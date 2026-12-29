from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Query, Request, Response

from trivae.bootstrap.application import TrivaeApplication
from trivae.capabilities.web_search import is_web_capability_ready
from trivae.data.ingestion.weflow_chatlab import ADAPTER as WEFLOW_ADAPTER
from trivae.observability.contracts import TraceProjection
from trivae.observability.sqlite import TraceStoreError

from . import conversation as conversation_routes
from .admin_models import project_chat_models
from .admin_routes import create_admin_router, serve_onebot_qrcode_response
from .contracts import (
    ConversationCreateRequest,
    ConversationRenameRequest,
    QueryStopRequest,
    QueryStreamRequest,
)
from .digest_routes import mount_digest_routes
from .projection import project_readiness, project_sessions
from .streaming import QueryStopRegistry, stream_query
from .system_status import (
    SystemStatusConfig,
    collect_system_status,
    probe_onebot_health,
)
from .trace_actions import TraceRevealError, reveal_trace_in_finder, trace_log_path_payload

MAX_CONVERSATION_LIST_LIMIT = 100


def create_api_router(
    application: TrivaeApplication,
    *,
    registry: QueryStopRegistry,
    allow_reveal: bool,
    system_status_config: SystemStatusConfig | None = None,
    admin_password: str | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api")
    if application.weflow_mode:
        resolved_status_config = SystemStatusConfig()
    else:
        resolved_status_config = system_status_config or SystemStatusConfig.from_environment()

    @router.get("/readiness")
    def readiness() -> dict[str, object]:
        return {
            **project_readiness(application.readiness()),
            "web_search": {
                "available": is_web_capability_ready(application.capability_registry),
                "provider": "tinyfish",
            },
        }

    @router.get("/models")
    async def chat_models() -> dict[str, object]:
        return await asyncio.to_thread(
            project_chat_models,
            application.control_store.read_config(),
            database_path=application.store.database_path,
        )

    @router.get("/system/status")
    async def system_status() -> dict[str, object]:
        return await asyncio.to_thread(
            collect_system_status,
            application,
            resolved_status_config,
            allow_qr=allow_reveal,
        )

    def _require_local_qr() -> None:
        if not allow_reveal:
            raise HTTPException(
                status_code=403,
                detail={
                    "error_code": "QR_LOCAL_ONLY",
                    "message": "QR code endpoint is only available when the server is bound to localhost",
                },
            )

    @router.get("/system/onebot-qrcode")
    async def onebot_qrcode() -> Response:
        _require_local_qr()
        return await serve_onebot_qrcode_response(
            resolved_status_config, refresh=False, probe_fn=probe_onebot_health,
        )

    @router.post("/system/onebot-qrcode/refresh")
    async def refresh_system_onebot_qrcode() -> Response:
        _require_local_qr()
        return await serve_onebot_qrcode_response(
            resolved_status_config, refresh=True, probe_fn=probe_onebot_health,
        )

    @router.get("/source-sessions")
    def source_sessions() -> list[dict[str, object]]:
        sessions = project_sessions(application.list_sessions())
        if application.weflow_mode:
            for session in sessions:
                session["adapter"] = WEFLOW_ADAPTER
        return sessions

    @router.get("/conversations")
    def conversations(
        scope_mode: str | None = None,
        session_id: str | None = None,
        limit: int = 50,
        query: str = "",
        offset: int = Query(default=0, ge=0),
        archived: bool = False,
    ) -> list[dict[str, object]]:
        bounded = max(1, min(limit, MAX_CONVERSATION_LIST_LIMIT))
        return conversation_routes.list_conversations(
            application,
            scope_mode=scope_mode,
            session_id=session_id,
            limit=bounded,
            query=query,
            offset=offset,
            archived=archived,
        )

    @router.post("/conversations", status_code=201)
    def create_conversation(payload: ConversationCreateRequest) -> dict[str, object]:
        return conversation_routes.create_conversation(application, payload)

    @router.get("/conversations/{conversation_id}")
    def read_conversation(conversation_id: str) -> dict[str, object]:
        return conversation_routes.read_conversation(application, conversation_id)

    @router.patch("/conversations/{conversation_id}")
    def rename_conversation(conversation_id: str, payload: ConversationRenameRequest) -> dict[str, object]:
        return conversation_routes.rename_conversation(application, conversation_id, payload)

    @router.delete("/conversations/{conversation_id}")
    def delete_conversation(conversation_id: str) -> dict[str, object]:
        return conversation_routes.delete_conversation(application, conversation_id)

    @router.get("/conversations/{conversation_id}/messages/{ordinal}/sources/{source_index}/context")
    def source_context(
        conversation_id: str,
        ordinal: int,
        source_index: int,
        before: int = 2,
        after: int = 2,
    ) -> dict[str, object]:
        return conversation_routes.inspect_source_context(
            application,
            conversation_id,
            ordinal,
            source_index,
            before=before,
            after=after,
        )

    @router.get("/conversations/{conversation_id}/messages/{ordinal}/sources/messages")
    def source_messages(conversation_id: str, ordinal: int) -> dict[str, object]:
        return conversation_routes.inspect_source_messages(application, conversation_id, ordinal)

    @router.post("/query/stream")
    async def query_stream(raw_request: Request, payload: QueryStreamRequest) -> object:
        return await stream_query(application, raw_request, payload, registry=registry)

    @router.post("/query/stop")
    async def query_stop(payload: QueryStopRequest) -> dict[str, object]:
        aborted = registry.abort(payload.request_id)
        if not aborted:
            raise HTTPException(
                status_code=404,
                detail={"error_code": "QUERY_NOT_RUNNING", "message": "no running query for this request_id"},
            )
        return {"status": "abort_requested", "request_id": payload.request_id}

    @router.get("/traces/{trace_id}")
    def read_trace(trace_id: str) -> TraceProjection:
        try:
            return application.read_trace(trace_id)
        except TraceStoreError as exc:
            raise HTTPException(
                status_code=404,
                detail={"error_code": "TRACE_NOT_FOUND", "message": str(exc)},
            ) from exc

    @router.get("/traces/{trace_id}/path")
    def trace_path(trace_id: str) -> dict[str, object]:
        try:
            return trace_log_path_payload(application, trace_id)
        except TraceRevealError as exc:
            return _reveal_error(exc)

    @router.post("/traces/{trace_id}/reveal")
    async def reveal_trace(trace_id: str) -> dict[str, object]:
        if not allow_reveal:
            raise HTTPException(
                status_code=403,
                detail={
                    "error_code": "REVEAL_LOCAL_ONLY",
                    "message": "reveal is only available when the server is bound to localhost",
                },
            )
        try:
            return await asyncio.to_thread(reveal_trace_in_finder, application, trace_id)
        except TraceRevealError as exc:
            return _reveal_error(exc)

    def _reveal_error(exc: TraceRevealError) -> dict[str, object]:
        status_by_code = {
            "TRACE_NOT_FOUND": 404,
            "TRACE_FILE_NOT_FOUND": 404,
            "TRACE_ID_INVALID": 400,
            "TRACE_PATH_OUTSIDE_ALLOWED_DIRECTORY": 400,
            "REVEAL_UNSUPPORTED_PLATFORM": 501,
        }
        raise HTTPException(
            status_code=status_by_code.get(exc.error_code, 500),
            detail={"error_code": exc.error_code, "message": exc.message},
        )

    if application.weflow_mode:
        return router

    mount_digest_routes(router, application)
    router.include_router(
        create_admin_router(
            application,
            allow_local=allow_reveal,
            system_status_config=resolved_status_config,
            admin_password=admin_password,
        )
    )
    return router


__all__ = ["create_api_router"]
