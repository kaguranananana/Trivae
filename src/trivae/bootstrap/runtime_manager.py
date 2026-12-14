"""运行时模型热切换管理器：按控制面配置按需构造并复用 AgentRuntime 与 QueryOrchestrator。"""

from __future__ import annotations

import hashlib
import inspect
import threading
from collections.abc import Callable
from typing import Literal

from trivae.bootstrap.status import ProviderReadiness
from trivae.capabilities.registry import CapabilityRegistry
from trivae.config.runtime_control import RuntimeControlConfig, resolve_effective_model_settings
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.config.settings import ModelSettings, SettingsError
from trivae.query.calibration import EvidenceAnswerCalibrator
from trivae.query.orchestrator import QueryOrchestrator
from trivae.query.runtime.contracts import AgentRuntime


def _settings_signature(settings: ModelSettings) -> tuple[object, ...]:
    return (
        settings.provider,
        settings.model_name,
        settings.base_url,
        hashlib.sha256(settings.api_key.encode()).digest(),
        settings.model_profile,
        settings.max_turns,
        settings.max_tool_rounds,
        settings.max_output_tokens,
        settings.completion_max_tokens,
        settings.chatgpt_reasoning_effort,
        settings.reasoning_effort,
        settings.answer_calibration_enabled,
        settings.tool_result_budget_mode,
        settings.model_context_window_tokens,
        settings.run_tool_evidence_budget,
    )


class DynamicRuntimeManager:
    """按最新 RuntimeControlConfig 热切换主模型，固定注入 runtime 时完全透传。"""

    def __init__(
        self,
        *,
        capability_registry: CapabilityRegistry,
        control_store: RuntimeControlStore | None = None,
        control_store_getter: Callable[[], RuntimeControlStore | None] | None = None,
        channel: Literal["web", "onebot"] = "web",
        pinned_runtime: AgentRuntime | None = None,
    ) -> None:
        self._capability_registry = capability_registry
        self._control_store = control_store
        self._control_store_getter = control_store_getter
        self._channel = channel
        self._pinned_runtime = pinned_runtime
        self._pinned_orchestrator: QueryOrchestrator | None = None
        self._lock = threading.RLock()
        self._cache: dict[tuple[object, ...], tuple[AgentRuntime, QueryOrchestrator]] = {}

    @property
    def pinned_runtime(self) -> AgentRuntime | None:
        return self._pinned_runtime

    @pinned_runtime.setter
    def pinned_runtime(self, runtime: AgentRuntime | None) -> None:
        with self._lock:
            self._pinned_runtime = runtime
            self._pinned_orchestrator = None

    def resolve_provider_readiness(self, *, group_id: str | None = None) -> ProviderReadiness:
        """基于当前生效配置计算 Provider 就绪态（不发起网络请求）。"""

        try:
            settings = self._resolve_settings(group_id=group_id)
            return ProviderReadiness.from_settings(settings)
        except SettingsError as exc:
            return ProviderReadiness.not_configured(type(exc).__name__, str(exc))

    def get_runtime_and_orchestrator(
        self,
        *,
        group_id: str | None = None,
        model_profile_id: str | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[AgentRuntime, QueryOrchestrator]:
        with self._lock:
            if self._pinned_runtime is not None:
                if self._pinned_orchestrator is None:
                    self._pinned_orchestrator = self._build_orchestrator(self._pinned_runtime)
                return self._pinned_runtime, self._pinned_orchestrator

            settings = self._resolve_settings(
                group_id=group_id,
                model_profile_id=model_profile_id,
                reasoning_effort=reasoning_effort,
            )
            signature = _settings_signature(settings)
            cached = self._cache.get(signature)
            if cached is not None:
                return cached

            from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

            runtime = OpenAIAgentsRuntimeAdapter(
                capability_registry=self._capability_registry,
                settings=settings,
            )
            orchestrator = self._build_orchestrator(runtime)
            # 最多保留 8 个近期热切组合，覆盖多模型 × 推理档位切换且限制 HTTP client 数量。
            if len(self._cache) >= 8:
                oldest_key = next(iter(self._cache))
                self._cache.pop(oldest_key, None)
            self._cache[signature] = (runtime, orchestrator)
            return runtime, orchestrator

    def get_runtime(
        self,
        *,
        group_id: str | None = None,
        model_profile_id: str | None = None,
        reasoning_effort: str | None = None,
    ) -> AgentRuntime:
        runtime, _ = self.get_runtime_and_orchestrator(
            group_id=group_id,
            model_profile_id=model_profile_id,
            reasoning_effort=reasoning_effort,
        )
        return runtime

    def _resolve_settings(
        self,
        *,
        group_id: str | None = None,
        model_profile_id: str | None = None,
        reasoning_effort: str | None = None,
    ) -> ModelSettings:
        store = self._control_store
        if store is None and self._control_store_getter is not None:
            store = self._control_store_getter()
        config = store.read_config() if store else RuntimeControlConfig()
        return resolve_effective_model_settings(
            config,
            channel=self._channel,
            group_id=group_id,
            model_id_override=model_profile_id,
            reasoning_effort_override=reasoning_effort,
        )

    def _build_orchestrator(self, runtime: AgentRuntime) -> QueryOrchestrator:
        calibration_completion = (
            getattr(runtime, "complete_calibration_text_with_observation", None)
            if getattr(runtime, "supports_answer_calibration", False)
            else None
        )
        calibrator = EvidenceAnswerCalibrator(calibration_completion) if callable(calibration_completion) else None
        return QueryOrchestrator(
            runtime,
            capability_names=self._capability_registry.names(),
            calibrator=calibrator,
        )

    async def aclose(self) -> None:
        with self._lock:
            runtimes: list[AgentRuntime] = []
            if self._pinned_runtime is not None:
                runtimes.append(self._pinned_runtime)
            runtimes.extend(runtime for runtime, _ in self._cache.values())
            self._cache.clear()
            self._pinned_orchestrator = None
        for runtime in runtimes:
            closer = getattr(runtime, "aclose", None)
            if callable(closer):
                result = closer()
                if inspect.isawaitable(result):
                    await result


__all__ = ["DynamicRuntimeManager"]
