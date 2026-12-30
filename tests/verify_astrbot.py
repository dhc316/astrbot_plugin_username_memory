"""Run with AstrBot's Python interpreter; all database writes use a new temp root."""

import asyncio
import atexit
import importlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

TEMP_ROOT = tempfile.mkdtemp(prefix="nickname-memory-sdk-")
atexit.register(shutil.rmtree, TEMP_ROOT, ignore_errors=True)
os.environ["ASTRBOT_ROOT"] = TEMP_ROOT
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))


async def verify():
    import astrbot
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.message_components import Plain
    from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
    from astrbot.api.provider import ProviderRequest
    from astrbot.core import db_helper, sp
    from astrbot.core.config.default import VERSION
    from astrbot.core.star.filter.command import CommandFilter
    from astrbot.core.star.filter.permission import PermissionTypeFilter
    from astrbot.core.star.star_handler import star_handlers_registry

    try:
        from astrbot.core.agent.message import Message, TextPart, dump_messages_with_checkpoints
    except ImportError:
        Message = TextPart = dump_messages_with_checkpoints = None

    module = importlib.import_module(f"{ROOT.name}.main")
    cls = module.UserMemoryPlugin
    # These attributes are normally injected by PluginManager before construction.
    cls.name = "astrbot_plugin_username_memory"
    cls.author = "dhc316"
    cls.plugin_id = "dhc316/astrbot_plugin_username_memory"
    if callable(getattr(db_helper, "initialize", None)):
        await db_helper.initialize()
    plugin = cls(SimpleNamespace(), {})
    await plugin.initialize()

    def event(text="hello"):
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.self_id = "review-bot"
        message.message_id = "sdk-check"
        message.sender = MessageMember(user_id="10001", nickname="Card")
        message.group_id = "888"
        message.message = [Plain(text)]
        message.message_str = text
        message.raw_message = {"sender": {"nickname": "Real", "card": "Card"}}
        evt = AstrMessageEvent(text, message, PlatformMetadata("aiocqhttp", "test", "test"), "888")
        evt.is_at_or_wake_command = True
        return evt

    checks = []
    try:
        req = ProviderRequest(prompt="hello", system_prompt="SYSTEM", contexts=[])
        evt = event()
        await plugin.on_llm_request(evt, req)
        use_temp_parts = module._supports_temp_parts(req)
        if use_temp_parts:
            assert len(req.extra_user_content_parts) == 1
            assert TextPart is not None and isinstance(req.extra_user_content_parts[0], TextPart)
            assert req.extra_user_content_parts[0]._no_save
            assert req.system_prompt == "SYSTEM" and req.contexts == []
            assembled = await req.assemble_context()
            assert assembled["content"][0]["text"] == "hello"
            assert assembled["content"][1]["text"].startswith(module.PROFILE_MARKER)
            if Message is not None and dump_messages_with_checkpoints is not None:
                persisted = dump_messages_with_checkpoints([Message.model_validate(assembled)])
                assert module.PROFILE_MARKER not in json.dumps(persisted)
                checks.append("profile_excluded_from_saved_history")
            checks.append("temporary_part_order")
        else:
            assert req.prompt == "hello" and req.contexts == []
            assert req.system_prompt.startswith("SYSTEM\n\n")
            assert module.PROFILE_MARKER in req.system_prompt
            assembled = await req.assemble_context()
            assert module.PROFILE_MARKER not in json.dumps(assembled, ensure_ascii=False)
            checks.append("system_prompt_fallback_not_in_user_message")

        assert plugin.store.get("aiocqhttp", "10001").seen == 1
        await plugin.store.flush()
        if plugin._use_kv_api:
            assert (await plugin.get_kv_data("username_memory.v1", None))["version"] == 1
            checks.append("real_kv_initial_write")
        else:
            saved_path = plugin._storage_file_path("username_memory.v1")
            assert saved_path.is_file()
            assert json.loads(saved_path.read_text(encoding="utf-8"))["version"] == 1
            checks.append("real_file_initial_write")

        reopened = cls(SimpleNamespace(), {})
        try:
            await reopened.store.load()
            assert reopened.store.get("aiocqhttp", "10001").nickname == "Real"
            checks.append("real_storage_reload")
        finally:
            await reopened.terminate()

        handlers = star_handlers_registry.get_handlers_by_module_name(module.__name__)
        commands = {
            f.command_name: (handler, f)
            for handler in handlers
            for f in handler.event_filters
            if isinstance(f, CommandFilter)
        }
        assert set(commands) == {"whoami", "wholist", "whoforget", "whostatus"}
        deletion = event("whoforget 10001")
        handler, command_filter = commands["whoforget"]
        assert command_filter.filter(deletion, {})
        assert module._get_extra(deletion, "parsed_params")["user_id"] == "10001"
        permissions = [f for f in handler.event_filters if isinstance(f, PermissionTypeFilter)]
        assert len(permissions) == 1
        assert not permissions[0].filter(deletion, {})
        deletion.role = "admin"
        assert permissions[0].filter(deletion, {})
        replies = [result async for result in plugin.whoforget(deletion, "10001")]
        assert replies and deletion.is_stopped()
        assert plugin.store.get("aiocqhttp", "10001") is None
        checks.extend(
            [
                "four_commands_registered",
                "typed_argument_parsing",
                "admin_permissions",
                "command_reply_and_event_stop",
                "profile_deletion",
            ]
        )
        print(
            json.dumps(
                {
                    "astrbot": getattr(astrbot, "__version__", VERSION),
                    "storage": "kv" if plugin._use_kv_api else "file",
                    "inject": "temp_part" if use_temp_parts else "system_prompt",
                    "checks": checks,
                }
            )
        )
    finally:
        await plugin.terminate()
        if callable(getattr(sp, "close", None)):
            await sp.close()
        engine = getattr(db_helper, "engine", None)
        if engine is not None and callable(getattr(engine, "dispose", None)):
            await engine.dispose()
        shutil.rmtree(TEMP_ROOT, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(verify())
