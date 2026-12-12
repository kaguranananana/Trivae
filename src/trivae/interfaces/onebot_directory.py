"""Web 管理端与接收端共用的 QQ 群目录协议。"""
from __future__ import annotations

import asyncio
import hashlib
import hmac

from trivae.interfaces.onebot_backfill import OneBotWsActionClient, OneBotWsActionError
from trivae.interfaces.onebot_reply import coerce_positive_id

DEFAULT_ONEBOT_HOST = "127.0.0.1"
DEFAULT_ONEBOT_PORT = 8711
DEFAULT_ONEBOT_HEALTH_URL = f"http://{DEFAULT_ONEBOT_HOST}:{DEFAULT_ONEBOT_PORT}/healthz"


def directory_signature(token: str, timestamp: str) -> str:
    """群目录专用短时签名，自动发现本机接收端时不发送原始令牌。"""
    return hmac.new(token.encode(), f"groups:{timestamp}".encode(), hashlib.sha256).hexdigest()


async def fetch_group_list(client: OneBotWsActionClient) -> list[dict[str, str]]:
    """只公开群号与群名，格式错误或断开连接不能解释为退群。"""
    try:
        response = await client.call_action("get_group_list", {"no_cache": True}, timeout=3.0)
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task and task.cancelling():
            raise
        raise OneBotWsActionError("NapCat disconnected") from None
    rows = response.get("data")
    if not isinstance(rows, list):
        raise OneBotWsActionError("Invalid group list")
    groups: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or not (gid := coerce_positive_id(row.get("group_id"))):
            raise OneBotWsActionError("Invalid group")
        name = row.get("group_name")
        groups[gid] = name.strip() if isinstance(name, str) and name.strip() else gid
    return [{"group_id": gid, "name": name} for gid, name in groups.items()]
