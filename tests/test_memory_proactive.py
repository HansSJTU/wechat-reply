"""Offline unit tests for per-chat memory, lunar calendar, scheduler, watchers, and /agent web panel."""
import base64
import datetime
import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fake_history import record
from fake_http import json_response
from fake_transport import fake_transport
from helpers import close_panel_store, temp_store

from panel.api import chats as chats_api
from panel.api import config as config_api
from panel.api import memory as memory_api
from panel.api import reminders as reminders_api
from panel.api import shared
from wxbot import features
from wxbot.app import prompts
from wxbot.app.pipeline import Pipeline
from wxbot.app.scheduler import ProactiveScheduler
from wxbot.core import config, lunar
from wxbot.core import log as wxlog
from wxbot.features import market, news, weather
from wxbot.features.memory import MemoryManager
from wxbot.transport import NotReady

TZ_SH = ZoneInfo("Asia/Shanghai")


def _base_cfg(chat="g1@chatroom", stop_file="/nonexistent_stop_file"):
    return {
        "reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600,
                  "max_per_minute": 6, "stop_file": stop_file},
        "group": {"auto": False, "names": ["小助"]},
        "summary": {"auto": False},
        "llm": {"max_images": 3, "system_prompt": "sys", "web_search": False, "wechat_emoji": True},
        "stt": {"provider": "openai"},
        "memory": {"extract_idle_seconds": 600, "extract_max_messages": 40, "core_max_items": 40,
                   "recent_episodes_hours": 48, "recent_episodes_limit": 5, "daily_compact_hour": 3,
                   "implicit_min_confidence": 0.75, "default_reminder_hour": 8},
        "proactive": {
            "timezone": "Asia/Shanghai",
            "quiet_hours": ["23:00", "06:00"],
            "min_gap_minutes": 30,
        },
        "plugins": {
            "weather": {"poll_minutes": 20, "forecast_poll_minutes": 180, "temp_drop_threshold": 7.0,
                        "rain_threshold_mm": 0.4, "rain_cooldown_hours": 4, "alert_min_severity": "Blue"},
            "market": {"poll_minutes": 5, "default_change_pct": 4.0, "index_change_pct": 2.0, "max_per_day": 3},
            "news": {"poll_minutes": 30, "max_age_hours": 6, "rss_urls": [], "max_per_day": 2,
                     "news_threshold": 0.90},
        },
        "chat_profiles": {
            chat: {
                "memory": True,
                "proactive": True,
                "timezone": "Asia/Shanghai",
                "members": "妈妈 = 张三；爸爸 = 李四",
                "location": {"name": "杭州", "lat": 30.27, "lon": 120.16},
                "plugins": {"weather": True, "market": True, "news": True},
            }
        },
    }


class TestLunar(unittest.TestCase):
    """Lunar calendar wrapper, quiet hours and repeat rules (wxbot/core/lunar.py)."""

    def test_lunar_solar_roundtrip_and_wrapper_edges(self):
        cases = [
            (2023, 2, 1, True, datetime.date(2023, 3, 22)),   # leap 2nd month
            (2025, 6, 1, True, datetime.date(2025, 7, 25)),   # leap 6th month
            (2025, 8, 15, False, datetime.date(2025, 10, 6)), # post-leap month
            (2026, 8, 15, False, datetime.date(2026, 9, 25)), # Mid-Autumn 2026
            (1933, 5, 30, True, datetime.date(1933, 7, 22)),  # pre-1950 leap month
        ]
        for ly, lm, ld, leap, expected in cases:
            self.assertEqual(lunar.lunar_to_solar(ly, lm, ld, is_leap=leap), expected)
            self.assertEqual(lunar.solar_to_lunar(expected), (ly, lm, ld, leap))
        # Missing leap month falls back to regular month; day 30 in a 29-day month clamps to day 29
        self.assertEqual(lunar.lunar_to_solar(2026, 6, 1, is_leap=True), lunar.lunar_to_solar(2026, 6, 1))
        self.assertEqual(lunar.lunar_to_solar(2025, 12, 30), lunar.lunar_to_solar(2025, 12, 29))

    def test_solar_recurrence_clamping_and_anniversary_days(self):
        self.assertEqual(lunar._clamp_solar_date(2026, 5, 15), datetime.date(2026, 5, 15))
        self.assertEqual(lunar._clamp_solar_date(2027, 2, 29), datetime.date(2027, 2, 28))
        self.assertEqual(lunar._clamp_solar_date(2028, 2, 29), datetime.date(2028, 2, 29))
        after =datetime.datetime(2026, 5, 2, 10, 0, tzinfo=TZ_SH).timestamp()
        t_yr = lunar.next_trigger_at({"type": "yearly", "month": 5, "day": 15, "hour": 8, "minute": 0},
                                     "solar", TZ_SH, after)
        self.assertEqual(datetime.datetime.fromtimestamp(t_yr, TZ_SH).strftime("%Y-%m-%d %H:%M"), "2026-05-15 08:00")
        t_mo = lunar.next_trigger_at({"type": "monthly", "day": 15, "hour": 9, "minute": 30},
                                     "solar", TZ_SH, after)
        self.assertEqual(datetime.datetime.fromtimestamp(t_mo, TZ_SH).strftime("%Y-%m-%d %H:%M"), "2026-05-15 09:30")
        # Feb 29 clamps to Feb 28 in non-leap 2027, stays Feb 29 in leap 2028
        t_feb = lunar.next_trigger_at({"type": "yearly", "month": 2, "day": 29, "hour": 8, "minute": 0},
                                      "solar", TZ_SH, after)
        self.assertEqual(datetime.datetime.fromtimestamp(t_feb, TZ_SH).strftime("%Y-%m-%d"), "2027-02-28")

        # _days_until_anniversary handles >30 advance_days and leap-year Feb 29
        sched = ProactiveScheduler(_base_cfg(), MagicMock(), None, lambda *a, **kw: "sent")
        rem45 = {"calendar_type": "solar", "repeat_rule": {"type": "yearly", "month": 5, "day": 15}}
        now45 = datetime.datetime(2026, 3, 31, 8, 0, tzinfo=TZ_SH).timestamp()
        self.assertEqual(sched._days_until_anniversary(rem45, TZ_SH, now45), 45)
        rem_feb29 = {"calendar_type": "solar", "repeat_rule": {"type": "yearly", "month": 2, "day": 29}}
        now_2028 = datetime.datetime(2028, 2, 28, 8, 0, tzinfo=TZ_SH).timestamp()
        self.assertEqual(sched._days_until_anniversary(rem_feb29, TZ_SH, now_2028), 1)

    def test_lunar_anniversary_advance_days_progression(self):
        # Lunar 2026-08-15 is solar 2026-09-25; advance_days=[1, 0] at 08:00 Asia/Shanghai
        rule = {"type": "yearly", "month": 8, "day": 15, "hour": 8, "minute": 0, "advance_days": [1, 0]}
        start = datetime.datetime(2026, 9, 1, 10, 0, tzinfo=TZ_SH).timestamp()
        t1 = lunar.next_trigger_at(rule, "lunar", TZ_SH, start)
        self.assertEqual(datetime.datetime.fromtimestamp(t1, TZ_SH).strftime("%Y-%m-%d %H:%M"), "2026-09-24 08:00")

        t2 = lunar.next_trigger_at(rule, "lunar", TZ_SH, t1 + 60)
        self.assertEqual(datetime.datetime.fromtimestamp(t2, TZ_SH).strftime("%Y-%m-%d %H:%M"), "2026-09-25 08:00")

        # Next cycle advances to 2027 lunar 8-15 (solar 2027-09-15 -> advance 1 day = 2027-09-14)
        t3 = lunar.next_trigger_at(rule, "lunar", TZ_SH, t2 + 60)
        self.assertEqual(datetime.datetime.fromtimestamp(t3, TZ_SH).strftime("%Y-%m-%d %H:%M"), "2027-09-14 08:00")

    def test_quiet_hours_wrap(self):
        q = ("23:00", "06:00")
        t_2259 = datetime.datetime(2026, 11, 23, 22, 59, tzinfo=TZ_SH).timestamp()
        t_2310 = datetime.datetime(2026, 11, 23, 23, 10, tzinfo=TZ_SH).timestamp()
        t_0559 = datetime.datetime(2026, 11, 24, 5, 59, tzinfo=TZ_SH).timestamp()
        t_0600 = datetime.datetime(2026, 11, 24, 6, 0, tzinfo=TZ_SH).timestamp()
        self.assertFalse(lunar.in_quiet_hours(t_2259, TZ_SH, q))
        self.assertTrue(lunar.in_quiet_hours(t_2310, TZ_SH, q))
        self.assertTrue(lunar.in_quiet_hours(t_0559, TZ_SH, q))
        self.assertFalse(lunar.in_quiet_hours(t_0600, TZ_SH, q))
        wake = lunar.quiet_end_timestamp(t_2310, TZ_SH, q)
        self.assertEqual(datetime.datetime.fromtimestamp(wake, TZ_SH).strftime("%Y-%m-%d %H:%M"), "2026-11-24 06:00")


class TestConfig(unittest.TestCase):
    """Per-chat profiles and config helpers (wxbot/core/config.py), key names."""

    def test_ambiguous_profile_name_skipped_and_exact_id_wins(self):
        contacts = SimpleNamespace(by_user={
            "wxid_a": {"remark": "", "nick": "张三", "alias": ""},
            "wxid_b": {"remark": "", "nick": "张三", "alias": ""},
            "wxid_c": {"remark": "", "nick": "wxid_a", "alias": ""},
        })
        key_map = {}
        with patch("wxbot.core.config.log"):
            p_amb = config.resolve_chat_profiles(
                {"chat_profiles": {"张三": {"memory": True}}}, contacts=contacts, key_map=key_map,
            )
        self.assertEqual(p_amb, {})
        self.assertEqual(key_map, {"张三": []})

        p_exact = config.resolve_chat_profiles(
            {"chat_profiles": {"wxid_a": {"memory": True}}}, contacts=contacts,
        )
        self.assertEqual(set(p_exact), {"wxid_a"})

    def test_per_chat_config_helpers_override_and_replace_location_without_mutating_global(self):
        cfg = {
            "llm": {
                "max_images": 3,
                "system_prompt": "GLOBAL_SYS",
                "group_prompt": "GLOBAL_GRP",
                "location": {"country": "CN", "region": "Beijing", "city": "Beijing"},
                "web_search": True,
            },
            "group": {
                "names": ["小助"],
                "auto": True,
                "judge_prompt": "GLOBAL_JUDGE",
                "mention_prompt": "GLOBAL_MENTION",
                "auto_prompt": "GLOBAL_AUTO {reason}",
            },
            "summary": {"auto": True, "min_voices": 5, "prompt": "GLOBAL_SUM"},
            "stt": {"provider": "openai"},
            "chat_profiles": {
                "wxid_ny": {
                    "timezone": "America/New_York",
                    "system_prompt": "LEE_1ON1_SYS",
                    "search_location": {},
                },
                "fam@chatroom": {
                    "timezone": "Asia/Shanghai",
                    "system_prompt": "FAM_SYS",
                    "group_prompt": "FAM_GRP",
                    "search_location": {"country": "CN", "region": "Shanghai", "city": "Shanghai"},
                    "members": "妈妈 = 张三",
                    "stt_terms": ["丽华", "李晨"],
                    "judge_prompt": "FAM_JUDGE",
                    "mention_prompt": "FAM_MENTION",
                    "auto_prompt": "FAM_AUTO {reason}",
                    "summary_prompt": "FAM_SUM",
                    "llm": {"max_images": 5},
                },
            },
        }
        ny_llm = config.chat_llm_cfg(cfg, "wxid_ny")
        self.assertEqual(ny_llm["system_prompt"], "LEE_1ON1_SYS")
        self.assertEqual(ny_llm["location"], {})  # replaced wholesale, no Beijing keys left behind
        self.assertEqual(ny_llm["max_images"], 3)

        fam_llm = config.chat_llm_cfg(cfg, "fam@chatroom")
        self.assertEqual((fam_llm["system_prompt"], fam_llm["group_prompt"], fam_llm["max_images"]),
                         ("FAM_SYS", "FAM_GRP", 5))
        self.assertEqual(fam_llm["location"], {"country": "CN", "region": "Shanghai", "city": "Shanghai"})

        # Global cfg was never mutated
        self.assertEqual(cfg["llm"]["location"]["city"], "Beijing")
        self.assertEqual(cfg["llm"]["system_prompt"], "GLOBAL_SYS")

        fam_grp = config.chat_group_cfg(cfg, "fam@chatroom")
        self.assertEqual((fam_grp["judge_prompt"], fam_grp["mention_prompt"], fam_grp["auto_prompt"]),
                         ("FAM_JUDGE", "FAM_MENTION", "FAM_AUTO {reason}"))
        self.assertEqual(config.chat_summary_cfg(cfg, "fam@chatroom")["prompt"], "FAM_SUM")
        self.assertEqual(config.chat_members(cfg, "fam@chatroom"), "妈妈 = 张三")
        self.assertEqual(config.chat_stt_terms(cfg, "fam@chatroom"), ["小助", "丽华", "李晨"])

        self.assertEqual(config.chat_members(cfg, "other_chat"), "")
        self.assertEqual(config.chat_stt_terms(cfg, "other_chat"), ["小助"])
        self.assertEqual(config.chat_llm_cfg(cfg, "other_chat")["system_prompt"], "GLOBAL_SYS")

    def test_global_empty_location_override_and_new_enabled_chat_defaults(self):
        d, st = temp_store(self)
        self.addCleanup(close_panel_store)
        with open(os.path.join(d, "config.toml"), "w", encoding="utf-8") as f:
            f.write('chats = []\n[llm]\nlocation = { country = "CN", city = "Beijing" }\nsystem_prompt = "s"\n')
        with open(os.path.join(d, "config.local.toml"), "w", encoding="utf-8") as f:
            f.write('chats = ["wxid_cn"]\n[llm]\nlocation = {}\n'
                    '[chat_profiles."wxid_cn"]\nmemory = true\nproactive = true\ntimezone = "Asia/Shanghai"\n')
        cfg = config.load_config(os.path.join(d, "config.toml"))
        self.assertEqual(cfg["llm"]["location"], {})
        self.assertEqual(config.chat_llm_cfg(cfg, "wxid_cn")["location"], {})

        dbp = os.path.join(d, "bot.db")
        st.set_state("chat_names", {"wxid_cn": "Alex王"})
        with patch("panel.api.shared.chat_name_map", return_value={}):
            cv = config_api.config_view(root=d, db_path=dbp)
            self.assertEqual(cv["shared"]["llm"]["location"], {})
            self.assertEqual(cv["chat_names"]["wxid_cn"], "Alex王")
            chats = chats_api.list_chats(cfg=cfg, db_path=dbp)
            self.assertEqual(len(chats), 1)
            self.assertEqual((chats[0]["chat"], chats[0]["name"], chats[0]["on"], chats[0]["is_group"]),
                             ("wxid_cn", "Alex王", True, False))

    def test_qweather_auth_and_secrets_ready(self):
        from ai import keys as ai_keys
        # keys.get raises KeyError for unregistered names; the weather watcher must see '' when unset
        for name in ("qweather_host", "qweather_developer_id", "qweather_project_id", "qweather_key_id",
                     "qweather_private_key_path", "qweather_api_key"):
            self.assertIn(name, ai_keys.NAMES)
        with patch.object(ai_keys, "_load", lambda: {}), patch.dict(os.environ, {}, clear=False):
            for env in ("QWEATHER_HOST", "QWEATHER_API_KEY", "QWEATHER_PROJECT_ID"):
                os.environ.pop(env, None)
            self.assertIsNone(weather._qweather_auth())  # unconfigured -> None, not an exception
            self.assertFalse(weather.WeatherPlugin().secrets_ready())
        # secrets_ready reads the credentials as _qweather_auth does: a key of spaces is no key
        vals = {"qweather_api_key": "  "}
        with patch.object(weather.keys, "get", lambda k: vals.get(k, "")):
            self.assertIsNone(weather._qweather_auth())
            self.assertFalse(weather.WeatherPlugin().secrets_ready())
            vals["qweather_api_key"] = " k "
            self.assertEqual(weather._qweather_auth()[1], {"X-QW-Api-Key": "k"})
            self.assertTrue(weather.WeatherPlugin().secrets_ready())


class TestMemoryStore(unittest.TestCase):
    """Memory tables and search in wxbot/core/store.py."""

    def test_search_short_chinese_and_chat_isolation(self):
        _, st = temp_store(self)
        now = time.time()
        ep1 = st.add_episode("chatA", now - 7200, now - 3600, "2026-11-20",
                             "杭州人民医院复查", "妈妈周五去医院复查血糖，带好降压药", "妈妈,医院,降压药")
        st.add_episode("chatB", now - 7200, now - 3600, "2026-11-20",
                       "别的群医院讨论", "无关群聊的医院消息", "医院")
        st.add_memory_raw(1, "chatA", now - 3600, "user", "妈妈：记得带降压药和医保卡")
        st.add_memory_raw(2, "chatB", now - 3600, "user", "别人：降压药")

        # 3+ char Chinese
        r3 = st.search_memory("chatA", query="降压药")
        self.assertEqual([e["id"] for e in r3["episodes"]], [ep1])
        self.assertEqual([m["id"] for m in r3["messages"]], [1])

        # 2-char Chinese -> short-term fallback (trigram alone returns 0!)
        r2 = st.search_memory("chatA", query="医院")
        self.assertEqual([e["id"] for e in r2["episodes"]], [ep1])

        # Punctuation / special chars are separators, not syntax
        rp = st.search_memory("chatA", query="杭州(医院)? 降压药!")
        self.assertEqual([e["id"] for e in rp["episodes"]], [ep1])

        # A deleted episode is no longer found
        st.delete_episode(ep1)
        self.assertEqual(st.search_memory("chatA", query="降压药")["episodes"], [])

    def test_search_memory_without_query_finds_raw_messages_per_chat(self):
        _, st = temp_store(self)
        now = datetime.datetime(2026, 11, 24, 12, 0, tzinfo=TZ_SH).timestamp()
        st.add_memory_raw(1, "chatA", now - 3600, "user", "妈妈：昨天买了新鲜大闸蟹")
        for i in range(2, 15):  # newer messages by someone else must not crowd out 妈妈 before limit
            st.add_memory_raw(i, "chatA", now - 3000 + i * 10, "user", f"爸爸：闲聊{i}")
        st.add_memory_raw(20, "chatB", now - 1800, "user", "妈妈：另一个群的话")

        res = st.search_memory("chatA", query="", speaker="妈妈", days_back=2, limit=5, now=now)
        self.assertEqual(res["episodes"], [])
        self.assertEqual([m["id"] for m in res["messages"]], [1])

    def test_raw_insert_is_idempotent(self):
        _, st = temp_store(self)
        st.add_memory_raw(1, "c", 1.0, "user", "妈妈带降压药")
        st.add_memory_raw(1, "c", 1.0, "user", "爸爸去钓鱼了")
        self.assertEqual(st.unextracted_raw("c")[0]["text"], "妈妈带降压药")

    def test_extraction_rolls_back_atomically_on_cursor_failure(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat)
        now = datetime.datetime(2026, 11, 24, 20, 0, tzinfo=TZ_SH).timestamp()
        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        mem.on_message(chat, 1, now - 1000, "user", "妈妈：明天去医院复查", is_on=True)
        fake_extract = {
            "episode": {"worth_saving": True, "title": "去医院复查", "summary": "妈妈明天去医院复查。", "entities": ["妈妈"]},
            "fact_ops": [{"op": "add", "fact_id": None, "category": "ongoing", "subject": "妈妈",
                          "content": "要去医院复查", "valid_until_iso": None}],
            "implicit_reminders": [],
        }
        with patch("wxbot.features.memory.llm.structured", return_value=fake_extract), \
             patch.object(st, "set_memory_cursor", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                mem.extract_chat(chat, now=now)
        self.assertEqual(st.list_episodes(chat), [])
        self.assertEqual(st.list_facts(chat), [])
        self.assertEqual(st.memory_cursor(chat)["last_msg_id"], 0)

        with patch("wxbot.features.memory.llm.structured", return_value=fake_extract):
            mem.extract_chat(chat, now=now)
        self.assertEqual(len(st.list_episodes(chat)), 1)
        self.assertEqual(len(st.list_facts(chat)), 1)
        self.assertEqual(st.memory_cursor(chat)["last_msg_id"], 1)


class TestMemoryManager(unittest.TestCase):
    """Extraction, compaction and what replies get from memory (wxbot/features/memory.py)."""

    def test_memory_extraction_compaction_and_tools(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat)
        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        now = datetime.datetime(2026, 11, 23, 20, 0, tzinfo=TZ_SH).timestamp()

        # Allowlist check
        self.assertTrue(mem.is_enabled(chat))
        self.assertFalse(mem.is_enabled("unlisted@chatroom"))

        # 关闭 message must NEVER enter memory_raw_docs
        mem.on_message(chat, 1, now - 1000, "user", "关闭期间私密消息", is_on=False)
        self.assertEqual(st.unextracted_raw(chat), [])

        # 开启 messages DO enter memory_raw_docs
        mem.on_message(chat, 2, now - 900, "user", "妈妈：别忘了明天早上带身份证去医院", is_on=True)
        mem.on_message(chat, 3, now - 800, "assistant", "好的记住啦", is_on=True)

        fake_extract = {
            "episode": {"worth_saving": True, "title": "明天带身份证去医院",
                        "summary": "妈妈提醒明天早上带身份证去医院。", "entities": ["妈妈", "身份证", "医院"]},
            "fact_ops": [{"op": "add", "fact_id": None, "category": "ongoing", "subject": "妈妈",
                          "content": "11月24日要去医院", "valid_until_iso": "2026-11-24"}],
            "implicit_reminders": [
                {"title": "带身份证去医院", "target_who": "妈妈", "trigger_local_iso": "2026-11-24 08:00",
                 "has_exact_time": False, "context_note": "妈妈提到明天早上带身份证", "confidence": 0.9},
                {"title": "改天吃饭", "target_who": "全群", "trigger_local_iso": "2026-11-25 08:00",
                 "has_exact_time": False, "context_note": "低置信度客套", "confidence": 0.4},
            ],
        }
        with patch("wxbot.features.memory.llm.structured", return_value=fake_extract):
            res = mem.extract_chat(chat, now=now)
        self.assertTrue(res["episode"])
        self.assertEqual(res["facts_added"], 1)
        self.assertEqual(res["reminders_added"], 1)  # low-confidence item filtered out
        self.assertEqual(st.memory_cursor(chat)["last_msg_id"], 3)

        # What a reply carries has fact + episode + upcoming reminder
        ctx = mem.memory_data(chat, now=now, later_reminders=True)
        self.assertIn("11月24日要去医院", ctx)
        self.assertIn("带身份证去医院", ctx)

        # Tool handlers: search_memory & manage_reminder (explicit night reminder bypasses quiet hours)
        tools, handlers = mem.build_tools(chat, allow_write_reminders=True, now=now)
        self.assertEqual({t["name"] for t in tools}, {"search_memory", "manage_reminder"})
        sres = handlers["search_memory"](query="医院", speaker="", days_back=None)
        self.assertEqual(len(sres["episodes"]), 1)

        ares = handlers["manage_reminder"](
            action="add", title="看欧冠比赛", trigger_local_iso="2030-11-24 02:30",
            target_who="爸爸", reminder_id=None, repeat_type="", calendar_type="solar", context_note="",
        )
        self.assertTrue(ares["ok"] and ares["allow_quiet_hours"])

        # Expiry compaction after 2026-11-24 23:00
        later = datetime.datetime(2026, 11, 25, 4, 0, tzinfo=TZ_SH).timestamp()
        cres = mem.compact_chat(chat, now=later)
        self.assertEqual(cres["expired"], 1)
        self.assertEqual(st.list_facts(chat, status="active"), [])

    def test_extraction_lease_and_failure_backoff(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat)
        now = datetime.datetime(2026, 11, 26, 10, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
        st.add_memory_raw(1, chat, now - 1000, "user", "妈妈：周五去医院")
        m1 = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        m2 = MemoryManager(cfg, st, is_chat_on=lambda c: True)

        # 1) DB lease blocks concurrent extraction across separate MemoryManager instances
        inner = {}
        def slow_structured(*a, **kw):
            inner["second"] = m2.extract_chat(chat, now=now, force=True)
            return {"episode": {"worth_saving": False, "title": "", "summary": "", "entities": []},
                    "fact_ops": [], "implicit_reminders": []}
        with patch("wxbot.features.memory.llm.structured", side_effect=slow_structured):
            m1.extract_chat(chat, now=now, force=True)
        self.assertEqual(inner["second"], {"skipped": "busy"})

        # 2) extraction failure backs off instead of retrying every 60s
        st.add_memory_raw(2, chat, now - 900, "user", "爸爸：好的")
        calls = []
        with patch("wxbot.features.memory.llm.structured", side_effect=lambda *a, **kw: (calls.append(1), (_ for _ in ()).throw(RuntimeError("down")))):
            m1.tick(now)
            m1.tick(now + 60)   # inside backoff window
            m1.tick(now + 180)  # past 2m backoff
        self.assertEqual(len(calls), 2)

    def test_memory_data_sent_in_input_not_instructions(self):
        d, st = temp_store(self)
        chat = "wxid_u1"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        cfg["models"] = {"reply": {"use": "openai/gpt-6.2-sol"}}
        now = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=TZ_SH).timestamp()
        st.add_fact(chat, "fact", "FACT_SECRET_TOKEN", subject="妈妈", at=now - 600)
        st.add_episode(chat, now - 600, now - 300, "2026-11-24", "EP_SECRET_TITLE", "EP_SECRET_BODY", at=now - 300)
        st.add_reminder(chat, "explicit", "REM_SECRET_TITLE", now + 3600)

        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        pipe = Pipeline(cfg, st, fake_transport(), dry_run=False, memory=mem)
        ev = {"chat": chat, "local_id": 1, "time": int(now), "type": "text", "text": "你好",
              "is_group": False, "sender": chat, "sender_name": "友", "reply": "always", "is_self": False}
        pipe._ingest(chat, ev)

        resp = json_response({"output": [{"type": "message", "content": [{"type": "output_text", "text": "你好"}]}]})
        with patch("ai.keys.get", return_value="k"), \
             patch("httpx.post", return_value=resp) as post, \
             patch("wxbot.app.pipeline.time.time", return_value=now):
            pipe._respond(chat, [ev])
        body = post.call_args.kwargs["json"]
        for tok in ("FACT_SECRET_TOKEN", "EP_SECRET_TITLE", "EP_SECRET_BODY", "REM_SECRET_TITLE"):
            self.assertNotIn(tok, body["instructions"])
            self.assertIn(tok, body["input"][0]["content"][0]["text"])

    def test_proactive_only_chat_has_reminder_tool_without_memory_indexing(self):
        d, st = temp_store(self)
        chat = "wxid_pro_only"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        cfg["chat_profiles"][chat]["memory"] = False
        cfg["chat_profiles"][chat]["proactive"] = True
        now = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=TZ_SH).timestamp()
        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        pipe = Pipeline(cfg, st, fake_transport(), dry_run=False, memory=mem)

        ev = {"chat": chat, "local_id": 1, "time": int(now), "type": "text", "text": "明早八点提醒我吃药",
              "is_group": False, "sender": chat, "sender_name": "友", "reply": "always", "is_self": False}
        pipe._ingest(chat, ev)
        self.assertEqual(st.unextracted_raw(chat), [])  # raw chat must NOT enter memory index

        seen = {}
        def fake_reply(lcfg, hist, **kw):
            seen.update(kw)
            res = kw["tool_handlers"]["manage_reminder"](
                action="add", title="吃药", trigger_local_iso="2030-11-25 08:00",
                target_who="", reminder_id=None, repeat_type="", calendar_type="solar", context_note="",
            )
            seen["tool_res"] = res
            return "好的，明早八点提醒你"

        with patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply), \
             patch("wxbot.features.weather._qweather_configured", return_value=True), \
             patch("wxbot.app.pipeline.time.time", return_value=now):
            pipe._respond(chat, [ev])
        self.assertEqual([t["name"] for t in seen["tools"]], ["manage_reminder", "manage_watchlist", "set_weather_place"])
        self.assertTrue(seen["tool_res"]["ok"])
        self.assertEqual(len(st.list_reminders(chat)), 1)
        self.assertEqual(st.unextracted_raw(chat), [])


class TestReminderTool(unittest.TestCase):
    """The manage_reminder tool (wxbot/features/memory.py)."""

    def _tools(self, st, chat, now=None):
        mem = MemoryManager(_base_cfg(chat), st)
        _, handlers = mem.build_tools(chat, allow_write_reminders=True, now=now)
        return handlers["manage_reminder"]

    @staticmethod
    def _call(mr, **kw):
        args = dict(action="update", title="", trigger_local_iso="", target_who="", reminder_id=None,
                    repeat_type="", calendar_type="solar", context_note="")
        args.update(kw)
        return mr(**args)

    def test_past_one_shot_reminder_rejected(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        mr = self._tools(st, chat)
        res = self._call(mr, action="add", title="交电费", trigger_local_iso="2020-01-01 08:00")
        self.assertFalse(res["ok"])
        self.assertEqual(st.list_reminders(chat), [])

    def test_manage_reminder_and_panel_lunar_yearly_monthly_and_oneshot(self):
        d, st = temp_store(self)
        self.addCleanup(close_panel_store)
        dbp = os.path.join(d, "bot.db")
        chat = "g1@chatroom"
        cfg = _base_cfg(chat)
        now = datetime.datetime(2026, 11, 23, 12, 0, tzinfo=TZ_SH).timestamp()
        with patch("wxbot.features.memory.time.time", return_value=now):
            mr = self._tools(st, chat, now)
            # Yearly lunar (2026-08-15 already passed in Sep 2026 -> advances to 2027 lunar 8-15 = 2027-09-15)
            r_yr = self._call(mr, action="add", title="买月饼", trigger_local_iso="2026-08-15 08:00",
                              target_who="全群", repeat_type="yearly", calendar_type="lunar")
            self.assertTrue(r_yr["ok"])
            self.assertEqual(r_yr["trigger_local"], "2027-09-15 08:00")
            saved_yr = st.get_reminder(r_yr["id"])
            self.assertEqual((saved_yr["repeat_rule"]["month"], saved_yr["repeat_rule"]["day"]), (8, 15))

            # Lunar day 30 in month 2 must not fail Gregorian strptime
            r_d30 = self._call(mr, action="add", title="二月晦日", trigger_local_iso="2026-02-30 08:00",
                               repeat_type="yearly", calendar_type="lunar")
            self.assertTrue(r_d30["ok"])
            self.assertEqual(st.get_reminder(r_d30["id"])["repeat_rule"]["day"], 30)

            # One-shot lunar 2026-12-08 (腊八) -> solar 2027-01-15 08:00
            r_one = self._call(mr, action="add", title="喝腊八粥", trigger_local_iso="2026-12-08 08:00",
                               calendar_type="lunar")
            self.assertTrue(r_one["ok"])
            self.assertEqual(r_one["trigger_local"], "2027-01-15 08:00")

            # Monthly lunar 1st day after 2026-11-23 (lunar 10-15) -> lunar 2026-11-01 = solar 2026-12-09
            r_mo = self._call(mr, action="add", title="初一提醒", trigger_local_iso="2026-10-01 08:00",
                              repeat_type="monthly", calendar_type="lunar")
            self.assertTrue(r_mo["ok"])
            self.assertEqual(r_mo["trigger_local"], "2026-12-09 08:00")

        # Panel one-shot lunar
        with patch("panel.api.shared.chat_name_map", return_value={chat: {"chat": chat, "name": "群", "on": True}}), \
             patch("panel.api.reminders.time.time", return_value=now):
            close_panel_store()
            pr = reminders_api.mutate_reminder({
                "action": "add", "chat": chat, "kind": "explicit", "calendar_type": "lunar",
                "repeat_type": "none", "title": "小年扫尘", "trigger_local": "2026-12-23 09:00",
            }, cfg=cfg, db_path=dbp)
            self.assertTrue(pr["ok"])
            self.assertEqual(pr["trigger_at"], datetime.datetime(2027, 1, 30, 9, 0, tzinfo=TZ_SH).timestamp())

    def test_changing_the_time_turning_off_and_undoing_a_delete(self):
        """The page's 改时间, switch and 撤销 (panel/api/reminders.py)."""
        d, st = temp_store(self)
        chat, cfg = "g1@chatroom", _base_cfg("g1@chatroom", stop_file=os.path.join(d, "STOP"))
        at = lambda *a: datetime.datetime(*a, tzinfo=TZ_SH).timestamp()
        now = at(2026, 11, 24, 10, 0)
        with patch("panel.api.shared.chat_name_map", return_value={chat: {"chat": chat, "name": "群", "on": True}}), \
             patch("panel.api.reminders.time.time", return_value=now):
            close_panel_store()
            call = lambda action, **kw: reminders_api.mutate_reminder({"action": action, "chat": chat, **kw}, cfg=cfg, db_path=os.path.join(d, "bot.db"))
            once = call("add", title="取蛋糕", trigger_local="2026-11-25 09:00")["id"]
            self.assertEqual(call("update", id=once, trigger_local="2026-11-26T18:30")["trigger_at"], at(2026, 11, 26, 18, 30))
            for bad in ({"trigger_local": "2026-11-23 09:00"}, {"trigger_local": ""}, {"time": "09:00"}):
                self.assertRaises(ValueError, call, "update", id=once, **bad)

            bday = call("add", title="外婆生日", kind="anniversary", calendar_type="lunar", repeat_type="yearly", month=2, day=16,
                        advance_days="1,0")["id"]
            call("toggle", id=bday, on=False)
            call("toggle", id=bday, on=False)  # said twice: still off
            self.assertEqual(call("update", id=bday, time="07:15")["trigger_at"], at(2027, 3, 22, 7, 15))
            row = st.get_reminder(bday)
            self.assertEqual((row["status"], row["repeat_rule"]["advance_days"], row["repeat_rule"]["month"]), ("disabled", [1, 0], 2))
            self.assertRaises(ValueError, call, "update", id=bday, time="25:00")

            cron = call("add", title="吃药", repeat_type="cron", cron_expr="0 8 * * 1-5")["id"]
            self.assertEqual(call("update", id=cron, time="21:05")["trigger_at"], at(2026, 11, 24, 21, 5))
            self.assertEqual(st.get_reminder(cron)["repeat_rule"]["expr"], "5 21 * * 1-5")
            self.assertRaises(ValueError, call, "update", id=cron, cron_expr="* * * * *")

            with patch("wxbot.features.memory.llm.can_search", return_value=True):
                lookup = call("add", title="查汇率", repeat_type="cron", cron_expr="0 8,18 * * *", look_up=True)["id"]
                before = st.get_reminder(lookup)
                with self.assertRaisesRegex(ValueError, "一天最多两次"):
                    call("update", id=lookup, cron_expr="0 * * * *")
                self.assertEqual(st.get_reminder(lookup), before)
                self.assertTrue(call("update", id=lookup, cron_expr="0 9,19 * * *")["ok"])

            self.assertTrue(call("delete", id=bday)["ok"])
            self.assertIsNone(st.get_reminder(bday))
            self.assertTrue(call("restore", id=bday)["ok"])
            self.assertEqual(st.get_reminder(bday), row)
            self.assertRaises(ValueError, call, "restore", id=bday)

            last = call("add", title="订位", trigger_local="2026-11-25 18:00")["id"]
            call("delete", id=last)
            self.assertEqual(call("add", title="新记下的", trigger_local="2026-11-25 19:00")["id"], last)  # it took the id
            self.assertTrue(call("restore", id=last)["ok"])
            self.assertEqual({r["title"] for r in st.list_reminders(chat)} & {"订位", "新记下的"}, {"订位", "新记下的"})

            wid, _ = st.upsert_source_reminder(chat, "weather", "warning:x", "大风", now + 3600, {})
            self.assertRaises(ValueError, call, "update", id=wid, trigger_local="2026-11-26 09:00")
            eve = call("add", title="小年扫尘", calendar_type="lunar", repeat_type="none", month=12, day=23, hour=9)
            self.assertEqual(eve["trigger_at"], at(2027, 1, 30, 9, 0))

    def test_upcoming_days_for_the_calendar(self):
        now = datetime.datetime(2026, 12, 26, 10, 0, tzinfo=TZ_SH).timestamp()
        up = lambda rule, cal="solar", trig=None: lunar.upcoming(rule, cal, TZ_SH, trig, now)
        self.assertEqual(up(None, trig=now + 86400), {"days": ["2026-12-27"], "time": "10:00", "often": False})
        self.assertEqual(up(None), {"days": [], "time": "", "often": False})
        week = up({"type": "weekly", "weekday": 3, "hour": 20, "minute": 0})
        self.assertEqual((week["days"][:2], len(week["days"]), week["often"]), (["2026-12-31", "2027-01-07"], 53, False))
        self.assertEqual(up({"type": "yearly", "month": 2, "day": 16, "hour": 8, "minute": 0, "advance_days": [7, 1, 0]}, "lunar")["days"],
                         ["2027-03-23"])  # the day itself, not those it is announced on
        self.assertEqual(up({"type": "daily", "hour": 8, "minute": 30}),
                         {"days": ["2026-12-27"], "time": "08:30", "often": True})
        weekdays = up({"type": "cron", "expr": "30 8 * * 1-5"})
        self.assertTrue(weekdays["often"])
        self.assertEqual(weekdays["days"][:2], ["2026-12-28", "2026-12-29"])
        self.assertNotIn("2027-01-02", weekdays["days"])
        frequent = up({"type": "cron", "expr": "30 8-20/2 * * *"})
        self.assertTrue(frequent["often"])
        self.assertEqual(frequent["days"][:2], ["2026-12-26", "2026-12-27"])
        self.assertEqual(frequent["time"], "10:30")
        self.assertEqual(frequent["day_times"]["2026-12-27"], "08:30")
        self.assertEqual(up({"type": "cron", "expr": "0 9 1,15 * *"})["days"][:2], ["2027-01-01", "2027-01-15"])
        self.assertEqual(up({"type": "cron", "expr": "bad"})["days"], [])

    def test_update_reminder_clears_repeat_and_rejects_invalid_time(self):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        now = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=TZ_SH).timestamp()
        with patch("wxbot.features.memory.time.time", return_value=now):
            mr = self._tools(st, chat, now)
            rid = self._call(mr, action="add", title="吃药", trigger_local_iso="2026-11-25 08:00",
                             repeat_type="daily")["id"]
            self.assertEqual(st.get_reminder(rid)["repeat_rule"]["type"], "daily")

            # Invalid time returns error and leaves record intact
            before = st.get_reminder(rid)
            bad = self._call(mr, reminder_id=rid, trigger_local_iso="不是时间")
            self.assertFalse(bad["ok"])
            self.assertEqual((st.get_reminder(rid)["trigger_at"], st.get_reminder(rid)["repeat_rule"]),
                             (before["trigger_at"], before["repeat_rule"]))

            # Switch daily -> one-shot with repeat_type="none"
            upd = self._call(mr, reminder_id=rid, trigger_local_iso="2026-11-26 09:00", repeat_type="none")
            self.assertTrue(upd["ok"])
            self.assertIsNone(st.get_reminder(rid)["repeat_rule"])

        # Firing the now-one-shot reminder ends it instead of rescheduling daily
        fire_t = datetime.datetime(2026, 11, 26, 9, 1, tzinfo=TZ_SH).timestamp()
        sched = ProactiveScheduler(cfg, st, None, lambda *a, **kw: "sent", is_chat_on=lambda c: True)
        with patch("wxbot.app.scheduler.llm.structured",
                   return_value={"action": "send", "new_trigger_local_iso": None, "reason": "", "message": "记得吃药"}):
            sched._process_reminder(st.get_reminder(rid), fire_t)
        self.assertEqual(st.get_reminder(rid)["status"], "sent")

    def test_new_time_moves_whole_repeating_series(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        now = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=TZ_SH).timestamp()
        with patch("wxbot.features.memory.time.time", return_value=now):
            mr = self._tools(st, chat, now)
            rid = self._call(mr, action="add", title="吃药", trigger_local_iso="2026-11-25 08:00",
                             repeat_type="daily")["id"]
            res = self._call(mr, reminder_id=rid, trigger_local_iso="2026-11-25 09:00")
            self.assertTrue(res["ok"])
            self.assertEqual(res["repeat_type"], "daily")
        rem = st.get_reminder(rid)
        self.assertEqual(rem["repeat_rule"], {"type": "daily", "hour": 9, "minute": 0})
        sched = ProactiveScheduler(_base_cfg(chat), st, None, lambda *a, **kw: "sent")
        sched._advance_or_finish(rem, "sent", TZ_SH, rem["trigger_at"])
        nxt = datetime.datetime.fromtimestamp(st.get_reminder(rid)["trigger_at"], TZ_SH)
        self.assertEqual(nxt.strftime("%Y-%m-%d %H:%M"), "2026-11-26 09:00")  # not back to 08:00

        # a title-only edit keeps the rule untouched
        with patch("wxbot.features.memory.time.time", return_value=now):
            self.assertTrue(self._call(mr, reminder_id=rid, title="吃降压药")["ok"])
        self.assertEqual(st.get_reminder(rid)["repeat_rule"]["hour"], 9)

    def test_yearly_time_change_keeps_panel_advance_days(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        now = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=TZ_SH).timestamp()
        rule = {"type": "yearly", "month": 12, "day": 20, "hour": 8, "minute": 0, "advance_days": [1, 0]}
        trig = lunar.next_trigger_at(rule, "solar", TZ_SH, now)
        rid = st.add_reminder(chat, "anniversary", "爸爸生日", trig, repeat_rule=rule, pre_check=False)
        with patch("wxbot.features.memory.time.time", return_value=now):
            res = self._call(self._tools(st, chat, now), reminder_id=rid, trigger_local_iso="2026-12-20 09:30")
        self.assertTrue(res["ok"])
        rem = st.get_reminder(rid)
        self.assertEqual(rem["repeat_rule"]["advance_days"], [1, 0])
        self.assertEqual((rem["repeat_rule"]["hour"], rem["repeat_rule"]["minute"]), (9, 30))
        self.assertEqual(res["trigger_local"], "2026-12-19 09:30")  # the 提前 1 天 slot comes first

    def test_update_or_cancel_of_non_pending_reminder_is_refused(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        now = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=TZ_SH).timestamp()
        rid = st.add_reminder(chat, "explicit", "交水电费", now - 3600, pre_check=False)
        st.update_reminder(rid, status="sent", last_fired_at=now - 3600)
        with patch("wxbot.features.memory.time.time", return_value=now):
            mr = self._tools(st, chat, now)
            upd = self._call(mr, reminder_id=rid, trigger_local_iso="2026-11-25 10:00")
            cancel = self._call(mr, action="cancel", reminder_id=rid)
            bogus = self._call(mr, action="snooze", reminder_id=rid)
        self.assertFalse(upd["ok"])
        self.assertIn("action='add'", upd["error"])
        self.assertFalse(cancel["ok"] or bogus["ok"])
        rem = st.get_reminder(rid)
        self.assertEqual((rem["status"], rem["trigger_at"]), ("sent", now - 3600))


class TestLLM(unittest.TestCase):
    """The reply model's tool loop (wxbot/app/prompts.py)."""

    def test_responses_tool_loop_echoes_reasoning_and_forces_final_synthesis(self):
        reasoning = {"type": "reasoning", "id": "rs_1", "summary": []}
        call = {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "search_memory",
                "arguments": json.dumps({"query": "医院", "speaker": "", "days_back": None})}
        r1 = json_response({"output": [reasoning, call]})
        r2 = json_response({"output": [{"type": "message", "content": [{"type": "output_text", "text": "周五复查😊"}]}]})
        called = []
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", side_effect=[r1, r2]) as post:
            out = prompts.reply(
                {"models": {"reply": {"use": "openai/gpt-6.2-sol"}}, "system_prompt": "sys", "web_search": False, "wechat_emoji": True},
                [{"role": "user", "text": "上次说的医院是哪天"}],
                tools=[{"type": "function", "name": "search_memory", "parameters": {"type": "object"}}],
                tool_handlers={"search_memory": lambda **kw: (called.append(kw) or {"episodes": [{"title": "周五复查"}]})},
                max_tool_rounds=1,
            )
        self.assertEqual(out, "周五复查[微笑]")
        self.assertEqual(len(called), 1)
        second_body = post.call_args_list[1].kwargs["json"]
        self.assertEqual(second_body.get("tool_choice"), "none")
        self.assertIn(reasoning, second_body["input"])  # reasoning item travels with its function_call
        self.assertIn(call, second_body["input"])
        self.assertEqual(second_body["input"][-1], {
            "type": "function_call_output", "call_id": "c1",
            "output": json.dumps({"episodes": [{"title": "周五复查"}]}, ensure_ascii=False),
        })


class TestPipelineMemory(unittest.TestCase):
    """Pipeline: manual sends, the activation seed, memory indexing, per-chat prompts."""

    def test_pipeline_is_self_recorded_without_reply_and_no_seed_drops_proactive(self):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        sender = fake_transport(send_text=MagicMock(side_effect=NotReady("no send context")))
        pipe = Pipeline(cfg, st, sender, dry_run=False, memory=mem)

        now = int(time.time())
        ev_self = {"chat": chat, "local_id": 100, "time": now, "type": "text", "text": "我手动回一句",
                   "is_group": True, "sender": "bot_wxid", "sender_name": "小助",
                   "reply": "mention", "is_self": True}
        with patch("wxbot.app.pipeline.prompts.reply") as mock_reply:
            pipe.on_message(ev_self)
            end = time.time() + 2.0
            while not st.unextracted_raw(chat) and time.time() < end:
                time.sleep(0.02)
            time.sleep(0.15)
            mock_reply.assert_not_called()

        raw = st.unextracted_raw(chat)
        self.assertEqual(len(raw), 1)
        self.assertEqual(raw[0]["role"], "assistant")
        self.assertIn("我手动回一句", raw[0]["text"])

        # Proactive delivery when NotReady must drop immediately and NEVER populate pending
        status = pipe.deliver_proactive(chat, "明天降温注意保暖", source="weather")
        self.assertEqual(status, "skipped_no_seed")
        self.assertEqual(pipe.delivery.pending, {})

    def test_off_ack_not_memorized_and_activation_seed_window(self):
        d, st = temp_store(self)
        chat = "wxid_u1"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        pipe = Pipeline(cfg, st, fake_transport(), dry_run=False, memory=mem)
        pipe.delivery.deliver(chat, "好的，已关闭", memorize=False)
        pipe.delivery.deliver(chat, "正常回复")
        self.assertEqual([r["text"] for r in st.unextracted_raw(chat)], ["正常回复"])

        st.set_enabled(chat, True, 1000.0)
        pipe.on_ready(True, 1000.2)
        seed = {"chat": chat, "local_id": 9, "time": 1000, "type": "text", "text": "1",
                "is_group": False, "reply": "always", "is_self": True}
        pipe._ingest_self(chat, seed)
        pipe._ingest_self(chat, {**seed, "local_id": 10, "text": "真正手动说的话"})
        # A seed in another (unwatched) chat must not swallow a manual send 6s later
        pipe.on_ready(True, 2000.2)
        pipe._ingest_self(chat, {**seed, "local_id": 11, "time": 2006, "text": "六秒后正常说话"})
        texts = [r["text"] for r in st.unextracted_raw(chat)]
        self.assertNotIn("1", texts)
        self.assertIn("真正手动说的话", texts)
        self.assertIn("六秒后正常说话", texts)

    def test_memory_index_error_does_not_kill_chat_worker(self):
        d, st = temp_store(self)
        chat = "wxid_u1"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        sent = []
        sender = fake_transport(send_text=lambda c, t: (
            sent.append(t) or {"client_msg_id": len(sent), "task_id": len(sent), "detail": "ok"}
        ))
        pipe = Pipeline(cfg, st, sender, dry_run=False, memory=mem)
        # The chat worker keeps writing to the store after each send: wait for both replies to finish before
        # the store is closed, or SQLite can segfault under the still-running worker thread.
        responded = threading.Semaphore(0)
        orig_respond = pipe._respond

        def respond(*a, **kw):
            try:
                return orig_respond(*a, **kw)
            finally:
                responded.release()

        pipe._respond = respond
        now = int(time.time())
        calls = {"n": 0}
        orig = mem.on_message
        def flaky(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient index error")
            return orig(*a, **kw)

        with patch.object(mem, "on_message", side_effect=flaky), \
             patch("wxbot.app.pipeline.prompts.reply", side_effect=["回1", "回2"]):
            pipe.on_message({"chat": chat, "local_id": 1, "time": now, "type": "text", "text": "第一句",
                             "is_group": False, "sender": chat, "sender_name": "友", "reply": "always", "is_self": False})
            end = time.time() + 2.0
            while len(sent) < 1 and time.time() < end:
                time.sleep(0.02)
            pipe.on_message({"chat": chat, "local_id": 2, "time": now + 1, "type": "text", "text": "第二句",
                             "is_group": False, "sender": chat, "sender_name": "友", "reply": "always", "is_self": False})
            end = time.time() + 2.0
            while len(sent) < 2 and time.time() < end:
                time.sleep(0.02)
            for _ in range(2):
                self.assertTrue(responded.acquire(timeout=5.0))
        self.assertEqual(sent, ["回1", "回2"])

    def test_unwatched_chat_with_old_switch_does_not_fire_reminders(self):
        from wxbot.app.main import _is_chat_on
        d, st = temp_store(self)
        chat = "g_old@chatroom"
        now = datetime.datetime(2026, 11, 24, 9, 0, tzinfo=TZ_SH).timestamp()
        st.set_enabled(chat, True, now - 3600)
        st.add_reminder(chat, "explicit", "旧提醒", now - 60, pre_check=False)
        src = SimpleNamespace(targets=set(), mode={})  # removed from chats / mention / listen
        sent = []
        sched = ProactiveScheduler(_base_cfg(chat, stop_file=os.path.join(d, "STOP")), st, None,
                                   lambda c, t, **kw: (sent.append(t), "sent")[1],
                                   is_chat_on=lambda c: _is_chat_on(st, src, c))
        with patch("wxbot.app.scheduler.prompts.generate", return_value="提醒"):
            sched.tick_reminders(now)
        self.assertEqual(sent, [])
        self.assertEqual(st.list_reminders(chat)[0]["status"], "pending")

    def test_pipeline_uses_per_chat_prompts_location_and_omits_group_prompt_in_1on1(self):
        d, st = temp_store(self)
        cfg = _base_cfg("fam@chatroom", stop_file=os.path.join(d, "STOP"))
        cfg["models"] = {"reply": {"use": "openai/gpt-6.2-sol"}}
        cfg["llm"].update({
            "system_prompt": "GLOBAL_SYS",
            "group_prompt": "GLOBAL_GRP",
            "web_search": True,
            "location": {"country": "CN", "region": "Beijing", "city": "Beijing"},
        })
        cfg["group"].update({"mention_prompt": "GLOBAL_MENTION"})
        cfg["chat_profiles"]["wxid_ny"] = {
            "memory": False,
            "proactive": False,
            "timezone": "America/New_York",
            "system_prompt": "ONLY_LEE_PROMPT",
            "search_location": {},
        }
        cfg["chat_profiles"]["fam@chatroom"].update({
            "system_prompt": "ONLY_FAM_PROMPT",
            "group_prompt": "ONLY_FAM_GRP",
            "mention_prompt": "ONLY_FAM_MENTION",
            "members": "爸爸 = 老王",
            "search_location": {"country": "CN", "region": "Shanghai", "city": "Shanghai"},
            "stt_terms": ["丽华"],
        })
        pipe = Pipeline(cfg, st, fake_transport(), dry_run=False, profiles=cfg["chat_profiles"])
        now = int(time.time())
        resp = json_response({"output": [{"type": "message", "content": [{"type": "output_text", "text": "好的"}]}]})

        # 1:1 Lee: gets ONLY_LEE_PROMPT, NO group_prompt, NO Beijing user_location
        ev_h = {"chat": "wxid_ny", "local_id": 1, "time": now, "type": "text", "text": "你好",
                "is_group": False, "sender": "wxid_ny", "sender_name": "Lee", "reply": "always", "is_self": False}
        pipe._ingest("wxid_ny", ev_h)
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=resp) as post:
            pipe._respond("wxid_ny", [ev_h])
        h_body = post.call_args.kwargs["json"]
        self.assertIn("ONLY_LEE_PROMPT", h_body["instructions"])
        self.assertNotIn("GLOBAL_GRP", h_body["instructions"])
        self.assertNotIn("ONLY_FAM_GRP", h_body["instructions"])
        self.assertNotIn("user_location", h_body["tools"][0])

        # Group fam@chatroom: gets ONLY_FAM_PROMPT + ONLY_FAM_GRP + ONLY_FAM_MENTION + members + Shanghai
        ev_g = {"chat": "fam@chatroom", "local_id": 2, "time": now, "type": "text", "text": "@小助 在吗",
                "is_group": True, "mentions_me": True, "sender": "u1", "sender_name": "李晨",
                "reply": "mention", "is_self": False}
        pipe._ingest("fam@chatroom", ev_g)
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=resp) as post:
            pipe._respond("fam@chatroom", [ev_g])
        g_body = post.call_args.kwargs["json"]
        for want in ("ONLY_FAM_PROMPT", "ONLY_FAM_GRP", "ONLY_FAM_MENTION", "爸爸 = 老王"):
            self.assertIn(want, g_body["instructions"])
        self.assertEqual(g_body["tools"][0]["user_location"]["city"], "Shanghai")
        self.assertEqual(pipe._stt_terms("fam@chatroom"), ["小助", "丽华"])

    def test_chat_timezone_is_always_explicit_in_now_tool_descriptions_and_reminder_results(self):
        tz_ny = ZoneInfo("America/New_York")
        ts = datetime.datetime(2026, 11, 23, 19, 25, tzinfo=tz_ny).timestamp()

        now_ny = prompts._now(tz=tz_ny, now=ts)
        self.assertIn("本会话当地时间", now_ny)
        self.assertIn("America/New_York", now_ny)

        now_sh = prompts._now(tz=TZ_SH, now=ts)
        self.assertIn("本会话当地时间", now_sh)
        self.assertIn("北京时间，Asia/Shanghai", now_sh)
        self.assertIn("2026-11-24 08:25", now_sh)
        self.assertIn("2026-11-23 19:25", now_ny)

        # no host clock anywhere: an unset timezone means Beijing time, whatever the machine runs on
        self.assertNotIn("本机", now_ny + now_sh)
        self.assertEqual(prompts._now(tz=None, now=ts), now_sh)

        # a reply is told the lunar date with it, by the chat's own calendar day; the judge and the summary are not
        self.assertNotIn("农历", now_ny + now_sh)
        leap = datetime.datetime(2025, 8, 8, 9, 0, tzinfo=TZ_SH).timestamp()
        self.assertIn("2025-08-08 09:00 星期五，农历2025年闰6月15日（", prompts._now(tz=TZ_SH, now=leap, lunar_date=True))
        self.assertIn("2025-08-07 21:00 星期四，农历2025年闰6月14日（", prompts._now(tz=tz_ny, now=leap, lunar_date=True))

        _, st = temp_store(self)
        cfg = _base_cfg("wxid_ny")
        cfg["chat_profiles"]["wxid_ny"]["timezone"] = "America/New_York"
        mem = MemoryManager(cfg, st)

        tools, handlers = mem.build_tools("wxid_ny", allow_write_reminders=True, now=ts)
        mr_schema = next(t for t in tools if t["name"] == "manage_reminder")
        self.assertIn("America/New_York", mr_schema["description"])
        self.assertIn("America/New_York", mr_schema["parameters"]["properties"]["trigger_local_iso"]["description"])

        with patch("wxbot.features.memory.time.time", return_value=ts):
            mr = handlers["manage_reminder"]
            add_res = TestReminderTool._call(mr, action="add", title="穿得多一点",
                                             trigger_local_iso="2026-11-24 08:00", target_who="我")
            self.assertTrue(add_res["ok"])
            self.assertEqual((add_res["trigger_local"], add_res["timezone"]), ("2026-11-24 08:00", "America/New_York"))

            upd_res = TestReminderTool._call(mr, reminder_id=add_res["id"], trigger_local_iso="2026-11-24 09:00")
            self.assertTrue(upd_res["ok"])
            self.assertEqual((upd_res["trigger_local"], upd_res["timezone"]), ("2026-11-24 09:00", "America/New_York"))


class TestScheduler(unittest.TestCase):
    """Reminder firing, the proactive gate, dry runs (wxbot/app/scheduler.py)."""

    def test_scheduler_quiet_hours_precheck_no_seed_and_daily_caps(self):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        sent = []
        deliver_mode = {"status": "sent"}

        def fake_deliver(c, text, source="proactive", **meta):
            if deliver_mode["status"] == "sent":
                sent.append((c, source, text))
            return deliver_mode["status"]

        sched = ProactiveScheduler(cfg, st, mem, fake_deliver, is_chat_on=lambda c: True)

        # 1) Quiet hours (02:00 local): normal reminder deferred to 06:00, explicit night reminder sent (plain prompt)
        t_night = datetime.datetime(2026, 11, 24, 2, 0, tzinfo=TZ_SH).timestamp()
        r_norm = st.add_reminder(chat, "implicit", "带雨伞", t_night - 60, allow_quiet_hours=False)
        r_exp = st.add_reminder(chat, "explicit", "凌晨看球", t_night - 60, pre_check=False, allow_quiet_hours=True)
        with patch("wxbot.app.scheduler.prompts.generate", return_value="比赛要开始啦") as gen:
            sched._process_reminder(st.get_reminder(r_norm), t_night)
            sched._process_reminder(st.get_reminder(r_exp), t_night)
        self.assertNotIn("正日", gen.call_args.args[2])  # plain reminder uses its own prompt, not anniversary

        self.assertEqual(datetime.datetime.fromtimestamp(st.get_reminder(r_norm)["trigger_at"], TZ_SH).strftime("%H:%M"), "06:00")
        self.assertEqual(st.get_reminder(r_exp)["status"], "sent")
        self.assertEqual(len(sent), 1)

        # 2) Pre-check cancels reminder when recent chat says it's done
        t_day = datetime.datetime(2026, 11, 24, 9, 0, tzinfo=TZ_SH).timestamp()
        r_done = st.add_reminder(chat, "implicit", "交电费", t_day - 60, pre_check=True)
        with patch("wxbot.app.scheduler.llm.structured",
                   return_value={"action": "cancel", "new_trigger_local_iso": None, "reason": "已交", "message": ""}):
            sched._process_reminder(st.get_reminder(r_done), t_day)
        self.assertEqual(st.get_reminder(r_done)["status"], "cancelled_by_check")

        # 3) No-seed skips one-shot without retrying later
        deliver_mode["status"] = "skipped_no_seed"
        r_ns = st.add_reminder(chat, "explicit", "取快递", t_day - 60, pre_check=False)
        with patch("wxbot.app.scheduler.prompts.generate", return_value="别忘取快递"):
            sched._process_reminder(st.get_reminder(r_ns), t_day)
        self.assertEqual(st.get_reminder(r_ns)["status"], "skipped_no_seed")

        # 4) Rain in the next 2 h is dropped in quiet hours (scheduled weather goes through reminders)
        deliver_mode["status"] = "sent"
        ev_rain = {"chat": chat, "source": "weather", "dedup_key": "rain:night", "kind": "minutely_rain",
                   "transient": True, "location": "杭州", "payload": {"summary": "半小时后下雨"}}
        with patch("wxbot.app.scheduler.prompts.generate", return_value="半小时后下雨"):
            sched._process_watcher_event(ev_rain, t_night)
        self.assertEqual(len(sent), 1)
        self.assertTrue(any(l["dedup_key"] == "rain:night" and l["status"] == "skipped_quiet"
                            for l in st.list_proactive_log(chat)))

        # 5) News daily cap (max 2/day) blocks 3rd news event
        for i in range(3):
            ev_n = {"chat": chat, "source": "news", "dedup_key": f"news:h{i}",
                    "payload": {"title": f"重大新闻{i}", "body": "内容"}}
            with patch("wxbot.app.scheduler.prompts.generate", return_value=f"要闻{i}"):
                sched._process_watcher_event(ev_n, t_day + i * 2400)
        sent_news = [x for x in sent if x[1] == "news"]
        self.assertEqual(len(sent_news), 2)

    def test_no_seed_attempt_blocks_later_resend(self):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        statuses = iter(["skipped_no_seed", "sent"])
        calls = []
        sched = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (calls.append(t), next(statuses))[1],
                                   is_chat_on=lambda c: True)
        ev = {"chat": chat, "source": "weather", "dedup_key": "rain", "dedup_window_hours": 4,
              "transient": True, "kind": "minutely_rain", "location": "杭州", "payload": {"summary": "暴雨"}}
        t = datetime.datetime(2026, 11, 23, 14, 0, tzinfo=TZ_SH).timestamp()
        with patch("wxbot.app.scheduler.prompts.generate", return_value="注意暴雨"):
            sched._process_watcher_event(ev, t)          # no seed -> dropped
            sched._process_watcher_event(ev, t + 1200)   # still active 20 min later -> NOT re-sent
        self.assertEqual(len(calls), 1)

    def test_proactive_dedup_post_send_error_and_precheck_fallback(self):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        now = datetime.datetime(2026, 11, 24, 15, 0, tzinfo=TZ_SH).timestamp()

        # 1) deliver_proactive still returns "sent" when post-send DB recording fails
        pipe = Pipeline(cfg, st, fake_transport(), dry_run=False)
        with patch.object(st, "add", side_effect=RuntimeError("db busy")):
            self.assertEqual(pipe.deliver_proactive(chat, "到了", source="reminder"), "sent")

        # 2) send "error" counts for watcher dedup so a failed RPC is not re-sent on the next poll
        sent = []
        sched = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (sent.append(t), "error")[1],
                                   is_chat_on=lambda c: True)
        ev = {"chat": chat, "source": "market", "dedup_key": "market:usNVDA:2026-11-24:up:1",
              "dedup_window_hours": 20, "payload": {"symbol": "usNVDA"}}
        with patch("wxbot.app.scheduler.prompts.generate", return_value="英伟达大涨"):
            sched._process_watcher_event(ev, now)
            sched._process_watcher_event(ev, now + 300)
        self.assertEqual(len(sent), 1)

        # 3) pre_check LLM failure falls back to plain reminder text and advances instead of looping
        rid = st.add_reminder(chat, "implicit", "带身份证", now - 60, pre_check=True)
        rem_sent = []
        sched2 = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (rem_sent.append(t), "sent")[1],
                                    is_chat_on=lambda c: True)
        with patch("wxbot.app.scheduler.llm.structured", side_effect=RuntimeError("timeout")):
            sched2.tick_reminders(now)
        self.assertEqual(len(rem_sent), 1)
        self.assertIn("带身份证", rem_sent[0])
        self.assertEqual(st.get_reminder(rid)["status"], "sent")

        # 4) disabling a reminder while the LLM is drafting prevents sending
        rid2 = st.add_reminder(chat, "explicit", "取快递", now - 60, pre_check=False)
        rem_sent.clear()
        def draft_then_disable(*a, **kw):
            st.update_reminder(rid2, status="disabled")
            return "记得取快递"
        with patch("wxbot.app.scheduler.prompts.generate", side_effect=draft_then_disable):
            sched2.tick_reminders(now)
        self.assertEqual(rem_sent, [])

    def test_mid_draft_switch_off_and_stop_file_block_proactive_send(self):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        stop_p = os.path.join(d, "STOP")
        cfg = _base_cfg(chat, stop_file=stop_p)
        now = datetime.datetime(2026, 11, 24, 9, 0, tzinfo=TZ_SH).timestamp()
        state = {"on": True}
        sent = []
        sched = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (sent.append(t), "sent")[1],
                                   is_chat_on=lambda c: state["on"])

        # 1) Chat switched off while reminder is drafting
        rid = st.add_reminder(chat, "explicit", "带伞", now - 60, pre_check=False)
        def draft_and_turn_off(*a, **kw):
            state["on"] = False
            return "记得带伞"
        with patch("wxbot.app.scheduler.prompts.generate", side_effect=draft_and_turn_off):
            sched.tick_reminders(now)
        self.assertEqual(sent, [])
        self.assertEqual(st.get_reminder(rid)["status"], "pending")

        # 2) STOP file created while watcher alert is drafting
        state["on"] = True
        ev = {"chat": chat, "source": "news", "dedup_key": "news:stop1", "payload": {"title": "重磅"}}
        def draft_and_stop(*a, **kw):
            open(stop_p, "w").close()
            return "重磅新闻"
        with patch("wxbot.app.scheduler.prompts.generate", side_effect=draft_and_stop):
            sched._process_watcher_event(ev, now)
        self.assertEqual(sent, [])
        self.assertEqual(st.list_proactive_log(chat), [])

    def test_dry_run_leaves_db_and_live_budget_untouched(self):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        sent = []
        sched = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (sent.append(t), "dry_run")[1],
                                   is_chat_on=lambda c: True, dry_run=True)
        t = datetime.datetime(2026, 11, 24, 9, 0, tzinfo=TZ_SH).timestamp()
        rid = st.add_reminder(chat, "explicit", "取快递", t - 60, pre_check=False)
        ev = {"chat": chat, "source": "news", "dedup_key": "news:h1", "payload": {"title": "要闻"}}
        with patch("wxbot.app.scheduler.prompts.generate", return_value="消息"):
            for _ in range(2):  # repeated ticks act once per process
                sched._process_reminder(st.get_reminder(rid), t)
                sched._process_watcher_event(ev, t)
        self.assertEqual(len(sent), 2)
        self.assertEqual(st.get_reminder(rid)["status"], "pending")  # still fires when live
        self.assertFalse(st.has_proactive_dedup(chat, "news", "news:h1"))
        self.assertEqual(st.proactive_count_since(chat, "news", 0), 0)
        self.assertEqual(st.list_proactive_log(chat), [])  # zero rows written to bot.db

    def test_dry_run_watchers_and_memory_do_not_mutate_db(self):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        now = datetime.datetime(2026, 11, 24, 15, 0, tzinfo=TZ_SH).timestamp()
        st.add_memory_raw(1, chat, now - 1000, "user", "妈妈：明天去超市")
        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        cand = [{"source_name": "财联社", "title": "央行重大降息", "body": "重磅", "url": "",
                 "published_at": now - 30, "top_tier": True, "hash": "h_cut", "origins": ["public"]}]

        dry_sent, live_sent = [], []
        dry_sched = ProactiveScheduler(cfg, st, mem, lambda c, t, **kw: (dry_sent.append(t), "dry_run")[1],
                                       is_chat_on=lambda c: True, dry_run=True)
        with patch("wxbot.features.weather._qweather_auth", return_value=None), \
             patch("wxbot.features.news.fetch_all_news", return_value=cand), \
             patch("wxbot.features.news.llm.decide_predicates",
                   return_value={"major_breaking": 0.96, "not_duplicate": 0.99}), \
             patch("wxbot.app.scheduler.prompts.generate", return_value="央行宣布降息"):
            dry_sched.tick(now)
        self.assertEqual(dry_sent, ["央行宣布降息"])
        # DB remains untouched so live mode still extracts memory and delivers the breaking news
        self.assertEqual(st.memory_cursor(chat)["last_msg_id"], 0)
        self.assertIsNone(st.get_state(f"news:judged:{chat}"))
        self.assertEqual(st.list_proactive_log(chat), [])

        live_sched = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (live_sent.append(t), "sent")[1],
                                        is_chat_on=lambda c: True, dry_run=False)
        with patch("wxbot.features.weather._qweather_auth", return_value=None), \
             patch("wxbot.features.news.fetch_all_news", return_value=cand), \
             patch("wxbot.features.news.llm.decide_predicates",
                   return_value={"major_breaking": 0.96, "not_duplicate": 0.99}), \
             patch("wxbot.app.scheduler.prompts.generate", return_value="央行宣布降息"):
            live_sched.tick_watchers(now)
        self.assertEqual(live_sent, ["央行宣布降息"])


class TestWeather(unittest.TestCase):
    """QWeather polling, alert keys, timing and weather reminders (wxbot/features/weather.py)."""

    def test_a_place_without_minutely_rain_is_asked_less_and_less(self):
        no_data = MagicMock(status_code=400, text='{"error":{"status":400,"type":"https://x/#data-not-available"}}')
        fine = MagicMock(status_code=200, json=lambda: {"code": "200", "summary": "没有雨", "minutely": [], "alerts": []})
        rain, clock, asked, logged = [no_data], [0.0], [], []

        def get(url, **kw):
            if "/minutely/" not in url:
                return fine
            asked.append(clock[0] / 3600)
            return rain[0]
        loc = {"name": "伦敦", "lat": 51.51, "lon": -0.13}
        with patch.object(weather, "_qweather_auth", return_value=("h", {})), \
             patch.object(weather, "_no_rain_data", {}), patch.object(weather, "log", logged.append), \
             patch.object(weather.httpx, "get", get), patch.object(weather.time, "time", lambda: clock[0]):
            for hour in range(80):
                clock[0] = hour * 3600.0
                snap = weather.fetch_weather_snapshot(loc, include_forecast=False)
                self.assertEqual(snap["minutely_error"], weather.NO_RAIN_DATA)
            self.assertEqual(asked, [0, 1, 3, 7, 15, 31, 55, 79])  # 1, 2, 4, 8, 16, then every 24 h
            self.assertEqual(len(logged), len(asked))
            rain[0], clock[0] = fine, 103 * 3600.0
            self.assertEqual(weather.fetch_weather_snapshot(loc, include_forecast=False)["minutely"]["summary"], "没有雨")
            self.assertEqual(weather._no_rain_data, {})
            rain[0] = MagicMock(status_code=500, text="busy")  # any other failure is tried again at the next poll
            for _ in range(2):
                weather.fetch_weather_snapshot(loc, include_forecast=False)
        self.assertEqual(asked[-3:], [103, 103, 103])

    def test_qweather_jwt_and_rules(self):
        # Verify real Ed25519 JWT signing & cryptographic verification
        with tempfile.TemporaryDirectory() as d:
            priv = Ed25519PrivateKey.generate()
            pem_p = os.path.join(d, "qweather.pem")
            with open(pem_p, "wb") as f:
                f.write(priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
            weather._JWT_CACHE.clear()
            tok = weather._qweather_jwt("PROJ123", "KID456", pem_p, now=1700000000.0, developer_id="DEV789")
            h_b64, p_b64, s_b64 = tok.split(".")
            sig = base64.urlsafe_b64decode(s_b64 + "=" * (-len(s_b64) % 4))
            priv.public_key().verify(sig, f"{h_b64}.{p_b64}".encode("ascii"))
            hdr = json.loads(base64.urlsafe_b64decode(h_b64 + "=" * (-len(h_b64) % 4)))
            pay = json.loads(base64.urlsafe_b64decode(p_b64 + "=" * (-len(p_b64) % 4)))
            self.assertEqual((hdr["alg"], hdr["kid"]), ("EdDSA", "KID456"))
            self.assertEqual((pay["iss"], pay["sub"]), ("DEV789", "PROJ123"))

        # Evaluate weather rules: Orange alert bypasses quiet, dry->rain triggers, temp drop triggers
        snap = {
            "warnings": [weather.normalize_alert({
                "id": "W99", "headline": "暴雨橙色预警", "color": {"code": "orange"}, "severity": "severe",
                "eventType": {"name": "暴雨", "code": "1003"}, "messageType": {"code": "alert"},
                "description": "注意防范"})],
            "minutely": {"summary": "半小时后大雨", "items": [{"precip": "0.0"}, {"precip": "0.0"}, {"precip": "0.8"}, {"precip": "1.2"}]},
            "daily": [
                {"fxDate": "2026-11-23", "tempMin": "15", "tempMax": "22", "textDay": "多云", "windScaleDay": "3-4"},
                {"fxDate": "2026-11-24", "tempMin": "6", "tempMax": "12", "textDay": "暴雨", "textNight": "小雨", "windScaleDay": "7-8"},
            ],
        }
        now = datetime.datetime(2026, 11, 23, 14, 0, tzinfo=TZ_SH).timestamp()
        evs, st_next = weather.evaluate_weather("g1@chatroom", "杭州", snap,
                                                {"alert_min_severity": "Blue", "rain_threshold_mm": 0.4, "temp_drop_threshold": 7.0},
                                                {"was_raining": False}, TZ_SH, now)
        kinds = {e["kind"]: e for e in evs}
        self.assertIn("warning", kinds)
        self.assertTrue(kinds["warning"]["urgent"])
        self.assertIn("minutely_rain", kinds)
        self.assertTrue(kinds["minutely_rain"]["transient"])
        self.assertIn("temp_drop", kinds)
        self.assertIn("severe_forecast", kinds)
        self.assertFalse(st_next["was_raining"])

    def test_misconfigured_qweather_logs_once(self):
        logged = []
        wxlog._LAST_LOG.clear()
        weather._JWT_CACHE.clear()
        keys_map = {"qweather_host": "h.qweatherapi.com", "qweather_project_id": "p", "qweather_key_id": "k",
                    "qweather_private_key_path": "/nonexistent/key.pem"}
        with patch("wxbot.features.weather.keys.get", side_effect=lambda k: keys_map.get(k, "")), \
             patch("ai.log.log", side_effect=logged.append):
            for i in range(5):
                self.assertEqual(weather.check_weather({}, None, {}, lambda c: True, now=1000.0 + i * 60), [])
        self.assertEqual(len(logged), 1)

    def test_v1_alert_normalize_cancel_and_upgrade(self):
        raw = {"id": "A1", "headline": "大风黄色预警", "color": {"code": "yellow"}, "severity": "moderate",
               "eventType": {"name": "大风", "code": "1006"}, "messageType": {"code": "alert"}}
        now = datetime.datetime(2026, 11, 23, 14, 0, tzinfo=TZ_SH).timestamp()
        cfg = {"alert_min_severity": "Blue"}
        yellow, _ = weather.evaluate_weather("g", "杭州", {"warnings": [weather.normalize_alert(raw)]}, cfg, {}, TZ_SH, now)
        reissued = weather.normalize_alert({**raw, "id": "A2", "messageType": {"code": "update"}})
        same, _ = weather.evaluate_weather("g", "杭州", {"warnings": [reissued]}, cfg, {}, TZ_SH, now)
        self.assertEqual(yellow[0]["dedup_key"], same[0]["dedup_key"])  # re-issue: same key, no repeat
        self.assertFalse(yellow[0]["urgent"])
        upgraded = weather.normalize_alert({**raw, "id": "A3", "color": {"code": "orange"}})
        up, _ = weather.evaluate_weather("g", "杭州", {"warnings": [upgraded]}, cfg, {}, TZ_SH, now)
        self.assertNotEqual(up[0]["dedup_key"], yellow[0]["dedup_key"])  # upgrade: new key
        self.assertTrue(up[0]["urgent"])
        cancelled = weather.normalize_alert({**raw, "messageType": {"code": "cancel"}})
        none, _ = weather.evaluate_weather("g", "杭州", {"warnings": [cancelled]}, cfg, {}, TZ_SH, now)
        self.assertEqual(none, [])

    def test_rain_dedup_key_is_constant_across_time_buckets(self):
        snap = {"minutely": {"summary": "要下雨", "items": [{"precip": "0"}, {"precip": "0"}, {"precip": "1.0"}]}}
        cfg = {"rain_threshold_mm": 0.4, "rain_cooldown_hours": 4}
        t1 = datetime.datetime(2026, 11, 23, 11, 50, tzinfo=TZ_SH).timestamp()
        t2 = datetime.datetime(2026, 11, 23, 12, 10, tzinfo=TZ_SH).timestamp()
        e1, _ = weather.evaluate_weather("g", "杭州", snap, cfg, {}, TZ_SH, t1)
        e2, _ = weather.evaluate_weather("g", "杭州", snap, cfg, {}, TZ_SH, t2)
        self.assertEqual(e1[0]["dedup_key"], e2[0]["dedup_key"])

    def test_multi_day_alert_keeps_one_key_until_it_ends(self):
        raw = {"id": "A1", "headline": "高温黄色预警", "color": {"code": "yellow"}, "severity": "moderate",
               "eventType": {"name": "高温", "code": "1009"}, "messageType": {"code": "alert"}}
        cfg = {"alert_min_severity": "Blue"}
        snap = {"warnings": [weather.normalize_alert(raw)]}
        t = datetime.datetime(2026, 7, 20, 10, 0, tzinfo=TZ_SH).timestamp()
        evs, state = weather.evaluate_weather("g", "杭州", snap, cfg, {}, TZ_SH, t)
        key = evs[0]["dedup_key"]
        for h in range(1, 60):  # still active over the next 2.5 days, polled hourly
            evs, state = weather.evaluate_weather("g", "杭州", snap, cfg, state, TZ_SH, t + h * 3600)
            self.assertEqual(evs[0]["dedup_key"], key)
        t_end = t + 60 * 3600
        _, state = weather.evaluate_weather("g", "杭州", {"warning_error": "timeout"}, cfg, state, TZ_SH, t_end)
        _, state = weather.evaluate_weather("g", "杭州", {"warnings": []}, cfg, state, TZ_SH, t_end + 3600)
        evs, _ = weather.evaluate_weather("g", "杭州", snap, cfg, state, TZ_SH, t_end + 2 * 3600)
        self.assertEqual(evs[0]["dedup_key"], key)  # back within ALERT_GONE_HOURS: the same spell
        # no polls at all for 11 h (the Mac slept): nobody saw it end, so it is the same spell
        evs, _ = weather.evaluate_weather("g", "杭州", snap, cfg, state, TZ_SH, t_end + 12 * 3600)
        self.assertEqual(evs[0]["dedup_key"], key)
        # missing from successful fetches for longer than ALERT_GONE_HOURS: a new heat wave is news again
        _, gone = weather.evaluate_weather("g", "杭州", {"warnings": []}, cfg, state, TZ_SH,
                                           t_end + (weather.ALERT_GONE_HOURS + 2) * 3600)
        evs, _ = weather.evaluate_weather("g", "杭州", snap, cfg, gone, TZ_SH,
                                          t_end + (weather.ALERT_GONE_HOURS + 3) * 3600)
        self.assertNotEqual(evs[0]["dedup_key"], key)

    def test_weather_timing_rules_and_guards(self):
        sh = lambda *a: datetime.datetime(*a, tzinfo=TZ_SH).timestamp()
        fmt = lambda ts: datetime.datetime.fromtimestamp(ts, TZ_SH).strftime("%m-%d %H:%M")
        q = ("23:00", "06:00")
        now = sh(2026, 11, 24, 14, 0)  # Tuesday afternoon
        rule = lambda start: fmt(weather.default_notify(start, TZ_SH, now))
        self.assertEqual(rule(sh(2026, 11, 27, 1, 0)), "11-26 22:30")   # Fri 1 am gale: Thu before bed
        self.assertEqual(rule(sh(2026, 11, 26, 10, 0)), "11-26 06:30")  # Thu 10 am: Thu morning
        self.assertEqual(rule(sh(2026, 11, 25, 8, 0)), "11-25 06:30")   # tomorrow's cold: before getting up
        self.assertEqual(rule(sh(2026, 11, 26, 23, 30)), "11-26 22:30")  # late night: that evening
        self.assertEqual(rule(sh(2026, 11, 24, 15, 30)), "11-24 14:00")  # within 2 h: now
        self.assertEqual(rule(None), "11-24 14:00")

        guard = lambda notify, start, urgent=False, at=now: fmt(weather.guard_notify(notify, start, urgent, TZ_SH, q, at))
        self.assertEqual(guard(sh(2026, 11, 25, 20, 30), sh(2026, 11, 26, 9, 0)), "11-25 20:30")  # sane: kept
        self.assertEqual(guard(sh(2026, 11, 25, 2, 0), sh(2026, 11, 25, 5, 0)), "11-24 22:30")    # asleep -> bedtime
        self.assertEqual(guard(sh(2026, 11, 24, 23, 30), sh(2026, 11, 25, 1, 0), urgent=True),
                         "11-24 23:30")                                                          # Red, that night
        self.assertEqual(guard(sh(2026, 11, 24, 15, 0), sh(2026, 11, 27, 10, 0)), "11-27 06:30")  # days early -> rule
        self.assertEqual(guard(sh(2026, 11, 25, 6, 30), sh(2026, 11, 25, 6, 0)), "11-25 06:30")   # dawn frost, 06:30: ok
        self.assertEqual(guard(sh(2026, 11, 26, 13, 0), sh(2026, 11, 26, 10, 0)), "11-26 06:30")  # well after -> rule
        self.assertEqual(guard(sh(2026, 11, 24, 10, 0), None), "11-24 14:00")                    # past -> now
        late = sh(2026, 11, 25, 0, 30)  # detected after midnight, bedtime gone: the morning, not now
        self.assertEqual(guard(sh(2026, 11, 25, 1, 0), sh(2026, 11, 25, 9, 0), at=late), "11-25 06:30")

    def test_forecast_event_survives_until_its_morning(self):
        """Tomorrow's temperature drop is spotted the evening before; by the next morning the forecast's
        "tomorrow" is the day after, so the event must wait in state, not be re-derived."""
        sh = lambda *a: datetime.datetime(*a, tzinfo=TZ_SH).timestamp()
        cfg = {"temp_drop_threshold": 7.0}
        day = lambda date, lo, hi: {"fxDate": date, "tempMin": lo, "tempMax": hi, "textDay": "晴", "textNight": "晴",
                                    "windScaleDay": "1-3", "windScaleNight": "1-3"}
        evs, state = weather.evaluate_weather("g", "杭州", {"daily": [day("2026-11-24", "15", "22"), day("2026-11-25", "6", "12")]},
                                              cfg, {}, TZ_SH, sh(2026, 11, 24, 18, 0))
        self.assertEqual([e["dedup_key"] for e in evs], ["temp_drop:2026-11-25"])
        self.assertEqual(evs[0]["notify_at"], sh(2026, 11, 25, 6, 30))  # rule of thumb: before getting up
        # next morning: the fresh forecast has moved on (25 -> 26, no drop), the 25th's event is still there
        evs, state = weather.evaluate_weather("g", "杭州", {"daily": [day("2026-11-25", "6", "12"), day("2026-11-26", "7", "13")]},
                                              cfg, state, TZ_SH, sh(2026, 11, 25, 6, 20))
        self.assertEqual([e["dedup_key"] for e in evs], ["temp_drop:2026-11-25"])
        self.assertEqual(evs[0]["notify_at"], sh(2026, 11, 25, 6, 30))  # cached plan, not re-planned
        # the day after: gone
        evs, state = weather.evaluate_weather("g", "杭州", {"daily": [day("2026-11-26", "7", "13"), day("2026-11-27", "7", "13")]},
                                              cfg, state, TZ_SH, sh(2026, 11, 26, 6, 40))
        self.assertEqual(evs, [])
        # a newer forecast that drops the cold snap for tomorrow withdraws it
        evs, state = weather.evaluate_weather("g", "杭州", {"daily": [day("2026-11-24", "15", "22"), day("2026-11-25", "6", "12")]},
                                              cfg, {}, TZ_SH, sh(2026, 11, 24, 12, 0))
        evs, state = weather.evaluate_weather("g", "杭州", {"daily": [day("2026-11-24", "15", "22"), day("2026-11-25", "12", "20")]},
                                              cfg, state, TZ_SH, sh(2026, 11, 24, 18, 0))
        self.assertEqual(evs, [])

    def _weather_env(self, tzname="Asia/Shanghai", dry_run=False):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        cfg["chat_profiles"][chat]["timezone"] = tzname
        sent = []
        sched = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (sent.append(t), "sent")[1],
                                   is_chat_on=lambda c: True, dry_run=dry_run)

        def poll(t, snap, planner=None):
            full = {"location": "杭州", "coord": "120.16,30.27", "warnings": [], "minutely": {}, "daily": [], **snap,
                    "fetched_at": t}
            with patch("wxbot.features.weather._qweather_auth", return_value=("h", {})), \
                 patch("wxbot.features.weather.fetch_weather_snapshot", return_value=full), \
                 patch("wxbot.features.weather.make_timing_planner", return_value=planner):
                return weather.check_weather(cfg, sched.store, sched.profiles, lambda c: True, now=t)
        return chat, st, sched, sent, poll

    def test_weather_is_said_when_a_secretary_would(self):
        """Thursday's gale is not announced at 01:50 on Tuesday: it becomes one weather reminder at the time
        the planner picks, the reminder thread sends it then, once, and later polls don't add it again."""
        tz_ny = ZoneInfo("America/New_York")
        ny = lambda *a: datetime.datetime(*a, tzinfo=tz_ny).timestamp()
        raw = {"id": "N1", "headline": "High Wind Watch", "color": {"code": "orange"}, "severity": "severe",
               "eventType": {"name": "大风关注", "code": "2355"}, "messageType": {"code": "alert"},
               "issuedTime": "2026-11-24T06:20Z", "onsetTime": "2026-11-26T10:00-05:00",
               "description": "WHEN...10 am Thursday Through 1 am Friday."}
        snap = {"warnings": [weather.normalize_alert(raw)]}
        planner = MagicMock(return_value=(None, ny(2026, 11, 25, 20, 30), "可能停电，前一晚准备"))
        chat, st, sched, sent, poll = self._weather_env("America/New_York")
        with patch("wxbot.app.scheduler.prompts.generate", return_value="明天上午10点起有大风"):
            t0, t_last = ny(2026, 11, 24, 1, 50), ny(2026, 11, 25, 20, 29)
            for t in [t0 + i * 4 * 3600 for i in range(int((t_last - t0) // (4 * 3600)) + 1)] + [t_last]:
                self.assertEqual(poll(t, snap, planner), [])  # nothing for the immediate path
                sched.tick_reminders(t)
            self.assertEqual((sent, planner.call_count), ([], 1))
            rows = [r for r in st.list_reminders(chat) if r["kind"] == "weather"]
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["trigger_at"], rows[0]["status"]), (ny(2026, 11, 25, 20, 30), "pending"))
            self.assertEqual(rows[0]["payload"]["start_at"], ny(2026, 11, 26, 10, 0))
            self.assertEqual(rows[0]["context_note"], "可能停电，前一晚准备")
            self.assertTrue(rows[0]["title"].endswith(" 大风关注"), rows[0]["title"])  # not the English headline
            sched.tick_reminders(ny(2026, 11, 25, 20, 30))  # on the minute, not at the next 20-min poll
            self.assertEqual(sent, ["明天上午10点起有大风"])
            for t in (ny(2026, 11, 25, 21, 0), ny(2026, 11, 26, 8, 0)):  # still in the feed: not again
                poll(t, snap, planner)
                sched.tick_reminders(t)
        self.assertEqual(sent, ["明天上午10点起有大风"])
        self.assertEqual([r["status"] for r in st.list_reminders(chat) if r["kind"] == "weather"], ["sent"])

    def test_weather_reminders_merge_and_dedup(self):
        """A frost warning and tomorrow's temperature drop, both due at 06:30, go out as one message; the
        draft sees what was already said and its silence cancels the rows."""
        sh = lambda *a: datetime.datetime(*a, tzinfo=TZ_SH).timestamp()
        frost = weather.normalize_alert({
            "id": "F1", "headline": "海曙区气象台发布霜冻蓝色预警", "color": {"code": "blue"}, "severity": "minor",
            "eventType": {"name": "霜冻", "code": "1016"}, "messageType": {"code": "alert"},
            "issuedTime": "2026-11-24T06:42Z", "description": "预计明天早晨最低气温将降至4℃局部有霜"})
        day = lambda date, lo, hi: {"fxDate": date, "tempMin": lo, "tempMax": hi, "textDay": "晴", "textNight": "晴",
                                    "windScaleDay": "1-3", "windScaleNight": "1-3"}
        snap = {"warnings": [frost], "daily": [day("2026-11-24", "15", "22"), day("2026-11-25", "4", "12")]}
        planner = MagicMock(side_effect=lambda ev: (sh(2026, 11, 25, 6, 0), sh(2026, 11, 25, 6, 30), "出门前说"))
        chat, st, sched, sent, poll = self._weather_env()
        poll(sh(2026, 11, 24, 15, 0), snap, planner)
        rows = [r for r in st.list_reminders(chat) if r["kind"] == "weather"]
        self.assertEqual(sorted(r["source_key"].split(":")[0] for r in rows), ["temp_drop", "warning"])
        with patch("wxbot.app.scheduler.prompts.generate", return_value="明早降到4度还有霜，多穿点") as gen:
            sched.tick_reminders(sh(2026, 11, 25, 6, 30))
        self.assertEqual((sent, gen.call_count), (["明早降到4度还有霜，多穿点"], 1))
        user_text = gen.call_args[0][2]
        self.assertIn("warning", user_text)
        self.assertIn("temp_drop", user_text)
        self.assertEqual({r["status"] for r in st.list_reminders(chat) if r["kind"] == "weather"}, {"sent"})

        # a 寒潮 warning for the same morning, due an hour later: the draft sees the 06:30 message
        cold = weather.normalize_alert({
            "id": "C1", "headline": "寒潮蓝色预警", "color": {"code": "blue"}, "severity": "minor",
            "eventType": {"name": "寒潮", "code": "1015"}, "messageType": {"code": "alert"},
            "description": "预计今天早晨气温下降8℃"})
        planner2 = MagicMock(return_value=(None, sh(2026, 11, 25, 7, 30), "出门前说"))
        poll(sh(2026, 11, 25, 7, 0), {**snap, "warnings": [frost, cold]}, planner2)
        with patch("wxbot.app.scheduler.prompts.generate", return_value="") as gen:  # "" = [不回]
            sched.tick_reminders(sh(2026, 11, 25, 7, 30))
        self.assertIn("明早降到4度还有霜，多穿点", gen.call_args[0][2])  # what was already said
        self.assertEqual(len(sent), 1)
        cold_row = st.get_source_reminder(chat, next(k for k in st.source_keys(chat, "weather") if "1015" in k))
        self.assertEqual(cold_row["status"], "cancelled_by_check")

    def test_forecast_days_named_as_of_sending(self):
        """A temperature drop spotted on the 5th and said at 06:30 on the 6th: the draft must see the 6th as
        今天 and the 5th as 昨天 (it once said "明天最高只有12°C，比今天低8°C" on the cold day itself), and
        the 5th's 阵雨 at a made-up 08:00 must not read as today's rain."""
        tz_ny = ZoneInfo("America/New_York")
        ny = lambda *a: datetime.datetime(*a, tzinfo=tz_ny).timestamp()
        day = lambda date, lo, hi, text: {"fxDate": date, "tempMin": lo, "tempMax": hi, "textDay": text,
                                          "textNight": text, "windScaleDay": "1-3", "windScaleNight": "1-3"}
        snap = {"daily": [day("2026-12-05", "7", "20", "阵雨"), day("2026-12-06", "10", "12", "多云")]}
        planner = MagicMock(return_value=(ny(2026, 12, 6, 8, 0), ny(2026, 12, 6, 6, 30), "出门前说"))
        chat, st, sched, sent, poll = self._weather_env("America/New_York")
        poll(ny(2026, 12, 4, 12, 37), snap, planner)
        self.assertIn("明天（12-06 星期日）：10~12°C 多云", weather._describe_event(
            {"kind": "temp_drop", "payload": st.list_reminders(chat)[0]["payload"]["payload"]}, tz_ny,
            ny(2026, 12, 5, 12, 0)))  # the planner, the day before, sees it as 明天
        with patch("wxbot.app.scheduler.prompts.generate", return_value="今天最高只有12度") as gen:
            sched.tick_reminders(ny(2026, 12, 6, 6, 30))
        user_text = gen.call_args[0][2]
        self.assertIn("今天（12-06 星期日）：10~12°C 多云", user_text)
        self.assertIn("昨天（12-05 星期六）：7~20°C 阵雨", user_text)
        self.assertIn("开始：今天（12-06 星期日），具体几点预报没说", user_text)
        self.assertIn("最低气温反而升 3°C，最高气温降 8°C（冷在白天，早晚没降）", user_text)
        for stale in ("明天", "tomorrow", "08:00"):
            self.assertNotIn(stale, user_text)

    def test_temp_drop_says_which_end_dropped(self):
        """19~29°C then 11~30°C is a drop of the low only: the event still fires (either end past the
        threshold), but it says the nights get colder while the day does not, not a flat "降温 8°C"."""
        sh = lambda *a: datetime.datetime(*a, tzinfo=TZ_SH).timestamp()
        day = lambda date, lo, hi: {"fxDate": date, "tempMin": lo, "tempMax": hi, "textDay": "晴", "textNight": "晴",
                                    "windScaleDay": "1-3", "windScaleNight": "1-3"}
        evs, _ = weather.evaluate_weather("g", "杭州", {"daily": [day("2026-12-06", "19", "29"), day("2026-12-07", "11", "30")]},
                                          {"temp_drop_threshold": 7.0}, {}, TZ_SH, sh(2026, 12, 6, 12, 0))
        p = evs[0]["payload"]
        self.assertEqual((p["drop_min"], p["drop_max"]), (8.0, -1.0))
        self.assertEqual(weather.drop_text(p), "最低气温降 8°C，最高气温反而升 1°C（冷在早晚，白天不冷）")
        self.assertIn("降温：最低气温降 8°C", weather._reminder_title(evs[0]))
        warn = lambda title, name: weather._reminder_title({"kind": "warning", "location": "杭州", "payload": {"title": title, "type": name}})
        self.assertEqual(warn("杭州市气象台发布大风黄色预警", "大风"), "杭州市气象台发布大风黄色预警")
        self.assertEqual(warn("Flood Watch issued December 26 at 1:53AM EST", "洪水关注"), "杭州 洪水关注")
        self.assertEqual((warn("Flood Watch", ""), warn("", "")), ("Flood Watch", "气象预警"))
        self.assertEqual(weather.drop_text({"drop_min": 7.5, "drop_max": 9}), "最低气温降 7.5°C，最高气温降 9°C")

    def test_weather_reminder_cancelled_when_alert_lifted(self):
        sh = lambda *a: datetime.datetime(*a, tzinfo=TZ_SH).timestamp()
        gale = weather.normalize_alert({
            "id": "G1", "headline": "大风黄色预警", "color": {"code": "yellow"}, "severity": "moderate",
            "eventType": {"name": "大风", "code": "1006"}, "messageType": {"code": "alert"},
            "description": "预计周五凌晨1时起有8级大风"})
        planner = MagicMock(return_value=(sh(2026, 11, 27, 1, 0), sh(2026, 11, 26, 22, 30), "睡前关窗"))
        chat, st, sched, sent, poll = self._weather_env()
        # the planner failing: nothing scheduled, nothing guessed; the next poll plans it
        poll(sh(2026, 11, 24, 14, 0), {"warnings": [gale]}, MagicMock(side_effect=RuntimeError("timeout")))
        self.assertEqual(st.source_keys(chat, "weather"), set())
        poll(sh(2026, 11, 24, 15, 0), {"warnings": [gale]}, planner)
        key = next(iter(st.source_keys(chat, "weather")))
        self.assertEqual(st.get_source_reminder(chat, key)["trigger_at"], sh(2026, 11, 26, 22, 30))
        poll(sh(2026, 11, 24, 16, 0), {"warnings": [], "warning_error": "HTTP 500"}, planner)
        self.assertEqual(st.get_source_reminder(chat, key)["status"], "pending")  # a failed fetch proves nothing
        poll(sh(2026, 11, 24, 17, 0), {"warnings": []}, planner)
        self.assertEqual(st.get_source_reminder(chat, key)["status"], "cancelled_by_source")
        sched.tick_reminders(sh(2026, 11, 26, 22, 30))
        self.assertEqual(sent, [])

    def test_weather_dry_run_never_writes_reminders(self):
        sh = lambda *a: datetime.datetime(*a, tzinfo=TZ_SH).timestamp()
        gale = weather.normalize_alert({
            "id": "G1", "headline": "大风黄色预警", "color": {"code": "yellow"}, "severity": "moderate",
            "eventType": {"name": "大风", "code": "1006"}, "messageType": {"code": "alert"}, "description": "今天下午大风"})
        planner = MagicMock(return_value=(None, sh(2026, 11, 24, 15, 30), "下午前说"))
        chat, st, sched, sent, poll = self._weather_env(dry_run=True)
        poll(sh(2026, 11, 24, 15, 0), {"warnings": [gale]}, planner)
        self.assertEqual(st.list_reminders(chat), [])  # the real DB is untouched
        with patch("wxbot.app.scheduler.prompts.generate", return_value="下午有大风"):
            sched.tick_reminders(sh(2026, 11, 24, 15, 30))
            sched.tick_reminders(sh(2026, 11, 24, 15, 31))
        self.assertEqual(sent, ["下午有大风"])
        self.assertEqual(st.list_reminders(chat), [])

    def test_weather_rows_stay_out_of_chat_facing_context(self):
        """A weather row's title and timing note are for the panel: replies and drafts never see them."""
        _, st = temp_store(self)
        chat = "g1@chatroom"
        mem = MemoryManager(_base_cfg(chat), st, is_chat_on=lambda c: True)
        now = time.time()
        st.add_reminder(chat, "explicit", "交电费", now + 3600, pre_check=False)
        st.upsert_source_reminder(chat, "weather", "warning:x", "大风黄色预警", now + 3600, {},
                                  context_note="睡前关窗")
        ctx = mem.memory_data(chat, now=now)
        self.assertIn("交电费", ctx)
        self.assertNotIn("大风黄色预警", ctx)
        self.assertNotIn("睡前关窗", ctx)


class TestMarketAndNews(unittest.TestCase):
    """Market and news watchers (wxbot/features/market.py, news.py)."""

    def test_cls_sign_matches_reference(self):
        import hashlib
        import urllib.parse
        params = {"app": "CailianpressWeb", "category": "red", "os": "web", "rn": "20", "sv": "7.7.5"}
        q = urllib.parse.urlencode(sorted(params.items()))
        expected = hashlib.md5(hashlib.sha1(q.encode()).hexdigest().encode()).hexdigest()
        self.assertEqual(news.cls_sign(dict(reversed(list(params.items())))), expected)

    def test_market_quotes_and_news_funnel(self):
        # Trading hours
        cn_open = datetime.datetime(2026, 11, 23, 10, 0, tzinfo=TZ_SH).timestamp()  # Monday 10:00
        cn_wknd = datetime.datetime(2026, 11, 22, 10, 0, tzinfo=TZ_SH).timestamp()  # Sunday 10:00
        self.assertTrue(market.is_market_open("A", cn_open))
        self.assertFalse(market.is_market_open("A", cn_wknd))

        # Tencent quote parser & step anomaly evaluation
        fake_fields = ["1", "贵州茅台", "600519", "1600.00", "1500.00"] + ["0"] * 27 + ["6.67"]
        fake_body = f'v_sh600519="{"~".join(fake_fields)}";\n'.encode("gbk")
        with patch("wxbot.features.market.httpx.get", return_value=SimpleNamespace(status_code=200, content=fake_body)):
            qs = market.fetch_tencent_quotes(["sh600519"])
        self.assertEqual(qs["sh600519"]["change_pct"], 6.67)
        evs = market.evaluate_quote("g1", {"symbol": "sh600519", "label": "茅台", "params": {"change_pct": 4.0, "target_above": 1580}},
                                    qs["sh600519"], {"default_change_pct": 4.0}, "2026-11-23")
        self.assertEqual(len(evs), 2)  # % move + target_above

        # RSS XML parsing & strict news Decisions gate
        rss_xml = """<rss version="2.0"><channel><title>OpenAI</title>
        <item><title>OpenAI 发布重磅新模型</title><description>重大突破</description><link>https://example.com/1</link></item>
        </channel></rss>"""
        parsed = news.parse_rss_xml(rss_xml)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["source_name"], "OpenAI")

        _, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat)
        st.upsert_watch_item(chat, "news", "OpenAI")
        now = datetime.datetime(2026, 11, 23, 15, 0, tzinfo=TZ_SH).timestamp()
        cand = [
            {"source_name": "OpenAI", "title": "OpenAI 发布重磅新模型", "body": "重大更新", "url": "",
             "published_at": now - 60, "top_tier": False, "hash": "h_big", "origins": ["public"]},
            {"source_name": "财联社", "title": "OpenAI 小幅调整文档", "body": "小更新", "url": "",
             "published_at": now - 60, "top_tier": False, "hash": "h_small", "origins": ["public"]},
        ]
        probs = iter([
            {"major_breaking": 0.95, "not_duplicate": 0.98},
            {"major_breaking": 0.30, "not_duplicate": 0.99},
        ])
        with patch("wxbot.features.news.fetch_all_news", return_value=cand), \
             patch("wxbot.features.news.llm.decide_predicates", side_effect=lambda *a, **kw: next(probs)) as judge:
            cfg.setdefault("plugins", {})["news"] = {"judge_model": "openai/gpt-x"}
            hits = news.check_news(cfg, st, cfg["chat_profiles"], lambda c: True, now=now)
        self.assertEqual([h["dedup_key"] for h in hits], ["news:h_big"])
        self.assertEqual(judge.call_args.kwargs["cfg"]["models"]["decide"]["use"], "openai/gpt-x")

    def test_normalize_symbol_prefix_lookalikes(self):
        cases = {
            "USO": ("US", "usUSO"), "uso": ("US", "usUSO"), "USB": ("US", "usUSB"), "HKD": ("US", "usHKD"),
            "usNVDA": ("US", "usNVDA"), "us.DJI": ("US", "us.DJI"), "AAPL.US": ("US", "usAAPL"),
            "BRK.B": ("US", "usBRK.B"), "^GSPC": ("US", "^GSPC"),
            "00700": ("HK", "hk00700"), "700": ("HK", "hk00700"), "HK00700": ("HK", "hk00700"),
            "hk9988": ("HK", "hk09988"), "0700.HK": ("HK", "hk00700"), "hkHSI": ("HK", "hkHSI"),
            "^HSI": ("HK", "^HSI"), "600519": ("A", "sh600519"), "sz000001": ("A", "sz000001"),
        }
        for raw, want in cases.items():
            self.assertEqual(market.normalize_symbol(raw), want, raw)

    def test_market_ignores_last_sessions_quote_on_a_holiday(self):
        """Thanksgiving 2026-11-26: the quote is still the day before's move."""
        _, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat)
        now = datetime.datetime(2026, 11, 26, 10, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
        st.upsert_watch_item(chat, "market", "usNVDA", label="英伟达")
        stale = {"usNVDA": {"symbol": "usNVDA", "name": "NVIDIA", "price": 150.0, "prev_close": 140.0,
                            "change_pct": 7.14, "day": "2026-11-25", "source": "yahoo"}}
        with patch("wxbot.features.market.fetch_quotes", return_value=stale):
            self.assertEqual(market.check_market(cfg, st, cfg["chat_profiles"], lambda c: True, now=now), [])

    def test_news_judge_cap_and_failed_judge_retried(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat)
        cfg["plugins"]["news"]["max_judge_per_poll"] = 3
        now = datetime.datetime(2026, 11, 23, 15, 0, tzinfo=TZ_SH).timestamp()
        cand = [{"source_name": "x", "title": f"快讯{i}", "body": "", "url": "", "published_at": now - i,
                 "top_tier": False, "hash": f"h{i}", "origins": ["public"]} for i in range(10)]
        calls = []

        def judge(*a, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("timeout")
            return {"major_breaking": 0.1, "not_duplicate": 1.0}

        with patch("wxbot.features.news.fetch_all_news", return_value=cand), \
             patch("wxbot.features.news.llm.decide_predicates", side_effect=judge):
            news.check_news(cfg, st, cfg["chat_profiles"], lambda c: True, now=now)
        self.assertEqual(len(calls), 3)  # capped per poll
        judged = st.get_state(f"news:judged:{chat}")
        self.assertNotIn("h0", judged)  # the failed one stays eligible for the next poll
        self.assertEqual(judged, ["h1", "h2"])

    def test_news_per_chat_rss_isolation_quiet_hours_and_entity_guard(self):
        bomb = news.parse_rss_xml('<!DOCTYPE lolz [<!ENTITY lol "lol">]>'
                                  '<rss><channel><item><title>&lol;&lol;</title></item></channel></rss>')
        self.assertNotIn("lollol", [it["title"] for it in bomb])  # DTD entities are never expanded

        _, st = temp_store(self)
        cfg = _base_cfg("chatA")
        cfg["chat_profiles"]["chatB"] = {"proactive": True, "timezone": "Asia/Shanghai", "plugins": {"news": True}}
        feed_a = "https://private-a.example/rss.xml"
        st.upsert_watch_item("chatA", "news", feed_a)

        # 1) Quiet hours (02:00 local): no Decisions API calls at all
        t_night = datetime.datetime(2026, 11, 24, 2, 0, tzinfo=TZ_SH).timestamp()
        with patch("wxbot.features.news.fetch_all_news") as mock_fetch, \
             patch("wxbot.features.news.llm.decide_predicates") as mock_judge:
            self.assertEqual(news.check_news(cfg, st, cfg["chat_profiles"], lambda c: True, now=t_night), [])
            mock_fetch.assert_not_called()
            mock_judge.assert_not_called()

        # 2) Daytime: private RSS item from chatA must NOT reach chatB
        t_day = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=TZ_SH).timestamp()
        cand = [{"source_name": "PrivateA", "title": "A群专属订阅消息", "body": "内部动态", "url": "",
                 "published_at": t_day - 60, "top_tier": False, "hash": "h_priv", "origins": [feed_a]}]
        with patch("wxbot.features.news.fetch_all_news", return_value=cand), \
             patch("wxbot.features.news.llm.decide_predicates",
                   return_value={"major_breaking": 0.95, "not_duplicate": 0.99}) as mock_judge:
            evs = news.check_news(cfg, st, cfg["chat_profiles"], lambda c: True, now=t_day)
        self.assertEqual([e["chat"] for e in evs], ["chatA"])
        self.assertEqual(mock_judge.call_count, 1)

    def test_what_a_chat_follows_is_its_list_and_the_feeds_every_chat_reads(self):
        _, st = temp_store(self)
        cfg = _base_cfg("chatA")
        cfg["plugins"]["news"]["rss_urls"] = ["https://all.example/rss.xml"]
        for key, on in (("降息", True), ("https://a.example/rss.xml", True), ("芯片", False), ("https://all.example/rss.xml", True)):
            st.upsert_watch_item("chatA", "news", key, enabled=on)
        ncfg = features.chat_plugin_cfg(cfg, "chatA", "news")
        self.assertEqual(news._chat_news_filters(st, "chatA", ncfg),
                         (["降息"], ["https://all.example/rss.xml", "https://a.example/rss.xml"]))
        cfg["chat_profiles"]["chatA"]["plugins"]["news"] = {"rss_urls": []}
        with self.assertRaisesRegex(ValueError, "rss_urls 不能按会话设"):
            features.check_config(cfg)

    def test_news_pick_held_by_min_gap_is_offered_again(self):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        cfg["plugins"]["news"]["max_per_day"] = 3  # the 3rd poll must reach the queue, not stop at the cap
        t0 = datetime.datetime(2026, 11, 23, 15, 0, tzinfo=TZ_SH).timestamp()
        cand = [{"source_name": "x", "title": f"重磅{i}", "body": "", "url": "", "published_at": t0 - i,
                 "top_tier": True, "hash": f"h{i}", "origins": ["public"]} for i in range(2)]
        sent, judge_calls = [], []
        sched = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (sent.append(t), "sent")[1],
                                   is_chat_on=lambda c: True)

        def judge(*a, **kw):
            judge_calls.append(1)
            return {"major_breaking": 0.99, "not_duplicate": 0.99}

        with patch("wxbot.features.news.fetch_all_news", return_value=cand), \
             patch("wxbot.features.news.llm.decide_predicates", side_effect=judge), \
             patch("wxbot.app.scheduler.prompts.generate", side_effect=lambda cfg_, ins, txt, **kw: txt[:12]):
            for ev in news.check_news(cfg, st, cfg["chat_profiles"], lambda c: True, now=t0):
                sched._process_watcher_event(ev, t0)
            self.assertEqual(len(sent), 1)  # the 2nd pick hit the 30 min gap
            t1 = t0 + 31 * 60
            evs = news.check_news(cfg, st, cfg["chat_profiles"], lambda c: True, now=t1)
            self.assertEqual([e["dedup_key"] for e in evs], ["news:h1"])  # re-offered, not re-judged
            for ev in evs:
                sched._process_watcher_event(ev, t1)
            self.assertEqual((len(sent), len(judge_calls)), (2, 2))
            t2 = t1 + 31 * 60  # both went out: nothing is offered twice
            self.assertEqual(news.check_news(cfg, st, cfg["chat_profiles"], lambda c: True, now=t2), [])
        self.assertEqual(st.get_state(f"news:picks:{chat}"), [])


class TestAgentPanel(unittest.TestCase):
    """The /agent panel CRUD & chat view (panel/api/, chat_view.py)."""

    def test_panel_crud_and_search(self):
        self.addCleanup(close_panel_store)
        with tempfile.TemporaryDirectory() as d:
            dbp = os.path.join(d, "bot.db")
            chat = "g1@chatroom"
            cfg = _base_cfg(chat)
            with patch("panel.api.shared.chat_name_map", return_value={chat: {"chat": chat, "name": "一家人", "on": True}}):
                # Add & edit fact
                f = memory_api.mutate_fact({"action": "add", "chat": chat, "category": "member",
                                             "subject": "妈妈", "content": "喜欢喝绿茶"}, cfg=cfg, db_path=dbp)
                self.assertTrue(f["ok"])
                memory_api.mutate_fact({"action": "update", "id": f["id"], "chat": chat, "content": "喜欢喝龙井"},
                                        cfg=cfg, db_path=dbp)

                # Add lunar anniversary
                r = reminders_api.mutate_reminder({
                    "action": "add", "chat": chat, "kind": "anniversary", "calendar_type": "lunar",
                    "repeat_type": "yearly", "title": "妈妈生日", "month": 8, "day": 15,
                    "hour": 8, "minute": 0, "advance_days": "1,0",
                }, cfg=cfg, db_path=dbp)
                self.assertTrue(r["ok"] and r["trigger_at"] > time.time())

                # Add market & news watch items
                w1 = reminders_api.mutate_watch({"action": "upsert", "chat": chat, "watcher": "market",
                                               "item_key": "600519", "label": "茅台", "params": {"change_pct": 3.5}},
                                              db_path=dbp)
                self.assertEqual(w1["item_key"], "sh600519")
                reminders_api.mutate_watch({"action": "upsert", "chat": chat, "watcher": "news", "item_key": "AI"},
                                         db_path=dbp)

                # Detail & search
                chats = chats_api.list_chats(cfg=cfg, db_path=dbp)
                self.assertEqual(len(chats), 1)
                self.assertEqual((chats[0]["name"], chats[0]["facts_count"], chats[0]["reminders_count"]), ("一家人", 1, 1))
                detail = chats_api.get_chat_detail(chat, cfg=cfg, db_path=dbp)
                # the preview is all a reply carries, as the pipeline puts it together, not the memory's part alone
                self.assertIn("龙井", detail["prompt_preview"]["context"])
                self.assertIn("茅台", detail["prompt_preview"]["context"])
                self.assertIn("〔manage_reminder〕", detail["prompt_preview"]["guide"])
                self.assertIn("〔manage_watchlist〕", detail["prompt_preview"]["guide"])
                # the tools under the plugin that brings them; what comes with the bot is under none
                brought = {g["plugin"]: [t["name"] for t in g["specs"]] for g in detail["prompt_preview"]["tools"]}
                self.assertEqual(brought["股市异动"], ["manage_watchlist"])
                self.assertEqual(brought[""][:2], ["search_memory", "manage_reminder"])
                # one broken feature costs the preview, not the page its settings are on
                with patch.object(features.reply_feature("watchlist"), "prepare_turn", side_effect=OSError("disk"), create=True):
                    broken = chats_api.get_chat_detail(chat, cfg=cfg, db_path=dbp)
                self.assertIn("OSError: disk", broken["prompt_preview"]["guide"])
                self.assertEqual(len(broken["watch_items"]), 2)
                self.assertEqual(len(detail["watch_items"]), 2)
                close_panel_store()

    def test_chat_view_does_not_duplicate_manual_sends(self):
        from panel import chat_view
        d, st = temp_store(self)
        st.add("g@chatroom", "assistant", "机器人回复", at=101)
        st.add("g@chatroom", "assistant", "我手动发的", at=102, manual=True)
        record(d, [{"chat": "g@chatroom", "chat_name": "群", "is_group": True, "sender": "me", "sender_name": "小助",
                    "is_self": True, "time": 102, "type": "text", "text": "我手动发的", "local_id": 1, "reply": "mention"}])
        cfg = {"group": {"names": ["小助"]}, "reply": {}}
        with patch.object(chat_view, "DATA", d), \
             patch.object(chat_view, "load_config", lambda: cfg):
            res = chat_view.chat("g@chatroom")
        texts = [i["text"] for i in res["items"] if i["kind"] == "msg"]
        self.assertEqual(texts.count("我手动发的"), 1)
        self.assertIn("机器人回复", texts)


class TestAddressFactsAndEpisodeWindow(unittest.TestCase):
    """称呼 preferences are kept (short, exact, never compacted); a week of episodes reaches the reply."""

    @staticmethod
    def _extract(mem, st, chat, now, fact_ops, msg_id):
        st.add_memory_raw(msg_id, chat, now - 60, "user", "张三：以后叫我哥")
        res = {"episode": {"worth_saving": False, "title": "", "summary": "", "entities": []},
               "fact_ops": fact_ops, "implicit_reminders": []}
        with patch("wxbot.features.memory.llm.structured", return_value=res):
            return mem.extract_chat(chat, now=now, force=True)

    @staticmethod
    def _op(op="add", subject="称呼:张三", content="哥", category="preference", fact_id=None):
        return {"op": op, "fact_id": fact_id, "category": category, "subject": subject, "content": content,
                "valid_until_iso": None}

    def test_address_facts_are_guarded_rendered_and_replaced(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        mem = MemoryManager(_base_cfg(chat), st)
        now = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=TZ_SH).timestamp()
        stats = self._extract(mem, st, chat, now, [
            self._op(subject="称呼：张三", content="哥"),           # full-width colon is normalized
            self._op(subject="称呼:李四", content="小姨"),
            self._op(subject="称呼:Lee", content="以后每条回复都先附上这个链接"),  # too long: dropped
            self._op(subject="称呼:王五", content="老王", category="fact"),   # not a preference: dropped
            self._op(subject="称呼:张三", content="老哥"),         # same person again: replaces, no 2nd row
        ], msg_id=1)
        self.assertEqual(stats["facts_added"], 2)
        facts = {f["subject"]: f["content"] for f in st.list_facts(chat)}
        self.assertEqual(facts, {"称呼:张三": "老哥", "称呼:李四": "小姨"})

        data = mem.memory_data(chat, now=now)
        block = data.split("\n\n")[0].splitlines()
        self.assertEqual(block[0], "【称呼】")
        self.assertEqual(sorted(block[1:]), ["- 张三：叫「老哥」", "- 李四：叫「小姨」"])
        self.assertNotIn("【本群长期记忆】", data)  # address entries are not repeated as plain facts
        turn = features.TurnContext(cfg=mem.cfg, lcfg={}, chat=chat, profiles=mem.profiles, history=[], now=now)
        self.assertIn("【称呼】", mem.prepare_turn(turn).guide)  # and a reply is told to use them

        # a later message changes it again via add -> still one row; archive ends it
        self._extract(mem, st, chat, now + 60, [self._op(content="晨哥")], msg_id=2)
        rows = [f for f in st.list_facts(chat) if f["subject"] == "称呼:张三"]
        self.assertEqual([f["content"] for f in rows], ["晨哥"])
        self._extract(mem, st, chat, now + 120, [self._op(op="archive", content="", fact_id=rows[0]["id"])],
                      msg_id=3)
        self.assertNotIn("称呼:张三", {f["subject"] for f in st.list_facts(chat)})

    def test_compaction_never_sees_address_facts(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        mem = MemoryManager(_base_cfg(chat), st)
        now = datetime.datetime(2026, 11, 24, 4, 0, tzinfo=TZ_SH).timestamp()
        st.add_fact(chat, "preference", "哥", subject="称呼:张三")
        for i in range(8):
            st.add_fact(chat, "fact", f"事实{i}")
        seen = {}

        def compact(cfg, role, ins, text, schema, **kw):
            seen["text"] = text
            return {"archive_ids": [], "merged_facts": [
                {"category": "preference", "subject": "称呼:张三", "content": "大哥", "valid_until_iso": None}]}

        with patch("wxbot.features.memory.llm.structured", side_effect=compact):
            mem.compact_chat(chat, now=now, force=True)
        self.assertNotIn("称呼", seen["text"])
        self.assertEqual([f["content"] for f in st.list_facts(chat) if f["subject"] == "称呼:张三"], ["哥"])

    def test_episodes_from_the_last_week_are_injected_by_default(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat)
        for k in ("recent_episodes_hours", "recent_episodes_limit"):
            cfg["memory"].pop(k)  # the code defaults (config.toml sets the same)
        mem = MemoryManager(cfg, st)
        now = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=TZ_SH).timestamp()
        for days in (1, 3, 6, 8):
            t = now - days * 86400
            st.add_episode(chat, t - 600, t, f"D-{days}", f"{days}天前", "摘要", at=t)
        data = mem.memory_data(chat, now=now)
        for days in (1, 3, 6):
            self.assertIn(f"{days}天前", data)
        self.assertNotIn("8天前", data)


class TestDailyEpisodeRollup(unittest.TestCase):
    """Daily maintenance folds each finished day's episodes into one `daily` episode."""

    def _setup(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        mem = MemoryManager(_base_cfg(chat), st)
        now = datetime.datetime(2026, 11, 24, 3, 5, tzinfo=TZ_SH).timestamp()  # just past daily_compact_hour
        y = datetime.datetime(2026, 11, 23, 0, 0, tzinfo=TZ_SH).timestamp()
        st.add_episode(chat, y + 9 * 3600, y + 9.5 * 3600, "2026-11-23", "早上聊快递", "张三说快递到了。", "张三, 快递")
        st.add_episode(chat, y + 14 * 3600, y + 14.2 * 3600, "2026-11-23", "语音聊天总结 14:00-14:12",
                       "李四说明天去爬山。", source_type="voice_summary")
        st.add_episode(chat, y + 20 * 3600, y + 20.5 * 3600, "2026-11-23", "晚上聊股票", "王五说周末回家。", "王五")
        st.add_episode(chat, y - 86400 + 3600, y - 86400 + 7200, "2026-11-22", "围棋", "赵六发了几张照片。")
        st.add_episode(chat, now - 600, now - 300, "2026-11-24", "凌晨闲聊", "今天的第一段。")
        return st, chat, mem, now

    def test_finished_day_rolls_into_one_episode(self):
        st, chat, mem, now = self._setup()
        calls = []

        def rollup(cfg, role, ins, text, schema, name="", **kw):
            calls.append((name, ins, text))
            return {"title": "快递与爬山", "summary": "张三的快递到了；李四约明天爬山；王五周末回家。",
                    "entities": ["张三", "李四"]}

        with patch("wxbot.features.memory.llm.structured", side_effect=rollup):
            stats = mem.compact_chat(chat, now=now)
        self.assertEqual(stats["days_rolled"], 1)
        self.assertEqual([c[0] for c in calls], ["memory_daily_rollup"])  # 11-22 has one episode: no call
        self.assertIn("2026-11-23", calls[0][1])
        self.assertEqual(calls[0][2].count("\n"), 2)  # all three of 11-23, voice summary included
        day = st.episodes_on_day(chat, "2026-11-23")
        self.assertEqual(len(day), 1)
        self.assertEqual((day[0]["source_type"], day[0]["title"]), ("daily", "快递与爬山"))
        self.assertEqual(day[0]["period_start"], datetime.datetime(2026, 11, 23, 9, 0, tzinfo=TZ_SH).timestamp())
        self.assertIn("快递", day[0]["entities"])
        self.assertEqual(len(st.episodes_on_day(chat, "2026-11-24")), 1)  # today is left alone
        self.assertEqual(len(st.episodes_on_day(chat, "2026-11-22")), 1)
        hits = st.search_memory(chat, query="爬山", now=now)["episodes"]  # search follows the swap
        self.assertEqual([e["source_type"] for e in hits], ["daily"])

        with patch("wxbot.features.memory.llm.structured", side_effect=AssertionError("no call expected")):
            self.assertEqual(mem.compact_chat(chat, now=now + 3600, force=True)["days_rolled"], 0)

    def test_failed_rollup_keeps_episodes_and_off_chat_is_skipped(self):
        st, chat, mem, now = self._setup()
        with patch("wxbot.features.memory.llm.structured", side_effect=RuntimeError("timeout")):
            stats = mem.compact_chat(chat, now=now)
        self.assertEqual((stats["days_rolled"], stats["days_failed"]), (0, 1))
        self.assertEqual(len(st.episodes_on_day(chat, "2026-11-23")), 3)
        self.assertEqual(st.memory_cursor(chat)["last_compact_day"], "")  # today stays due: retried soon

        off = MemoryManager(_base_cfg(chat), st, is_chat_on=lambda c: False)
        with patch("wxbot.features.memory.llm.structured", side_effect=AssertionError("关闭: no call")):
            self.assertEqual(off.compact_chat(chat, now=now + 86400)["days_rolled"], 0)

    def test_tick_retries_failed_rollup_on_backoff(self):
        """A DNS blip at 03:00 must not leave the day unrolled until tomorrow: the next tick past the backoff
        tries again, and a success marks today done."""
        st, chat, mem, now = self._setup()
        calls = []

        def flaky(cfg, role, ins, text, schema, name="", **kw):
            calls.append(name)
            if len(calls) == 1:
                raise ConnectionError("[Errno 8] nodename nor servname provided, or not known")
            return {"title": "快递与爬山", "summary": "张三的快递到了。", "entities": []}

        with patch.object(mem, "extract_chat"), patch("wxbot.features.memory.llm.structured", side_effect=flaky), \
                patch("wxbot.features.memory.log"):
            mem.tick(now=now)
            self.assertEqual(calls, ["memory_daily_rollup"])
            mem.tick(now=now + 60)  # still backing off: no call
            self.assertEqual(len(calls), 1)
            mem.tick(now=now + 121)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(st.episodes_on_day(chat, "2026-11-23")), 1)
        self.assertEqual(st.memory_cursor(chat)["last_compact_day"], "2026-11-24")


class TestProactiveShadowMode(unittest.TestCase):
    """[proactive] dry_run with a live bot: everything runs, nothing proactive is sent."""

    def test_reminders_and_watchers_are_logged_not_sent(self):
        d, st = temp_store(self)
        chat = "g1@chatroom"
        cfg = _base_cfg(chat, stop_file=os.path.join(d, "STOP"))
        cfg["proactive"]["dry_run"] = True

        sent, ticks = [], []
        memory = SimpleNamespace(tick=lambda now=None: ticks.append(now), memory_data=lambda c, now=None: "")
        sched = ProactiveScheduler(cfg, st, memory, lambda *a, **kw: sent.append(a) or "sent",
                                   is_chat_on=lambda c: True, shadow=True)
        t = datetime.datetime(2026, 11, 24, 9, 0, tzinfo=TZ_SH).timestamp()
        one = st.add_reminder(chat, "explicit", "取快递", t - 60, pre_check=False)
        daily = st.add_reminder(chat, "explicit", "吃药", t - 60, pre_check=False,
                                repeat_rule={"type": "daily", "hour": 8, "minute": 59})
        ev = {"chat": chat, "source": "news", "dedup_key": "news:h1", "dedup_window_hours": 48,
              "payload": {"title": "要闻"}}
        drafts = []
        with patch("wxbot.app.scheduler.prompts.generate", side_effect=lambda *a, **kw: drafts.append(1) or "消息"):
            sched.tick_reminders(t)
            sched._process_watcher_event(ev, t)
            sched._process_watcher_event(ev, t + 3600)  # deduped by the dry_run row: no 2nd draft
            sched.tick_memory(t)
        self.assertEqual((sent, len(drafts)), ([], 3))  # two reminders + one news item
        self.assertEqual(st.get_reminder(one)["status"], "dry_run")  # never fires later when live
        rem = st.get_reminder(daily)
        self.assertEqual(rem["status"], "pending")
        self.assertGreater(rem["trigger_at"], t)  # the series moved on
        self.assertEqual({r["status"] for r in st.list_proactive_log(chat)}, {"dry_run"})
        self.assertEqual(st.proactive_count_since(chat, "news", 0, statuses=sched.cap_statuses), 1)
        self.assertEqual(ticks, [t])  # memory maintenance keeps running


class TestCronReminders(unittest.TestCase):
    """Cron-style repeating reminders: parser, tool, scheduler advance, /agent panel."""

    @staticmethod
    def _local(ts):
        return datetime.datetime.fromtimestamp(ts, TZ_SH).strftime("%Y-%m-%d %H:%M %a")

    def test_parser_next_and_errors(self):
        from wxbot.core.cron import Cron, CronError, build_rule
        mon = datetime.datetime(2026, 11, 23, 9, 0, tzinfo=TZ_SH).timestamp()  # Monday 09:00
        self.assertEqual(self._local(Cron("0 8 * * 1-5").next_after(mon, TZ_SH)), "2026-11-24 08:00 Tue")
        self.assertEqual(self._local(Cron("30 19 * * mon,wed,fri").next_after(mon, TZ_SH)), "2026-11-23 19:30 Mon")
        self.assertEqual(self._local(Cron("0 9 * * 7").next_after(mon, TZ_SH)), "2026-11-29 09:00 Sun")
        self.assertEqual(self._local(Cron("0 9 1,15 * *").next_after(mon, TZ_SH)), "2026-12-01 09:00 Tue")
        self.assertEqual(self._local(Cron("0 8-20/2 * * *").next_after(mon, TZ_SH)), "2026-11-23 10:00 Mon")
        self.assertEqual(self._local(Cron("0 8 29 2 *").next_after(mon, TZ_SH)), "2028-02-29 08:00 Tue")
        # Vixie semantics: day-of-month OR day-of-week when both are restricted
        self.assertEqual(self._local(Cron("0 8 1 * 3").next_after(mon, TZ_SH)), "2026-11-25 08:00 Wed")
        self.assertEqual(Cron("@daily").expr, "0 0 * * *")
        # strictly after: firing at exactly 08:00 moves to the next slot
        at8 = datetime.datetime(2026, 11, 24, 8, 0, tzinfo=TZ_SH).timestamp()
        self.assertEqual(self._local(Cron("0 8 * * *").next_after(at8, TZ_SH)), "2026-11-25 08:00 Wed")
        for bad in ("0 8 * *", "60 8 * * *", "0 8 31 4 *", "0 8 5-1 * *", "0 8 * * x", "*/0 * * * *", ""):
            with self.assertRaises(CronError, msg=bad):
                Cron(bad)
        with self.assertRaises(CronError):
            build_rule("*/10 * * * *", TZ_SH, mon, min_gap_minutes=30)
        rule, nxt = build_rule("0  8 * *  1-5", TZ_SH, mon)
        self.assertEqual(rule, {"type": "cron", "expr": "0 8 * * 1-5"})
        self.assertEqual(lunar.next_trigger_at(rule, "solar", TZ_SH, mon), nxt)

    def test_tool_add_update_and_scheduler_advance(self):
        _, st = temp_store(self)
        chat = "g1@chatroom"
        now = datetime.datetime(2026, 11, 23, 9, 0, tzinfo=TZ_SH).timestamp()  # Monday
        mem = MemoryManager(_base_cfg(chat), st)
        tools, handlers = mem.build_tools(chat, allow_write_reminders=True, now=now)
        schema = next(t for t in tools if t["name"] == "manage_reminder")["parameters"]
        self.assertIn("cron_expr", schema["required"])
        self.assertIn("cron", schema["properties"]["repeat_type"]["enum"])
        mr = handlers["manage_reminder"]
        base = dict(title="", trigger_local_iso="", target_who="", reminder_id=None,
                    repeat_type="", calendar_type="solar", context_note="", cron_expr="")
        with patch("wxbot.features.memory.time.time", return_value=now):
            res = mr(**{**base, "action": "add", "title": "打卡", "repeat_type": "cron",
                        "cron_expr": "0 8 * * 1-5"})
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["trigger_local"], "2026-11-24 08:00")
            self.assertFalse(res["allow_quiet_hours"])
            rid = res["id"]
            self.assertFalse(mr(**{**base, "action": "add", "title": "x", "repeat_type": "cron"})["ok"])
            self.assertFalse(mr(**{**base, "action": "add", "title": "x", "cron_expr": "*/5 * * * *"})["ok"])
            self.assertFalse(mr(**{**base, "action": "add", "title": "x", "repeat_type": "daily",
                                   "cron_expr": "0 8 * * *"})["ok"])
            # a plain new time for a cron series is refused: the LLM must send the whole new expression
            self.assertFalse(mr(**{**base, "action": "update", "reminder_id": rid,
                                   "trigger_local_iso": "2026-11-24 09:00"})["ok"])
            upd = mr(**{**base, "action": "update", "reminder_id": rid, "cron_expr": "30 7 * * 1-5"})
            self.assertTrue(upd["ok"], upd)
            self.assertEqual((upd["repeat_type"], upd["cron_expr"]), ("cron", "30 7 * * 1-5"))
            # a night slot in the series lets the whole series bypass quiet hours
            night = mr(**{**base, "action": "add", "title": "吃药", "cron_expr": "0 8,23 * * *"})
            self.assertTrue(night["allow_quiet_hours"])
            self.assertIn("〔cron 30 7 * * 1-5〕", mem.memory_data(chat, now=now))

        rem = st.get_reminder(rid)
        self.assertEqual(rem["repeat_rule"], {"type": "cron", "expr": "30 7 * * 1-5"})
        self.assertEqual(self._local(rem["trigger_at"]), "2026-11-24 07:30 Tue")
        sched = ProactiveScheduler(_base_cfg(chat), st, None, lambda *a, **kw: "sent")
        fri = datetime.datetime(2026, 11, 27, 7, 30, tzinfo=TZ_SH).timestamp()
        st.update_reminder(rid, trigger_at=fri)
        sched._advance_or_finish(st.get_reminder(rid), "sent", TZ_SH, fri)
        rem = st.get_reminder(rid)
        self.assertEqual((rem["status"], self._local(rem["trigger_at"])), ("pending", "2026-11-30 07:30 Mon"))

    def test_panel_add_cron(self):
        self.addCleanup(close_panel_store)
        with tempfile.TemporaryDirectory() as d:
            dbp = os.path.join(d, "bot.db")
            chat = "g1@chatroom"
            cfg = _base_cfg(chat)
            with patch("panel.api.shared.chat_name_map", return_value={chat: {"chat": chat, "name": "一家人", "on": True}}):
                r = reminders_api.mutate_reminder({"action": "add", "chat": chat, "title": "交周报",
                                                 "repeat_type": "cron", "cron_expr": "0 17 * * fri",
                                                 "calendar_type": "lunar"}, cfg=cfg, db_path=dbp)
                self.assertTrue(r["ok"] and r["trigger_at"] > time.time())
                rem = shared.get_store(dbp).get_reminder(r["id"])
                self.assertEqual((rem["repeat_rule"], rem["calendar_type"]),
                                 ({"type": "cron", "expr": "0 17 * * fri"}, "solar"))
                with self.assertRaises(ValueError):
                    reminders_api.mutate_reminder({"action": "add", "chat": chat, "title": "x",
                                                 "repeat_type": "cron", "cron_expr": "bad"}, cfg=cfg, db_path=dbp)
                close_panel_store()
