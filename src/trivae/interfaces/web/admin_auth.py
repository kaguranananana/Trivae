"""管理后台访问保护：回环免密或显式口令鉴权（HMAC 签名 HttpOnly Cookie / Bearer）。"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time

from fastapi import HTTPException, Request, Response

ENV_ADMIN_PASSWORD = "TRIVAE_ADMIN_PASSWORD"
ADMIN_SESSION_COOKIE = "trivae_admin_session"
_SESSION_TTL_SECONDS = 86_400
_LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})
_PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host")


def _extract_host_hostname(host_header: str) -> str:
    raw = host_header.strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end != -1 else raw
    return raw.rsplit(":", 1)[0]


def _is_proxied_or_non_loopback_request(request: Request) -> bool:
    for header in _PROXY_HEADERS:
        if request.headers.get(header, "").strip():
            return True
    if request.headers.get("authorization", "").strip().lower().startswith("basic "):
        return True
    host_header = request.headers.get("host", "").strip()
    if host_header:
        hostname = _extract_host_hostname(host_header)
        if hostname not in _LOOPBACK_HOSTNAMES:
            return True
    return False


class AdminAuthGate:
    """后台访问门禁：无口令时仅允许本机回环访问，配置口令后强制验证。"""

    def __init__(self, *, allow_local: bool, password: str | None = None) -> None:
        raw_password = os.environ.get(ENV_ADMIN_PASSWORD, "") if password is None else password
        self._password = raw_password.strip()
        self._allow_local = allow_local
        self._signing_key = secrets.token_bytes(32)

    @property
    def password_configured(self) -> bool:
        return bool(self._password)

    @property
    def local_only_blocked(self) -> bool:
        return not self._allow_local and not self._password

    def _password_fingerprint(self) -> str:
        return hashlib.sha256(self._password.encode("utf-8")).hexdigest()[:16]

    def issue_cookie_token(self, *, now: int | None = None) -> str:
        issued_at = int(time.time()) if now is None else now
        payload = f"{issued_at}.{self._password_fingerprint()}"
        sig = hmac.new(self._signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def _verify_cookie_token(self, token: str) -> bool:
        parts = token.split(".")
        if len(parts) != 3:
            return False
        raw_ts, fingerprint, sig = parts
        if not raw_ts.isdigit():
            return False
        issued_at = int(raw_ts)
        now = int(time.time())
        if issued_at > now + 60 or (now - issued_at) > _SESSION_TTL_SECONDS:
            return False
        if not hmac.compare_digest(fingerprint, self._password_fingerprint()):
            return False
        expected = hmac.new(self._signing_key, f"{raw_ts}.{fingerprint}".encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)

    def verify_password(self, candidate: str) -> bool:
        if not self._password or not candidate:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), self._password.encode("utf-8"))

    def is_local_only_blocked_for(self, request: Request) -> bool:
        if self._password:
            return False
        if not self._allow_local:
            return True
        return _is_proxied_or_non_loopback_request(request)

    def is_authenticated(self, request: Request) -> bool:
        if self.is_local_only_blocked_for(request):
            return False
        if not self._password:
            return self._allow_local
        auth_header = request.headers.get("authorization", "").strip()
        if auth_header.lower().startswith("bearer "):
            if self.verify_password(auth_header[7:].strip()):
                return True
        header_token = request.headers.get("x-admin-token", "").strip()
        if header_token and self.verify_password(header_token):
            return True
        cookie_val = request.cookies.get(ADMIN_SESSION_COOKIE, "").strip()
        return bool(cookie_val and self._verify_cookie_token(cookie_val))

    def status_payload(self, request: Request) -> dict[str, object]:
        return {
            "auth_required": self.password_configured,
            "authenticated": self.is_authenticated(request),
            "local_only_blocked": self.is_local_only_blocked_for(request),
        }

    def require(self, request: Request) -> None:
        if self.is_local_only_blocked_for(request):
            raise HTTPException(
                status_code=403,
                detail={
                    "error_code": "ADMIN_LOCAL_ONLY",
                    "message": "管理后台在非回环或反向代理访问下必须配置 TRIVAE_ADMIN_PASSWORD",
                },
            )
        if not self.is_authenticated(request):
            raise HTTPException(
                status_code=401,
                detail={
                    "error_code": "ADMIN_AUTH_REQUIRED",
                    "message": "请先输入管理后台口令登录",
                },
            )

    def set_session_cookie(self, response: Response, *, secure: bool = False) -> None:
        response.set_cookie(
            key=ADMIN_SESSION_COOKIE,
            value=self.issue_cookie_token(),
            max_age=_SESSION_TTL_SECONDS,
            httponly=True,
            samesite="strict",
            secure=secure,
            path="/api/admin",
        )

    @staticmethod
    def clear_session_cookie(response: Response) -> None:
        response.delete_cookie(key=ADMIN_SESSION_COOKIE, path="/api/admin")


__all__ = ["ADMIN_SESSION_COOKIE", "AdminAuthGate", "ENV_ADMIN_PASSWORD"]
