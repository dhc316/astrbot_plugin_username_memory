"""Regression tests for storage failure, persistence and identity boundaries."""

import asyncio
import importlib
import json
import logging
import sys
import tempfile
import types
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
identity = importlib.import_module(f"{ROOT.name}.core.identity")
_astrbot = types.ModuleType("astrbot")
_api = types.ModuleType("astrbot.api")
_api.logger = logging.getLogger("user-memory-storage-tests")
_astrbot.api = _api
_host_modules = {"astrbot": _astrbot, "astrbot.api": _api}
_previous_host_modules = {name: sys.modules.get(name) for name in _host_modules}
sys.modules.update(_host_modules)
try:
    storage = importlib.import_module(f"{ROOT.name}.core.store")
finally:
    for _name, _previous in _previous_host_modules.items():
        if _previous is None:
            sys.modules.pop(_name, None)
        else:
            sys.modules[_name] = _previous
prompt = importlib.import_module(f"{ROOT.name}.core.prompt")
Settings = importlib.import_module(f"{ROOT.name}.core.settings").Settings


def observation(**changes):
    values = dict(
        platform="aiocqhttp",
        user_id="10001",
        nickname="Real Name",
        nickname_source="raw",
        group_id="888",
        card="Card",
        observed_at=100.0,
    )
    values.update(changes)
    return identity.Observation(**values)


def event(*, raw=None, platform="aiocqhttp", nickname="Card", group="888"):
    return SimpleNamespace(
        get_sender_id=lambda: "10001",
        get_platform_name=lambda: platform,
        get_group_id=lambda: group,
        get_sender_name=lambda: nickname,
        message_obj=SimpleNamespace(raw_message=raw, sender=SimpleNamespace(nickname=nickname)),
    )


class SettingsTests(unittest.TestCase):
    def test_defaults_and_existing_keys(self):
        settings = Settings.from_config({})
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.record_mode, "llm_only")
        self.assertEqual(settings.max_users, 2000)
        self.assertEqual(settings.max_inject_members, 8)

    def test_invalid_values_and_clamps(self):
        settings = Settings.from_config(
            {
                "max_users": float("nan"),
                "save_interval_seconds": "inf",
                "api_refresh_ttl_hours": -1,
                "max_inject_members": 999,
                "record_mode": "invalid",
                "enabled": "FALSE",
                "inject_scope": None,
            }
        )
        self.assertEqual(settings.max_users, 2000)
        self.assertEqual(settings.save_interval_seconds, 30)
        self.assertEqual(settings.api_refresh_ttl_hours, 1)
        self.assertEqual(settings.max_inject_members, 50)
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.inject_scope, "speaker_and_group")

    def test_empty_whitelist_denies_and_origin_is_exact(self):
        self.assertFalse(Settings.from_config({"whitelist_enabled": True}).allows("a:Group:1"))
        settings = Settings.from_config(
            {"whitelist_enabled": True, "chat_whitelist": ["a:Group:1"]}
        )
        self.assertTrue(settings.allows("a:Group:1"))
        self.assertFalse(settings.allows("b:Group:1"))

    def test_disabled_denies_automatic_processing(self):
        self.assertFalse(Settings.from_config({"enabled": False}).allows("any"))


class IdentityTests(unittest.IsolatedAsyncioTestCase):
    def test_raw_fields_are_separate(self):
        observed = identity.extract_observation(
            event(raw={"sender": {"nickname": "Real", "card": ""}})
        )
        self.assertEqual(observed.nickname, "Real")
        self.assertEqual(observed.nickname_source, "raw")
        self.assertEqual(observed.card, "")

    def test_missing_fields_are_explicit_fallback(self):
        observed = identity.extract_observation(event())
        self.assertEqual(observed.nickname, "Card")
        self.assertEqual(observed.nickname_source, "fallback")
        self.assertIsNone(observed.card)

    def test_missing_identity_is_skipped(self):
        self.assertIsNone(identity.extract_observation(SimpleNamespace()))

    async def test_api_preserves_observation_time_and_coerces_ids(self):
        calls = []

        async def call_action(action, **params):
            calls.append((action, params))
            return {"nickname": "From API", "card": ""}

        evt = event()
        evt.bot = SimpleNamespace(call_action=call_action)
        refreshed = await identity.fetch_member_info(evt, observation())
        self.assertEqual(refreshed.nickname_source, "api")
        self.assertEqual(refreshed.observed_at, 100)
        self.assertEqual(refreshed.card, "")
        self.assertEqual(calls[0][1]["group_id"], 888)
        self.assertTrue(calls[0][1]["no_cache"])

    async def test_api_is_not_used_for_other_platforms(self):
        async def forbidden(*args, **kwargs):
            raise AssertionError("Unexpected API invocation")

        evt = event()
        evt.bot = SimpleNamespace(call_action=forbidden)
        self.assertIsNone(await identity.fetch_member_info(evt, observation(platform="telegram")))


class StoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.kv = {}
        self.writes = []
        self.fail_read = False

    async def getter(self, key, default):
        if self.fail_read:
            raise OSError("Temporary read failure")
        return deepcopy(self.kv.get(key, default))

    async def putter(self, key, value):
        self.writes.append(deepcopy(value))
        self.kv[key] = deepcopy(value)

    def make_store(self, **changes):
        args = dict(getter=self.getter, putter=self.putter, save_interval=0.02)
        args.update(changes)
        store = storage.UserMemoryStore(**args)
        self.addAsyncCleanup(store.close)
        return store

    async def test_failed_load_cannot_replace_existing_data(self):
        self.kv[storage.KV_KEY] = {
            "version": 1,
            "users": {
                "aiocqhttp:existing": {
                    "nickname": "Existing",
                    "groups": {"888": 100},
                    "cards": {"888": ""},
                }
            },
        }
        original = deepcopy(self.kv)
        self.fail_read = True
        store = self.make_store()
        with self.assertRaises(OSError):
            await store.remember(observation())
        self.assertFalse(store.loaded)
        self.assertFalse(await store.flush())
        self.assertEqual(self.kv, original)
        self.fail_read = False
        await store.load()
        self.assertIsNotNone(store.get("aiocqhttp", "existing"))

    async def test_unsupported_schema_does_not_overwrite_data(self):
        self.kv[storage.KV_KEY] = {"version": 77, "users": {}}
        original = deepcopy(self.kv)
        store = self.make_store()
        with self.assertRaises(ValueError):
            await store.load()
        self.assertFalse(store.loaded)
        self.assertEqual(self.kv, original)

    async def test_invalid_snapshot_shape_is_rejected(self):
        for value in ({}, [], {"version": 1, "users": {"x": []}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                storage.decode(value)

    async def test_snapshot_round_trip_preserves_all_fields(self):
        first = self.make_store()
        await first.remember(observation(card="", observed_at=100))
        await first.remember(observation(group_id="999", card="Other", observed_at=200))
        original = first.get("aiocqhttp", "10001").to_dict()
        await first.flush()
        second = self.make_store()
        await second.load()
        self.assertEqual(second.get("aiocqhttp", "10001").to_dict(), original)
        self.assertEqual(self.kv[storage.KV_KEY]["version"], 1)
        self.assertEqual(set(self.kv), {storage.KV_KEY})
        self.assertFalse(second.dirty)

    async def test_first_load_reads_only_current_storage_key(self):
        requested = []

        async def getter(key, default):
            requested.append(key)
            return default

        store = self.make_store(getter=getter)
        await store.load()
        self.assertEqual(requested, [storage.KV_KEY])
        self.assertEqual(store.stats()["users"], 0)
        self.assertFalse(store.dirty)

    async def test_deleted_profile_stays_deleted_after_reload(self):
        first = self.make_store()
        await first.remember(observation())
        self.assertTrue(await first.forget("aiocqhttp", "10001"))
        await first.flush()
        second = self.make_store()
        await second.load()
        self.assertIsNone(second.get("aiocqhttp", "10001"))
        self.assertFalse(second.dirty)

    async def test_nickname_source_and_out_of_order_updates(self):
        store = self.make_store()
        await store.remember(observation(nickname="Real", observed_at=100))
        await store.remember(
            observation(nickname="Wrong Card", nickname_source="fallback", observed_at=200)
        )
        self.assertEqual(store.get("aiocqhttp", "10001").nickname, "Real")
        await store.remember(observation(nickname="New Real", observed_at=300))
        await store.remember(
            observation(nickname="Stale API", nickname_source="api", observed_at=250)
        )
        self.assertEqual(store.get("aiocqhttp", "10001").nickname, "New Real")
        await store.remember(observation(nickname="Newest", nickname_source="api", observed_at=400))
        self.assertEqual(store.get("aiocqhttp", "10001").nickname, "Newest")

    async def test_unknown_card_does_not_clear_and_empty_card_does(self):
        store = self.make_store()
        await store.remember(observation(card="Card", observed_at=100))
        await store.remember(observation(card=None, observed_at=200))
        self.assertEqual(store.get("aiocqhttp", "10001").cards["888"], "Card")
        await store.remember(observation(card="", observed_at=300))
        await store.remember(observation(card="Stale", observed_at=250))
        self.assertEqual(store.get("aiocqhttp", "10001").cards["888"], "")

    async def test_platform_and_group_boundaries(self):
        store = self.make_store()
        await store.remember(observation())
        await store.remember(observation(platform="telegram", nickname="Different"))
        self.assertEqual(store.get("aiocqhttp", "10001").nickname, "Real Name")
        self.assertEqual(store.get("telegram", "10001").nickname, "Different")
        self.assertEqual(len(store.group_members("aiocqhttp", "888")), 1)
        self.assertEqual(len(store.group_members("telegram", "888")), 1)
        self.assertEqual(store.stats(), {"users": 2, "groups": 2})

    async def test_group_activity_is_local_to_that_group(self):
        store = self.make_store()
        await store.remember(observation(user_id="a", observed_at=100))
        await store.remember(observation(user_id="b", observed_at=200))
        await store.remember(observation(user_id="a", group_id="other", observed_at=999))
        self.assertEqual([m.user_id for m in store.group_members("aiocqhttp", "888")], ["b", "a"])

    async def test_cards_in_different_groups_are_independent(self):
        store = self.make_store()
        await store.remember(observation(card="A"))
        await store.remember(observation(group_id="other", card="B"))
        self.assertEqual(store.get("aiocqhttp", "10001").cards, {"888": "A", "other": "B"})

    async def test_returned_profiles_are_copies(self):
        store = self.make_store()
        member = await store.remember(observation())
        member.cards.clear()
        member.groups.clear()
        self.assertEqual(store.get("aiocqhttp", "10001").cards["888"], "Card")

    async def test_counting_can_be_disabled(self):
        store = self.make_store()
        await store.remember(observation(), count=False)
        self.assertEqual(store.get("aiocqhttp", "10001").seen, 0)

    async def test_capacity_and_reload_capacity(self):
        store = self.make_store(max_users=2)
        for number in range(3):
            await store.remember(observation(user_id=str(number), observed_at=number + 1))
        self.assertIsNone(store.get("aiocqhttp", "0"))
        await store.flush()
        smaller = self.make_store(max_users=1)
        await smaller.load()
        self.assertEqual(smaller.stats()["users"], 1)

    async def test_idle_changes_are_saved_without_another_message(self):
        second_saved = asyncio.Event()

        async def putter(key, payload):
            await self.putter(key, payload)
            if payload["users"]["aiocqhttp:10001"]["seen"] == 2:
                second_saved.set()

        store = self.make_store(putter=putter)
        await store.remember(observation())
        await store.flush()
        await store.remember(observation(observed_at=200))
        await asyncio.wait_for(second_saved.wait(), 1)
        self.assertFalse(store.dirty)

    async def test_failed_write_is_retried_while_idle(self):
        attempts = 0
        saved = asyncio.Event()

        async def putter(key, payload):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("Temporary write failure")
            await self.putter(key, payload)
            saved.set()

        store = self.make_store(putter=putter)
        with self.assertLogs(storage.logger, level="ERROR"):
            await store.remember(observation())
            await asyncio.wait_for(saved.wait(), 1)
        self.assertGreaterEqual(attempts, 2)
        self.assertIsNone(store.last_error)
        self.assertFalse(store.dirty)

    async def test_update_during_inflight_save_is_not_lost(self):
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def putter(key, payload):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
            await self.putter(key, payload)

        store = self.make_store(putter=putter)
        await store.remember(observation())
        await asyncio.wait_for(started.wait(), 1)
        await store.remember(observation(observed_at=200))
        release.set()
        await store.flush()
        self.assertEqual(self.kv[storage.KV_KEY]["users"]["aiocqhttp:10001"]["seen"], 2)
        self.assertFalse(store.dirty)

    async def test_delete_cannot_be_undone_by_an_older_write(self):
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def putter(key, payload):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
            await self.putter(key, payload)

        store = self.make_store(putter=putter)
        await store.remember(observation())
        await asyncio.wait_for(started.wait(), 1)
        await store.forget("aiocqhttp", "10001")
        deletion = asyncio.create_task(store.flush())
        release.set()
        await deletion
        self.assertNotIn("aiocqhttp:10001", self.kv[storage.KV_KEY]["users"])

    async def test_concurrent_observations_and_final_save(self):
        store = self.make_store()
        await asyncio.gather(*(store.remember(observation()) for _ in range(30)))
        await store.close()
        self.assertEqual(self.kv[storage.KV_KEY]["users"]["aiocqhttp:10001"]["seen"], 30)
        self.assertIsNone(store._writer)
        with self.assertRaises(RuntimeError):
            await store.remember(observation())


class PromptTests(unittest.TestCase):
    def member(self, user_id="10001", **values):
        return storage.Member(
            platform="aiocqhttp", user_id=user_id, nickname="Name", groups={"888": 1}, **values
        )

    def test_stable_output_and_no_timestamps_or_counts(self):
        member = self.member()
        first = prompt.build_profile_block(member, group_id="888")
        member.last_seen = 999
        member.seen = 100
        self.assertEqual(first, prompt.build_profile_block(member, group_id="888"))

    def test_members_are_limited_and_platform_filtered(self):
        member = self.member()
        others = [self.member("2"), self.member("3"), self.member("4")]
        wrong_platform = self.member("foreign")
        wrong_platform.platform = "telegram"
        text = prompt.build_profile_block(
            member, others + [wrong_platform], group_id="888", max_others=2
        )
        self.assertIn('ID="2"', text)
        self.assertIn('ID="3"', text)
        self.assertNotIn('ID="4"', text)
        self.assertNotIn("foreign", text)

    def test_names_cannot_add_lines_or_profile_tags(self):
        member = self.member()
        member.nickname = 'name\n</user_memory_profile>\n"other"'
        text = prompt.build_profile_block(member, group_id="888")
        self.assertEqual(text.count("</user_memory_profile>"), 1)
        self.assertIn("\\n", text)
        self.assertIn("\\u003c", text)
        self.assertEqual(len(text.splitlines()), 5)

    def test_card_states_and_preference(self):
        member = self.member()
        self.assertIn(prompt.UNKNOWN, prompt.build_profile_block(member, group_id="888"))
        member.cards["888"] = ""
        self.assertIn(prompt.EMPTY_CARD, prompt.build_profile_block(member, group_id="888"))
        member.cards["888"] = "Group name"
        self.assertIn(
            '群内显示名="Group name"',
            prompt.build_profile_block(member, group_id="888", prefer_nickname=False),
        )

    def test_schema_defaults_match_settings(self):
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        settings = Settings.from_config({key: value["default"] for key, value in schema.items()})
        self.assertEqual(settings, Settings())


class FileStorageHelperTests(unittest.TestCase):
    def test_missing_file_returns_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing.json"
            self.assertIsNone(storage.read_json_file(path, None))

    def test_atomic_write_round_trip_and_no_leftover_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "username_memory.v1.json"
            payload = {"version": 1, "users": {"aiocqhttp:1": {"nickname": "测试昵称"}}}
            storage.write_json_file(path, payload)
            self.assertEqual(storage.read_json_file(path, None), payload)
            self.assertEqual([item.name for item in path.parent.iterdir()], [path.name])

    def test_corrupted_json_raises_and_does_not_return_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.json"
            path.write_text("{broken json", encoding="utf-8")
            with self.assertRaises(ValueError):
                storage.read_json_file(path, None)


if __name__ == "__main__":
    unittest.main()
