"""Offline unit tests for editable web configuration, TOML materialization, and live bot hot-reload."""
import json
import os
import sqlite3
import sys
import tempfile
import tomllib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from helpers import close_panel_store, temp_store

from ai import usage
from panel import toml_edit
from panel.api import chats as chats_api
from panel.api import config as config_api
from panel.api import shared
from wxbot.app import main
from wxbot.app.main import ConfigReloader
from wxbot.app.pipeline import Pipeline
from wxbot.app.scheduler import ProactiveScheduler
from wxbot.core import config, schema
from wxbot.core.paths import ROOT
from wxbot.core.store import CONFIG_APPLIED_KEY, PROFILE_IDS_KEY, Store
from wxbot.features.memory import MemoryManager
from wxbot.transport.local.source import Source

sys.path.insert(0, os.path.join(ROOT, "scripts"))
import convert_config_tables  # noqa: E402

with open(os.path.join(ROOT, "config.toml"), encoding="utf-8") as _f:
    BASE_TOML = _f.read()

SAMPLE_LOCAL_TOML = """# Personal settings (gitignored).
# 1:1 chats
chats = ["wxid_alice"]
# 幸福里1号: family chat
mention = ["10001@chatroom"]
listen = ["wxid_bob"]

[models.reply]
use = "openai/gpt-local"          # pinned model

[llm]
location = {}                # 不限定地区

[group]
names = ["小助"]

[proactive]
dry_run = false

[chat_profiles."10001@chatroom"]   # 幸福里1号
memory = true
proactive = true
timezone = "Asia/Shanghai"
location = { name = "杭州", lat = 30.27, lon = 120.16 }
system_prompt = \"\"\"你是家人群的伙伴。
第二行提示词。\"\"\"
stt_terms = ["丽华：王建国的小名", "李晨",
             "小助"]

[chat_profiles."10001@chatroom".plugins]
weather = true
market = { enabled = true, symbols = ["VOO", "QQQ"], default_change_pct = 2.0 }

[chat_profiles."wxid_alice"]       # Alice
memory = true
proactive = false
timezone = "America/New_York"
quiet_hours = ["00:00", "00:00"]   # 免打扰关闭
"""


class TestTomlMaterialization(unittest.TestCase):
    """Comment-preserving TOML patching, serialization edge cases, and atomic writes."""

    def test_site_tables_need_no_bare_links_header(self):
        """[links.<site>] alone: no empty [links] above it; once [links] holds a setting, its header comes back."""
        only_site = toml_edit.patch_toml_text("", {"links": {"xhs": {"images": False}}})
        self.assertEqual(only_site.split("\n")[0], "[links.xhs]")
        both = toml_edit.patch_toml_text(only_site, {"links": {"max_chars": 4000, "xhs": {"images": False}}})
        self.assertEqual(tomllib.loads(both), {"links": {"max_chars": 4000, "xhs": {"images": False}}})
        kept = toml_edit.patch_toml_text("# mine\n[links]\nmax_chars = 4000\n",
                                         {"links": {"max_chars": 4000, "bili": {"enabled": False}}})
        self.assertTrue(kept.startswith("# mine\n[links]\nmax_chars = 4000\n"))
        self.assertEqual(tomllib.loads(kept)["links"]["bili"], {"enabled": False})

    def test_patch_preserves_comments_and_untouched_sections(self):
        old_data = tomllib.loads(SAMPLE_LOCAL_TOML)
        new_data = json.loads(json.dumps(old_data))
        new_data["models"]["reply"]["use"] = "openai/gpt-updated"
        new_data["chat_profiles"]["wxid_alice"]["proactive"] = True
        new_data["chat_profiles"]["wxid_new"] = {"memory": True, "system_prompt": "行一\n行二"}

        patched = toml_edit.patch_toml_text(SAMPLE_LOCAL_TOML, new_data,
                                         header_comments={("chat_profiles", "wxid_new"): "新朋友"})
        self.assertEqual(tomllib.loads(patched), new_data)
        # Existing comments & section headers stay intact
        self.assertIn("# Personal settings (gitignored).", patched)
        self.assertIn("# 幸福里1号: family chat", patched)
        self.assertIn('[chat_profiles."10001@chatroom"]   # 幸福里1号', patched)
        self.assertIn("# 不限定地区", patched)
        self.assertIn("# 免打扰关闭", patched)
        self.assertIn('use = "openai/gpt-updated"          # pinned model', patched)  # a changed value keeps its comment
        # New section gets display-name comment and multiline string
        self.assertIn('[chat_profiles.wxid_new] # 新朋友', patched)
        self.assertIn('"""行一\n行二"""', patched)

    def test_plugin_tables_render_without_bare_headers(self):
        out = toml_edit.patch_toml_text("", {
            "plugins": {"weather": {"temp_drop_threshold": 6.0}},
            "models": {"reply": {"use": "openai/gpt-x"}},
            "providers": {"openai": {"base_url": "https://proxy.example/v1"}},
            "chat_profiles": {"g": {"plugins": {"weather": True}, "models": {"reply": {"effort": "high"}}}},
        })
        for bare in ("[plugins]\n", "[models]\n", "[providers]\n", "[chat_profiles.g.models]\n"):
            self.assertNotIn(bare, out)
        self.assertIn("[plugins.weather]", out)
        self.assertIn("[models.reply]", out)
        self.assertIn("[providers.openai]", out)
        self.assertIn("[chat_profiles.g.models.reply]", out)
        self.assertIn("[chat_profiles.g.plugins]\nweather = true", out)  # a chat's own table keeps its header

    def test_int_list_coercion_rejects_bools(self):
        self.assertEqual(toml_edit.coerce_value(["1", 2], [1, 2]), [1, 2])
        with self.assertRaises(ValueError):
            toml_edit.coerce_value([True], [1, 2])

    def test_patch_removes_empty_sections_and_handles_special_strings(self):
        old_data = tomllib.loads(SAMPLE_LOCAL_TOML)
        new_data = json.loads(json.dumps(old_data))
        del new_data["proactive"]
        tricky = '\n含反斜杠 \\ 和三引号 """ 还有结尾引号"'
        new_data["chat_profiles"]["10001@chatroom"]["system_prompt"] = tricky

        patched = toml_edit.patch_toml_text(SAMPLE_LOCAL_TOML, new_data)
        parsed = tomllib.loads(patched)
        self.assertEqual(parsed, new_data)
        self.assertNotIn("[proactive]", patched)
        self.assertEqual(parsed["chat_profiles"]["10001@chatroom"]["system_prompt"], tricky)

    def test_patch_split_tables_and_dates(self):
        raw = ('[chat_profiles."a"]   # Alice\nmemory = true\n\n[proactive]\ndry_run = false\n\n'
               '[chat_profiles."b"]   # Bob\nmemory = true\n\nstart = 2026-01-01\n')
        new = tomllib.loads(raw)
        new["chat_profiles"]["b"]["memory"] = False
        out = toml_edit.patch_toml_text(raw, new)
        self.assertEqual(tomllib.loads(out), new)
        self.assertIn("# Alice", out)  # a table split around [proactive] is edited in place, comments kept
        self.assertIn("# Bob", out)
        self.assertIn("start = 2026-01-01", out)  # a date value compares without crashing
        self.assertTrue(shared.pid_alive(1))

    def test_patch_keeps_dotted_keys(self):
        raw = 'llm.max_images = 3\n'
        new_data = {"llm": {"max_images": 5, "location": {}}}
        patched = toml_edit.patch_toml_text(raw, new_data)
        self.assertEqual(tomllib.loads(patched), new_data)
        self.assertIn("location = {}", patched)

    def test_write_local_config_validates_before_touching_disk(self):
        with tempfile.TemporaryDirectory() as d:
            base_p = os.path.join(d, "config.toml")
            local_p = os.path.join(d, "config.local.toml")
            with open(base_p, "w", encoding="utf-8") as f:
                f.write(BASE_TOML)
            with open(local_p, "w", encoding="utf-8") as f:
                f.write(SAMPLE_LOCAL_TOML)

            # Invalid TOML syntax
            with self.assertRaises(ValueError):
                config.write_local_config("[llm\nbroken", base_path=base_p)
            # Invalid timezone
            with self.assertRaises(ValueError):
                config.write_local_config('[proactive]\ntimezone = "Mars/Olympus"\n', base_path=base_p)
            # Invalid quiet_hours
            with self.assertRaises(ValueError):
                config.write_local_config('[proactive]\nquiet_hours = ["25:00", "06:00"]\n', base_path=base_p)
            # Invalid lat
            with self.assertRaises(ValueError):
                config.write_local_config('[chat_profiles."10001@chatroom"]\nlocation = { lat = 99.0, lon = 120.0 }\n', base_path=base_p)
            # Invalid judge_api
            with self.assertRaises(ValueError):
                config.write_local_config('[group]\njudge_api = "magic"\n', base_path=base_p)

            # Original file untouched on disk
            with open(local_p, encoding="utf-8") as f:
                self.assertEqual(f.read(), SAMPLE_LOCAL_TOML)


class TestLiveHotReload(unittest.TestCase):
    """ConfigReloader and live reload across Pipeline, MemoryManager, ProactiveScheduler, and Source."""

    def test_components_reflect_reloaded_config_immediately(self):
        d, st = temp_store(self)
        base_p = os.path.join(d, "config.toml")
        local_p = os.path.join(d, "config.local.toml")
        with open(base_p, "w", encoding="utf-8") as f:
            f.write(BASE_TOML)
        with open(local_p, "w", encoding="utf-8") as f:
            f.write(SAMPLE_LOCAL_TOML)

        cfg0 = config.load_config(base_p)
        prof0 = config.resolve_chat_profiles(cfg0)
        mem = MemoryManager(cfg0, st, profiles=prof0)
        pipe = Pipeline(cfg0, st, SimpleNamespace(), dry_run=True, memory=mem, profiles=prof0)
        sched = ProactiveScheduler(cfg0, st, mem, lambda *a, **kw: "sent", profiles=prof0, shadow=False)

        self.assertEqual(pipe.r["debounce_seconds"], 2)
        self.assertEqual(mem.mcfg["core_max_items"], 40)
        self.assertFalse(sched.shadow)
        self.assertEqual(sched.cap_statuses, ("sent", "uncertain"))
        self.assertFalse(mem.is_proactive_enabled("wxid_alice"))

        reloads = []

        def apply_reload(new_cfg):
            new_profs = config.resolve_chat_profiles(new_cfg)
            mem.reload_config(new_cfg, new_profs)
            pipe.reload_config(new_cfg, new_profs)
            sched.reload_config(new_cfg, new_profs)
            reloads.append(new_cfg)

        reloader = ConfigReloader(base_p, st, apply_reload)
        reloader.record_status(ok=True)
        self.assertFalse(reloader.check_once())  # nothing changed yet

        # Edit config.local.toml on disk
        updated_local = SAMPLE_LOCAL_TOML.replace("dry_run = false", "dry_run = true") + (
            "\n[reply]\ndebounce_seconds = 5\n"
            "[memory]\ncore_max_items = 25\n"
        )
        updated_local = updated_local.replace('proactive = false', 'proactive = true')
        config.write_local_config(updated_local, base_path=base_p)

        self.assertTrue(reloader.check_once())
        self.assertEqual(len(reloads), 1)
        self.assertEqual(pipe.r["debounce_seconds"], 5)
        self.assertEqual(mem.mcfg["core_max_items"], 25)
        self.assertTrue(sched.shadow)
        self.assertEqual(sched.cap_statuses, ("sent", "uncertain", "dry_run"))
        self.assertTrue(mem.is_proactive_enabled("wxid_alice"))
        applied = st.get_state(CONFIG_APPLIED_KEY)
        self.assertTrue(applied["ok"] and applied["pid"] == os.getpid())

        # Broken edit: keeps previous config and records error in watcher_state
        with open(local_p, "w", encoding="utf-8") as f:
            f.write("[llm\nbroken = \n")
        self.assertFalse(reloader.check_once())
        self.assertEqual(pipe.r["debounce_seconds"], 5)  # previous valid config still active
        bad_state = st.get_state(CONFIG_APPLIED_KEY)
        self.assertFalse(bad_state["ok"])
        self.assertTrue(bad_state["error"])

    def test_source_reload_updates_targets_and_skips_old_messages_for_hot_added_chat(self):
        d, st = temp_store(self)
        src = object.__new__(Source)
        src.cfg = {"chats": ["wxid_a"], "mention": [], "listen": []}
        src.store = st
        src.started = 1000.0
        src._added_at, src._reread = {}, set()
        src.last = {}
        seen = []
        src.events = SimpleNamespace(put=seen.append)
        src.contacts = SimpleNamespace(
            by_user={"wxid_a": {"remark": "A", "nick": "A", "alias": ""},
                     "wxid_b": {"remark": "B", "nick": "B", "alias": ""}},
            name=lambda u: {"wxid_a": "A", "wxid_b": "B"}.get(u, u),
            resolve=lambda xs: set(xs),
            reload=lambda force=False: None,
        )
        src.mode, src.targets = src._compute_targets(src.cfg)
        self.assertEqual(src.targets, {"wxid_a"})

        # Hot-add wxid_b at t=2000
        with patch("wxbot.transport.local.source.time.time", return_value=2000.0), patch("wxbot.transport.local.source.log"):
            diff = src.reload_config({"chats": ["wxid_a"], "mention": [], "listen": ["wxid_b"]})
        self.assertEqual(diff["added"], ["wxid_b"])
        self.assertEqual(src.mode["wxid_b"], "never")

        # Prepare an in-memory WeChat-like message DB containing an old msg (t=1500) and a new msg (t=2005)
        import hashlib
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.execute("create table Name2Id (user_name text)")
        con.execute("insert into Name2Id values ('wxid_b')")
        tbl = "Msg_" + hashlib.md5(b"wxid_b").hexdigest()
        con.execute(
            f"create table '{tbl}' (local_id int, server_id int, local_type int, real_sender_id int, "
            "create_time int, message_content text, WCDB_CT_message_content int, "
            "packed_info_data blob, source text, WCDB_CT_source int)"
        )
        con.execute(f"insert into '{tbl}' values (1, 10, 1, 1, 1500, '旧消息', 0, null, '', 0)")
        con.execute(f"insert into '{tbl}' values (2, 20, 1, 1, 2005, '刚来的新消息', 0, null, '', 0)")

        db_file = os.path.join(d, "message_0.db")
        with open(db_file, "wb") as f:
            f.write(b"x")
        # wxid_b was watched before (a saved cursor at 0, and a read position from earlier in this run):
        # it must not replay what came meanwhile
        st.set_cursor(src._cursor_key((db_file, tbl)), 0)
        src.last[(db_file, tbl)] = 0
        src._scan_db(db_file, con, is_init=False)
        # Only msg #2 (arrived after hot-add) should be emitted, never msg #1!
        self.assertEqual([item[3][0] for item in seen], [2])


class TestStartupConfig(unittest.TestCase):
    def test_a_config_rejected_at_start_shows_in_the_log_and_the_panel(self):
        """The bot starts with whatever it reads, but a setting validate_config rejects (a config.local.toml still
        in the old layout, whose keys nothing reads any more) is reported as a failed reload would be."""
        _, st = temp_store(self)
        with tempfile.TemporaryDirectory() as d:
            base_p = os.path.join(d, "config.toml")
            open(base_p, "w").close()
            r = ConfigReloader(base_p, st, lambda new_cfg: None)
            with patch("wxbot.app.main.log") as log:
                self.assertFalse(r.record_start({"links": {"xhs_images": False}}))
            applied = st.get_state(CONFIG_APPLIED_KEY)
            self.assertFalse(applied["ok"])
            self.assertIn("links.xhs.images", applied["error"])
            self.assertIn("links.xhs.images", log.call_args[0][0])
            self.assertTrue(r.record_start({}))
            self.assertEqual(st.get_state(CONFIG_APPLIED_KEY)["error"], "")

    def test_the_bot_waits_for_an_old_layout_to_be_converted(self):
        """Started as it is, it would read 小红书 links and videos the owner switched off."""
        _, st = temp_store(self)
        with tempfile.TemporaryDirectory() as d:
            base_p, local_p = os.path.join(d, "config.toml"), os.path.join(d, "config.local.toml")
            with open(base_p, "w", encoding="utf-8") as f:
                f.write(BASE_TOML)

            def write(text):
                with open(local_p + ".new", "w", encoding="utf-8") as f:
                    f.write(text)
                os.replace(local_p + ".new", local_p)
            write("[links]\nxhs_enabled = false\n[channels]\nenabled = false\n")
            cfg = config.load_config(base_p)
            r = ConfigReloader(base_p, st, lambda new_cfg: None)
            edits = ["[links\n", "[channels]\nenabled = false\n[links.xhs]\nenabled = false\n",
                     "[links.xhs]\nenabled = false\n[video]\nenabled = false\n"]

            def owner_edits(_):
                self.assertFalse(st.get_state(CONFIG_APPLIED_KEY)["ok"])
                self.assertIn("convert_config_tables.py", st.get_state(CONFIG_APPLIED_KEY)["error"])
                write(edits.pop(0))
            with patch("wxbot.app.main.log"), patch("wxbot.app.main.time.sleep", side_effect=owner_edits):
                cfg = r.wait_until_converted(cfg)
            self.assertEqual(edits, [])  # a broken file and a half-converted one both kept it waiting
            self.assertEqual((cfg["links"]["xhs"]["enabled"], cfg["video"]["enabled"]), (False, False))
            self.assertTrue(r.record_start(cfg))

    def test_only_an_old_layout_keeps_the_bot_waiting(self):
        _, st = temp_store(self)
        with tempfile.TemporaryDirectory() as d, patch("wxbot.app.main.time.sleep", side_effect=AssertionError("waits")):
            r = ConfigReloader(os.path.join(d, "config.toml"), st, lambda new_cfg: None)
            # a wrong number, and the old video model keys (the converter leaves them to the owner), only show an error
            for cfg in ({}, {"video": {"fps": 0}}, {"channels": {"provider": "ark"}}, {"channels": {}}, {"links": 3}):
                self.assertIs(r.wait_until_converted(cfg), cfg)

    def test_the_wait_comes_before_anything_runs(self):
        with tempfile.TemporaryDirectory() as d, patch.object(main, "DATA", d), usage.use_sink(None), \
             patch.object(ConfigReloader, "wait_until_converted", side_effect=InterruptedError), \
             patch("wxbot.app.housekeeping.start") as housekeeping, patch("wxbot.transport.create") as transport:
            with self.assertRaises(InterruptedError):
                main.run({}, dry_run=True, config_path=os.path.join(d, "config.toml"))
        housekeeping.assert_not_called()
        transport.assert_not_called()


class TestWebConfigEditing(unittest.TestCase):
    """End-to-end tests for /api/agent/config/{system,chat}, /api/agent/chat_switch, and live sync."""

    def tearDown(self):
        close_panel_store()

    def _setup_dir(self, d):
        base_p = os.path.join(d, "config.toml")
        local_p = os.path.join(d, "config.local.toml")
        dbp = os.path.join(d, "bot.db")
        with open(base_p, "w", encoding="utf-8") as f:
            f.write(BASE_TOML)
        with open(local_p, "w", encoding="utf-8") as f:
            f.write(SAMPLE_LOCAL_TOML)
        st = Store(dbp)
        st.set_state(PROFILE_IDS_KEY, {"10001@chatroom": ["10001@chatroom"], "wxid_alice": ["wxid_alice"]})
        st.set_state("chat_names", {"10001@chatroom": "幸福里1号", "wxid_alice": "Alice", "wxid_bob": "Bob"})
        st.db.close()
        return base_p, local_p, dbp

    def test_a_converted_old_config_can_still_be_saved(self):
        """A value the older version took (nothing checked it) must not block saving an unrelated setting."""
        with tempfile.TemporaryDirectory() as d:
            _, local_p, dbp = self._setup_dir(d)
            with open(local_p, "w", encoding="utf-8") as f:
                f.write(convert_config_tables.convert_text(
                    "[channels]\nmax_frames = 0\ninline_max_mb = 0\ncompress_crf = 45\n"
                    "[links]\nzhihu_question_answers = 30\nbili_short_video_max_seconds = 0\n"
                    "[housekeeping]\nimage_days = -1\n")[0])
            with patch("panel.api.shared.chat_name_map", return_value={}):
                config_api.save_system_config({"updates": {"reply.max_per_minute": 7}}, root=d, db_path=dbp)
            with open(local_p, "rb") as f:
                cfg = tomllib.load(f)
            self.assertEqual((cfg["reply"]["max_per_minute"], cfg["video"]["max_frames"]), (7, 0))

    def test_save_system_config_materializes_resets_and_rejects_profiles(self):
        with tempfile.TemporaryDirectory() as d:
            base_p, local_p, dbp = self._setup_dir(d)
            with patch("panel.api.shared.chat_name_map", return_value={}):
                res = config_api.save_system_config({
                    "updates": {
                        "models.reply.use": "openai/gpt-6.3",
                        "llm.web_search": False,
                        "plugins.weather.temp_drop_threshold": 6,  # coerced to float 6.0
                        "chats": ["wxid_alice", "wxid_carol"],
                    },
                    "resets": ["proactive.dry_run"],
                }, root=d, db_path=dbp)
                self.assertTrue(res["ok"])
                # Materialized to config.local.toml
                with open(local_p, encoding="utf-8") as f:
                    raw = f.read()
                parsed = tomllib.loads(raw)
                self.assertEqual(parsed["models"]["reply"]["use"], "openai/gpt-6.3")
                self.assertIs(parsed["llm"]["web_search"], False)
                self.assertEqual(parsed["llm"]["location"], {})  # untouched explicit empty dict preserved
                self.assertIsInstance(parsed["plugins"]["weather"]["temp_drop_threshold"], float)
                self.assertEqual(parsed["plugins"]["weather"]["temp_drop_threshold"], 6.0)
                self.assertNotIn("proactive", parsed)  # dry_run was its only key
                self.assertEqual(parsed["chats"], ["wxid_alice", "wxid_carol"])
                self.assertIn("# Personal settings (gitignored).", raw)

                # Resetting nested subtable key prunes empty parent table
                res2 = config_api.save_system_config({
                    "updates": {},
                    "resets": ["plugins.weather.temp_drop_threshold", "llm.location"],
                }, root=d, db_path=dbp)
                self.assertTrue(res2["ok"])
                cv = res2["config"]
                self.assertFalse(cv["bot_running"])
                self.assertNotIn("chat_profiles", cv["shared"])
                self.assertNotIn("chat_profiles", cv["shared_local"])
                self.assertEqual(cv["profile_count"], 2)
                self.assertNotIn("proactive", cv["shared_local"])
                self.assertNotIn("plugins", cv["shared_local"])
                # llm.location reset falls back to Beijing default from config.toml
                self.assertEqual(cv["shared"]["llm"]["location"]["city"], "Beijing")

                # System endpoint must refuse chat_profiles modifications
                with self.assertRaises(ValueError):
                    config_api.save_system_config({"updates": {"chat_profiles.wxid_alice.memory": False}},
                                                   root=d, db_path=dbp)

    def test_save_chat_config_1on1_and_group_and_new_chat(self):
        with tempfile.TemporaryDirectory() as d:
            base_p, local_p, dbp = self._setup_dir(d)
            known = {
                "10001@chatroom": {"chat": "10001@chatroom", "name": "幸福里1号", "is_group": True, "on": True},
                "wxid_alice": {"chat": "wxid_alice", "name": "Alice", "is_group": False, "on": True},
                "wxid_bob": {"chat": "wxid_bob", "name": "Bob", "is_group": False, "on": False},
            }
            with patch("panel.api.shared.chat_name_map", return_value=known):
                # 1) 1:1 chat cannot set group-only keys
                with self.assertRaises(ValueError):
                    config_api.save_chat_config({
                        "chat": "wxid_alice",
                        "updates": {"group_prompt": "不应允许"},
                    }, root=d, db_path=dbp)

                # 2) Edit 1:1 chat: watch_list, prompts, search_location, llm override, weather
                r1 = config_api.save_chat_config({
                    "chat": "wxid_alice",
                    "watch_list": "listen",
                    "updates": {
                        "proactive": True,
                        "system_prompt": "和 Alice 聊天\n轻松一点",
                        "search_location": {"country": "US", "region": "New York", "city": "New York"},
                        "models.reply.use": "openrouter/x/gpt-alice",
                        "models.reply.effort": "medium",
                        "stt_terms": ["Alice", "纽约"],
                        "plugins.weather": True,
                        "plugins.weather.temp_drop_threshold": 5.5,
                    },
                    "resets": ["quiet_hours"],
                }, root=d, db_path=dbp)
                self.assertTrue(r1["ok"])
                det = r1["detail"]
                self.assertFalse(det["is_group"])
                self.assertEqual(det["bot_names"], ["小助"])
                self.assertTrue(det["proactive_enabled"])
                self.assertEqual(det["quiet_hours"], ["23:00", "06:00"])
                self.assertEqual(det["reply_role"]["model"], "OpenRouter · x/gpt-alice")
                self.assertEqual(det["reply_role"]["params"]["effort"], "medium")
                self.assertEqual(det["profile"]["search_location"]["city"], "New York")
                self.assertEqual(det["profile"]["stt_terms"], ["Alice", "纽约"])
                self.assertEqual(det["plugins"]["weather"]["overrides"]["temp_drop_threshold"]["value"], 5.5)

                # Verify disk materialization
                disk = tomllib.loads(open(local_p, encoding="utf-8").read())
                self.assertNotIn("wxid_alice", disk.get("chats", []))
                self.assertIn("wxid_alice", disk["listen"])
                self.assertEqual(disk["chat_profiles"]["wxid_alice"]["plugins"]["weather"],
                                 {"enabled": True, "temp_drop_threshold": 5.5})

                # `emoji = false` is short for send_enabled = false: resetting send_enabled drops it; editing another key expands it
                config_api.save_chat_config({"chat": "wxid_alice", "updates": {"emoji": False}}, root=d, db_path=dbp)
                config_api.save_chat_config({"chat": "wxid_alice", "resets": ["emoji.send_enabled"]}, root=d, db_path=dbp)
                disk = tomllib.loads(open(local_p, encoding="utf-8").read())
                self.assertNotIn("emoji", disk["chat_profiles"]["wxid_alice"])
                for upd in ({"emoji": False}, {"emoji.min_gap_seconds": 60}):
                    config_api.save_chat_config({"chat": "wxid_alice", "updates": upd}, root=d, db_path=dbp)
                disk = tomllib.loads(open(local_p, encoding="utf-8").read())
                self.assertEqual(disk["chat_profiles"]["wxid_alice"]["emoji"], {"send_enabled": False, "min_gap_seconds": 60})

                # 3) Reset feature override collapses dict back to plain bool
                r2 = config_api.save_chat_config({
                    "chat": "wxid_alice",
                    "resets": ["plugins.weather.temp_drop_threshold", "search_location"],
                }, root=d, db_path=dbp)
                self.assertTrue(r2["ok"])
                disk2 = tomllib.loads(open(local_p, encoding="utf-8").read())
                self.assertIs(disk2["chat_profiles"]["wxid_alice"]["plugins"]["weather"], True)
                self.assertNotIn("search_location", disk2["chat_profiles"]["wxid_alice"])

                # 4) Group chat: edit group & summary params + members + reset market overrides
                r3 = config_api.save_chat_config({
                    "chat": "10001@chatroom",
                    "updates": {
                        "members": "张三：爸爸\n李四：妈妈",
                        "group.reply_threshold": 0.85,
                        "group.fact_thresholds": {"answerable": 0.5, "life_chat": 0.7},
                        "summary.min_voices": 8,
                        "plugins.market": False,  # preserves overrides while toggling enabled=False
                    },
                }, root=d, db_path=dbp)
                self.assertTrue(r3["ok"])
                self.assertEqual(r3["detail"]["profile"]["group"]["reply_threshold"], 0.85)
                self.assertEqual(r3["detail"]["profile"]["summary"]["min_voices"], 8)
                disk3 = tomllib.loads(open(local_p, encoding="utf-8").read())
                self.assertEqual(disk3["chat_profiles"]["10001@chatroom"]["plugins"]["market"]["enabled"], False)
                self.assertEqual(disk3["chat_profiles"]["10001@chatroom"]["plugins"]["market"]["symbols"], ["VOO", "QQQ"])

                # 5) Brand-new chat (wxid_bob had no profile yet): creates [chat_profiles."wxid_bob"] # Bob
                r4 = config_api.save_chat_config({
                    "chat": "wxid_bob",
                    "updates": {"memory": True, "timezone": "Asia/Tokyo"},
                }, root=d, db_path=dbp)
                self.assertTrue(r4["ok"])
                raw4 = open(local_p, encoding="utf-8").read()
                self.assertIn('[chat_profiles.wxid_bob] # Bob', raw4)
                # list_chats includes top-level watch-list chats too
                ids = {c["chat"] for c in chats_api.list_chats(cfg=config.load_config(base_p), db_path=dbp)}
                self.assertIn("wxid_bob", ids)

    def test_dynamic_per_chat_bool_section_expand_override_reset_and_collapse(self):
        """A newly registered `per_chat_bool=True` section works end-to-end in `save_chat_config`
        with zero hardcoded special cases: collapse on switch-only write, expand on sub-key edit,
        override switch while preserving sub-keys, collapse back on sub-key reset, and delete on switch reset."""
        custom = schema.Section(
            "custom_alert",
            (schema.Field("active", "bool"), schema.Field("cooldown", "num", lo=0)),
            defaults={"active": False, "cooldown": 10.0},
            per_chat="custom_alert",
            per_chat_bool=True,
            per_chat_switch="active",
        )
        with tempfile.TemporaryDirectory() as d, \
             patch.dict(schema._SECTIONS, {**schema._SECTIONS, custom.path: custom}, clear=True):
            base_p, local_p, dbp = self._setup_dir(d)
            known = {"wxid_alice": {"chat": "wxid_alice", "name": "Alice", "is_group": False, "on": True}}

            def prof():
                return tomllib.loads(open(local_p, encoding="utf-8").read())["chat_profiles"]["wxid_alice"]

            with patch("panel.api.shared.chat_name_map", return_value=known):
                # 1) Setting only the switch key collapses to a plain bool
                config_api.save_chat_config(
                    {"chat": "wxid_alice", "updates": {"custom_alert.active": True}}, root=d, db_path=dbp)
                self.assertIs(prof()["custom_alert"], True)
                self.assertEqual(config.chat_section_cfg(config.load_config(base_p), "wxid_alice", "custom_alert"),
                                 {"active": True, "cooldown": 10.0})

                # 2) Setting another key expands the bool shorthand into a table (and coerces int -> float via Section.defaults)
                config_api.save_chat_config(
                    {"chat": "wxid_alice", "updates": {"custom_alert.cooldown": 5}}, root=d, db_path=dbp)
                self.assertEqual(prof()["custom_alert"], {"active": True, "cooldown": 5.0})
                self.assertIsInstance(prof()["custom_alert"]["cooldown"], float)

                # 3) Overriding the switch key preserves other overrides
                config_api.save_chat_config(
                    {"chat": "wxid_alice", "updates": {"custom_alert.active": False}}, root=d, db_path=dbp)
                self.assertEqual(prof()["custom_alert"], {"active": False, "cooldown": 5.0})

                # 4) Resetting the extra key collapses the remaining single-switch table back to plain bool
                config_api.save_chat_config(
                    {"chat": "wxid_alice", "resets": ["custom_alert.cooldown"]}, root=d, db_path=dbp)
                self.assertIs(prof()["custom_alert"], False)

                # 5) Resetting the switch key removes the bool shorthand completely
                config_api.save_chat_config(
                    {"chat": "wxid_alice", "resets": ["custom_alert.active"]}, root=d, db_path=dbp)
                self.assertNotIn("custom_alert", prof())

                # 6) Direct bool write -> expand -> reset switch leaves only extra key -> reset extra key removes table
                config_api.save_chat_config(
                    {"chat": "wxid_alice", "updates": {"custom_alert": True}}, root=d, db_path=dbp)
                config_api.save_chat_config(
                    {"chat": "wxid_alice", "updates": {"custom_alert.cooldown": 3}}, root=d, db_path=dbp)
                self.assertEqual(prof()["custom_alert"], {"active": True, "cooldown": 3.0})
                config_api.save_chat_config(
                    {"chat": "wxid_alice", "resets": ["custom_alert.active"]}, root=d, db_path=dbp)
                self.assertEqual(prof()["custom_alert"], {"cooldown": 3.0})
                config_api.save_chat_config(
                    {"chat": "wxid_alice", "resets": ["custom_alert.cooldown"]}, root=d, db_path=dbp)
                self.assertNotIn("custom_alert", prof())

    def test_list_chats_plugins_active_skips_paused_and_non_proactive(self):
        """plugins_active (what 概览's 缺凭据 todo counts): attached, not paused, and the chat is proactive."""
        with tempfile.TemporaryDirectory() as d:
            base_p, local_p, dbp = self._setup_dir(d)
            with open(local_p, "w", encoding="utf-8") as f:
                f.write('[chat_profiles.wxid_on]\nproactive = true\n[chat_profiles.wxid_on.plugins]\nweather = true\n'
                        'market = false\n'
                        '[chat_profiles.wxid_quiet]\nproactive = false\n[chat_profiles.wxid_quiet.plugins]\nweather = true\n')
            with patch("panel.api.shared.chat_name_map", return_value={}):
                chats = {c["chat"]: c for c in chats_api.list_chats(cfg=config.load_config(base_p), db_path=dbp)}
            self.assertEqual(chats["wxid_on"]["plugins"], ["weather", "market"])
            self.assertEqual(chats["wxid_on"]["plugins_active"], ["weather"])
            self.assertEqual(chats["wxid_quiet"]["plugins"], ["weather"])
            self.assertEqual(chats["wxid_quiet"]["plugins_active"], [])

    def test_broken_toml_blocks_structured_save_and_switch_works(self):
        with tempfile.TemporaryDirectory() as d:
            base_p, local_p, dbp = self._setup_dir(d)
            with open(local_p, "w", encoding="utf-8") as f:
                f.write("[llm\nbroken\n")
            with patch("panel.api.shared.chat_name_map", return_value={}):
                # Structured save refuses while file has TOML syntax error, and says which file to fix
                with self.assertRaisesRegex(ValueError, "config.local.toml"):
                    config_api.save_system_config({"updates": {"models.reply.use": "openai/x"}}, root=d, db_path=dbp)
                self.assertTrue(config_api.config_view(root=d, db_path=dbp)["error"])
                with open(local_p, "w", encoding="utf-8") as f:  # fixed in an editor
                    f.write(SAMPLE_LOCAL_TOML)
                res = config_api.save_system_config({"updates": {"models.reply.use": "openai/x"}}, root=d, db_path=dbp)
                self.assertTrue(res["ok"])
                self.assertEqual(res["config"]["error"], "")

                # Chat switch writes bot.db immediately
                sw = chats_api.set_chat_switch({"chat": "wxid_bob", "on": True}, db_path=dbp)
                self.assertTrue(sw["ok"] and sw["on"])
                st = shared.get_store(dbp)
                self.assertIs(st.enabled("wxid_bob"), True)
                self.assertGreater(st.history_floor("wxid_bob"), 0.0)

    def test_end_to_end_live_reloader_syncs_web_edits(self):
        """A running ConfigReloader thread picks up web config edits and reports applied_live=True."""
        with tempfile.TemporaryDirectory() as d:
            base_p, local_p, dbp = self._setup_dir(d)
            st = Store(dbp)
            cfg0 = config.load_config(base_p)
            prof0 = config.resolve_chat_profiles(cfg0)
            mem = MemoryManager(cfg0, st, profiles=prof0)
            pipe = Pipeline(cfg0, st, SimpleNamespace(), dry_run=True, memory=mem, profiles=prof0)
            sched = ProactiveScheduler(cfg0, st, mem, lambda *a, **kw: "sent", profiles=prof0, shadow=False)

            def apply_reload(new_cfg):
                new_profs = config.resolve_chat_profiles(new_cfg)
                mem.reload_config(new_cfg, new_profs)
                pipe.reload_config(new_cfg, new_profs)
                sched.reload_config(new_cfg, new_profs)

            reloader = ConfigReloader(base_p, st, apply_reload)
            reloader.record_status(ok=True)
            reloader.start()
            try:
                with patch("panel.api.shared.chat_name_map", return_value={}):
                    res = config_api.save_system_config({
                        "updates": {"models.reply.use": "openai/gpt-live-reloaded", "proactive.dry_run": True},
                    }, root=d, db_path=dbp)
                    self.assertTrue(res["ok"])
                    self.assertTrue(res["bot_running"])
                    self.assertTrue(res["applied_live"])
                    self.assertTrue(res["config"]["bot_synced"])
                    self.assertEqual(pipe.cfg["models"]["reply"]["use"], "openai/gpt-live-reloaded")
                    self.assertTrue(sched.shadow)

                    res2 = config_api.save_chat_config({
                        "chat": "10001@chatroom",
                        "updates": {"system_prompt": "热更新后的群提示词"},
                    }, root=d, db_path=dbp)
                    self.assertTrue(res2["applied_live"])
                    self.assertEqual(config.chat_llm_cfg(pipe.cfg, "10001@chatroom", resolved=pipe.profiles)["system_prompt"],
                                     "热更新后的群提示词")
            finally:
                reloader.stop()
                st.db.close()

    def test_http_routes_and_csrf_guard(self):
        from functools import partial

        from fake_http import request

        from panel.server import Handler

        _invoke = partial(request, Handler)

        with tempfile.TemporaryDirectory() as d:
            base_p, local_p, dbp = self._setup_dir(d)
            orig_sys = config_api.save_system_config
            orig_chat = config_api.save_chat_config
            orig_sw = chats_api.set_chat_switch
            with patch("panel.api.shared.chat_name_map", return_value={}), \
                 patch.object(config_api, "save_system_config", lambda r: orig_sys(r, root=d, db_path=dbp)), \
                 patch.object(config_api, "save_chat_config", lambda r: orig_chat(r, root=d, db_path=dbp)), \
                 patch.object(chats_api, "set_chat_switch", lambda r: orig_sw(r, db_path=dbp)):
                payload = json.dumps({"updates": {"models.reply.use": "openai/gpt-http"}}).encode()
                code, raw, _ = _invoke("POST", "/api/agent/config/system", payload)
                self.assertEqual(code, 200)
                self.assertTrue(json.loads(raw)["ok"])

                chat_p = json.dumps({"chat": "wxid_alice", "updates": {"timezone": "UTC"}}).encode()
                code, raw, _ = _invoke("POST", "/api/agent/config/chat", chat_p)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(raw)["detail"]["timezone"], "UTC")

                sw_p = json.dumps({"chat": "wxid_alice", "on": False}).encode()
                code, raw, _ = _invoke("POST", "/api/agent/chat_switch", sw_p)
                self.assertEqual(code, 200)
                self.assertFalse(json.loads(raw)["on"])

                # Validation error -> HTTP 400
                bad_p = json.dumps({"updates": "not a table"}).encode()
                code, raw, _ = _invoke("POST", "/api/agent/config/system", bad_p)
                self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
