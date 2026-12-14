"""ChatGPT 官方 OAuth：凭证只属于本机认证层。"""

from trivae.auth.chatgpt import ChatGPTAuthError, ChatGPTAuthManager, ChatGPTAuthStore
from trivae.auth.chatgpt_bridge import (
    ENV_CHATGPT_BRIDGE_URL,
    BridgedChatGPTAuth,
    chatgpt_bridge_url,
    probe_bridge_status,
    resolve_chatgpt_runtime_auth,
)

__all__ = [
    "BridgedChatGPTAuth",
    "ChatGPTAuthError",
    "ChatGPTAuthManager",
    "ChatGPTAuthStore",
    "ENV_CHATGPT_BRIDGE_URL",
    "chatgpt_bridge_url",
    "probe_bridge_status",
    "resolve_chatgpt_runtime_auth",
]
