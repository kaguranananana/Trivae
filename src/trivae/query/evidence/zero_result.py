"""零结果与取证不足的 Host 正向证据判定。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal

from trivae.query.evidence.models import INSUFFICIENT_EVIDENCE_KIND, NO_RESULT_KIND
from trivae.query.evidence.tool_records import ToolResultRecord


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


def _is_auxiliary_sql_aggregate(
    record: ToolResultRecord,
    *,
    start_timestamp: int,
    end_timestamp: int,
) -> bool:
    """区分 SQL 统计行和实际候选消息；零结果仍由完整时间窗检索证明。"""

    if record.tool_name != "execute_sql" or record.status != "ok" or record.limitations:
        return False
    query = record.query_scope_snapshot.get("query")
    sql = query.get("sql") if isinstance(query, Mapping) else None
    # SQL row 本身仍是可引用事实；这里只允许以聚合函数开头的数值统计作为辅助诊断。
    if not isinstance(sql, str) or re.match(r"^\s*SELECT\s+(COUNT|MIN|MAX)\s*\(", sql, re.I) is None:
        return False
    for item in record.structured_items:
        if item.locator_kind != "row" or not isinstance(item.value_snapshot, Mapping):
            return False
        values = tuple(item.value_snapshot.values())
        # 文本/消息列不是纯统计，不能绕过 no_result 的候选事实拒绝规则。
        if any(value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))) for value in values):
            return False
        # 同一时间窗的正计数与零条检索相冲突，必须显式拒绝而非猜测哪边正确。
        if str(start_timestamp) in sql and str(end_timestamp) in sql:
            if any(isinstance(value, (int, float)) and value > 0 for value in values):
                return False
    return True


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
    recent = next(
        (
            record for record in retrieval_records
            if record.tool_name == "get_recent_messages"
            and record.query_scope_snapshot.get("total_hits") == 0
            and isinstance(record.query_scope_snapshot.get("resolved_time_range"), Mapping)
        ),
        None,
    )
    if recent is None or any(record.message_items for record in tool_results):
        return None
    start = recent.query_scope_snapshot.get("start_timestamp")
    end = recent.query_scope_snapshot.get("end_timestamp")
    if not isinstance(start, int) or not isinstance(end, int):
        return None
    if all(
        record.tool_name == "get_schema"
        or not record.structured_items
        or _is_auxiliary_sql_aggregate(record, start_timestamp=start, end_timestamp=end)
        for record in tool_results
    ):
        return NO_RESULT_KIND
    return None


def has_verified_zero_result_evidence(tool_results: tuple[ToolResultRecord, ...]) -> bool:
    return classify_empty_result(tool_results) == NO_RESULT_KIND


def has_incomplete_empty_result_evidence(tool_results: tuple[ToolResultRecord, ...]) -> bool:
    return classify_empty_result(tool_results) == INSUFFICIENT_EVIDENCE_KIND
