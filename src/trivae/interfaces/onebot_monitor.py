"""OneBot 实时采集掉线巡检与防抖邮件告警（复用 Trivae SMTP 发件通道）。"""

from __future__ import annotations

import argparse
import html
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from trivae.config.dotenv import DotenvError, load_environment_file
from trivae.digest.contracts import TIMEZONE
from trivae.digest.mail import MailNotSubmittedError, MailSettings, send_digest_mail
from trivae.interfaces.onebot_directory import DEFAULT_ONEBOT_HEALTH_URL
from trivae.interfaces.web.system_status import probe_onebot_health

DEFAULT_MONITOR_STATE_PATH = Path("data/onebot-monitor-state.json")
DEFAULT_OFFLINE_THRESHOLD_MINUTES = 15


@dataclass(frozen=True)
class OneBotMonitorSettings:
    """单次巡检与告警配置。"""

    health_url: str = DEFAULT_ONEBOT_HEALTH_URL
    state_file: Path = DEFAULT_MONITOR_STATE_PATH
    offline_minutes: int = DEFAULT_OFFLINE_THRESHOLD_MINUTES
    mail_env_file: Path | None = None
    recipient: str | None = None
    webui_url: str | None = None


@dataclass(frozen=True)
class OneBotMonitorResult:
    """一次巡检的可观测结果。"""

    status: str
    action: str
    offline_minutes_elapsed: float | None = None
    message_id: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "action": self.action,
            "offline_minutes_elapsed": self.offline_minutes_elapsed,
            "message_id": self.message_id,
            "detail": self.detail,
        }


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load_mail_settings(mail_env_file: Path | None, recipient_override: str | None) -> MailSettings:
    env_map = dict(os.environ)
    if mail_env_file is not None:
        load_environment_file(mail_env_file, environ=env_map)
    else:
        default_digest_env = Path.cwd() / ".env.digest"
        if default_digest_env.is_file():
            load_environment_file(default_digest_env, environ=env_map)
    settings = MailSettings.from_environment(env_map)
    if recipient_override and recipient_override.strip():
        return replace(settings, recipient=recipient_override.strip())
    return settings


def _render_offline_mail(
    *,
    offline_since: datetime,
    now: datetime,
    probe: dict[str, Any],
    webui_url: str | None,
) -> tuple[str, str, str]:
    elapsed_min = max(1, int((now - offline_since).total_seconds() // 60))
    since_text = offline_since.strftime("%Y-%m-%d %H:%M:%S")
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    reason = "OneBot 接收服务无响应" if probe.get("status") == "unreachable" else "NapCat WebSocket 已断开（QQ 小号可能掉线）"
    subject = "【Trivae 告警】NapCat 实时群聊采集已断开，请扫码重连"
    url_line = f"\n请打开 Trivae WebUI 左下角状态条直接扫码重连：\n{webui_url}\n" if webui_url else "\n请打开 Trivae WebUI 左下角状态条查看二维码并扫码重连。\n"
    text = (
        f"Trivae 实时采集巡检发现异常：\n"
        f"- 当前状态：{reason}\n"
        f"- 首次检测到断开：{since_text}\n"
        f"- 已持续断开：约 {elapsed_min} 分钟（检测时间：{now_text}）\n"
        f"- 累计已入库消息：{probe.get('inserted', 0)} 条\n"
        f"{url_line}"
        f"重新扫码上线后，系统将自动补拉断线期间的群聊消息。\n"
    )
    escaped_url = html.escape(webui_url) if webui_url else ""
    action_html = (
        f'<p><a href="{escaped_url}" style="display:inline-block;padding:8px 14px;background:#245d4e;color:#fff;text-decoration:none;border-radius:6px;">打开 Trivae WebUI 扫码重连</a></p>'
        if escaped_url
        else "<p>请打开 Trivae WebUI 左下角状态条查看最新登录二维码并扫码重连。</p>"
    )
    document = (
        "<!doctype html><html><body style=\"font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;color:#1e1d1a;line-height:1.6;\">"
        "<h2 style=\"margin:0 0 12px;color:#b83a2d;\">NapCat 实时群聊采集已断开</h2>"
        "<ul>"
        f"<li><strong>状态</strong>：{html.escape(reason)}</li>"
        f"<li><strong>首次断开</strong>：{html.escape(since_text)}</li>"
        f"<li><strong>持续时长</strong>：约 {elapsed_min} 分钟</li>"
        f"<li><strong>检测时间</strong>：{html.escape(now_text)}</li>"
        "</ul>"
        f"{action_html}"
        "<p style=\"color:#68635b;font-size:13px;\">重新扫码上线后，Trivae 会自动补拉断线期间漏掉的群聊消息。本次断线仅提醒一次，恢复后自动重置。</p>"
        "</body></html>"
    )
    return subject, text, document


def _render_recovery_mail(*, offline_since: datetime, now: datetime, probe: dict[str, Any]) -> tuple[str, str, str]:
    elapsed_min = max(1, int((now - offline_since).total_seconds() // 60))
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    subject = "【Trivae 恢复】NapCat 实时群聊采集已重新上线"
    text = (
        f"NapCat 实时群聊采集已恢复在线：\n"
        f"- 恢复时间：{now_text}\n"
        f"- 本次累计离线：约 {elapsed_min} 分钟\n"
        f"- 当前 WS 连接数：{probe.get('ws_connections', 1)}\n"
        f"- 自动补漏已触发（累计补入 {probe.get('backfill_inserted', 0)} 条）。\n"
    )
    document = (
        "<!doctype html><html><body style=\"font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;color:#1e1d1a;line-height:1.6;\">"
        "<h2 style=\"margin:0 0 12px;color:#245d4e;\">NapCat 实时采集已恢复在线</h2>"
        "<ul>"
        f"<li><strong>恢复时间</strong>：{html.escape(now_text)}</li>"
        f"<li><strong>本次离线</strong>：约 {elapsed_min} 分钟</li>"
        f"<li><strong>当前连接</strong>：WS {int(probe.get('ws_connections', 1))}</li>"
        "</ul>"
        "</body></html>"
    )
    return subject, text, document


def check_onebot_health_and_notify(
    settings: OneBotMonitorSettings,
    *,
    now: datetime | None = None,
    probe_fn: Callable[[str], dict[str, Any]] = probe_onebot_health,
    send_mail_fn: Callable[..., str] = send_digest_mail,
) -> OneBotMonitorResult:
    """执行单次健康巡检并在持续断线超阈值时发邮件告警。"""

    current = datetime.now(TIMEZONE) if now is None else now.astimezone(TIMEZONE)
    now_ts = current.timestamp()
    state = _load_state(settings.state_file)
    probe = probe_fn(settings.health_url)
    status = str(probe.get("status", "unreachable"))

    if status == "online":
        had_alert = bool(state.get("alert_sent_at"))
        offline_since_ts = state.get("offline_since_ts")
        message_id: str | None = None
        action = "ok"
        if had_alert and isinstance(offline_since_ts, (int, float)):
            offline_since = datetime.fromtimestamp(offline_since_ts, tz=TIMEZONE)
            mail_settings = _load_mail_settings(settings.mail_env_file, settings.recipient)
            subject, text, document = _render_recovery_mail(
                offline_since=offline_since,
                now=current,
                probe=probe,
            )
            message_id = send_mail_fn(mail_settings, subject=subject, text=text, document=document)
            action = "recovery_sent"

        _save_state(
            settings.state_file,
            {
                "last_status": "online",
                "last_checked_at": current.isoformat(),
                "offline_since_ts": None,
                "alert_sent_at": None,
            },
        )
        return OneBotMonitorResult(status="online", action=action, message_id=message_id)

    offline_since_ts = state.get("offline_since_ts")
    if not isinstance(offline_since_ts, (int, float)):
        offline_since_ts = now_ts
        state["offline_since_ts"] = offline_since_ts
        state["alert_sent_at"] = None

    elapsed_minutes = (now_ts - float(offline_since_ts)) / 60.0
    state["last_status"] = status
    state["last_checked_at"] = current.isoformat()

    if state.get("alert_sent_at"):
        _save_state(settings.state_file, state)
        return OneBotMonitorResult(
            status=status,
            action="already_alerted",
            offline_minutes_elapsed=round(elapsed_minutes, 1),
        )

    if elapsed_minutes < settings.offline_minutes:
        _save_state(settings.state_file, state)
        return OneBotMonitorResult(
            status=status,
            action="waiting_threshold",
            offline_minutes_elapsed=round(elapsed_minutes, 1),
        )

    offline_since = datetime.fromtimestamp(float(offline_since_ts), tz=TIMEZONE)
    mail_settings = _load_mail_settings(settings.mail_env_file, settings.recipient)
    subject, text, document = _render_offline_mail(
        offline_since=offline_since,
        now=current,
        probe=probe,
        webui_url=settings.webui_url,
    )
    message_id = send_mail_fn(mail_settings, subject=subject, text=text, document=document)
    state["alert_sent_at"] = current.isoformat()
    _save_state(settings.state_file, state)
    return OneBotMonitorResult(
        status=status,
        action="alert_sent",
        offline_minutes_elapsed=round(elapsed_minutes, 1),
        message_id=message_id,
    )


def configure_onebot_check_health_parser(subparsers: Any) -> None:
    """注册 ``trivae onebot check-health`` 子命令。"""

    check = subparsers.add_parser(
        "check-health",
        help="Check OneBot receiver health and send an email alert if offline past threshold",
    )
    check.add_argument("--health-url", default=DEFAULT_ONEBOT_HEALTH_URL, help="OneBot receiver /healthz URL")
    check.add_argument("--state-file", type=Path, default=DEFAULT_MONITOR_STATE_PATH, help="Debounce state JSON path")
    check.add_argument(
        "--offline-minutes",
        type=int,
        default=DEFAULT_OFFLINE_THRESHOLD_MINUTES,
        help="Consecutive offline minutes before alerting (default: 15)",
    )
    check.add_argument("--mail-env-file", type=Path, default=None, help="Optional SMTP dotenv file")
    check.add_argument("--recipient", default=None, help="Optional recipient email override")
    check.add_argument("--webui-url", default=None, help="Optional Trivae WebUI URL included in alert email")


def run_onebot_check_health(args: argparse.Namespace) -> int:
    try:
        result = check_onebot_health_and_notify(
            OneBotMonitorSettings(
                health_url=args.health_url,
                state_file=args.state_file,
                offline_minutes=args.offline_minutes,
                mail_env_file=args.mail_env_file,
                recipient=args.recipient,
                webui_url=args.webui_url,
            )
        )
        print(json.dumps(result.to_dict(), ensure_ascii=False))
        return 0
    except (DotenvError, MailNotSubmittedError, ValueError, OSError) as exc:
        print(f"Error: {exc}")
        return 1


__all__ = [
    "DEFAULT_MONITOR_STATE_PATH",
    "DEFAULT_OFFLINE_THRESHOLD_MINUTES",
    "DEFAULT_ONEBOT_HEALTH_URL",
    "OneBotMonitorResult",
    "OneBotMonitorSettings",
    "check_onebot_health_and_notify",
    "configure_onebot_check_health_parser",
    "run_onebot_check_health",
]
