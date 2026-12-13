"""Run with AstrBot's Python interpreter; all database writes use a new temp root."""

import asyncio
import importlib
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ["ASTRBOT_ROOT"] = tempfile.mkdtemp(prefix="user-memory-v2-sdk-")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))


async def verify():
    import astrbot
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.message_components import Plain
    from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
    from astrbot.api.provider import ProviderRequest
    from astrbot.core import db_helper, sp
    from astrbot.core.agent.message import Message, TextPart, dump_messages_with_checkpoints
    from astrbot.core.star.filter.command import CommandFilter
    from astrbot.core.star.filter.permission import PermissionTypeFilter
    from astrbot.core.star.star_handler import star_handlers_registry

    module = importlib.import_module(f"{ROOT.name}.main")
    cls = module.UserMemoryPlugin
    # These attributes are normally injected by PluginManager before construction.
    cls.name = "astrbot_plugin_user_memory"
    cls.author = "dhc316"
    cls.plugin_id = "dhc316/astrbot_plugin_user_memory"
    await db_helper.initialize()
    plugin = cls(SimpleNamespace(), {})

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

    try:
        await plugin.put_kv_data(
            "user_memory.v1",
            {
                "version": 1,
                "users": {
                    "aiocqhttp:10001": {
                        "platform": "aiocqhttp",
                        "nickname": "Legacy",
                        "seen": 7,
                        "first_seen": 10,
                        "last_seen": 20,
                        "cards": {"888": "Old"},
                        "groups": ["888"],
                    }
                },
            },
        )
        req = ProviderRequest(prompt="hello", system_prompt="SYSTEM", contexts=[])
        evt = event()
        await plugin.on_llm_request(evt, req)
        assert len(req.extra_user_content_parts) == 1
        assert isinstance(req.extra_user_content_parts[0], TextPart)
        assert req.extra_user_content_parts[0]._no_save
        assert req.system_prompt == "SYSTEM" and req.contexts == []
        assembled = await req.assemble_context()
        assert assembled["content"][0]["text"] == "hello"
        assert assembled["content"][1]["text"].startswith(module.PROFILE_MARKER)
        persisted = dump_messages_with_checkpoints([Message.model_validate(assembled)])
        assert module.PROFILE_MARKER not in json.dumps(persisted)
        assert plugin.store.get("aiocqhttp", "10001").seen == 8
        await plugin.store.flush()
        assert (await plugin.get_kv_data("user_memory.v2", None))["version"] == 2
        assert (await plugin.get_kv_data("user_memory.v1", None))["users"]["aiocqhttp:10001"][
            "seen"
        ] == 7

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
        assert deletion.get_extra("parsed_params")["user_id"] == "10001"
        permissions = [f for f in handler.event_filters if isinstance(f, PermissionTypeFilter)]
        assert len(permissions) == 1
        assert not permissions[0].filter(deletion, {})
        deletion.role = "admin"
        assert permissions[0].filter(deletion, {})
        replies = [result async for result in plugin.whoforget(deletion, "10001")]
        assert replies and deletion.is_stopped()
        assert plugin.store.get("aiocqhttp", "10001") is None
        print(
            json.dumps(
                {
                    "astrbot": astrbot.__version__,
                    "checks": [
                        "real_kv_v1_migration",
                        "real_kv_v2_write",
                        "legacy_unchanged",
                        "temporary_part_order",
                        "profile_excluded_from_saved_history",
                        "four_commands_registered",
                        "typed_argument_parsing",
                        "admin_permissions",
                        "command_reply_and_event_stop",
                        "profile_deletion",
                    ],
                }
            )
        )
    finally:
        await plugin.terminate()
        await sp.close()
        await db_helper.engine.dispose()


if __name__ == "__main__":
    asyncio.run(verify())
