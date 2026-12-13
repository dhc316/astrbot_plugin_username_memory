"""Validate configuration without depending on the AstrBot runtime."""

import math
from dataclasses import dataclass
from typing import Any


def _flag(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        value = value.strip().lower()
        if value in {"true", "1", "yes", "on"}:
            return True
        if value in {"false", "0", "no", "off"}:
            return False
    return default


def _number(value: Any, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Non-finite configuration value")
    except (TypeError, ValueError, OverflowError):
        number = default
    return max(low, min(high, number))


@dataclass(frozen=True, slots=True)
class Settings:
    enabled: bool = True
    record_mode: str = "llm_only"
    max_users: int = 2000
    inject_enabled: bool = True
    inject_scope: str = "speaker_and_group"
    max_inject_members: int = 8
    include_hint: bool = True
    prefer_nickname: bool = True
    refresh_via_api: bool = False
    api_refresh_ttl_hours: float = 24.0
    save_interval_seconds: float = 30.0
    whitelist_enabled: bool = False
    chat_whitelist: frozenset[str] = frozenset()
    debug_log: bool = False

    def allows(self, origin: str) -> bool:
        return self.enabled and (not self.whitelist_enabled or origin in self.chat_whitelist)

    @classmethod
    def from_config(cls, config: Any) -> "Settings":
        config = config if hasattr(config, "get") else {}
        defaults = cls()
        choices = {
            "record_mode": ("llm_only", "all_group"),
            "inject_scope": ("speaker_only", "speaker_and_group"),
        }
        values: dict[str, Any] = {}
        for field in (
            "enabled",
            "inject_enabled",
            "include_hint",
            "prefer_nickname",
            "refresh_via_api",
            "whitelist_enabled",
            "debug_log",
        ):
            default = getattr(defaults, field)
            values[field] = _flag(config.get(field, default), default)
        for field, options in choices.items():
            default = getattr(defaults, field)
            candidate = str(config.get(field, default)).strip().lower()
            values[field] = candidate if candidate in options else default
        for field, default, low, high in (
            ("max_users", 2000, 10, 100000),
            ("max_inject_members", 8, 0, 50),
            ("api_refresh_ttl_hours", 24, 1, 720),
            ("save_interval_seconds", 30, 5, 3600),
        ):
            number = _number(config.get(field, default), default, low, high)
            values[field] = int(number) if field in {"max_users", "max_inject_members"} else number
        whitelist = config.get("chat_whitelist", [])
        if isinstance(whitelist, str):
            whitelist = whitelist.replace("，", ",").split(",")
        if not isinstance(whitelist, (list, tuple, set, frozenset)):
            whitelist = []
        values["chat_whitelist"] = frozenset(
            str(item).strip() for item in whitelist if str(item).strip()
        )
        return cls(**values)
