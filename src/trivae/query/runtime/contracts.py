"""不依赖 Agent SDK 的 Runtime request/context/result 契约。"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Mapping, Protocol

from trivae.capabilities.contracts import (
    BEIJING_TIMEZONE,
    CapabilityContractError,
    CapabilityScopeError,
    ExecutionScope,
)
from trivae.capabilities.registry import CapabilityRegistry
from trivae.config.limits import DEFAULT_MAX_TOOL_ROUNDS
from trivae.query.evidence import ToolResultRecord
from trivae.query.evidence.transcript import SeenMessages
from trivae.query.runtime.budget import (
    ToolResultBudgetCall,
    ToolResultBudgetConfig,
    ToolResultBudgetPolicy,
    ToolResultBudgetSnapshot,
    compute_round_search_budget,
)
from trivae.retrieval.discussion import DiscussionSearch

SEARCH_TOOL_NAMES = frozenset({"search_messages", "lexical_search", "semantic_search", "hybrid_search"})
CalendarPeriod = Literal["today", "yesterday", "this_week", "last_week"]


class AgentRuntimeContractError(ValueError):
    """Runtime 请求违反公开契约。"""


class ModelBehaviorError(ValueError):
    """模型公开输出违反 Runtime 约定，必须被归类为可见的失败终态。"""


@dataclass(frozen=True)
class ModelContextMessage:
    """模型可见的有限历史消息；trusted scope 不允许通过这个类型传入。"""

    role: Literal["user", "assistant"]
    content: str

    def __post_init__(self) -> None:
        """在 runtime 边界拒绝空内容，避免把无效上下文送给 provider。"""

        if self.role not in ("user", "assistant"):
            raise AgentRuntimeContractError("model context role must be user or assistant")
        if not isinstance(self.content, str) or not self.content.strip():
            raise AgentRuntimeContractError("model context content must be a non-empty string")
        object.__setattr__(self, "content", self.content.strip())


@dataclass(frozen=True)
class AgentRunRequest:
    """一次 Agent 执行所需的用户问题、trusted scope 和显式工具白名单。"""

    query: str
    scope: ExecutionScope
    # Application 的 QueryRequest 会显式编译 canonical surface；低层直接 caller 默认保留 legacy contract。
    available_capabilities: tuple[str, ...] = ("search_messages",)
    model_context: tuple[ModelContextMessage, ...] = ()
    request_id: str | None = None
    # Query 只通过本地对象传递 Trace operation，不把 collector 序列化到 provider input。
    trace_context: object | None = None
    # Evaluation-only trusted context window 上限；None 表示完全保持生产默认行为。
    context_window_limit: int | None = None
    evaluation_time: datetime | None = None

    def __post_init__(self) -> None:
        """在 Runtime 边界一次性校验用户 query 与 capability 名称。"""

        if not isinstance(self.query, str) or not self.query.strip():
            raise AgentRuntimeContractError("query must be a non-empty string")
        object.__setattr__(self, "query", self.query.strip())
        if self.evaluation_time is not None and (
            not isinstance(self.evaluation_time, datetime) or self.evaluation_time.utcoffset() is None
        ):
            raise AgentRuntimeContractError("evaluation_time must include a timezone")
        if not isinstance(self.scope, ExecutionScope):
            raise AgentRuntimeContractError("scope must be an ExecutionScope")
        if self.context_window_limit is not None and (
            isinstance(self.context_window_limit, bool)
            or not isinstance(self.context_window_limit, int)
            or self.context_window_limit < 0
        ):
            raise AgentRuntimeContractError(
                "context_window_limit must be a non-negative integer or null"
            )
        if not isinstance(self.available_capabilities, tuple):
            raise AgentRuntimeContractError("available_capabilities must be a tuple")
        if any(not isinstance(name, str) or not name for name in self.available_capabilities):
            raise AgentRuntimeContractError("available_capabilities must contain non-empty names")
        if len(set(self.available_capabilities)) != len(self.available_capabilities):
            raise AgentRuntimeContractError("available_capabilities must not contain duplicates")
        if not isinstance(self.model_context, tuple):
            raise AgentRuntimeContractError("model_context must be a tuple")
        if any(not isinstance(message, ModelContextMessage) for message in self.model_context):
            raise AgentRuntimeContractError("model_context must contain ModelContextMessage values")
        if self.request_id is not None:
            if not isinstance(self.request_id, str) or not self.request_id.strip():
                raise AgentRuntimeContractError("request_id must be a non-empty string when provided")
            object.__setattr__(self, "request_id", self.request_id.strip())


@dataclass(frozen=True)
class RuntimeToolCall:
    """Tool 调用的安全状态投影，不保留 SDK item 或原始参数。"""

    name: str
    status: Literal["ok", "partial", "error", "failed"]
    error_code: str | None = None
    tool_call_id: str | None = None
    round: int | None = None
    # M5 provenance 扩展放在原有字段之后，保留 M4 positional projection 的顺序。
    tool_result_id: str | None = None
    # model projection 只记录 Host 的 bounded estimate；provider 原始 tool-result token 可能 unavailable。
    model_result_estimated_tokens: int | None = None
    model_result_truncated: bool | None = None
    model_result_omitted_hit_messages: int | None = None
    model_result_omitted_context_messages: int | None = None
    tool_result_budget: ToolResultBudgetSnapshot | None = None
    # model projection 的消息覆盖单独记录，不能与 retrieval returned count 混为一谈。
    model_result_projected_messages: int | None = None
    model_result_omitted_messages: int | None = None

    @property
    def tool_round(self) -> int | None:
        """提供语义化读取名，内部仍保持最小 round 投影字段。"""

        return self.round


@dataclass
class RuntimeContext:
    """进程内 local context；不会自动序列化到模型 prompt。"""

    scope: ExecutionScope
    capability_registry: CapabilityRegistry
    available_capabilities: tuple[str, ...]
    tool_calls: list[RuntimeToolCall] = field(default_factory=list)
    tool_rounds: int = 0
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS
    aborted: bool = False
    abort_event: object | None = None
    current_tool_round: int = 1
    # run_id 是当前执行的本地关联键，不把 provider call ID 当成公共身份。
    run_id: str = "run-unknown"
    # M5 的 tool locator 曾以 request_id 为前缀；保留该已验证的 locator 形状，
    # 但 run_id 本身仍由 Runtime 独立生成，二者不再混用为同一个 identity。
    tool_identity_prefix: str | None = None
    tool_results: list[ToolResultRecord] = field(default_factory=list)
    current_tool_call_id: str | None = None
    # observability operation context 只存在进程内，Tool adapter 可选地消费它。
    trace_context: object | None = None
    # Evaluation-only trusted context window 上限；None 表示完全保持生产默认行为。
    # 非 None 时 retrieval tool adapter 在构造 typed input 前钳制 context_before/after。
    context_window_limit: int | None = None
    # 每次 RuntimeContext 都拥有独立账本；直接构造 context 也遵循 dynamic unknown 的 16k shared fallback。
    tool_result_budget_policy: ToolResultBudgetPolicy = field(
        default_factory=lambda: ToolResultBudgetConfig().new_policy()
    )
    # provider call ID 只存在 adapter local context，用于把 SDK hook 对回 Trivae-owned identity。
    _provider_tool_call_ids: dict[str, str] = field(default_factory=dict, repr=False)
    _next_tool_call_number: int = field(default=0, repr=False)
    # 当前 SDK 响应的每个调用先预留一个预算错误结果，保证整轮协议能闭合。
    budget_stop_reservations: dict[str, ToolResultBudgetCall] = field(default_factory=dict, repr=False)
    # 同轮多路搜索共享剩余额度，非终轮保留后续补读原文与二次追查空间。
    pending_search_calls: set[str] = field(default_factory=set, repr=False)
    round_search_budget_remaining: int | None = field(default=None, repr=False)
    tool_result_budget_exhausted: bool = False
    # 同一次 Run 内已发给模型的消息去重表：(internal_message_id, content_offset) -> (首次 source_id, 字符长度, 是否为 full 视图)。
    seen_projected_messages: SeenMessages = field(default_factory=dict, repr=False)
    # 同一 Run 的异步工具调用共享顺序锁：既释放 FastAPI 事件循环，又保持同轮共享预算结算顺序确定。
    tool_execution_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    question: str = ""
    # 每次提问只取一次时钟，避免跨午夜或跨轮查询漂移；归档滚动窗口仍由 Capability 解析。
    query_time: datetime = field(default_factory=lambda: datetime.now(BEIJING_TIMEZONE))
    # 同轮同范围内按模型声明的独立搜索分配补搜词，键为 SDK call id。
    supplemental_keywords: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def configure_round_search_budget(
        self, search_calls: list[tuple[str, int]], *, all_search_calls: bool,
    ) -> None:
        """非终轮为检索类工具预留 40% 共享池给后续补读；终轮保持原全搜索批次均分语义。"""

        self.pending_search_calls.clear()
        self.round_search_budget_remaining = None
        remaining = self.tool_result_budget_policy.remaining_run_tool_evidence_budget
        if not search_calls or remaining is None:
            return
        if self.tool_rounds + 1 >= self.max_tool_rounds:
            if len(search_calls) > 1 and all_search_calls:
                self.pending_search_calls.update(call_id for call_id, _ in search_calls)
            return
        self.pending_search_calls.update(call_id for call_id, _ in search_calls)
        self.round_search_budget_remaining = compute_round_search_budget(
            remaining=remaining,
            minimum_total=sum(minimum for _, minimum in search_calls),
            tool_rounds=self.tool_rounds,
            max_tool_rounds=self.max_tool_rounds,
        )

    def search_call_budget_limit(self, tool_call_id: str, minimum: int) -> int | None:
        """返回本轮待执行检索调用的单次预算上限；非检索调用不受本轮搜索池限流。"""

        remaining = self.tool_result_budget_policy.remaining_run_tool_evidence_budget
        if tool_call_id not in self.pending_search_calls or remaining is None:
            return None
        if self.round_search_budget_remaining is None:
            return max(1, remaining // len(self.pending_search_calls))
        pool = min(remaining, self.round_search_budget_remaining)
        return max(1, min(remaining, max(minimum, pool // len(self.pending_search_calls))))

    def consume_search_call_budget(self, tool_call_id: str, estimated_tokens: int) -> None:
        """结算单次检索调用后释放剩余本轮搜索配额给同轮其余检索。"""

        if tool_call_id not in self.pending_search_calls:
            return
        self.pending_search_calls.discard(tool_call_id)
        if self.round_search_budget_remaining is not None:
            self.round_search_budget_remaining = max(0, self.round_search_budget_remaining - estimated_tokens)

    def discussion_options(
        self, call_id: str | None, before: int | None, after: int | None,
    ) -> DiscussionSearch:
        extras = self.supplemental_keywords.get(call_id, ()) if call_id else ()
        return DiscussionSearch(extras, compact_neighbors=before is None and after is None)

    def time_bounds(
        self, calendar: CalendarPeriod | None, start: int | None, end: int | None,
    ) -> tuple[int | None, int | None]:
        """把明确的自然日意图编译为既有左闭右开时间参数，后续仍接受 trusted scope 校验。"""
        if calendar is None:
            return start, end
        if start is not None or end is not None:
            raise CapabilityContractError("calendar cannot be combined with timestamps")
        now = self.query_time.astimezone(BEIJING_TIMEZONE)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        monday = today - timedelta(days=today.weekday())
        if calendar == "yesterday":
            begin, stop = today - timedelta(days=1), today
        elif calendar == "last_week":
            begin, stop = monday - timedelta(weeks=1), monday
        elif calendar in ("today", "this_week"):
            begin = today if calendar == "today" else monday
            stop = now + timedelta(milliseconds=1)
        else:
            raise CapabilityContractError("unknown calendar period")
        # 日历由 Host 展开，只查询与权限相交的部分。显式时间戳仍由 Capability 原样校验。
        lower, upper = int(begin.timestamp() * 1000), int(stop.timestamp() * 1000)
        if self.scope.start_timestamp is not None:
            lower = max(lower, self.scope.start_timestamp)
        if self.scope.end_timestamp is not None:
            upper = min(upper, self.scope.end_timestamp)
        if lower >= upper:
            raise CapabilityScopeError("calendar period is outside trusted scope")
        return lower, upper

    def resolve_tool_call_id(self, provider_tool_call_id: str | None) -> str:
        """为一次 SDK tool call 分配稳定的 Trivae-owned identity。"""

        if provider_tool_call_id is None and self.current_tool_call_id is not None:
            return self.current_tool_call_id
        if provider_tool_call_id is not None:
            existing = self._provider_tool_call_ids.get(provider_tool_call_id)
            if existing is not None:
                self.current_tool_call_id = existing
                return existing
        self._next_tool_call_number += 1
        identity_prefix = self.tool_identity_prefix or self.run_id
        local_id = f"{identity_prefix}/tool-call/{self._next_tool_call_number}"
        if provider_tool_call_id is not None:
            self._provider_tool_call_ids[provider_tool_call_id] = local_id
        self.current_tool_call_id = local_id
        return local_id

    def allocate_tool_call_id(self, provider_tool_call_id: str | None) -> str:
        """在 tool-start 边界为缺少 provider ID 的调用强制分配新 identity。"""

        if provider_tool_call_id is not None:
            return self.resolve_tool_call_id(provider_tool_call_id)
        self._next_tool_call_number += 1
        identity_prefix = self.tool_identity_prefix or self.run_id
        local_id = f"{identity_prefix}/tool-call/{self._next_tool_call_number}"
        self.current_tool_call_id = local_id
        return local_id

    def resolve_context_message_id(self, *, source_id: str | None, message_id: str | None) -> str:
        """两种字段只收一个。保留编号命名空间，禁止把未展示的编号当作库中 ID 回查。"""

        if (source_id is None) == (message_id is None):
            raise CapabilityContractError("provide exactly one of source_id or message_id")
        if message_id is None:
            assert source_id is not None
            return self.resolve_message_source_handle(source_id)
        locator = message_id.strip()
        if re.fullmatch(r"[ms][0-9]+-[0-9]+", locator):
            return self.resolve_message_source_handle(locator)
        return locator

    def resolve_message_source_handle(self, source_id: str) -> str:
        """将模型 source handle 解析为 context tool 所需的 canonical message ID。"""

        matches: list[str] = []
        for record in self.tool_results:
            resolved = record.resolve_source_handle(source_id)
            if resolved is None:
                continue
            if resolved[0] != "message":
                raise CapabilityContractError("source handle does not identify a message")
            message = getattr(resolved[1], "message", None)
            internal_message_id = getattr(message, "internal_message_id", None)
            if not isinstance(internal_message_id, str) or not internal_message_id:
                raise AgentRuntimeContractError("source handle resolved to an invalid message projection")
            matches.append(internal_message_id)
        if not matches:
            raise CapabilityContractError("source handle does not identify a current message")
        if len(matches) > 1:
            raise AgentRuntimeContractError("source handle identifies multiple current messages")
        return matches[0]


@dataclass(frozen=True)
class RuntimeErrorInfo:
    """Runtime terminal error 的可见、非敏感投影。"""

    code: str
    message: str
    stage: str = "runtime"
    category: str | None = None
    diagnostic_type: str | None = None
    # 只记录异常类型名，便于 Trace 区分 provider/runtime 根因，不传播异常正文。
    exception_type: str | None = None


@dataclass(frozen=True)
class RuntimeResult:
    """Agent Runtime 的稳定输出；不暴露 SDK result、exception 或 client。"""

    final_answer: str | None
    provider: str
    model: str
    termination: Literal["completed", "max_turns_exceeded", "failed", "aborted"]
    tool_calls: tuple[RuntimeToolCall, ...]
    error: RuntimeErrorInfo | None = None
    usage: Mapping[str, int | float] | None = None
    tool_rounds: int = 0
    # M5 只携带 bounded provenance projection，不携带 SDK raw result。
    run_id: str | None = None
    tool_results: tuple[ToolResultRecord, ...] = ()

    @property
    def answer(self) -> str | None:
        """提供简短只读别名，仍返回同一个 Trivae-owned answer。"""

        return self.final_answer

    @property
    def tool_count(self) -> int:
        """返回已进入本地 tool adapter 的调用数量。"""

        return len(self.tool_calls)


@dataclass(frozen=True)
class RuntimeEvent:
    """跨 Runtime adapter 的稳定事件；payload 只允许安全的普通值。"""

    type: Literal[
        "run_started",
        "turn_started",
        "thinking_delta",
        "thinking_completed",
        "content_delta",
        "tool_started",
        "tool_completed",
        "model_output",
        "turn_completed",
        "usage_update",
        "finalizing",
        "completed",
        "failed",
        "aborted",
    ]
    provider: str
    model: str
    sequence: int
    text: str | None = None
    # thinking_delta 的可见性来源：public_summary 是 provider 公开 summary；
    # provider_reasoning 是 provider/SDK 实际下发且应用层合法获得的 reasoning text。
    # 两者都只透传 provider 真实返回的内容，不反推、不伪造 hidden CoT。
    thinking_visibility: Literal["public_summary", "provider_reasoning"] = "public_summary"
    tool_call: RuntimeToolCall | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    # Tool 完成事件携带同一调用的 canonical bounded record，供接口层生成安全明细。
    tool_result: ToolResultRecord | None = None
    result: RuntimeResult | None = None
    tool_round: int | None = None
    usage: Mapping[str, int | float] | None = None
    # 下面三个字段是 additive，供 Trace mapper 关联 run identity 与 model-visible facts。
    run_id: str | None = None
    model_visible_context: tuple[Mapping[str, object], ...] | None = None
    # 这是模型公开产生的 message/tool action，不包含 provider 内部 reasoning 或 SDK raw object。
    observable_output: tuple[Mapping[str, object], ...] | None = None
    # Provider response 的 bounded shape/status/usage 诊断，正文和 hidden reasoning 永不进入这里。
    provider_observation: Mapping[str, object] | None = None
    # 明确区分工具轮次耗尽与 Tool Result Token 耗尽，不借用模型回合编号表达预算种类。
    budget_kind: Literal["tool_rounds", "tool_result_tokens"] | None = None


class AgentRuntime(Protocol):
    """Trivae-owned 的异步 Runtime 边界。"""

    async def run(self, request: AgentRunRequest) -> RuntimeResult:
        """执行一次 bounded Agent run。"""
