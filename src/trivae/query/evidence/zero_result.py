"""零结果与取证不足的 Host 正向证据判定。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from trivae.query.evidence.models import INSUFFICIENT_EVIDENCE_KIND, NO_RESULT_KIND
from trivae.query.evidence.tool_records import ToolResultRecord
from trivae.retrieval.sql import is_auxiliary_message_statistic


def tool_results_have_result_facts(tool_results: tuple[ToolResultRecord, ...]) -> bool:
    """Host 判定当前 run 是否存在任何可引用的检索事实。

    message items 或非 schema 的 structured row（SQL rows/aggregate buckets/member
    candidates）都算事实；schema inspection tables[] 只是 metadata，不构成事实。
    这是 zero-result 候选的唯一放行依据，模型无法通过参数影响。
    """

    for record in tool_results:
        if record.message_items:
            return True
        if any(
            item.locator_kind == "row" and not item.locator.startswith("tables[")
            for item in record.structured_items
        ):
            return True
    return False


# 只有这些 Agent-facing retrieval 工具的成功空结果才能为 kind=no_result 提供
# positive proof；get_schema/find_members 等不产生候选集合完整性的证据。
_RETRIEVAL_TOOL_NAMES = frozenset(
    {
        "lexical_search",
        "semantic_search",
        "hybrid_search",
        "search_messages",
        "get_recent_messages",
        "get_message_context",
        "web_search",
    }
)

# 这些 limitation 信号表示该次 retrieval 未能"完整确定地返回空集合"：
# 执行失败、部分覆盖、未知 coverage、被截断的结果集都不能支持"范围内没有数据"。
_INCOMPLETE_ZERO_SIGNALS = frozenset(
    {
        "tool_result_partial",
        "retrieval_partial",
        "retrieval_truncated",
        "unexpanded_forward_content",
    }
)


def _is_complete_empty_retrieval_record(record: ToolResultRecord) -> bool:
    """单个 retrieval record 是否构成“明确成功且完整确定为空”的证据。"""

    # error/partial envelope 一律不构成 proof；error_code 同时记录在 limitations。
    if record.status != "ok":
        return False
    for limitation in record.limitations:
        if limitation in _INCOMPLETE_ZERO_SIGNALS or limitation.startswith("tool_error:"):
            return False
        if limitation.startswith("coverage:") and limitation != "coverage:complete":
            return False
    return True


def _is_auxiliary_sql_aggregate(record: ToolResultRecord) -> bool:
    if record.tool_name != "execute_sql" or record.status != "ok" or record.limitations:
        return False
    if len(record.structured_items) != 1:
        return False
    item = record.structured_items[0]
    query = record.query_scope_snapshot.get("query")
    sql = query.get("sql") if isinstance(query, Mapping) else None
    return (
        item.locator_kind == "row"
        and isinstance(item.value_snapshot, Mapping)
        and isinstance(sql, str)
        and is_auxiliary_message_statistic(sql, item.value_snapshot)
    )


def classify_empty_result(
    tool_results: tuple[ToolResultRecord, ...],
) -> Literal["no_result", "insufficient_evidence"] | None:
    """根据检索执行事实决定唯一允许的空结果类型，None 表示没有空结果证明。"""

    retrieval_records = [record for record in tool_results if record.tool_name in _RETRIEVAL_TOOL_NAMES]
    if not retrieval_records:
        return None
    if not all(_is_complete_empty_retrieval_record(record) for record in retrieval_records):
        if any(record.status == "error" for record in tool_results) or tool_results_have_result_facts(tool_results):
            return None
        return INSUFFICIENT_EVIDENCE_KIND
    if not tool_results_have_result_facts(tool_results):
        return NO_RESULT_KIND
    # get_recent_messages 对明确时间窗返回 complete/0 时，SQL 的聚合统计行不表示
    # 该时间窗存在消息。其他检索和任意消息/非聚合行仍按原契约拒绝 no_result。
    has_empty_window = any(
        record.tool_name == "get_recent_messages"
        and record.query_scope_snapshot.get("total_hits") == 0
        and isinstance(record.query_scope_snapshot.get("resolved_time_range"), Mapping)
        and type(record.query_scope_snapshot.get("start_timestamp")) is int
        and type(record.query_scope_snapshot.get("end_timestamp")) is int
        for record in retrieval_records
    )
    if not has_empty_window or any(record.message_items for record in tool_results):
        return None
    if all(
        record.tool_name == "get_schema"
        or not record.structured_items
        or _is_auxiliary_sql_aggregate(record)
        for record in tool_results
    ):
        return NO_RESULT_KIND
    return None


def has_verified_zero_result_evidence(tool_results: tuple[ToolResultRecord, ...]) -> bool:
    return classify_empty_result(tool_results) == NO_RESULT_KIND


def has_incomplete_empty_result_evidence(tool_results: tuple[ToolResultRecord, ...]) -> bool:
    return classify_empty_result(tool_results) == INSUFFICIENT_EVIDENCE_KIND
