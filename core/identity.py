"""Extract account identity separately from mutable display names."""

import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any


def field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _call(event: Any, name: str) -> str:
    method = getattr(event, name, None)
    if not callable(method):
        return ""
    try:
        value = method()
        return "" if value is None else str(value).strip()
    except Exception:
        return ""


@dataclass(frozen=True, slots=True)
class Observation:
    platform: str
    user_id: str
    nickname: str = ""
    nickname_source: str = "fallback"
    group_id: str = ""
    card: str | None = None
    observed_at: float = 0.0


def extract_observation(event: Any) -> Observation | None:
    user_id = _call(event, "get_sender_id")
    platform = _call(event, "get_platform_name") or _call(event, "get_platform_id")
    if not user_id or not platform:
        return None
    message = getattr(event, "message_obj", None)
    raw_sender = field(field(message, "raw_message"), "sender")
    raw_name = str(field(raw_sender, "nickname") or "").strip()
    raw_card = field(raw_sender, "card")
    fallback = str(field(field(message, "sender"), "nickname") or "").strip()
    return Observation(
        platform=platform,
        user_id=user_id,
        nickname=raw_name or fallback or _call(event, "get_sender_name"),
        nickname_source="raw" if raw_name else "fallback",
        group_id=_call(event, "get_group_id"),
        card=None if raw_card is None else str(raw_card).strip(),
        observed_at=time.time(),
    )


async def fetch_member_info(event: Any, observation: Observation) -> Observation | None:
    """Refresh OneBot fields; callers own retry throttling and error reporting."""
    if observation.platform != "aiocqhttp" or not observation.group_id:
        return None
    call_action = getattr(getattr(event, "bot", None), "call_action", None)
    if not callable(call_action):
        return None
    group_id: str | int = observation.group_id
    user_id: str | int = observation.user_id
    if group_id.isdecimal():
        group_id = int(group_id)
    if user_id.isdecimal():
        user_id = int(user_id)
    data = await asyncio.wait_for(
        call_action(
            "get_group_member_info",
            group_id=group_id,
            user_id=user_id,
            no_cache=True,
        ),
        timeout=3.0,
    )
    if not isinstance(data, Mapping):
        return None
    nickname = str(data.get("nickname") or "").strip()
    card = data.get("card")
    if not nickname and card is None:
        return None
    return replace(
        observation,
        nickname=nickname or observation.nickname,
        nickname_source="api" if nickname else observation.nickname_source,
        card=observation.card if card is None else str(card).strip(),
    )
