from __future__ import annotations

import asyncio
import fcntl
import json
import os
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

DIRECT_SCOPE = "chatgpt.tokens.use.direct"


class ChatGPTAuthError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        oauth_code: str | None = None,
        status_code: int | None = None,
        request_id: str | None = None,
    ) -> None:
        self.code = code
        self.oauth_code = oauth_code
        self.status_code = status_code
        self.request_id = request_id
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True, slots=True, repr=False)
class _Credential:
    client_id: str
    subject: str
    email: str
    issuer: str
    access_token: str
    refresh_token: str
    id_token: str
    scopes: tuple[str, ...]
    expires_at: float
    token_type: str = "Bearer"

    def cleared(self) -> _Credential:
        return replace(self, access_token="", refresh_token="", id_token="", expires_at=0)

    def metadata(self) -> dict[str, object]:
        signed_in = bool(self.access_token and (self.expires_at > time.time() or self.refresh_token))
        return {
            "account_id": self.client_id,
            "client_id": self.client_id,
            "subject": self.subject,
            "email": self.email,
            "label": f"{self.email or self.subject} ({self.client_id})",
            "signed_in": signed_in,
            "expires_at": self.expires_at,
            "scopes": list(self.scopes),
            "plan_usage_enabled": signed_in and {DIRECT_SCOPE, "resource.invoke"}.issubset(self.scopes),
        }


class ChatGPTAuthStore:
    def __init__(self, directory: Path | None = None) -> None:
        self.directory = (directory or Path.home() / ".config" / "trivae" / "chatgpt").resolve()
        if any((parent / ".git").exists() for parent in (self.directory, *self.directory.parents)):
            raise ChatGPTAuthError("AUTH_STORAGE", "Credential directory must be outside a Git repository")
        self.path = self.directory / "credentials.json"
        self.lock_path = self.directory / "credentials.lock"

    def _prepare(self) -> None:
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.directory.stat().st_mode & 0o077:
            raise ChatGPTAuthError("AUTH_STORAGE", "Credential directory requires owner-only permissions (0700)")

    def _lock_fd(self) -> int:
        self._prepare()
        return os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)

    @contextmanager
    def locked(self) -> Iterator[None]:
        fd = self._lock_fd()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    @asynccontextmanager
    async def async_locked(self) -> AsyncIterator[None]:
        fd = self._lock_fd()
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            yield
        finally:
            os.close(fd)

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {
                "ext_agent_host_id": f"urn:uuid:{uuid.uuid4()}",
                "selected_account": None,
                "accounts": {},
                "pending_registrations": [],
            }
        if self.path.stat().st_mode & 0o077:
            raise ChatGPTAuthError("AUTH_STORAGE", "Credential file requires owner-only permissions (0600)")
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or not isinstance(value.get("accounts"), dict):
                raise ValueError("expected account records")
            if not isinstance(value.get("ext_agent_host_id"), str) or not value["ext_agent_host_id"]:
                raise ValueError("missing host identity")
            return value
        except (ValueError, OSError) as exc:
            raise ChatGPTAuthError("AUTH_STORAGE", f"Cannot read credential records: {exc}") from None

    def _write(self, data: Mapping[str, Any]) -> None:
        fd, name = tempfile.mkstemp(prefix=".credentials-", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    @staticmethod
    def _credential(data: Mapping[str, Any], account_id: str | None = None) -> _Credential:
        selected = account_id or data.get("selected_account")
        record = data["accounts"].get(selected)
        if record is None:
            raise ChatGPTAuthError("AUTH_REQUIRED", "Sign in with ChatGPT first or select a saved account")
        try:
            return _Credential(**{**record, "scopes": tuple(record["scopes"])})
        except (KeyError, TypeError) as exc:
            raise ChatGPTAuthError("AUTH_STORAGE", f"Invalid credential record: {type(exc).__name__}") from None

    def host_id(self) -> str:
        with self.locked():
            data = self._read()
            self._write(data)
            return str(data["ext_agent_host_id"])

    @staticmethod
    def _bump_generation(data: dict[str, Any]) -> None:
        raw = data.get("auth_generation", 0)
        data["auth_generation"] = (raw if isinstance(raw, int) and not isinstance(raw, bool) else 0) + 1

    def _apply_select_account(self, account_id: str) -> None:
        data = self._read()
        self._credential(data, account_id)
        data["selected_account"] = account_id
        self._bump_generation(data)
        self._write(data)

    def select_account(self, account_id: str) -> None:
        with self.locked():
            self._apply_select_account(account_id)

    async def async_select_account(self, account_id: str) -> None:
        async with self.async_locked():
            self._apply_select_account(account_id)

    def status(self) -> dict[str, object]:
        data = self._read()
        accounts = [self._credential(data, key).metadata() for key in data["accounts"]]
        selected = next((item for item in accounts if item["account_id"] == data["selected_account"]), None)
        raw_gen = data.get("auth_generation", 0)
        return {
            "provider": "chatgpt-plan",
            "selected_account": data["selected_account"],
            "auth_generation": raw_gen if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else 0,
            "accounts": accounts,
            "authenticated": bool(selected and selected["signed_in"]),
            "plan_usage_enabled": bool(selected and selected["plan_usage_enabled"]),
            "pending_registrations": list(data.get("pending_registrations", [])),
        }
