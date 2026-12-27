from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from agents import RunContextWrapper, function_tool
from agents.exceptions import ModelBehaviorError
from agents.tool_context import ToolContext
from pydantic import Field, TypeAdapter, WithJsonSchema

from trivae.capabilities.contracts import (
    CapabilityContractError,
    ExecuteSQLInput,
    FindMembersInput,
    GetMessageContextInput,
    GetRecentMessagesInput,
    GetSchemaInput,
    HybridSearchInput,
    RelativeTimeRange,
    SearchMessagesInput,
    SemanticSearchInput,
)
from trivae.capabilities.registry import CapabilityRegistry
from trivae.config.limits import (
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_LEXICAL_RESULT_LIMIT,
    DEFAULT_MEMBER_RESULT_LIMIT,
    DEFAULT_RECENT_MESSAGES_LIMIT,
    DEFAULT_SEMANTIC_RESULT_LIMIT,
    MAX_LEXICAL_RESULT_LIMIT,
    MAX_MEMBER_RESULT_LIMIT,
    MAX_MESSAGE_CONTENT_PAGE_CHARS,
    MAX_RECENT_MESSAGES_LIMIT,
    MAX_SEMANTIC_RESULT_LIMIT,
)
from trivae.query.runtime.contracts import CalendarPeriod, RuntimeContext
from trivae.query.runtime.tool_execution import (
    _bounded_limit,
    _clamp_context_window,
    _execute_sdk_tool,
    _patch_schema_bound,
    _validate_trusted_max_results,
    minimum_budget_stop_tokens,
    protect_tool_result_budget,
    reserve_budget_stop_results,
)
from trivae.retrieval.sql import MAX_SQL_RESULT_ROWS, SQL_QUERY_TIMEOUT_SECONDS


class _SDKToolAdapter:
    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry


def _opt_tuple(values: list[str] | None) -> tuple[str, ...] | None:
    return None if values is None else tuple(values)


class SearchMessagesSDKToolAdapter(_SDKToolAdapter):
    def __init__(self, registry: CapabilityRegistry, *, tool_name: str = "search_messages") -> None:
        super().__init__(registry)
        self.tool_name = tool_name

    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results, default_limit=DEFAULT_LEXICAL_RESULT_LIMIT, max_limit=MAX_LEXICAL_RESULT_LIMIT,
        )
        default_discussion = self.tool_name == "lexical_search"
        description = (
            "Exact FTS5 lexical search in Trivae messages. Best for names, URLs, repos, code, errors, and exact terms. "
            "Includes discussion context, linked replies, and name/version expansion by default (discussion=true); "
            "omit context_before/context_after for compact discussion neighbors, pass 0 for hits only, "
            "or pass explicit counts for raw neighbors. Set discussion=false for pure literal hits. "
            "Use calendar for named days. For bounded topics omit limit for broad recall. Limit counts hits only."
            if default_discussion
            else "Legacy exact lexical search; prefer lexical_search."
        )
        if trusted_max_results is not None:
            description += f" Max limit={effective_maximum}."

        @function_tool(name_override=self.tool_name, description_override=description, failure_error_function=None, strict_mode=False)
        async def search_messages(
            context: RunContextWrapper[RuntimeContext],
            keyword: str,
            session_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            start_timestamp: int | None = None,
            end_timestamp: int | None = None,
            calendar: CalendarPeriod | None = None,
            time_range: dict[str, object] | None = None,
            sender_user_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            message_types: Annotated[list[str] | None, Field(min_length=1)] = None,
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
            context_before: Annotated[int, Field(strict=True, ge=0)] | None = None,
            context_after: Annotated[int, Field(strict=True, ge=0)] | None = None,
            discussion: Annotated[bool, Field(strict=True)] = default_discussion,
            detail: Literal["index", "full"] = "index",
        ) -> dict[str, object]:
            """只接受 typed 字段；scope、registry 和 call identity 都来自 local context。"""

            def _build(rc: RuntimeContext) -> SearchMessagesInput:
                start, end = rc.time_bounds(calendar, start_timestamp, end_timestamp)
                before, after = _clamp_context_window(rc, context_before, context_after, discussion)
                return SearchMessagesInput(
                    discussion=rc.discussion_options(getattr(context, "tool_call_id", None), context_before, context_after) if discussion else None,
                    keyword=keyword, session_ids=_opt_tuple(session_ids), start_timestamp=start, end_timestamp=end,
                    time_range=time_range, sender_user_ids=_opt_tuple(sender_user_ids),
                    message_types=_opt_tuple(message_types), limit=limit, context_before=before, context_after=after,
                )

            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name=self.tool_name, build_request=_build, detail=detail
            )

        if trusted_max_results is not None:
            _patch_schema_bound(search_messages, self.tool_name, "limit", maximum=effective_maximum, default=default_limit)
        return search_messages


class LexicalSearchSDKToolAdapter(SearchMessagesSDKToolAdapter):
    def __init__(self, registry: CapabilityRegistry) -> None:
        super().__init__(registry, tool_name="lexical_search")


class SemanticSearchSDKToolAdapter(_SDKToolAdapter):
    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results, default_limit=DEFAULT_SEMANTIC_RESULT_LIMIT, max_limit=MAX_SEMANTIC_RESULT_LIMIT,
        )
        description = (
            "Semantic embedding search over conversation chunks with canonical message recovery. "
            "Best for paraphrases or vague memories without exact wording. "
            "Defaults to detail='index' with context=0; expand key anchors with get_message_context."
        )
        if trusted_max_results is not None:
            description += f" Max limit={effective_maximum}."

        @function_tool(name_override="semantic_search", description_override=description, failure_error_function=None, strict_mode=False)
        async def semantic_search(
            context: RunContextWrapper[RuntimeContext],
            query: Annotated[str, Field(strict=True, min_length=1, description="One non-empty semantic query string.")],
            session_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            start_timestamp: int | None = None,
            end_timestamp: int | None = None,
            calendar: CalendarPeriod | None = None,
            time_range: dict[str, object] | None = None,
            sender_user_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            message_types: Annotated[list[str] | None, Field(min_length=1)] = None,
            source_message_id: str | None = None,
            reply_to_source_message_id: str | None = None,
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
            context_before: Annotated[int, Field(strict=True, ge=0)] = 0,
            context_after: Annotated[int, Field(strict=True, ge=0)] = 0,
            dense_top_k: Annotated[int, Field(strict=True, ge=1, description="Positive integer count of dense candidates before reranking.")] = 40,
            detail: Literal["index", "full"] = "index",
        ) -> dict[str, object]:
            """将模型字段投影为 SemanticSearchInput，scope 仍由 RuntimeContext 注入。"""

            def _build(rc: RuntimeContext) -> SemanticSearchInput:
                start, end = rc.time_bounds(calendar, start_timestamp, end_timestamp)
                before, after = _clamp_context_window(rc, context_before, context_after)
                return SemanticSearchInput(
                    query=query, session_ids=_opt_tuple(session_ids), start_timestamp=start, end_timestamp=end,
                    time_range=time_range, sender_user_ids=_opt_tuple(sender_user_ids),
                    message_types=_opt_tuple(message_types), source_message_id=source_message_id,
                    reply_to_source_message_id=reply_to_source_message_id, limit=limit,
                    context_before=before, context_after=after, dense_top_k=dense_top_k,
                )

            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name="semantic_search", build_request=_build, detail=detail
            )

        if trusted_max_results is not None:
            _patch_schema_bound(semantic_search, "semantic_search", "limit", maximum=effective_maximum, default=default_limit)
        return semantic_search


class HybridSearchSDKToolAdapter(_SDKToolAdapter):
    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results, default_limit=60, max_limit=MAX_LEXICAL_RESULT_LIMIT,
        )
        description = (
            "Combined FTS5 lexical + semantic embedding search fused with RRF in one call. "
            "Use when a topic mixes exact terms (optional keyword) with paraphrased discussion (query). "
            "Includes discussion context and replies by default; omit context_before/context_after for compact "
            "discussion neighbors, pass 0 for hits only, or pass explicit counts for raw neighbors. "
            "Set discussion=false for hits only."
        )
        if trusted_max_results is not None:
            description += f" Max limit={effective_maximum}."

        @function_tool(name_override="hybrid_search", description_override=description, failure_error_function=None, strict_mode=False)
        async def hybrid_search(
            context: RunContextWrapper[RuntimeContext],
            query: Annotated[str, Field(strict=True, min_length=1, description="Natural-language query for semantic matching.")],
            keyword: Annotated[str | None, Field(description="Optional short exact keyword for FTS5 lexical matching; defaults to query.")] = None,
            session_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            start_timestamp: int | None = None,
            end_timestamp: int | None = None,
            calendar: CalendarPeriod | None = None,
            time_range: dict[str, object] | None = None,
            sender_user_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            message_types: Annotated[list[str] | None, Field(min_length=1)] = None,
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
            context_before: Annotated[int, Field(strict=True, ge=0)] | None = None,
            context_after: Annotated[int, Field(strict=True, ge=0)] | None = None,
            dense_top_k: Annotated[int, Field(strict=True, ge=1)] = 40,
            discussion: Annotated[bool, Field(strict=True)] = True,
            detail: Literal["index", "full"] = "index",
        ) -> dict[str, object]:
            def _build(rc: RuntimeContext) -> HybridSearchInput:
                start, end = rc.time_bounds(calendar, start_timestamp, end_timestamp)
                before, after = _clamp_context_window(rc, context_before, context_after, discussion)
                return HybridSearchInput(
                    discussion=rc.discussion_options(getattr(context, "tool_call_id", None), context_before, context_after) if discussion else None,
                    query=query, keyword=keyword, session_ids=_opt_tuple(session_ids), start_timestamp=start, end_timestamp=end,
                    time_range=time_range, sender_user_ids=_opt_tuple(sender_user_ids),
                    message_types=_opt_tuple(message_types), limit=limit,
                    context_before=before, context_after=after, dense_top_k=dense_top_k,
                )

            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name="hybrid_search", build_request=_build, detail=detail
            )

        if trusted_max_results is not None:
            _patch_schema_bound(hybrid_search, "hybrid_search", "limit", maximum=effective_maximum, default=default_limit)
        return hybrid_search


class GetMessageContextSDKToolAdapter(_SDKToolAdapter):
    def as_sdk_tool(self) -> Any:
        description = (
            "Read bounded same-conversation neighbors, direct replies (include_replies=true), "
            "or next text page (content_offset, context_before=0, context_after=0) around one message. "
            "Pass exactly one of source_id (mN-K handle) or message_id (canonical ID or mN-K)."
        )

        @function_tool(name_override="get_message_context", description_override=description, failure_error_function=None, strict_mode=False)
        async def get_message_context(
            context: RunContextWrapper[RuntimeContext],
            source_id: Annotated[str | None, Field(description=(
                "A run-local message source handle in mN-K form, for example m1-1 or m2-3, "
                "copied exactly from a current ToolResult source_id. Prefer this parameter for returned messages. "
                "Provide source_id or message_id, never both."
            ))] = None,
            message_id: Annotated[str | None, Field(description=(
                "Canonical internal message ID or a current message handle (mN-K). "
                "Provide message_id or source_id, never both."
            ))] = None,
            context_before: Annotated[int, Field(strict=True, ge=0, description=(
                "Number of messages before the anchor to include; this is a message count, not a "
                "duration in minutes or seconds. Use 0 when earlier context is unnecessary."
            ))] = DEFAULT_CONTEXT_WINDOW,
            context_after: Annotated[int, Field(strict=True, ge=0, description=(
                "Number of messages after the anchor to include; this is a message count, not a "
                "duration in minutes or seconds. Increase it when checking later replies or advice; "
                "a small value cannot establish that no reply exists."
            ))] = DEFAULT_CONTEXT_WINDOW,
            include_replies: Annotated[bool, Field(strict=True, description=(
                "Retrieve explicit direct replies to the anchor in the trusted session/time scope, "
                "regardless of distance. Does not recursively follow replies. Default false."
            ))] = False,
            content_offset: Annotated[int, Field(strict=True, ge=0, description=(
                "Zero-based character offset in the original anchor message. Copy next_content_offset "
                "from the prior projection to continue reading; 0 starts from the beginning."
            ))] = 0,
            content_limit: Annotated[int, Field(strict=True, ge=1, le=MAX_MESSAGE_CONTENT_PAGE_CHARS,
                description="Maximum original characters in this anchor page; defaults to 8000."
            )] = MAX_MESSAGE_CONTENT_PAGE_CHARS,
        ) -> dict[str, object]:
            """恢复由 Search 结果公开的 source handle，兼容旧的 canonical message_id。"""

            return await _execute_sdk_tool(
                context,
                registry=self.registry,
                tool_name="get_message_context",
                build_request=lambda rc: GetMessageContextInput(
                    message_id=rc.resolve_context_message_id(source_id=source_id, message_id=message_id),
                    context_before=context_before, context_after=context_after,
                    include_replies=include_replies, content_offset=content_offset, content_limit=content_limit,
                ),
            )

        return get_message_context


class FindMembersSDKToolAdapter(_SDKToolAdapter):
    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results, default_limit=DEFAULT_MEMBER_RESULT_LIMIT, max_limit=MAX_MEMBER_RESULT_LIMIT,
        )
        description = (
            "Resolve candidate members by nickname, group card, remark, or UIN to obtain canonical user_id "
            "for sender_user_ids. Multiple candidates may match; do not silently pick one."
        )
        if trusted_max_results is not None:
            description += f" Max limit={effective_maximum}."

        @function_tool(name_override="find_members", description_override=description, failure_error_function=None, strict_mode=False)
        async def find_members(
            context: RunContextWrapper[RuntimeContext],
            query: Annotated[str, Field(strict=True, min_length=1, description="One non-empty identity query string.")],
            session_ids: Annotated[list[str] | None, Field(min_length=1, description="Optional non-empty session ID array; omit when unused.")] = None,
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
        ) -> dict[str, object]:
            """只将模型身份查询字段转换成 FindMembersInput。"""

            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name="find_members",
                build_request=lambda _: FindMembersInput(query=query, session_ids=_opt_tuple(session_ids), limit=limit),
            )

        if trusted_max_results is not None:
            _patch_schema_bound(find_members, "find_members", "limit", maximum=effective_maximum, default=default_limit)
        return find_members


class GetSchemaSDKToolAdapter(_SDKToolAdapter):
    def as_sdk_tool(self) -> Any:
        description = "Inspect exposed read-only canonical SQLite tables and columns before writing SQL. Accepts no arguments."

        @function_tool(name_override="get_schema", description_override=description, failure_error_function=None, strict_mode=True)
        async def get_schema(context: RunContextWrapper[RuntimeContext]) -> dict[str, object]:
            """读取 schema；模型不能通过参数选择未公开的表或列。"""
            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name="get_schema", build_request=lambda _: GetSchemaInput()
            )

        invoke_schema = get_schema.on_invoke_tool

        async def invoke_without_arguments(context: ToolContext[RuntimeContext], arguments: str) -> Any:
            try:
                parsed = json.loads(arguments) if arguments else {}
            except json.JSONDecodeError as exc:
                raise ModelBehaviorError("get_schema accepts no arguments: invalid JSON") from exc
            if parsed != {}:
                raise ModelBehaviorError("get_schema accepts no arguments")
            return await invoke_schema(context, arguments)

        get_schema.on_invoke_tool = invoke_without_arguments
        return get_schema


class ExecuteSQLSDKToolAdapter(_SDKToolAdapter):
    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        validated = _validate_trusted_max_results(trusted_max_results)
        description = (
            "Execute one read-only, scope-enforced SQL statement for exact counts, rankings, GROUP BY, "
            "or structured comparisons. Call get_schema first if unsure; filter messages.sender_user_id by canonical users.user_id."
        )
        if validated is not None:
            description += f" Max rows={min(validated, MAX_SQL_RESULT_ROWS)}."
        description += f" Timeout={SQL_QUERY_TIMEOUT_SECONDS:g}s."

        @function_tool(name_override="execute_sql", description_override=description, failure_error_function=None, strict_mode=False)
        async def execute_sql(
            context: RunContextWrapper[RuntimeContext],
            sql: str,
            max_rows: Annotated[int | None, Field(strict=True, ge=1)] = None,
        ) -> dict[str, object]:
            """执行一条模型 SQL；scope 不从 SQL 文本或模型参数读取。"""
            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name="execute_sql",
                build_request=lambda _: ExecuteSQLInput(sql=sql, max_rows=max_rows), invoke_async=True,
            )

        if validated is not None:
            _patch_schema_bound(execute_sql, "execute_sql", "max_rows", maximum=min(validated, MAX_SQL_RESULT_ROWS))
        return execute_sql


class GetRecentMessagesSDKToolAdapter(_SDKToolAdapter):
    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        effective_maximum, default_limit = _bounded_limit(
            trusted_max_results, default_limit=DEFAULT_RECENT_MESSAGES_LIMIT, max_limit=MAX_RECENT_MESSAGES_LIMIT,
        )
        description = (
            "Read chronological messages in a time window for time-determined overviews or topic discovery. "
            "Defaults to last 2 days anchored at archive_latest. Continue with the exact host next_cursor. "
            "For busy windows where shown_time_span covers only part of the requested range, combine min_chars "
            "(to scan longer posts across the full window) or execute_sql (for per-group/time breakdowns) with targeted follow-ups. "
            "Pass canonical user_id in sender_user_ids when filtering by a person."
        )

        @function_tool(name_override="get_recent_messages", description_override=description, failure_error_function=None, strict_mode=False)
        async def get_recent_messages(
            context: RunContextWrapper[RuntimeContext],
            calendar: CalendarPeriod | None = None,
            time_range: Annotated[dict[str, object], WithJsonSchema(TypeAdapter(RelativeTimeRange).json_schema())] | None = None,
            start_timestamp: int | None = None,
            end_timestamp: int | None = None,
            session_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            sender_user_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            cursor: dict[str, object] | None = None,
            min_chars: Annotated[int | None, Field(strict=True, ge=1)] = None,
            limit: Annotated[int, Field(strict=True, ge=1)] = default_limit,
        ) -> dict[str, object]:
            """只接受 typed 时间窗字段；trusted scope 不从模型参数读取。

            Args:
                time_range: Relative range object anchored to archive_latest, e.g.
                    {"kind":"relative","amount":2,"unit":"day","anchor":"archive_latest"};
                    Host resolves absolute timestamps and records them in Trace.
                start_timestamp: Optional integer inclusive lower bound in milliseconds;
                    cannot be combined with time_range.
                end_timestamp: Optional integer exclusive upper bound in milliseconds;
                    cannot be combined with time_range.
                session_ids: Optional non-empty session ID array; use null when unused.
                sender_user_ids: Optional non-empty canonical user_id array from find_members; use
                    null for a topic-wide query. Never pass a display name, nickname, group card, or UIN.
                cursor: Optional host-issued continuation cursor. When present, pass it back exactly;
                    omit calendar and time_range. Never edit its scope/position.
                min_chars: Optional minimum character length. Excludes all shorter messages, including answers.
                limit: Positive message count no greater than the trusted result bound.
            """

            def _build(rc: RuntimeContext) -> GetRecentMessagesInput:
                if calendar is not None and cursor is not None:
                    raise CapabilityContractError("calendar cannot be combined with cursor")
                start, end = rc.time_bounds(calendar, start_timestamp, end_timestamp)
                return GetRecentMessagesInput(
                    time_range=time_range, start_timestamp=start, end_timestamp=end,
                    session_ids=_opt_tuple(session_ids), sender_user_ids=_opt_tuple(sender_user_ids),
                    cursor=cursor, min_chars=min_chars, limit=limit,
                )

            return await _execute_sdk_tool(
                context, registry=self.registry, tool_name="get_recent_messages", build_request=_build,
            )

        if trusted_max_results is not None:
            _patch_schema_bound(get_recent_messages, "get_recent_messages", "limit", maximum=effective_maximum, default=default_limit)
        return get_recent_messages


def core_tool_specs() -> tuple[tuple[str, type[Any], bool], ...]:
    return (
        ("search_messages", SearchMessagesSDKToolAdapter, True),
        ("lexical_search", LexicalSearchSDKToolAdapter, True),
        ("semantic_search", SemanticSearchSDKToolAdapter, True),
        ("hybrid_search", HybridSearchSDKToolAdapter, True),
        ("get_recent_messages", GetRecentMessagesSDKToolAdapter, True),
        ("get_message_context", GetMessageContextSDKToolAdapter, False),
        ("find_members", FindMembersSDKToolAdapter, True),
        ("get_schema", GetSchemaSDKToolAdapter, False),
        ("execute_sql", ExecuteSQLSDKToolAdapter, True),
    )


__all__ = [
    "ExecuteSQLSDKToolAdapter",
    "FindMembersSDKToolAdapter",
    "GetMessageContextSDKToolAdapter",
    "GetRecentMessagesSDKToolAdapter",
    "GetSchemaSDKToolAdapter",
    "HybridSearchSDKToolAdapter",
    "LexicalSearchSDKToolAdapter",
    "SearchMessagesSDKToolAdapter",
    "SemanticSearchSDKToolAdapter",
    "_bounded_limit",
    "_execute_sdk_tool",
    "_patch_schema_bound",
    "core_tool_specs",
    "minimum_budget_stop_tokens",
    "protect_tool_result_budget",
    "reserve_budget_stop_results",
]
