"""运行时模型热切换管理器：按控制面配置按需构造并复用 AgentRuntime 与 QueryOrchestrator。"""

from __future__ import annotations

import hashlib
import inspect
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from trivae.auth import chatgpt_auth_epoch
from trivae.bootstrap.status import ProviderReadiness
from trivae.capabilities.registry import CapabilityRegistry
from trivae.config.runtime_control import RuntimeControlConfig, resolve_effective_model_settings
from trivae.config.runtime_control_store import RuntimeControlStore
from trivae.config.settings import ModelSettings, SettingsError
from trivae.query.calibration import EvidenceAnswerCalibrator
from trivae.query.orchestrator import QueryOrchestrator
from trivae.query.runtime.contracts import AgentRuntime


def _settings_signature(settings: ModelSettings, *, chatgpt_epoch: object = None) -> tuple[object, ...]:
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
        settings.discovered_context_window_tokens,
        settings.run_tool_evidence_budget,
        chatgpt_epoch,
    )


async def _close_runtime(runtime: AgentRuntime) -> None:
    closer = getattr(runtime, "aclose", None)
    if callable(closer):
        result = closer()
        if inspect.isawaitable(result):
            await result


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
        database_path: Path | None = None,
    ) -> None:
        self._capability_registry = capability_registry
        self._control_store = control_store
        self._control_store_getter = control_store_getter
        self._channel = channel
        self._database_path = database_path
        self._pinned_runtime = pinned_runtime
        self._pinned_orchestrator: QueryOrchestrator | None = None
        self._lock = threading.RLock()
        self._cache: dict[tuple[object, ...], tuple[AgentRuntime, QueryOrchestrator]] = {}
        self._in_flight: dict[int, int] = {}
        self._retired: dict[int, AgentRuntime] = {}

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
            epoch = chatgpt_auth_epoch() if settings.provider == "chatgpt-plan" else None
            signature = _settings_signature(settings, chatgpt_epoch=epoch)
            cached = self._cache.get(signature)
            if cached is not None:
                return cached

            if settings.provider == "chatgpt-plan":
                stale_keys = [key for key in self._cache if key and key[0] == "chatgpt-plan" and key[-1] != epoch]
                for stale_key in stale_keys:
                    stale_entry = self._cache.pop(stale_key, None)
                    if stale_entry is not None:
                        self._retired[id(stale_entry[0])] = stale_entry[0]

            from trivae.query.runtime.openai_adapter import OpenAIAgentsRuntimeAdapter

            runtime = OpenAIAgentsRuntimeAdapter(
                capability_registry=self._capability_registry,
                settings=settings,
            )
            orchestrator = self._build_orchestrator(runtime)
            # 最多保留 8 个近期热切组合，覆盖多模型 × 推理档位切换且限制 HTTP client 数量。
            if len(self._cache) >= 8:
                oldest_key = next(iter(self._cache))
                oldest_entry = self._cache.pop(oldest_key, None)
                if oldest_entry is not None:
                    self._retired[id(oldest_entry[0])] = oldest_entry[0]
            self._cache[signature] = (runtime, orchestrator)
            return runtime, orchestrator

    @asynccontextmanager
    async def lease_runtime_and_orchestrator(
        self,
        *,
        group_id: str | None = None,
        model_profile_id: str | None = None,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[tuple[AgentRuntime, QueryOrchestrator]]:
        """在查询期间租借 Runtime；切号淘汰只移出缓存，待最后一个在途使用者释放后再关闭。"""

        with self._lock:
            runtime, orchestrator = self.get_runtime_and_orchestrator(
                group_id=group_id,
                model_profile_id=model_profile_id,
                reasoning_effort=reasoning_effort,
            )
            tracked = runtime is not self._pinned_runtime
            if tracked:
                rid = id(runtime)
                self._in_flight[rid] = self._in_flight.get(rid, 0) + 1
            idle_retired = self._drain_idle_retired_locked()
        for retired in idle_retired:
            await _close_runtime(retired)
        try:
            yield runtime, orchestrator
        finally:
            to_close: list[AgentRuntime] = []
            if tracked:
                with self._lock:
                    rid = id(runtime)
                    remaining = self._in_flight.get(rid, 0) - 1
                    if remaining > 0:
                        self._in_flight[rid] = remaining
                    else:
                        self._in_flight.pop(rid, None)
                        retired_rt = self._retired.pop(rid, None)
                        if retired_rt is not None:
                            to_close.append(retired_rt)
            for retired in to_close:
                await _close_runtime(retired)

    def _drain_idle_retired_locked(self) -> list[AgentRuntime]:
        idle_ids = [rid for rid in self._retired if self._in_flight.get(rid, 0) <= 0]
        return [self._retired.pop(rid) for rid in idle_ids]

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
            database_path=self._database_path,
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

    async def invalidate_chatgpt(self) -> None:
        """切号或重新授权后将已缓存的 ChatGPT Runtime 移出缓存；无在途查询时立即关闭，否则延迟到最后一个查询结束后关闭。"""

        with self._lock:
            keys = [key for key in self._cache if key and key[0] == "chatgpt-plan"]
            to_close: list[AgentRuntime] = []
            for key in keys:
                entry = self._cache.pop(key, None)
                if entry is None:
                    continue
                runtime = entry[0]
                rid = id(runtime)
                if self._in_flight.get(rid, 0) > 0:
                    self._retired[rid] = runtime
                else:
                    to_close.append(runtime)
            to_close.extend(self._drain_idle_retired_locked())
        for runtime in to_close:
            await _close_runtime(runtime)

    async def aclose(self) -> None:
        with self._lock:
            runtimes: list[AgentRuntime] = []
            if self._pinned_runtime is not None:
                runtimes.append(self._pinned_runtime)
            runtimes.extend(runtime for runtime, _ in self._cache.values())
            runtimes.extend(self._retired.values())
            self._cache.clear()
            self._retired.clear()
            self._in_flight.clear()
            self._pinned_orchestrator = None
        for runtime in runtimes:
            await _close_runtime(runtime)


__all__ = ["DynamicRuntimeManager"]
