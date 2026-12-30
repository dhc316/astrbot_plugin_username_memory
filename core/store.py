"""Versioned identity storage with ordered writes and bounded delayed saving."""

import asyncio
import json
import math
import os
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .identity import Observation

KV_KEY = "username_memory.v1"
SCHEMA_VERSION = 1
Getter = Callable[[str, Any], Awaitable[Any]]
Putter = Callable[[str, Any], Awaitable[None]]
SOURCE_RANK = {"fallback": 0, "raw": 1, "api": 1}


def storage_key(platform: str, user_id: str) -> str:
    return f"{platform}:{user_id}" if platform else user_id


def read_json_file(path: Path, default: Any = None) -> Any:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    return json.loads(raw)


def write_json_file(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def _number(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError, OverflowError):
        return default


@dataclass(slots=True)
class Member:
    platform: str
    user_id: str
    nickname: str = ""
    nickname_source: str = "fallback"
    nickname_updated: float = 0.0
    first_seen: float = 0.0
    last_seen: float = 0.0
    seen: int = 0
    cards: dict[str, str] = field(default_factory=dict)
    card_updated: dict[str, float] = field(default_factory=dict)
    groups: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "user_id": self.user_id,
            "nickname": self.nickname,
            "nickname_source": self.nickname_source,
            "nickname_updated": self.nickname_updated,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "seen": self.seen,
            "cards": dict(self.cards),
            "card_updated": dict(self.card_updated),
            "groups": dict(self.groups),
        }


def decode(payload: Any) -> dict[str, Member]:
    """Reject unreadable snapshots rather than replacing them with empty state."""
    if not isinstance(payload, Mapping) or not isinstance(payload.get("users"), Mapping):
        raise ValueError("User memory snapshot is not a valid object")
    if payload.get("version") != SCHEMA_VERSION:
        raise ValueError("Unsupported user memory snapshot version")
    users: dict[str, Member] = {}
    for key, raw in payload["users"].items():
        if not isinstance(raw, Mapping) or not str(key).strip():
            raise ValueError("User memory snapshot contains an invalid profile")
        platform, sep, user_id = str(key).partition(":")
        if not sep:
            platform, user_id = "", str(key)
        platform = str(raw.get("platform") or platform)
        user_id = str(raw.get("user_id") or user_id)
        if not user_id:
            raise ValueError("User memory profile is missing its account ID")
        last_seen = _number(raw.get("last_seen"))
        raw_cards = raw.get("cards", {})
        if not isinstance(raw_cards, Mapping):
            raise ValueError("User memory profile has invalid group cards")
        cards = {str(g): str(c or "").strip() for g, c in raw_cards.items() if str(g)}
        raw_groups = raw.get("groups", {})
        if isinstance(raw_groups, Mapping):
            groups = {str(g): _number(t, last_seen) for g, t in raw_groups.items()}
        else:
            raise ValueError("User memory profile has invalid group membership")
        for group in cards:
            groups.setdefault(group, last_seen)
        raw_card_times = raw.get("card_updated", {})
        if not isinstance(raw_card_times, Mapping):
            raise ValueError("User memory profile has invalid card timestamps")
        source = str(raw.get("nickname_source", "fallback"))
        source = source if source in SOURCE_RANK else "fallback"
        member = Member(
            platform=platform,
            user_id=user_id,
            nickname=str(raw.get("nickname") or "").strip(),
            nickname_source=source,
            nickname_updated=_number(raw.get("nickname_updated"), last_seen),
            first_seen=_number(raw.get("first_seen"), last_seen),
            last_seen=last_seen,
            seen=max(0, int(_number(raw.get("seen")))),
            cards=cards,
            groups=groups,
            card_updated={g: _number(raw_card_times.get(g), last_seen) for g in cards},
        )
        users[storage_key(platform, user_id)] = member
    return users


class UserMemoryStore:
    def __init__(
        self,
        getter: Getter,
        putter: Putter,
        *,
        max_users: int = 2000,
        save_interval: float = 30.0,
    ) -> None:
        self._getter, self._putter = getter, putter
        self._max_users = max(1, max_users)
        self._interval = max(0.01, save_interval)
        self._users: dict[str, Member] = {}
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._loaded = False
        self._closed = False
        self._revision = 0
        self._saved_revision = 0
        self._last_save = 0.0
        self._writer: asyncio.Task[None] | None = None
        self.last_error: str | None = None

    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def dirty(self) -> bool:
        return self._revision > self._saved_revision

    async def load(self) -> None:
        async with self._lock:
            if self._closed:
                raise RuntimeError("User memory store has been closed")
            if self._loaded:
                return
            # A read exception leaves the store unloaded, so no writes can follow.
            payload = await self._getter(KV_KEY, None)
            users = {} if payload is None else decode(payload)
            self._users = users
            self._loaded = True
            trimmed = self._evict()
            if trimmed:
                self._changed()

    def _changed(self) -> None:
        self._revision += 1
        if not self._closed and (self._writer is None or self._writer.done()):
            self._writer = asyncio.create_task(self._save_loop(), name="user-memory-save")

    async def _save_loop(self) -> None:
        try:
            while self.dirty and not self._closed:
                delay = max(0.0, self._last_save + self._interval - time.monotonic())
                if delay:
                    await asyncio.sleep(delay)
                try:
                    await self.flush()
                except Exception:
                    logger.exception("User memory save failed; keeping pending changes")
                    await asyncio.sleep(min(5.0, self._interval))
        finally:
            self._writer = None

    async def flush(self) -> bool:
        # Keep the write lock through I/O so older snapshots cannot win a race.
        async with self._write_lock:
            async with self._lock:
                if not self._loaded or not self.dirty:
                    return False
                revision = self._revision
                payload = {
                    "version": SCHEMA_VERSION,
                    "users": {key: member.to_dict() for key, member in self._users.items()},
                }
            try:
                await self._putter(KV_KEY, payload)
            except Exception as exc:
                self.last_error = type(exc).__name__
                raise
            self._saved_revision = revision
            self._last_save = time.monotonic()
            self.last_error = None
            return True

    async def remember(self, observation: Observation, *, count: bool = True) -> Member:
        await self.load()
        async with self._lock:
            if self._closed:
                raise RuntimeError("User memory store has been closed")
            key = storage_key(observation.platform, observation.user_id)
            now = observation.observed_at or time.time()
            member = self._users.get(key)
            if member is None:
                member = Member(observation.platform, observation.user_id, first_seen=now)
                self._users[key] = member
            source = observation.nickname_source
            if source not in SOURCE_RANK:
                source = "fallback"
            if observation.nickname and (
                not member.nickname
                or (
                    SOURCE_RANK[source] >= SOURCE_RANK[member.nickname_source]
                    and now >= member.nickname_updated
                )
            ):
                member.nickname = observation.nickname
                member.nickname_source = source
                member.nickname_updated = now
            if observation.group_id:
                group = observation.group_id
                member.groups[group] = max(member.groups.get(group, 0.0), now)
                if observation.card is not None and now >= member.card_updated.get(group, 0.0):
                    member.cards[group] = observation.card
                    member.card_updated[group] = now
            member.last_seen = max(member.last_seen, now)
            member.first_seen = min(member.first_seen, now)
            member.seen += int(count)
            self._evict()
            self._changed()
            return deepcopy(member)

    def get(self, platform: str, user_id: str) -> Member | None:
        return deepcopy(self._users.get(storage_key(platform, user_id)))

    def group_members(self, platform: str, group_id: str) -> list[Member]:
        members = [
            deepcopy(member)
            for member in self._users.values()
            if member.platform == platform and group_id and group_id in member.groups
        ]
        return sorted(members, key=lambda m: (-m.groups[group_id], m.user_id))

    async def forget(self, platform: str, user_id: str) -> bool:
        await self.load()
        async with self._lock:
            if self._closed:
                raise RuntimeError("User memory store has been closed")
            if self._users.pop(storage_key(platform, user_id), None) is None:
                return False
            self._changed()
            return True

    def stats(self) -> dict[str, int]:
        return {
            "users": len(self._users),
            "groups": len({(m.platform, g) for m in self._users.values() for g in m.groups}),
        }

    def _evict(self) -> bool:
        overflow = len(self._users) - self._max_users
        if overflow <= 0:
            return False
        keys = sorted(self._users, key=lambda key: (self._users[key].last_seen, key))
        for key in keys[:overflow]:
            del self._users[key]
        return True

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
        if self._writer is not None:
            self._writer.cancel()
            with suppress(asyncio.CancelledError):
                await self._writer
        await self.flush()
