"""Bounded real-model query smoke on isolated *synthetic* Trivae data.

Reuses the repository's configured query model (.env + config/models.yaml / OAuth)
without touching any real chat database or printing credentials.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from fixture_server import populate_fixture

from trivae.bootstrap.application import create_application
from trivae.capabilities.contracts import ExecutionScope
from trivae.config.dotenv import load_environment_file
from trivae.config.settings import ModelSettings, load_settings
from trivae.query.contracts import QueryRequest


def resolve_smoke_settings(model_id: str | None) -> ModelSettings:
    load_environment_file()
    selected_model = model_id or os.environ.get("TRIVAE_VERIFY_MODEL_ID") or None
    settings = load_settings(model_id=selected_model, role="query")
    return replace(
        settings,
        max_turns=min(settings.max_turns, 6),
        max_tool_rounds=min(settings.max_tool_rounds, 4),
        max_output_tokens=min(settings.max_output_tokens, 2048),
        completion_max_tokens=min(settings.completion_max_tokens, 600),
        run_tool_evidence_budget=None,
    )


async def run(model_id: str | None) -> int:
    settings = resolve_smoke_settings(model_id)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="trivae-real-agent-smoke.") as workspace:
        root = Path(workspace)
        raw = populate_fixture(root)
        application = create_application(root / "canonical.sqlite3", agent_settings=settings)
        try:
            application.import_directory(raw)
            application.rebuild_lexical_index()
            result = await asyncio.wait_for(
                application.query(
                    QueryRequest(
                        "群里有人发了「分享一个技术项目」，有没有人直接回复给出实际使用反馈？请检索并引用直接回复的原始消息作为证据。",
                        ExecutionScope(allowed_session_ids=("qq:100",), end_timestamp=2_500, max_results=10),
                        available_capabilities=("lexical_search", "get_message_context"),
                    )
                ),
                timeout=120,
            )
            tools = [record.tool_name for record in result.runtime_result.tool_results]
            sources = [
                source.reference.internal_message_id
                for evidence in (result.answer_artifact.evidence_items if result.answer_artifact else ())
                for source in evidence.sources
                if getattr(source.reference, "internal_message_id", None)
            ]
            passed = bool(result.is_successful and "qq:100:reply" in sources)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            # Only bounded public metadata; never persist credentials or private text.
            print(
                json.dumps(
                    {
                        "status": "passed" if passed else "failed",
                        "real_provider": True,
                        "model_profile": settings.model_profile,
                        "provider": settings.provider,
                        "model_name": settings.model_name,
                        "is_successful": result.is_successful,
                        "termination": result.runtime_result.termination,
                        "finalization_status": result.finalization_status,
                        "elapsed_ms": elapsed_ms,
                        "trace_id": result.trace_id,
                        "tools": tools,
                        "bound_source_ids": sources,
                        "max_model_turns": settings.max_turns,
                        "max_tool_rounds": settings.max_tool_rounds,
                    },
                    ensure_ascii=False,
                )
            )
            return 0 if passed else 1
        finally:
            await application.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run bounded real-model smoke on synthetic data.")
    parser.add_argument("--model", dest="model_id", default=None, help="Optional model profile from config/models.yaml")
    args = parser.parse_args()
    return asyncio.run(run(args.model_id))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        # Provider SDK errors may include request bodies: never echo exception details.
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        raise SystemExit(1) from None
