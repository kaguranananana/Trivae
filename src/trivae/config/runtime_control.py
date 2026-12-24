"""运行时控制面契约、校验与模型解析（Web/OneBot 共用的单一真相源）。"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from trivae.config.model_capabilities import is_valid_reasoning_effort
from trivae.config.models import ModelCatalog, ModelConfigurationError, load_model_catalog, models_config_path
from trivae.config.settings import ModelSettings, SettingsError, load_settings
from trivae.digest.contracts import TIMEZONE

if TYPE_CHECKING:
    from trivae.config.runtime_control_store import RuntimeControlStore

GroupReplyMode = Literal["off", "admins_only", "allowlist", "everyone"]
DigestPriority = Literal["priority", "normal"]
_VALID_REPLY_MODES = frozenset({"off", "admins_only", "allowlist", "everyone"})
_VALID_DIGEST_PRIORITIES = frozenset({"priority", "normal"})
_MAX_DIGEST_PREFERENCES_CHARS = 4000
_POSITIVE_INT_RE = re.compile(r"^[1-9][0-9]*$")
_MIN_TOOL_ROUNDS = 1
_MAX_TOOL_ROUNDS = 12
_MAX_COOLDOWN_SECONDS = 3600.0
ENV_ONEBOT_TOKEN = "TRIVAE_ONEBOT_TOKEN"
ENV_ONEBOT_GROUP_IDS = "TRIVAE_ONEBOT_GROUP_IDS"
ENV_ONEBOT_REPLY_PRIVATE_USER_IDS = "TRIVAE_ONEBOT_REPLY_PRIVATE_USER_IDS"
ENV_ONEBOT_REPLY_GROUP_IDS = "TRIVAE_ONEBOT_REPLY_GROUP_IDS"
DEFAULT_ONEBOT_MONITOR_STATE_PATH = Path("data/onebot-monitor-state.json")


class RuntimeControlError(ValueError):
    """控制面配置非法或存储读写异常。"""


def default_control_database_path(canonical_database_path: Path) -> Path:
    """派生与 Canonical Store 同目录的伴生控制库路径。"""

    return canonical_database_path.with_name(f"{canonical_database_path.name}.control.sqlite3")


def today_date_key(now: datetime | None = None) -> str:
    current = datetime.now(TIMEZONE) if now is None else now.astimezone(TIMEZONE)
    return current.strftime("%Y-%m-%d")


def _validate_id_tuple(raw: Any, *, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        parts = [item.strip() for item in re.split(r"[\s,，]+", raw) if item.strip()]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        parts = [str(item).strip() for item in raw if str(item).strip()]
    else:
        raise RuntimeControlError(f"{field_name} must be a list of positive numeric IDs")
    seen: set[str] = set()
    ordered: list[str] = []
    for item in parts:
        if not _POSITIVE_INT_RE.fullmatch(item):
            raise RuntimeControlError(f"Invalid numeric ID in {field_name}: {item!r}")
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def _validate_optional_str(raw: Any, *, field_name: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise RuntimeControlError(f"{field_name} must be a string or null")
    cleaned = raw.strip()
    return cleaned or None


def _validate_optional_int(raw: Any, *, field_name: str, minimum: int, maximum: int | None = None) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise RuntimeControlError(f"{field_name} must be an integer or null")
    if raw < minimum or (maximum is not None and raw > maximum):
        bound = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
        raise RuntimeControlError(f"{field_name} must be {bound}")
    return raw


def _validate_optional_float(raw: Any, *, field_name: str, minimum: float, maximum: float) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise RuntimeControlError(f"{field_name} must be a number or null")
    value = float(raw)
    if value < minimum or value > maximum:
        raise RuntimeControlError(f"{field_name} must be between {minimum} and {maximum}")
    return value


def _validate_optional_bool(raw: Any, *, field_name: str) -> bool | None:
    if raw is None:
        return None
    if not isinstance(raw, bool):
        raise RuntimeControlError(f"{field_name} must be a boolean or null")
    return raw


@dataclass(frozen=True)
class ModelControlConfig:
    """网页、QQ 与每日日报的模型与推理参数。未单独指定时跟随网页模型。"""

    web_model_id: str | None = None
    onebot_model_id: str | None = None
    digest_model_id: str | None = None
    max_tool_rounds: int | None = None
    reasoning_effort: str | None = None
    api_reasoning_effort: str | None = None
    answer_calibration_enabled: bool | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "web_model_id": self.web_model_id, "onebot_model_id": self.onebot_model_id,
            "digest_model_id": self.digest_model_id, "max_tool_rounds": self.max_tool_rounds,
            "reasoning_effort": self.reasoning_effort, "api_reasoning_effort": self.api_reasoning_effort,
            "answer_calibration_enabled": self.answer_calibration_enabled,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> ModelControlConfig:
        data = raw or {}
        if not isinstance(data, Mapping):
            raise RuntimeControlError("models config must be an object")
        effort = _validate_optional_str(data.get("reasoning_effort"), field_name="models.reasoning_effort")
        if effort is not None and not is_valid_reasoning_effort(effort):
            raise RuntimeControlError("models.reasoning_effort must be a valid effort token or null")
        api_effort = _validate_optional_str(data.get("api_reasoning_effort"), field_name="models.api_reasoning_effort")
        if api_effort is not None and not is_valid_reasoning_effort(api_effort):
            raise RuntimeControlError("models.api_reasoning_effort must be a valid effort token or null")
        return cls(
            web_model_id=_validate_optional_str(data.get("web_model_id"), field_name="models.web_model_id"),
            onebot_model_id=_validate_optional_str(data.get("onebot_model_id"), field_name="models.onebot_model_id"),
            digest_model_id=_validate_optional_str(data.get("digest_model_id"), field_name="models.digest_model_id"),
            max_tool_rounds=_validate_optional_int(data.get("max_tool_rounds"), field_name="models.max_tool_rounds", minimum=_MIN_TOOL_ROUNDS, maximum=_MAX_TOOL_ROUNDS),
            reasoning_effort=effort,
            api_reasoning_effort=api_effort,
            answer_calibration_enabled=_validate_optional_bool(data.get("answer_calibration_enabled"), field_name="models.answer_calibration_enabled"),
        )


@dataclass(frozen=True)
class GroupControlRule:
    """单个 QQ 群的采集、@小号 回复权限、冷却、配额与模型覆盖规则。

    ``ingest_enabled=None`` 表示沿用启动期 ``TRIVAE_ONEBOT_GROUP_IDS`` 白名单，避免只改回复策略时误开采集。
    """

    ingest_enabled: bool | None = None
    digest_enabled: bool | None = None
    digest_priority: DigestPriority | None = None
    reply_mode: GroupReplyMode | None = None
    reply_allowlist_user_ids: tuple[str, ...] = ()
    cooldown_seconds: float | None = None
    daily_limit: int | None = None
    user_daily_limit: int | None = None
    model_id: str | None = None

    def should_ingest(self, gid: str, allowed: Collection[str] | None) -> bool:
        return (allowed is not None and gid in allowed) if self.ingest_enabled is None else self.ingest_enabled

    def should_digest(self) -> bool:
        return self.digest_enabled is not False

    def effective_digest_priority(self) -> DigestPriority:
        return self.digest_priority or "normal"

    def effective_reply_mode(self, gid: str, allowed: Collection[str]) -> GroupReplyMode:
        return self.reply_mode or ("everyone" if gid in allowed else "off")

    def to_dict(self) -> dict[str, object]:
        return {
            "ingest_enabled": self.ingest_enabled, "digest_enabled": self.digest_enabled,
            "digest_priority": self.digest_priority,
            **({"reply_mode": self.reply_mode} if self.reply_mode is not None else {}),
            "reply_allowlist_user_ids": list(self.reply_allowlist_user_ids),
            "cooldown_seconds": self.cooldown_seconds, "daily_limit": self.daily_limit,
            "user_daily_limit": self.user_daily_limit, "model_id": self.model_id,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, group_id: str) -> GroupControlRule:
        if not isinstance(raw, Mapping):
            raise RuntimeControlError(f"groups[{group_id}] must be an object")
        ingest = _validate_optional_bool(raw.get("ingest_enabled"), field_name=f"groups[{group_id}].ingest_enabled")
        digest = _validate_optional_bool(raw.get("digest_enabled"), field_name=f"groups[{group_id}].digest_enabled")
        priority = raw.get("digest_priority")
        if priority is not None and (not isinstance(priority, str) or priority not in _VALID_DIGEST_PRIORITIES):
            raise RuntimeControlError(f"groups[{group_id}].digest_priority must be priority, normal, or null")
        mode = raw.get("reply_mode")
        if mode is not None and (not isinstance(mode, str) or mode not in _VALID_REPLY_MODES):
            raise RuntimeControlError(f"groups[{group_id}].reply_mode must be one of {sorted(_VALID_REPLY_MODES)}")
        return cls(
            ingest_enabled=ingest,
            digest_enabled=digest,
            digest_priority=cast(DigestPriority | None, priority),
            reply_mode=cast(GroupReplyMode | None, mode),
            reply_allowlist_user_ids=_validate_id_tuple(raw.get("reply_allowlist_user_ids"), field_name=f"groups[{group_id}].reply_allowlist_user_ids"),
            cooldown_seconds=_validate_optional_float(raw.get("cooldown_seconds"), field_name=f"groups[{group_id}].cooldown_seconds", minimum=0.0, maximum=_MAX_COOLDOWN_SECONDS),
            daily_limit=_validate_optional_int(raw.get("daily_limit"), field_name=f"groups[{group_id}].daily_limit", minimum=1),
            user_daily_limit=_validate_optional_int(raw.get("user_daily_limit"), field_name=f"groups[{group_id}].user_daily_limit", minimum=1),
            model_id=_validate_optional_str(raw.get("model_id"), field_name=f"groups[{group_id}].model_id"),
        )


@dataclass(frozen=True)
class OneBotControlConfig:
    """OneBot 实时采集与群聊/私聊问答全局规则。"""

    reply_paused: bool = False
    admin_user_ids: tuple[str, ...] = ()
    private_reply_enabled: bool = True
    private_reply_user_ids: tuple[str, ...] | None = None
    default_group_cooldown_seconds: float = 15.0
    default_group_daily_limit: int | None = None
    default_user_daily_limit: int | None = None
    groups: Mapping[str, GroupControlRule] = ()  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if not isinstance(self.groups, dict):
            object.__setattr__(self, "groups", dict(self.groups))

    def to_dict(self) -> dict[str, object]:
        return {
            "reply_paused": self.reply_paused, "admin_user_ids": list(self.admin_user_ids),
            "private_reply_enabled": self.private_reply_enabled,
            "private_reply_user_ids": None if self.private_reply_user_ids is None else list(self.private_reply_user_ids),
            "default_group_cooldown_seconds": self.default_group_cooldown_seconds,
            "default_group_daily_limit": self.default_group_daily_limit,
            "default_user_daily_limit": self.default_user_daily_limit,
            "groups": {gid: rule.to_dict() for gid, rule in sorted(self.groups.items())},
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> OneBotControlConfig:
        data = raw or {}
        if not isinstance(data, Mapping):
            raise RuntimeControlError("onebot config must be an object")
        reply_paused = data.get("reply_paused", False)
        if not isinstance(reply_paused, bool):
            raise RuntimeControlError("onebot.reply_paused must be a boolean")
        private_enabled = data.get("private_reply_enabled", True)
        if not isinstance(private_enabled, bool):
            raise RuntimeControlError("onebot.private_reply_enabled must be a boolean")
        raw_private_ids = data.get("private_reply_user_ids")
        private_ids = None if raw_private_ids is None else _validate_id_tuple(raw_private_ids, field_name="onebot.private_reply_user_ids")
        cooldown = _validate_optional_float(data.get("default_group_cooldown_seconds", 15.0), field_name="onebot.default_group_cooldown_seconds", minimum=0.0, maximum=_MAX_COOLDOWN_SECONDS)
        raw_groups = data.get("groups") or {}
        if not isinstance(raw_groups, Mapping):
            raise RuntimeControlError("onebot.groups must be an object")
        groups: dict[str, GroupControlRule] = {}
        for raw_gid, raw_rule in raw_groups.items():
            gid = str(raw_gid).strip()
            if not _POSITIVE_INT_RE.fullmatch(gid):
                raise RuntimeControlError(f"Invalid QQ group ID in onebot.groups: {raw_gid!r}")
            groups[gid] = GroupControlRule.from_dict(raw_rule, group_id=gid)
        return cls(
            reply_paused=reply_paused,
            admin_user_ids=_validate_id_tuple(data.get("admin_user_ids"), field_name="onebot.admin_user_ids"),
            private_reply_enabled=private_enabled, private_reply_user_ids=private_ids,
            default_group_cooldown_seconds=15.0 if cooldown is None else cooldown,
            default_group_daily_limit=_validate_optional_int(data.get("default_group_daily_limit"), field_name="onebot.default_group_daily_limit", minimum=1),
            default_user_daily_limit=_validate_optional_int(data.get("default_user_daily_limit"), field_name="onebot.default_user_daily_limit", minimum=1),
            groups=groups,
        )


@dataclass(frozen=True)
class DigestControlConfig:
    """每日日报定时调度与阅读偏好（不影响手动运行）。"""

    schedule_paused: bool = False
    preferences: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"schedule_paused": self.schedule_paused, "preferences": self.preferences}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> DigestControlConfig:
        data = raw or {}
        if not isinstance(data, Mapping):
            raise RuntimeControlError("digest config must be an object")
        paused = data.get("schedule_paused", False)
        if not isinstance(paused, bool):
            raise RuntimeControlError("digest.schedule_paused must be a boolean")
        raw_prefs = data.get("preferences", "")
        if raw_prefs is None:
            prefs = ""
        elif isinstance(raw_prefs, str):
            prefs = raw_prefs.strip()
            if len(prefs) > _MAX_DIGEST_PREFERENCES_CHARS:
                raise RuntimeControlError(f"digest.preferences must be at most {_MAX_DIGEST_PREFERENCES_CHARS} characters")
        else:
            raise RuntimeControlError("digest.preferences must be a string or null")
        return cls(schedule_paused=paused, preferences=prefs)


@dataclass(frozen=True)
class RuntimeControlConfig:
    """统一控制面快照。"""

    models: ModelControlConfig = ModelControlConfig()
    onebot: OneBotControlConfig = OneBotControlConfig()
    digest: DigestControlConfig = DigestControlConfig()
    version: int = 0
    updated_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version, "updated_at": self.updated_at,
            "models": self.models.to_dict(), "onebot": self.onebot.to_dict(), "digest": self.digest.to_dict(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None, *, version: int = 0, updated_at: str | None = None) -> RuntimeControlConfig:
        data = raw or {}
        if not isinstance(data, Mapping):
            raise RuntimeControlError("runtime config must be an object")
        return cls(
            models=ModelControlConfig.from_dict(data.get("models")),
            onebot=OneBotControlConfig.from_dict(data.get("onebot")),
            digest=DigestControlConfig.from_dict(data.get("digest")),
            version=version, updated_at=updated_at,
        )


def validate_model_references(
    config: RuntimeControlConfig, *, environ: Mapping[str, str] | None = None, database_path: Path | None = None,
) -> None:
    """校验配置中引用的模型 profile ID 是否登记在模型目录中。"""
    catalog = load_model_catalog(models_config_path(environ, database_path=database_path))
    refs: list[tuple[str, str | None]] = [
        ("models.web_model_id", config.models.web_model_id),
        ("models.onebot_model_id", config.models.onebot_model_id),
        ("models.digest_model_id", config.models.digest_model_id),
    ]
    for gid, rule in config.onebot.groups.items():
        if rule.model_id is not None:
            refs.append((f"onebot.groups[{gid}].model_id", rule.model_id))
    for field_name, model_id in refs:
        if model_id is not None and model_id not in catalog.profiles:
            raise RuntimeControlError(f"Unknown model profile in {field_name}: {model_id!r}")


def resolve_effective_model_settings(
    config: RuntimeControlConfig,
    *,
    channel: Literal["web", "onebot", "digest"],
    group_id: str | None = None,
    environ: Mapping[str, str] | None = None,
    catalog: ModelCatalog | None = None,
    database_path: Path | None = None,
    model_id_override: str | None = None,
    reasoning_effort_override: str | None = None,
) -> ModelSettings:
    """解析给定通道的实际生效 ModelSettings，并应用动态运行参数或单次对话覆盖。"""

    try:
        catalog = catalog or load_model_catalog(models_config_path(environ, database_path=database_path))
    except ModelConfigurationError as exc:
        raise SettingsError(str(exc)) from exc
    models = catalog.channels or config.models
    selected_id: str | None = None
    if model_id_override is not None:
        override_profile = catalog.profiles.get(model_id_override)
        if override_profile is None or not override_profile.selectable:
            raise SettingsError(f"所选模型不在可选目录中：{model_id_override}")
        selected_id = model_id_override
    elif channel == "onebot":
        group_rule = config.onebot.groups.get(group_id) if group_id else None
        selected_id = (
            (group_rule.model_id if group_rule is not None else None)
            or models.onebot_model_id
            or models.web_model_id
        )
    elif channel == "digest":
        selected_id = models.digest_model_id or models.web_model_id
    else:
        selected_id = models.web_model_id

    # 保存通道前保留旧部署的显式选择。channels 要求指定网页模型，保存后两端均不再自动选型。
    base = load_settings(environ=environ, model_id=selected_id, role="web", catalog=catalog)
    updates: dict[str, Any] = {}
    if models.max_tool_rounds is not None:
        updates["max_tool_rounds"] = models.max_tool_rounds
        if base.max_turns < models.max_tool_rounds + 2:
            updates["max_turns"] = models.max_tool_rounds + 2
    if models.answer_calibration_enabled is not None:
        updates["answer_calibration_enabled"] = models.answer_calibration_enabled
    is_chatgpt = base.provider == "chatgpt-plan"
    supported_efforts = base.supported_reasoning_efforts
    effort_field = "chatgpt_reasoning_effort" if is_chatgpt else "reasoning_effort"
    if reasoning_effort_override is not None:
        if reasoning_effort_override not in supported_efforts:
            raise SettingsError(f"模型 {base.model_name} 不支持推理强度 {reasoning_effort_override}")
        updates[effort_field] = reasoning_effort_override
    else:
        channel_effort = models.reasoning_effort if is_chatgpt else models.api_reasoning_effort
        if channel_effort is not None and channel_effort in supported_efforts:
            updates[effort_field] = channel_effort
    return replace(base, **updates) if updates else base


def list_model_profiles_status(catalog: ModelCatalog) -> list[dict[str, object]]:
    """仅展示开放给交互入口的配置，本机凭据状态不保证模型远端可用。"""

    from trivae.bootstrap.status import ProviderReadiness
    from trivae.config.model_capabilities import resolve_context_window

    items: list[dict[str, object]] = []
    for profile_id, profile in catalog.profiles.items():
        if not profile.selectable:
            continue
        loaded_settings: ModelSettings | None = None
        try:
            loaded_settings = load_settings(model_id=profile_id, catalog=catalog)
            readiness = ProviderReadiness.from_settings(loaded_settings)
            ready, error_code, message = readiness.status == "ready", readiness.error_code, readiness.message
        except SettingsError as exc:
            ready, error_code, message = False, type(exc).__name__, str(exc)
        resolved_ctx = resolve_context_window(
            explicit_context_window_tokens=(
                loaded_settings.model_context_window_tokens if loaded_settings is not None else profile.model_context_window_tokens
            ),
            provider=loaded_settings.provider if loaded_settings is not None else profile.provider,
            model_name=loaded_settings.model_name if loaded_settings is not None else profile.model,
            discovered_context_window_tokens=(
                loaded_settings.discovered_context_window_tokens
                if loaded_settings is not None
                else profile.discovered_context_window_tokens
            ),
        )
        items.append({
            "id": profile_id, "base_url": profile.base_url, "provider": profile.provider, "model": profile.model,
            "auth_type": profile.auth_type, "auth_env": profile.auth_env,
            "default_reasoning_effort": profile.reasoning_effort or profile.default_reasoning_effort,
            "supported_reasoning_efforts": list(profile.supported_reasoning_efforts),
            "model_context_window_tokens": profile.model_context_window_tokens,
            "discovered_context_window_tokens": profile.discovered_context_window_tokens,
            "effective_context_window_tokens": resolved_ctx.context_window_tokens,
            "is_catalog_default": profile_id == catalog.web_default,
            "ready": ready, "error_code": error_code, "message": message,
        })
    return items


def is_group_ingest_enabled(
    group_id: str, *, control_store: RuntimeControlStore | None, startup_allowed_group_ids: Collection[str] | None,
) -> bool:
    """单一真相源：判断某个群当前是否允许实时入库。"""
    groups = control_store.read_config().onebot.groups if control_store else {}
    return groups.get(group_id, GroupControlRule()).should_ingest(group_id, startup_allowed_group_ids)


def effective_ingest_group_ids(
    *, control_store: RuntimeControlStore | None, startup_allowed_group_ids: Collection[str] | None,
) -> frozenset[str]:
    """补采和实时写入共用群授权规则，缺省不采集。"""
    groups = control_store.read_config().onebot.groups if control_store else {}
    candidates = set(startup_allowed_group_ids or ()) | groups.keys()
    return frozenset(gid for gid in candidates if groups.get(gid, GroupControlRule()).should_ingest(gid, startup_allowed_group_ids))


def excluded_digest_session_ids(config: RuntimeControlConfig | None) -> frozenset[str]:
    """返回在控制面显式关闭日报的 QQ 群会话 ID 集合。"""
    if config is None:
        return frozenset()
    return frozenset(f"qq:{gid}" for gid, rule in config.onebot.groups.items() if not rule.should_digest())


def priority_digest_session_ids(config: RuntimeControlConfig | None) -> frozenset[str]:
    """返回在控制面设为重点关注且参与日报的 QQ 群会话 ID 集合。"""
    if config is None:
        return frozenset()
    return frozenset(
        f"qq:{gid}"
        for gid, rule in config.onebot.groups.items()
        if rule.should_digest() and rule.effective_digest_priority() == "priority"
    )


__all__ = [
    "DEFAULT_ONEBOT_MONITOR_STATE_PATH", "DigestControlConfig", "DigestPriority", "ENV_ONEBOT_GROUP_IDS",
    "ENV_ONEBOT_REPLY_GROUP_IDS", "ENV_ONEBOT_REPLY_PRIVATE_USER_IDS", "ENV_ONEBOT_TOKEN",
    "GroupControlRule", "GroupReplyMode", "ModelControlConfig", "OneBotControlConfig",
    "RuntimeControlConfig", "RuntimeControlError", "default_control_database_path",
    "effective_ingest_group_ids", "excluded_digest_session_ids", "is_group_ingest_enabled",
    "list_model_profiles_status", "priority_digest_session_ids", "resolve_effective_model_settings",
    "today_date_key", "validate_model_references",
]
