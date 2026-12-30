"""AstrBot integration for identity profiles and temporary prompt context."""

import asyncio
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig
from astrbot.api import logger as astrbot_logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

try:
    from astrbot.api.star import StarTools
except ImportError:  # Minimal stubs or AstrBot < 3.5.3
    StarTools = None  # type: ignore[assignment,misc]

try:
    from astrbot.core.agent.message import TextPart
except ImportError:  # AstrBot < 4.10.2
    TextPart = None  # type: ignore[assignment,misc]

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path
except ImportError:
    get_astrbot_data_path = None  # type: ignore[assignment]

from .core.identity import Observation, extract_observation, fetch_member_info
from .core.prompt import EMPTY_CARD, PROFILE_MARKER, UNKNOWN, build_profile_block
from .core.settings import Settings
from .core.store import (
    KV_KEY,
    Member,
    UserMemoryStore,
    decode,
    read_json_file,
    write_json_file,
)

PLUGIN_NAME = "astrbot_plugin_username_memory"
PLUGIN_VERSION = "v1.0.2"
COUNTED_FLAG = "user_memory.counted"
API_ATTEMPT_LIMIT = 5000


def _get_extra(event: Any, key: str, default: Any = None) -> Any:
    getter = getattr(event, "get_extra", None)
    if not callable(getter):
        return default
    try:
        return getter(key, default)
    except TypeError:  # AstrBot < 4.3.5 get_extra(key=None) takes only one argument
        value = getter(key)
        return default if value is None else value


def _set_extra(event: Any, key: str, value: Any) -> None:
    setter = getattr(event, "set_extra", None)
    if callable(setter):
        setter(key, value)


def _supports_temp_parts(req: Any) -> bool:
    return (
        isinstance(getattr(req, "extra_user_content_parts", None), list)
        and TextPart is not None
        and callable(getattr(TextPart, "mark_as_temp", None))
    )


def already_injected(parts: list[Any]) -> bool:
    for part in parts:
        text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        if isinstance(text, str) and text.startswith(PROFILE_MARKER):
            return True
    return False


def _request_already_injected(req: Any) -> bool:
    parts = getattr(req, "extra_user_content_parts", None)
    if isinstance(parts, list) and already_injected(parts):
        return True
    system_prompt = getattr(req, "system_prompt", None)
    return isinstance(system_prompt, str) and PROFILE_MARKER in system_prompt


class UserMemoryPlugin(Star):
    """Remember accounts, keep per-group names and enrich current LLM requests."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        if not hasattr(self, "logger"):
            self.logger = astrbot_logger
        self.config = config or {}
        self.settings = Settings.from_config(self.config)
        self._use_kv_api = callable(getattr(self, "get_kv_data", None)) and callable(
            getattr(self, "put_kv_data", None)
        )
        self._data_dir: Path | None = None
        self.store = UserMemoryStore(
            self._kv_get,
            self._kv_put,
            max_users=self.settings.max_users,
            save_interval=self.settings.save_interval_seconds,
        )
        self._api_attempts: OrderedDict[tuple[str, str, str], float] = OrderedDict()
        self._api_tasks: set[asyncio.Task] = set()
        self._stopping = False

    async def initialize(self) -> None:
        """Defer database access until the first actual operation."""
        self.logger.info(
            "Nickname memory initialized; mode=%s storage=%s inject=%s",
            self.settings.record_mode,
            "kv" if self._use_kv_api else "file",
            "temp_part"
            if (TextPart is not None and callable(getattr(TextPart, "mark_as_temp", None)))
            else "system_prompt",
        )

    def _legacy_file_path(self, key: str) -> Path | None:
        if callable(get_astrbot_data_path):
            try:
                return Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME / f"{key}.json"
            except Exception:
                return None
        return None

    def _storage_file_path(self, key: str) -> Path:
        if self._data_dir is None:
            data_dir: Path | None = None
            if StarTools is not None and callable(getattr(StarTools, "get_data_dir", None)):
                try:
                    data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
                except Exception:
                    data_dir = None
            if data_dir is None and callable(get_astrbot_data_path):
                try:
                    data_dir = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
                except Exception:
                    data_dir = None
            if data_dir is None:
                data_dir = Path(__file__).resolve().parent / "data"
            self._data_dir = data_dir
        return self._data_dir / f"{key}.json"

    async def _kv_get(self, key: str, default: Any) -> Any:
        if self._use_kv_api:
            value = await self.get_kv_data(key, default)
            if value is None:
                legacy_path = self._legacy_file_path(key)
                if legacy_path is not None:
                    migrated = await asyncio.to_thread(read_json_file, legacy_path, None)
                    if migrated is not None:
                        decode(migrated)
                        await self.put_kv_data(key, migrated)
                        self.logger.info(
                            "Migrated user memory from local file to AstrBot KV store"
                        )
                        return migrated
            return value
        return await asyncio.to_thread(read_json_file, self._storage_file_path(key), default)

    async def _kv_put(self, key: str, value: Any) -> None:
        if self._use_kv_api:
            await self.put_kv_data(key, value)
            return
        await asyncio.to_thread(write_json_file, self._storage_file_path(key), value)

    async def terminate(self) -> None:
        """Stop owned tasks and persist pending updates before unload."""
        self._stopping = True
        pending = list(self._api_tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        try:
            await self.store.close()
        except Exception:
            self.logger.exception("Final user memory save failed; pending state was retained")
            raise

    def _allowed(self, event: AstrMessageEvent) -> bool:
        origin = getattr(event, "unified_msg_origin", "") or ""
        return not self._stopping and self.settings.allows(origin)

    @staticmethod
    def _is_command(event: AstrMessageEvent) -> bool:
        return bool(_get_extra(event, "handlers_parsed_params", {}))

    async def _remember(
        self,
        event: AstrMessageEvent,
        observation: Observation,
        *,
        count: bool,
    ) -> Member:
        member = await self.store.remember(observation, count=count)
        if not self.settings.refresh_via_api or observation.platform != "aiocqhttp":
            return member
        if not observation.group_id or (
            observation.nickname_source == "raw" and observation.card is not None
        ):
            return member
        if not callable(getattr(getattr(event, "bot", None), "call_action", None)):
            return member
        key = (observation.platform, observation.group_id, observation.user_id)
        now = time.monotonic()
        last = self._api_attempts.get(key)
        if last is not None and now - last < self.settings.api_refresh_ttl_hours * 3600:
            return member
        self._api_attempts[key] = now
        self._api_attempts.move_to_end(key)
        while len(self._api_attempts) > API_ATTEMPT_LIMIT:
            self._api_attempts.popitem(last=False)
        task = asyncio.create_task(fetch_member_info(event, observation))
        self._api_tasks.add(task)
        try:
            refreshed = await task
            if refreshed is not None and not self._stopping:
                await self.store.remember(refreshed, count=False)
        except Exception:
            self.logger.warning(
                "OneBot member refresh failed; using stored identity", exc_info=True
            )
        finally:
            self._api_tasks.discard(task)
        return self.store.get(observation.platform, observation.user_id) or member

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """Record the speaker once and attach one provider-only profile block."""
        if not self._allowed(event) or self._is_command(event):
            return
        use_temp_parts = _supports_temp_parts(req)
        if not use_temp_parts and not hasattr(req, "system_prompt"):
            return
        if _request_already_injected(req):
            return
        observation = extract_observation(event)
        if observation is None:
            return
        try:
            count = not bool(_get_extra(event, COUNTED_FLAG, False))
            speaker = await self._remember(event, observation, count=count)
            _set_extra(event, COUNTED_FLAG, True)
            if not self.settings.inject_enabled:
                return
            others = []
            if self.settings.inject_scope == "speaker_and_group" and observation.group_id:
                others = self.store.group_members(observation.platform, observation.group_id)
            block = build_profile_block(
                speaker,
                others,
                group_id=observation.group_id,
                max_others=self.settings.max_inject_members,
                include_hint=self.settings.include_hint,
                prefer_nickname=self.settings.prefer_nickname,
            )
            if use_temp_parts:
                req.extra_user_content_parts.append(TextPart(text=block).mark_as_temp())
            else:
                existing = req.system_prompt or ""
                req.system_prompt = f"{existing}\n\n{block}" if existing else block
            if self.settings.debug_log:
                self.logger.info(
                    "Attached user profile; candidates=%d via=%s",
                    len(others),
                    "temp_part" if use_temp_parts else "system_prompt",
                )
        except Exception:
            self.logger.exception("User profile processing failed; leaving the request usable")

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_message(self, event: AstrMessageEvent) -> None:
        """Observe ordinary group messages without counting them as conversations."""
        if self.settings.record_mode != "all_group" or not self._allowed(event):
            return
        if self._is_command(event):
            return
        observation = extract_observation(event)
        if observation is None or not observation.group_id:
            return
        get_self_id = getattr(event, "get_self_id", None)
        try:
            self_id = str(get_self_id() or "").strip() if callable(get_self_id) else ""
        except Exception:
            self_id = ""
        if self_id and observation.user_id == self_id:
            return
        try:
            await self._remember(event, observation, count=False)
        except Exception:
            self.logger.exception("Group identity observation failed")

    @filter.command("whoami", alias={"我是谁"})
    async def whoami(self, event: AstrMessageEvent) -> AsyncGenerator:
        """查看当前平台中自己的身份档案。"""
        observation = extract_observation(event)
        if observation is None:
            yield event.plain_result("无法获取当前平台或用户 ID。")
            event.stop_event()
            return
        try:
            await self.store.load()
            member = self.store.get(observation.platform, observation.user_id)
            lines = [
                "你的身份档案",
                f"平台：{observation.platform}",
                f"用户 ID：{observation.user_id}",
            ]
            if member is None:
                lines.append("暂未记录。与机器人聊天后会建立档案。")
            else:
                lines.extend(
                    [
                        f"昵称：{member.nickname or UNKNOWN}",
                        f"交流次数：{member.seen}",
                    ]
                )
                if observation.group_id:
                    card = member.cards.get(observation.group_id)
                    lines.append(f"本群名片：{UNKNOWN if card is None else card or EMPTY_CARD}")
                if member.first_seen:
                    lines.append(
                        "首次记录："
                        + time.strftime("%Y-%m-%d %H:%M", time.localtime(member.first_seen))
                    )
                if member.last_seen:
                    lines.append(
                        "最近出现："
                        + time.strftime("%Y-%m-%d %H:%M", time.localtime(member.last_seen))
                    )
                lines.append(f"已记录群数：{len(member.groups)}")
            reply = "\n".join(lines)
        except Exception:
            self.logger.exception("Could not read the identity profile")
            reply = "档案读取失败，已保留原数据；请查看后台日志后重试。"
        yield event.plain_result(reply)
        event.stop_event()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("wholist", alias={"昵称名单"})
    async def wholist(self, event: AstrMessageEvent) -> AsyncGenerator:
        """列出当前平台、当前群的已知成员。"""
        observation = extract_observation(event)
        if observation is None or not observation.group_id:
            yield event.plain_result("请在群聊中使用此命令。")
            event.stop_event()
            return
        try:
            await self.store.load()
            members = self.store.group_members(observation.platform, observation.group_id)
            lines = [f"本群已知成员：{len(members)} 人"]
            for member in members[:30]:
                card = member.cards.get(observation.group_id)
                lines.append(
                    f"· {member.user_id} ｜ 昵称：{member.nickname or UNKNOWN}"
                    f" ｜ 名片：{UNKNOWN if card is None else card or EMPTY_CARD}"
                )
            if len(members) > 30:
                lines.append(f"其余 {len(members) - 30} 人暂未显示。")
            if not members:
                lines.append("当前还没有记录。默认只记与机器人交流过的用户。")
            reply = "\n".join(lines)
        except Exception:
            self.logger.exception("Could not list group profiles")
            reply = "名单读取失败，已保留原数据；请查看后台日志后重试。"
        yield event.plain_result(reply)
        event.stop_event()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("whoforget", alias={"删除记忆"})
    async def whoforget(self, event: AstrMessageEvent, user_id: str = "") -> AsyncGenerator:
        """删除当前平台中指定用户的完整档案。"""
        observation = extract_observation(event)
        user_id = user_id.strip()
        if observation is None or not user_id:
            yield event.plain_result(
                "用法：/whoforget <用户ID>。删除范围为当前平台的完整用户档案。"
            )
            event.stop_event()
            return
        try:
            removed = await self.store.forget(observation.platform, user_id)
            await self.store.flush()
            if removed:
                reply = f"已删除当前平台用户 {user_id} 的档案。后续交流会重新建立档案。"
            else:
                reply = f"当前平台没有用户 {user_id} 的档案。"
        except Exception:
            self.logger.exception("Could not persist profile deletion")
            reply = "删除操作未确认落盘，请查看后台日志并重试；不会写入空档案替代旧数据。"
        yield event.plain_result(reply)
        event.stop_event()

    def _injection_mode_label(self) -> str:
        if TextPart is not None and callable(getattr(TextPart, "mark_as_temp", None)):
            return "临时内容块"
        return "系统提示词兼容"

    def _storage_label(self) -> str:
        if self._use_kv_api:
            return f"KV ({KV_KEY})"
        return f"本地文件 ({self._storage_file_path(KV_KEY)})"

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("whostatus", alias={"昵称状态"})
    async def whostatus(self, event: AstrMessageEvent) -> AsyncGenerator:
        """查看作用范围、持久化状态和档案统计。"""
        try:
            await self.store.load()
            stats = self.store.stats()
            observation = extract_observation(event)
            here = (
                0
                if observation is None
                else len(self.store.group_members(observation.platform, observation.group_id))
            )
            reply = "\n".join(
                [
                    f"昵称记忆 · {PLUGIN_VERSION}",
                    f"记录：{'开启' if self.settings.enabled else '关闭'} / {self.settings.record_mode}",
                    (
                        f"注入：{'开启' if self.settings.inject_enabled else '关闭'}"
                        f" / {self.settings.inject_scope}（{self._injection_mode_label()}）"
                    ),
                    f"档案：{stats['users']} / {self.settings.max_users}；群：{stats['groups']}；本群：{here}",
                    f"待保存：{'是' if self.store.dirty else '否'}；保存间隔：{self.settings.save_interval_seconds:g} 秒",
                    f"最近写入错误：{self.store.last_error or '无'}",
                    f"存储：{self._storage_label()}",
                    f"会话白名单：{'开启' if self.settings.whitelist_enabled else '关闭'}",
                ]
            )
        except Exception:
            self.logger.exception("Could not read user memory status")
            reply = "档案尚未成功读取，自动记录与写入已阻止。请检查后台日志后重试。"
        yield event.plain_result(reply)
        event.stop_event()
