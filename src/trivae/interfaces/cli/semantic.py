"""Trivae CLI semantic 索引与检索烟雾命令实现。"""

from __future__ import annotations

import argparse
import json
import os
import shlex

import trivae.interfaces.cli as _cli
from trivae.bootstrap.application import TrivaeApplication
from trivae.capabilities.contracts import CapabilityContractError, ExecutionScope, SemanticSearchInput
from trivae.config.dotenv import DotenvError
from trivae.interfaces.cli.evaluation import _write_json_projection
from trivae.retrieval.semantic.contracts import (
    SemanticError,
    SemanticIndexStatusReport,
    SemanticRetrievalResult,
)
from trivae.retrieval.semantic.embedding_api import create_embedding_provider
from trivae.retrieval.structured import RetrievalError


def _semantic_smoke_projection(
    application: TrivaeApplication,
    args: argparse.Namespace,
) -> dict[str, object]:
    """执行一个不输出聊天正文的 semantic retrieval smoke projection。"""

    if isinstance(args.limit, bool) or not isinstance(args.limit, int) or args.limit <= 0:
        raise CapabilityContractError("semantic smoke limit must be positive")
    # Smoke 的 trusted scope 由显式 CLI 参数编译，不能由模型或检索结果反推。
    session_ids = None if args.session_id is None else tuple(args.session_id)
    scope = ExecutionScope(
        allowed_session_ids=session_ids,
        start_timestamp=args.start_timestamp,
        end_timestamp=args.end_timestamp,
        max_results=args.limit,
    )
    envelope = application.invoke_tool(
        "semantic_search",
        SemanticSearchInput(
            query=args.query,
            session_ids=session_ids,
            start_timestamp=args.start_timestamp,
            end_timestamp=args.end_timestamp,
            limit=args.limit,
            context_before=args.context_before,
            context_after=args.context_after,
            dense_top_k=args.dense_top_k,
        ),
        scope,
    )
    projection: dict[str, object] = {
        "tool_status": envelope.status,
        "error": None if envelope.error is None else {
            "code": envelope.error.code,
            "message": envelope.error.message,
        },
        "meta": dict(envelope.meta),
    }
    if isinstance(envelope.data, SemanticRetrievalResult):
        result = envelope.data
        projection["retrieval"] = {
            "strategy": result.strategy,
            "query": result.query.to_dict(),
            "hit_count": len(result.hits),
            "hits": [
                {
                    "chunk_id": hit.chunk_id,
                    "parent_id": hit.parent_id,
                    "session_id": hit.session_id,
                    "start_message_id": hit.start_message_id,
                    "end_message_id": hit.end_message_id,
                    "score": hit.score,
                    "score_type": hit.score_type,
                    "dense_rank": hit.dense_rank,
                }
                for hit in result.hits
            ],
            "expanded_message_count": len(result.expanded_messages),
            "total_hits": result.total_hits,
            "returned_messages": result.returned_messages,
            "coverage": {"status": result.coverage.status, "basis": result.coverage.basis},
            "partial": result.partial,
            "truncated": result.truncated,
            "metadata": {
                "ordering": result.metadata.ordering,
                "latency_ms": result.metadata.latency_ms,
                "details": dict(result.metadata.details),
            },
        }
    elif envelope.data is not None:
        raise RuntimeError("semantic smoke received an unexpected tool result type")
    return projection


def _semantic_status_projection(
    status: SemanticIndexStatusReport,
    args: argparse.Namespace,
) -> dict[str, object]:
    """给 status 增加可复制的下一步命令，同时保留原始可运维字段。"""

    projection = status.to_dict()
    state = projection.get("status")
    common = ["--database", str(args.database)]
    if args.semantic_index is not None:
        common.extend(("--semantic-index", str(args.semantic_index)))
    if state == "completed":
        next_action = "run a bounded semantic smoke or an explicit semantic-enabled query"
        command = shlex.join(["trivae", "semantic", "smoke", *common, "--query", "<query>"])
    elif state == "building":
        next_action = "wait for the active rebuild and poll status"
        command = shlex.join(["trivae", "semantic", "status", *common])
    else:
        # missing/stale/failed/partial 都需要用户显式重建；CLI 不会自动切换到 lexical。
        next_action = "explicitly rebuild the semantic derived index"
        command = shlex.join(["trivae", "semantic", "rebuild", *common])
    projection["operational_guidance"] = {
        "next_action": next_action,
        "next_command": command,
    }
    return projection


def _run_semantic_command(args: argparse.Namespace) -> int:
    """semantic CLI 只通过 Application facade 操作独立 derived index。"""

    try:
        merged_env = dict(os.environ)
        _cli.load_environment_file(None, environ=merged_env)
        semantic_provider = create_embedding_provider(merged_env)
        with _cli.create_application(
            args.database,
            semantic_index_path=args.semantic_index,
            semantic_provider=semantic_provider,
        ) as application:
            rebuild: dict[str, object] | None = None
            integrity: dict[str, object] | None = None
            if args.semantic_command == "update" and args.scheduled:
                stats, integrity = application.scheduled_semantic_update()
                rebuild = stats.to_dict()
            elif args.semantic_command == "update":
                # 增量更新与完整性校验共享同一 WAL 只读快照，避免 OneBot 并发写入导致刚发布即误报 stale；
                # 退出快照后再读取实时 status，如实汇报本轮发布水位与当前最新 lag。
                with application.read_snapshot():
                    rebuild = application.update_semantic_index().to_dict()
                    integrity = application.validate_semantic_index().to_dict()
            elif args.semantic_command == "rebuild":
                # 续建必须由用户显式选择；默认 rebuild 仍然清空并重建派生索引。
                rebuild = application.rebuild_semantic_index(resume=args.resume).to_dict()
                integrity = application.validate_semantic_index().to_dict()
            elif args.semantic_command == "smoke" and args.rebuild:
                rebuild = application.rebuild_semantic_index().to_dict()
                integrity = application.validate_semantic_index().to_dict()

            status = application.semantic_index_status()
            status_projection = _semantic_status_projection(status, args)
            if args.semantic_command == "status":
                _write_json_projection(status_projection, None)
                return 0
            if args.semantic_command in ("update", "rebuild"):
                _write_json_projection(
                    {args.semantic_command: rebuild, "integrity": integrity, "status": status_projection},
                    None,
                )
                return 0 if integrity is not None and integrity["status"] == "valid" else 1
            if args.semantic_command == "smoke":
                smoke = _semantic_smoke_projection(application, args)
                _write_json_projection(
                    {
                        "status": smoke["tool_status"],
                        "index": status_projection,
                        "integrity": integrity,
                        "rebuild": rebuild,
                        "smoke": smoke,
                    },
                    None,
                )
                return 0 if smoke["tool_status"] in ("ok", "partial") else 1
    except (CapabilityContractError, DotenvError, SemanticError, RetrievalError) as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_code": getattr(exc, "error_code", type(exc).__name__),
                    "error": str(exc),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    raise RuntimeError(f"unsupported semantic command: {args.semantic_command}")
