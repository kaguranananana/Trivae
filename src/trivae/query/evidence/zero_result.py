from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from trivae.query.evidence.models import INSUFFICIENT_EVIDENCE_KIND, NO_RESULT_KIND
from trivae.query.evidence.tool_records import ToolResultRecord
from trivae.retrieval.sql import is_auxiliary_message_statistic


def tool_results_have_result_facts(tool_results: tuple[ToolResultRecord, ...]) -> bool:
    for record in tool_results:
        if record.message_items:
            return True
        if any(
            item.locator_kind == "row" and not item.locator.startswith("tables[")
            for item in record.structured_items
        ):
            return True
    return False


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

_INCOMPLETE_ZERO_SIGNALS = frozenset(
    {
        "tool_result_partial",
        "retrieval_partial",
        "retrieval_truncated",
        "unexpanded_forward_content",
    }
)


def _is_complete_empty_retrieval_record(record: ToolResultRecord) -> bool:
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
    retrieval_records = [record for record in tool_results if record.tool_name in _RETRIEVAL_TOOL_NAMES]
    if not retrieval_records:
        return None
    if not all(_is_complete_empty_retrieval_record(record) for record in retrieval_records):
        if any(record.status == "error" for record in tool_results) or tool_results_have_result_facts(tool_results):
            return None
        return INSUFFICIENT_EVIDENCE_KIND
    if not tool_results_have_result_facts(tool_results):
        return NO_RESULT_KIND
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
