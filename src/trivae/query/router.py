"""两路 Query Router：先结构化判断，再按需使用受约束的 LLM 分类。"""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass, replace
from time import perf_counter
from typing import Literal, Mapping, Protocol

from trivae.query.completion import CompletionCallback, CompletionProviderError, invoke_completion
from trivae.query.contracts import QueryContext

RouteName = Literal["standard_execution", "planned_execution"]
RouteSource = Literal["rule", "llm", "evaluation_override"]
RouterInput = QueryContext


@dataclass(frozen=True)
class RouteDecision:
    """Router 的安全决定；不会携带工具参数、数据库结果或 trusted scope。"""

    route: RouteName
    confidence: float
    source: RouteSource
    reason: str
    degraded: bool = False
    degradation_code: str | None = None
    usage: Mapping[str, int | float] | None = None
    provider: str | None = None
    model: str | None = None
    primary_latency_ms: float | None = None
    provider_error_type: str | None = None
    # 只接受 Provider 边界已经脱敏的传输事实，不保存凭证或原始 SDK 对象。
    provider_transport: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        """把 Router output 限制为两个 route 与有界的普通 metadata。"""

        if self.route not in ("standard_execution", "planned_execution"):
            raise ValueError("route must be standard_execution or planned_execution")
        if self.source not in ("rule", "llm", "evaluation_override"):
            raise ValueError("route source must be rule, llm, or evaluation_override")
        if isinstance(self.confidence, bool) or not isinstance(self.confidence, (int, float)):
            raise ValueError("route confidence must be numeric")
        if not math.isfinite(float(self.confidence)) or not 0 <= self.confidence <= 1:
            raise ValueError("route confidence must be between 0 and 1")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("route reason must be non-empty")
        if self.degraded and not self.degradation_code:
            raise ValueError("degraded route must have a degradation code")
        if self.primary_latency_ms is not None and (
            not math.isfinite(self.primary_latency_ms) or self.primary_latency_ms < 0
        ):
            raise ValueError("primary router latency must be finite and non-negative")
        if self.provider_error_type is not None and not self.provider_error_type.strip():
            raise ValueError("provider error type must be non-empty when present")


class Router(Protocol):
    """Provider-neutral Router boundary。"""

    async def route(self, context: RouterInput) -> RouteDecision:
        """选择 standard 或 planned execution。"""


def router_context_projection(context: RouterInput) -> dict[str, object]:
    """生成既有 Router 可见状态；不包含 ExecutionScope 或 Capability inventory。"""

    projected: dict[str, object] = {
        "query": context.query,
        "locale": context.locale,
        "prior_model_context": [
            {"role": message.role, "content": message.content}
            for message in context.prior_context
        ],
        "data_snapshot": dict(context.data_snapshot),
    }
    return json.loads(json.dumps(projected, ensure_ascii=False, default=str))


class RuleRouter:
    """以任务结构判断 route，避免单关键词业务特判。"""

    _STRUCTURED_QUERY = re.compile(
        r"(多少|数量|计数|统计|发言最多|发言量|排名|排名|总数|最近\s*\d+\s*(条|条消息)|每天的?发言)"
    )
    _RECOVERY = re.compile(r"(恢复|补充|完整上下文|前后文|继续调查|重新检索|追踪讨论|找回遗漏)")
    _MULTI_GOAL = re.compile(r"(并且|同时|以及|不仅.+还|先.+再|分别.+(?:并|以及)|并分析)")
    _TEMPORAL_CHANGE = re.compile(r"(从.+到.+(?:变化|演变|转变)|前后.+变化|期间.+后来|趋势(?:变化|演变))")
    _EVIDENCE_CHAIN = re.compile(r"(证据链|完整证据|依据.+判断|找出.+(?:并|然后).+(?:解释|判断|比较)|定位.+(?:然后|再))")
    _DEPENDENT_SEMANTIC = re.compile(r"(哪些.+为什么|比较.+并(?:说明|解释|判断)|关联.+原因|围绕.+追踪)")

    def __init__(
        self,
        completion: CompletionCallback | None = None,
        *,
        completion_timeout_seconds: float = 10.0,
    ) -> None:
        if completion_timeout_seconds <= 0:
            raise ValueError("router provider timeouts must be positive")
        self._completion = completion
        self._completion_timeout_seconds = completion_timeout_seconds

    async def route(self, context: RouterInput) -> RouteDecision:
        """先保留 deterministic Rule，低置信度时回落到 strict-JSON LLM 分类。"""

        route_started = perf_counter()
        static_decision = self._rule_decision(context.query)
        if static_decision.confidence >= 0.8:
            return replace(static_decision, primary_latency_ms=_elapsed_ms(route_started))
        return await self._route_llm(context, static_decision, route_started)

    async def _route_llm(
        self,
        context: RouterInput,
        static_decision: RouteDecision,
        route_started: float,
    ) -> RouteDecision:
        """运行 strict-JSON fallback，并把调用错误与输出错误分别标记。"""

        if self._completion is None:
            return replace(static_decision, primary_latency_ms=_elapsed_ms(route_started))
        try:
            result = await asyncio.wait_for(
                invoke_completion(self._completion, self._build_prompt(context)),
                timeout=self._completion_timeout_seconds,
            )
        except asyncio.TimeoutError:
            return replace(
                static_decision,
                degraded=True,
                degradation_code="ROUTER_COMPLETION_TIMEOUT",
                primary_latency_ms=_elapsed_ms(route_started),
            )
        except Exception as exc:
            observation = exc.completion_observation if isinstance(exc, CompletionProviderError) else None
            if isinstance(exc, CompletionProviderError) and exc.stops_inference:
                exc.origin_stage = "router"
                raise
            return replace(
                static_decision,
                degraded=True,
                degradation_code="ROUTER_COMPLETION_PROVIDER_ERROR",
                primary_latency_ms=_elapsed_ms(route_started),
                provider_error_type=type(exc).__name__,
                provider=None if observation is None else observation.provider,
                model=None if observation is None else observation.model,
                provider_transport=None if observation is None else observation.transport,
            )
        observation = result.observation
        try:
            if not isinstance(result.content, str) or not result.content.strip():
                raise ValueError("router completion returned no text")
            decision = self._parse_completion(result.content)
        except Exception:
            return replace(
                static_decision,
                degraded=True,
                degradation_code="ROUTER_COMPLETION_INVALID",
                primary_latency_ms=_elapsed_ms(route_started),
                usage=None if observation is None else observation.usage,
                provider=None if observation is None else observation.provider,
                model=None if observation is None else observation.model,
                provider_transport=None if observation is None else observation.transport,
            )
        return replace(
            decision,
            usage=None if observation is None else observation.usage,
            provider=None if observation is None else observation.provider,
            model=None if observation is None else observation.model,
            primary_latency_ms=_elapsed_ms(route_started),
            provider_transport=None if observation is None else observation.transport,
        )

    @classmethod
    def _rule_decision(cls, query: str) -> RouteDecision:
        """按多个任务结构信号判断，单一“分析/总结”词不改变标准路径。"""

        if cls._STRUCTURED_QUERY.search(query) and not cls._has_planning_signal(query):
            return RouteDecision(
                route="standard_execution",
                confidence=0.95,
                source="rule",
                reason="structured lookup or aggregation can use the standard execution path",
            )

        signals = sum(
            bool(pattern.search(query))
            for pattern in (
                cls._MULTI_GOAL,
                cls._TEMPORAL_CHANGE,
                cls._EVIDENCE_CHAIN,
                cls._DEPENDENT_SEMANTIC,
            )
        )
        if cls._RECOVERY.search(query) or signals >= 2:
            return RouteDecision(
                route="planned_execution",
                confidence=0.92,
                source="rule",
                reason="the request contains dependent investigation or recovery structure",
            )

        return RouteDecision(
            route="standard_execution",
            confidence=0.45,
            source="rule",
            reason="no decisive multi-stage structure was detected; standard path is conservative",
        )

    @classmethod
    def _has_planning_signal(cls, query: str) -> bool:
        """识别统计问题中的真正多阶段要求，避免结构化查询被误路由。"""

        return bool(
            cls._RECOVERY.search(query)
            or cls._MULTI_GOAL.search(query)
            or cls._TEMPORAL_CHANGE.search(query)
            or cls._EVIDENCE_CHAIN.search(query)
            or cls._DEPENDENT_SEMANTIC.search(query)
        )

    @staticmethod
    def _build_prompt(context: RouterInput) -> str:
        """把已有 context projection 编译为 strict-JSON prompt。"""

        state = router_context_projection(context)
        prior_context = state["prior_model_context"]
        history = "\n".join(
            f"{message['role']}: {message['content']}"
            for message in prior_context
            if isinstance(message, Mapping)
        ) if isinstance(prior_context, list) else ""
        snapshot = json.dumps(state["data_snapshot"], ensure_ascii=False)
        return (
            "Classify the Trivae query into exactly one route. Return JSON only with keys "
            '`route` (standard_execution or planned_execution), `confidence` (0..1), and `reason`.\n'
            "Use planned_execution only when the query has dependent multi-stage investigation, "
            "temporal change plus evidence, or explicit context recovery. Simple lookup, count, "
            "ranking, or aggregation remains standard_execution.\n"
            f"locale: {state['locale']}\nquery: {state['query']}\n"
            f"prior model context:\n{history or '<none>'}\ndata snapshot: {snapshot}"
        )

    @staticmethod
    def _parse_completion(raw: str) -> RouteDecision:
        """严格解析 JSON；未知 route 或非法 confidence 进入 static degraded path。"""

        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("router completion must be a JSON object")
        route = payload.get("route")
        confidence = payload.get("confidence")
        reason = payload.get("reason")
        if route not in ("standard_execution", "planned_execution"):
            raise ValueError("router completion returned an unknown route")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise ValueError("router completion confidence must be numeric")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("router completion reason must be non-empty")
        return RouteDecision(
            route=route,
            confidence=max(0.0, min(1.0, float(confidence))),
            source="llm",
            reason=reason.strip()[:240],
        )


def _elapsed_ms(started_at: float) -> float:
    """统一将本地 monotonic elapsed 转换成 Trace 可接受的毫秒数。"""

    return max(0.0, (perf_counter() - started_at) * 1000)
