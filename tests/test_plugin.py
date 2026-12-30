"""Entry-point regressions with a minimal facade; SDK checks run separately."""

import importlib
import json
import logging
import sys
import tempfile
import types
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))


def decorator(*args, **kwargs):
    return lambda function: function


class FakeStar:
    def __init__(self, context):
        self.context = context
        self.logger = logging.getLogger("user-memory-tests")

    async def get_kv_data(self, key, default):
        if self.context.fail_read:
            raise OSError("Temporary read failure")
        return deepcopy(self.context.kv.get(key, default))

    async def put_kv_data(self, key, value):
        self.context.kv[key] = deepcopy(value)


class FakeTextPart:
    def __init__(self, text):
        self.text = text
        self._no_save = False

    def mark_as_temp(self):
        self._no_save = True
        return self


modules = {
    name: types.ModuleType(name)
    for name in (
        "astrbot",
        "astrbot.api",
        "astrbot.api.event",
        "astrbot.api.provider",
        "astrbot.api.star",
        "astrbot.core",
        "astrbot.core.agent",
        "astrbot.core.agent.message",
    )
}
modules["astrbot.api"].AstrBotConfig = dict
modules["astrbot.api"].logger = logging.getLogger("user-memory-tests")
modules["astrbot.api.event"].AstrMessageEvent = object
modules["astrbot.api.event"].filter = types.SimpleNamespace(
    command=decorator,
    permission_type=decorator,
    on_llm_request=decorator,
    event_message_type=decorator,
    EventMessageType=types.SimpleNamespace(GROUP_MESSAGE="group"),
    PermissionType=types.SimpleNamespace(ADMIN="admin"),
)
modules["astrbot.api.provider"].ProviderRequest = object
modules["astrbot.api.star"].Context = object
modules["astrbot.api.star"].Star = FakeStar
modules["astrbot.core.agent.message"].TextPart = FakeTextPart
previous = {name: sys.modules.get(name) for name in modules}
sys.modules.update(modules)
try:
    main = importlib.import_module(f"{ROOT.name}.main")
finally:
    for name, old in previous.items():
        if old is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = old


class Event:
    def __init__(
        self,
        *,
        user="10001",
        platform="aiocqhttp",
        group="888",
        command=False,
        raw=True,
        nickname="Real Name",
        card="Card",
    ):
        self.user, self.platform, self.group = user, platform, group
        self.unified_msg_origin = f"{platform}:GroupMessage:{group}"
        self.message_str = "hello"
        self.extras = {"handlers_parsed_params": {"command": {}} if command else {}}
        self.message_obj = types.SimpleNamespace(
            raw_message={"sender": {"nickname": nickname, "card": card}} if raw else None,
            sender=types.SimpleNamespace(nickname=card or nickname),
        )
        self.stopped = False

    def get_sender_id(self):
        return self.user

    def get_platform_name(self):
        return self.platform

    def get_group_id(self):
        return self.group

    def get_self_id(self):
        return "bot"

    def get_sender_name(self):
        return self.message_obj.sender.nickname

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key, value):
        self.extras[key] = value

    def plain_result(self, text):
        return text

    def stop_event(self):
        self.stopped = True


def request():
    return types.SimpleNamespace(
        prompt="hello",
        system_prompt="SYSTEM",
        contexts=[{"role": "user", "content": "past"}],
        extra_user_content_parts=[],
    )


async def response(generator):
    return "\n".join([part async for part in generator])


class PluginTests(unittest.IsolatedAsyncioTestCase):
    def plugin(self, config=None, context=None):
        context = context or types.SimpleNamespace(kv={}, fail_read=False)
        plugin = main.UserMemoryPlugin(context, config or {})
        plugin.store._interval = 0.02
        self.addAsyncCleanup(plugin.terminate)
        return plugin

    async def test_injection_is_temporary_and_preserves_original_messages(self):
        plugin = self.plugin()
        req = request()
        await plugin.on_llm_request(Event(), req)
        self.assertEqual(req.prompt, "hello")
        self.assertEqual(req.system_prompt, "SYSTEM")
        self.assertEqual(req.contexts, [{"role": "user", "content": "past"}])
        self.assertEqual(len(req.extra_user_content_parts), 1)
        self.assertTrue(req.extra_user_content_parts[0]._no_save)

    async def test_duplicate_hook_does_not_double_count(self):
        plugin = self.plugin()
        evt, req = Event(), request()
        await plugin.on_llm_request(evt, req)
        await plugin.on_llm_request(evt, req)
        await plugin.on_llm_request(evt, request())
        self.assertEqual(len(req.extra_user_content_parts), 1)
        self.assertEqual(plugin.store.get("aiocqhttp", "10001").seen, 1)

    async def test_injection_disabled_still_records_once(self):
        plugin = self.plugin({"inject_enabled": False})
        evt, req = Event(), request()
        await plugin.on_llm_request(evt, req)
        await plugin.on_llm_request(evt, req)
        self.assertEqual(req.extra_user_content_parts, [])
        self.assertEqual(plugin.store.get("aiocqhttp", "10001").seen, 1)

    async def test_all_group_skips_commands_and_self(self):
        plugin = self.plugin({"record_mode": "all_group"})
        await plugin.on_group_message(Event(command=True))
        await plugin.on_group_message(Event(user="bot"))
        self.assertFalse(plugin.store.loaded)
        await plugin.on_group_message(Event())
        self.assertEqual(plugin.store.get("aiocqhttp", "10001").seen, 0)

    async def test_disabled_and_whitelist_do_not_observe(self):
        for settings in ({"enabled": False}, {"whitelist_enabled": True}):
            plugin = self.plugin(settings)
            req = request()
            await plugin.on_llm_request(Event(), req)
            self.assertFalse(plugin.store.loaded)
            self.assertEqual(req.extra_user_content_parts, [])

    async def test_members_injected_only_from_current_platform_and_group(self):
        plugin = self.plugin()
        await plugin.on_llm_request(
            Event(user="other", platform="telegram", nickname="Foreign"), request()
        )
        await plugin.on_llm_request(Event(user="local", nickname="Local"), request())
        req = request()
        await plugin.on_llm_request(Event(), req)
        self.assertIn("Local", req.extra_user_content_parts[0].text)
        self.assertNotIn("Foreign", req.extra_user_content_parts[0].text)

    async def test_private_chat_has_no_other_members(self):
        plugin = self.plugin()
        await plugin.on_llm_request(Event(user="other"), request())
        req = request()
        await plugin.on_llm_request(Event(group=""), req)
        self.assertNotIn("本群其他已知成员", req.extra_user_content_parts[0].text)

    async def test_commands_only_query_or_manage_existing_records(self):
        plugin = self.plugin()
        evt = Event()
        self.assertIn("暂未记录", await response(plugin.whoami(evt)))
        self.assertTrue(evt.stopped)
        self.assertEqual(plugin.store.stats()["users"], 0)
        self.assertIn("还没有记录", await response(plugin.wholist(Event())))
        self.assertIn("用法", await response(plugin.whoforget(Event())))
        self.assertIn("v1.0.2", await response(plugin.whostatus(Event())))

    async def test_deletion_is_scoped_to_platform(self):
        plugin = self.plugin()
        await plugin.on_llm_request(Event(), request())
        await plugin.on_llm_request(Event(platform="telegram"), request())
        self.assertIn("已删除", await response(plugin.whoforget(Event(), "10001")))
        self.assertIsNone(plugin.store.get("aiocqhttp", "10001"))
        self.assertIsNotNone(plugin.store.get("telegram", "10001"))

    async def test_read_error_does_not_break_or_modify_llm_request(self):
        plugin = self.plugin(context=types.SimpleNamespace(kv={}, fail_read=True))
        req = request()
        with self.assertLogs("user-memory-tests", level="ERROR"):
            await plugin.on_llm_request(Event(), req)
        self.assertFalse(plugin.store.loaded)
        self.assertEqual(req.extra_user_content_parts, [])
        self.assertEqual(req.prompt, "hello")

    async def test_api_failures_are_throttled(self):
        plugin = self.plugin({"refresh_via_api": True})
        evt = Event(raw=False)
        evt.bot = types.SimpleNamespace(call_action=lambda: None)
        refresh = AsyncMock(side_effect=OSError("Offline"))
        with patch.object(main, "fetch_member_info", refresh):
            with self.assertLogs("user-memory-tests", level="WARNING"):
                await plugin.on_llm_request(evt, request())
            await plugin.on_llm_request(Event(raw=False), request())
            await plugin.on_llm_request(evt, request())
        self.assertEqual(refresh.await_count, 1)

    async def test_reload_reads_saved_state(self):
        context = types.SimpleNamespace(kv={}, fail_read=False)
        first = self.plugin(context=context)
        await first.on_llm_request(Event(), request())
        await first.terminate()
        second = self.plugin(context=context)
        await second.store.load()
        self.assertEqual(second.store.get("aiocqhttp", "10001").seen, 1)

    async def test_optional_config_and_missing_star_logger_fallback(self):
        context = types.SimpleNamespace(kv={}, fail_read=False)
        with patch.object(FakeStar, "__init__", lambda self, ctx: setattr(self, "context", ctx)):
            plugin = main.UserMemoryPlugin(context)
            plugin.store._interval = 0.02
            self.addAsyncCleanup(plugin.terminate)
            self.assertIs(plugin.logger, main.astrbot_logger)
            await plugin.initialize()

    async def test_legacy_one_arg_get_extra_works(self):
        class LegacyEvent(Event):
            def get_extra(self, key=None):
                return self.extras.get(key)

        plugin = self.plugin({"record_mode": "all_group"})
        await plugin.on_group_message(LegacyEvent(command=True))
        self.assertFalse(plugin.store.loaded)
        evt = LegacyEvent()
        req = request()
        await plugin.on_llm_request(evt, req)
        await plugin.on_llm_request(evt, req)
        await plugin.on_llm_request(evt, request())
        self.assertEqual(len(req.extra_user_content_parts), 1)
        self.assertEqual(plugin.store.get("aiocqhttp", "10001").seen, 1)

    async def test_legacy_request_without_extra_parts_uses_system_prompt(self):
        plugin = self.plugin()
        req = types.SimpleNamespace(
            prompt="hello",
            system_prompt="SYSTEM",
            contexts=[{"role": "user", "content": "past"}],
        )
        evt = Event()
        await plugin.on_llm_request(evt, req)
        await plugin.on_llm_request(evt, req)
        self.assertEqual(req.prompt, "hello")
        self.assertEqual(req.contexts, [{"role": "user", "content": "past"}])
        self.assertTrue(req.system_prompt.startswith("SYSTEM\n\n"))
        self.assertEqual(req.system_prompt.count(main.PROFILE_MARKER), 1)
        self.assertEqual(plugin.store.get("aiocqhttp", "10001").seen, 1)

    async def test_text_part_without_mark_as_temp_falls_back_to_system_prompt(self):
        class PlainTextPart:
            def __init__(self, text):
                self.text = text

        plugin = self.plugin()
        req = request()
        with patch.object(main, "TextPart", PlainTextPart):
            await plugin.on_llm_request(Event(), req)
            status = await response(plugin.whostatus(Event()))
        self.assertEqual(req.extra_user_content_parts, [])
        self.assertIn(main.PROFILE_MARKER, req.system_prompt)
        self.assertIn("系统提示词兼容", status)

    async def test_legacy_file_storage_fallback_without_kv_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_tools = types.SimpleNamespace(get_data_dir=lambda name: Path(tmp) / name)
            with (
                patch.object(main, "StarTools", fake_tools),
                patch.object(FakeStar, "get_kv_data", None),
                patch.object(FakeStar, "put_kv_data", None),
            ):
                first = self.plugin()
                self.assertFalse(first._use_kv_api)
                await first.on_llm_request(Event(), request())
                status = await response(first.whostatus(Event()))
                await first.terminate()
                self.assertIn("本地文件", status)
                saved = Path(tmp) / main.PLUGIN_NAME / f"{main.KV_KEY}.json"
                self.assertTrue(saved.is_file())

                second = self.plugin()
                await second.store.load()
                self.assertEqual(second.store.get("aiocqhttp", "10001").nickname, "Real Name")
                self.assertEqual(second.store.get("aiocqhttp", "10001").seen, 1)

    async def test_kv_mode_migrates_existing_legacy_file_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy_file = Path(tmp) / "plugin_data" / main.PLUGIN_NAME / f"{main.KV_KEY}.json"
            legacy_file.parent.mkdir(parents=True, exist_ok=True)
            legacy_file.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "users": {
                            "aiocqhttp:10001": {
                                "platform": "aiocqhttp",
                                "user_id": "10001",
                                "nickname": "Migrated",
                                "nickname_source": "raw",
                                "seen": 3,
                                "groups": {"888": 100.0},
                                "cards": {"888": "OldCard"},
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            context = types.SimpleNamespace(kv={}, fail_read=False)
            with patch.object(main, "get_astrbot_data_path", lambda: tmp):
                plugin = self.plugin(context=context)
                await plugin.store.load()
            self.assertEqual(plugin.store.get("aiocqhttp", "10001").nickname, "Migrated")
            self.assertEqual(context.kv[main.KV_KEY]["users"]["aiocqhttp:10001"]["seen"], 3)

    async def test_corrupt_legacy_file_does_not_overwrite_kv(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy_file = Path(tmp) / "plugin_data" / main.PLUGIN_NAME / f"{main.KV_KEY}.json"
            legacy_file.parent.mkdir(parents=True, exist_ok=True)
            legacy_file.write_text("{corrupt", encoding="utf-8")
            context = types.SimpleNamespace(kv={}, fail_read=False)
            with patch.object(main, "get_astrbot_data_path", lambda: tmp):
                plugin = self.plugin(context=context)
                with self.assertRaises(ValueError):
                    await plugin.store.load()
            self.assertEqual(context.kv, {})
            self.assertFalse(plugin.store.loaded)


if __name__ == "__main__":
    unittest.main()
