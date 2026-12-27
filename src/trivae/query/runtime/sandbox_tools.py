from __future__ import annotations

from typing import Annotated, Any

from agents import RunContextWrapper, function_tool
from pydantic import Field, TypeAdapter, WithJsonSchema

from trivae.capabilities.contracts import CapabilityContractError, RelativeTimeRange
from trivae.capabilities.python_sandbox import PythonAnalysisInput
from trivae.capabilities.registry import CapabilityRegistry
from trivae.query.runtime.contracts import CalendarPeriod, RuntimeContext
from trivae.query.runtime.openai_tools import _execute_sdk_tool
from trivae.query.runtime.tool_execution import _patch_schema_bound
from trivae.sandbox.contracts import (
    MAX_SANDBOX_CODE_CHARS,
    MAX_SANDBOX_SLICE_MESSAGES,
    MAX_SANDBOX_TEXT_CONTAINS_TERMS,
)
from trivae.sandbox.runner import DockerSandboxRunner


def _active_slice_limit(registry: CapabilityRegistry) -> int:
    tool = registry.get("run_python_analysis")
    runner = getattr(getattr(tool, "capability", None), "runner", None)
    if isinstance(runner, DockerSandboxRunner):
        return runner.current_config().max_slice_messages
    return MAX_SANDBOX_SLICE_MESSAGES


class PythonAnalysisSDKToolAdapter:
    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry

    def as_sdk_tool(self, *, trusted_max_results: int | None = None) -> Any:
        _ = trusted_max_results
        description = (
            "Run a short Python script inside an isolated, network-disabled, read-only container against a "
            "scoped SQLite slice at `/data/messages.sqlite3` (env `TRIVAE_DB_PATH`). "
            "Use for batch regex/URL extraction, deduplication, quantitative aggregation, or time-trend analysis "
            "across large windows instead of pulling hundreds of raw messages into context. "
            "Tables: `chat_sessions(session_id, name, chat_type)`, "
            "`messages(internal_message_id, session_id, session_name, timestamp, timestamp_beijing, seq, message_type, "
            "content_text, sender_user_id, sender_name, source_message_id, reply_to_source_message_id, recalled, system)`, "
            "and `forwarded_messages(..., root_message_id, parent_message_id, path, original_timestamp)`. "
            "Print concise results (including representative `internal_message_id` values so you can follow up with "
            "`get_message_context` for verbatim `[mN-K]` citations). Returns an `[sN-1]` handle."
        )

        @function_tool(
            name_override="run_python_analysis",
            description_override=description,
            failure_error_function=None,
            strict_mode=False,
        )
        async def run_python_analysis(
            context: RunContextWrapper[RuntimeContext],
            code: Annotated[
                str,
                Field(
                    strict=True,
                    min_length=1,
                    max_length=MAX_SANDBOX_CODE_CHARS,
                    description="Python 3 script reading `/data/messages.sqlite3` (read-only) and printing concise stdout.",
                ),
            ],
            calendar: CalendarPeriod | None = None,
            time_range: Annotated[
                dict[str, object], WithJsonSchema(TypeAdapter(RelativeTimeRange).json_schema())
            ] | None = None,
            start_timestamp: int | None = None,
            end_timestamp: int | None = None,
            session_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
            max_messages: Annotated[
                int | None,
                Field(strict=True, ge=1, le=MAX_SANDBOX_SLICE_MESSAGES),
            ] = None,
            text_contains: Annotated[
                list[str] | None,
                Field(
                    min_length=1,
                    max_length=MAX_SANDBOX_TEXT_CONTAINS_TERMS,
                    description=(
                        "Optional case-insensitive OR substring pre-filter pushed down before exporting the slice "
                        "(e.g. ['http://', 'https://'] for URLs or topic/product keywords over large multi-group "
                        "windows to avoid the 50,000-row slice cap). Omit when you need unfiltered totals, "
                        "all-member activity, or non-matching replies/neighbors inside the slice."
                    ),
                ),
            ] = None,
        ) -> dict[str, object]:
            def _build(runtime_context: RuntimeContext) -> PythonAnalysisInput:
                if calendar is not None and time_range is not None:
                    raise CapabilityContractError("calendar cannot be combined with time_range")
                start, end = runtime_context.time_bounds(calendar, start_timestamp, end_timestamp)
                return PythonAnalysisInput(
                    code=code,
                    time_range=time_range,
                    start_timestamp=start,
                    end_timestamp=end,
                    session_ids=None if session_ids is None else tuple(session_ids),
                    max_messages=max_messages,
                    text_contains=None if text_contains is None else tuple(text_contains),
                )

            return await _execute_sdk_tool(
                context,
                registry=self.registry,
                tool_name="run_python_analysis",
                build_request=_build,
                invoke_async=True,
                invoke_kwargs=lambda ctx: {
                    "slice_cache": ctx.sandbox_slice_cache,
                    "sandbox_session": ctx.sandbox_session,
                },
            )

        _patch_schema_bound(
            run_python_analysis,
            "run_python_analysis",
            "max_messages",
            maximum=_active_slice_limit(self.registry),
        )
        return run_python_analysis


def sandbox_tool_specs() -> tuple[tuple[str, type[Any], bool], ...]:
    return (("run_python_analysis", PythonAnalysisSDKToolAdapter, False),)
