"""Offline unit tests for the proactive plugin architecture, PATH commute monitor, and per-chat plugin UI/API."""
import datetime
import json
import os
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from helpers import close_panel_store, run_ui_js, temp_store

from panel.api import chats as chats_api
from panel.api import config as config_api
from panel.api import plugins as plugins_api
from wxbot import features
from wxbot.app.scheduler import ProactiveScheduler
from wxbot.core import config
from wxbot.core.paths import ROOT
from wxbot.core.store import PROFILE_IDS_KEY, Store
from wxbot.features import path as path_plugin

TZ_NY = ZoneInfo("America/New_York")
TZ_SH = ZoneInfo("Asia/Shanghai")


def _ms_date(dt: datetime.datetime) -> str:
    return f"/Date({int(dt.timestamp() * 1000)})/"


def _alert(ebid, mid, dt, subject, message, *, state="Open", template="PATH - Track Condition"):
    return {
        "ebid": ebid,
        "messageid": mid,
        "sentdate2": _ms_date(dt),
        "SentDate": dt.astimezone(datetime.timezone.utc).strftime("%m/%d/%Y"),
        "SentTime": dt.astimezone(datetime.timezone.utc).strftime("%H:%M:%S"),
        "SentTo": "PATH",
        "Subject": subject,
        "SentMessage": message,
        "TemplateName": template,
        "state": state,
    }


class TestPluginArchitecture(unittest.TestCase):
    """Plugin registry auto-discovery, custom plugin extensibility, config merging, and DB migration."""

    def test_builtin_plugins_discovered(self):
        self.assertEqual(tuple(features.attachables())[:4], ("weather", "market", "news", "path"))
        self.assertFalse(features.attachable("path").min_gap)

    def test_config_precedence_and_attached_plugins(self):
        cfg = {
            "proactive": {"timezone": "America/New_York"},
            "plugins": {
                "path": {"poll_minutes": 4, "min_severity": "significant_delay"},
                "news": {"max_per_day": 4, "poll_minutes": 25},
            },
            "chat_profiles": {
                "commute@chatroom": {
                    "proactive": True,
                    "timezone": "America/New_York",
                    "plugins": {
                        "weather": True,
                        "path": {"enabled": True, "lines": ["NWK-WTC"]},
                        "market": False,   # paused: attached but disabled
                    },
                },
                "quiet@chatroom": {
                    "proactive": False,
                    "plugins": {"path": True},
                },
            },
        }
        self.assertEqual(features.chat_attached_plugins(cfg, "commute@chatroom"), ["weather", "market", "path"])
        p_cfg = features.chat_plugin_cfg(cfg, "commute@chatroom", "path")
        self.assertTrue(p_cfg["enabled"])
        self.assertEqual(p_cfg["poll_minutes"], 4)
        self.assertEqual(p_cfg["lines"], ["NWK-WTC"])
        self.assertEqual(p_cfg["windows"], ["07:00-10:30 to_ny", "17:00-18:30 to_nj"])  # built-in default
        self.assertTrue(p_cfg["exclude_holidays"])
        self.assertEqual(p_cfg["stations"], [])
        self.assertFalse(features.chat_plugin_cfg(cfg, "commute@chatroom", "market")["enabled"])
        self.assertFalse(features.chat_plugin_cfg(cfg, "commute@chatroom", "news")["enabled"])
        self.assertEqual(features.plugin_global_cfg(cfg, "news")["max_per_day"], 4)
        # Master proactive=False disables effective plugin even when attached
        self.assertFalse(features.chat_plugin_cfg(cfg, "quiet@chatroom", "path")["enabled"])

    def test_pre_plugin_config_keys_are_rejected(self):
        for bad in ({"proactive": {"weather": {"poll_minutes": 20}}},
                    {"proactive": {"max_news_per_day": 2}},
                    {"chat_profiles": {"g@chatroom": {"weather": True}}}):
            with self.assertRaisesRegex(ValueError, "已移到"):
                config.validate_config(bad)

    def test_custom_plugin_works_end_to_end_without_touching_core(self):
        class DummyPlugin(features.ChatAttachable, features.Pusher):
            id = "dummy_test"
            defaults = {"threshold": 10, "max_per_day": 1}

            def validate_config(self, pcfg, pfx):
                if "threshold" in pcfg and pcfg["threshold"] < 1:
                    raise ValueError(f"{pfx}.threshold must be >= 1")

            def check(self, cfg, store, profiles, is_chat_on, now=None, force=False, sent_statuses=("sent",)):
                out = []
                for chat in profiles:
                    c = features.chat_plugin_cfg(cfg, chat, self.id, resolved=profiles)
                    if c.get("enabled") and is_chat_on(chat):
                        out.append({"chat": chat, "source": self.id, "dedup_key": f"dummy:{int(now or 0)}",
                                    "payload": {"threshold": c["threshold"]}})
                return out

            def draft_event(self, scheduler, ev, now):
                return f"测试告警 threshold={ev['payload']['threshold']}"

        dummy = DummyPlugin()
        with patch.dict(features._PUSHERS, {"dummy_test": dummy}), patch.dict(features._ATTACHABLE, {"dummy_test": dummy}):
            # Validation runs custom plugin validator
            config.validate_config({"plugins": {"dummy_test": {"threshold": 5}}})
            with self.assertRaises(ValueError):
                config.validate_config({"plugins": {"dummy_test": {"threshold": 0}}})
            with self.assertRaises(ValueError):
                config.validate_config({"chat_profiles": {"g1@chatroom": {"plugins": {"dummy_test": {"threshold": 0}}}}})

            d, st = temp_store(self)
            chat = "g_custom@chatroom"
            # watch_items accepts arbitrary plugin IDs
            self.assertGreater(st.upsert_watch_item(chat, "dummy_test", "item-1", label="测试项"), 0)
            # Scheduler polls, drafts, enforces daily cap automatically
            cfg = {
                "reply": {"stop_file": os.path.join(d, "STOP")},
                "proactive": {"timezone": "Asia/Shanghai", "quiet_hours": ["23:00", "06:00"], "min_gap_minutes": 0},
                "chat_profiles": {chat: {"proactive": True, "timezone": "Asia/Shanghai",
                                         "plugins": {"dummy_test": {"enabled": True, "threshold": 42}}}},
            }
            sent = []
            sched = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (sent.append((c, kw.get("source"), t)), "sent")[1],
                                       is_chat_on=lambda c: True)
            t = datetime.datetime(2026, 11, 24, 10, 0, tzinfo=TZ_SH).timestamp()
            sched.tick_watchers(t)
            sched.tick_watchers(t + 60)  # blocked by daily_cap=1
            self.assertEqual(sent, [(chat, "dummy_test", "测试告警 threshold=42")])


class TestPathPlugin(unittest.TestCase):
    """PATH train commute monitor: windows, classification, escalation, dedup, line filter, and scheduler."""

    def test_commute_window_boundaries(self):
        pcfg = path_plugin.PLUGIN.defaults
        ny = lambda y, mo, d, h, mi: datetime.datetime(y, mo, d, h, mi, tzinfo=TZ_NY).timestamp()
        # 2026-11-23 is Monday; 2026-11-27 is Friday; 2026-11-28 is Saturday; 2026-11-29 is Sunday
        self.assertFalse(path_plugin.in_commute_window(ny(2026, 11, 23, 6, 59), TZ_NY, pcfg))
        self.assertEqual(path_plugin.active_commute_direction(ny(2026, 11, 23, 7, 0), TZ_NY, pcfg), "to_ny")
        self.assertEqual(path_plugin.active_commute_direction(ny(2026, 11, 23, 8, 45), TZ_NY, pcfg), "to_ny")
        self.assertEqual(path_plugin.active_commute_direction(ny(2026, 11, 23, 10, 30), TZ_NY, pcfg), "to_ny")
        self.assertFalse(path_plugin.in_commute_window(ny(2026, 11, 23, 10, 31), TZ_NY, pcfg))
        self.assertFalse(path_plugin.in_commute_window(ny(2026, 11, 27, 16, 59), TZ_NY, pcfg))
        self.assertEqual(path_plugin.active_commute_direction(ny(2026, 11, 27, 17, 0), TZ_NY, pcfg), "to_nj")
        self.assertEqual(path_plugin.active_commute_direction(ny(2026, 11, 27, 18, 30), TZ_NY, pcfg), "to_nj")
        self.assertFalse(path_plugin.in_commute_window(ny(2026, 11, 27, 18, 31), TZ_NY, pcfg))
        self.assertFalse(path_plugin.in_commute_window(ny(2026, 11, 28, 8, 0), TZ_NY, pcfg))
        self.assertFalse(path_plugin.in_commute_window(ny(2026, 11, 29, 17, 30), TZ_NY, pcfg))

        # Omitted direction defaults to "both"; overlapping opposite windows merge to "both"
        plain_cfg = {**pcfg, "windows": ["07:00-10:30"]}
        self.assertEqual(path_plugin.active_commute_direction(ny(2026, 11, 23, 8, 0), TZ_NY, plain_cfg), "both")
        overlap_cfg = {**pcfg, "windows": ["07:00-10:30 to_ny", "08:00-09:00 to_nj"]}
        self.assertEqual(path_plugin.active_commute_direction(ny(2026, 11, 23, 7, 30), TZ_NY, overlap_cfg), "to_ny")
        self.assertEqual(path_plugin.active_commute_direction(ny(2026, 11, 23, 8, 30), TZ_NY, overlap_cfg), "both")

    def test_us_federal_holidays_exclusion(self):
        pcfg = path_plugin.PLUGIN.defaults
        pcfg_no_excl = {**pcfg, "exclude_holidays": False}
        ny = lambda y, mo, d: datetime.datetime(y, mo, d, 8, 15, tzinfo=TZ_NY).timestamp()
        # Representative fixed, floating, observed Fri/Mon, and cross-year observed Dec 31
        for y, mo, d in ((2026, 1, 1), (2026, 7, 3), (2026, 11, 26), (2027, 7, 5), (2027, 12, 31)):
            self.assertFalse(path_plugin.in_commute_window(ny(y, mo, d), TZ_NY, pcfg), f"{y}-{mo}-{d}")
            self.assertTrue(path_plugin.in_commute_window(ny(y, mo, d), TZ_NY, pcfg_no_excl), f"{y}-{mo}-{d}")
        self.assertTrue(path_plugin.in_commute_window(ny(2026, 11, 27), TZ_NY, pcfg))  # Black Friday is a workday

    def test_incidents_remembered_per_direction(self):
        """The drafter may decline an NJ-bound incident in the morning; the evening commute still hears of it."""
        pcfg = dict(path_plugin.PLUGIN.defaults)
        t = datetime.datetime(2026, 11, 24, 8, 15, tzinfo=TZ_NY)
        raw = [_alert(301, 1, t, "PATHAlert", "08:15 AM: NWK-bound NWK-WTC trains suspended due to signal issue.")]
        evs, st, _ = path_plugin.evaluate_path_alerts("c", raw, pcfg, {}, t.timestamp(), direction="to_ny")
        self.assertEqual([e["payload"]["direction"] for e in evs], ["to_ny"])
        evs, st, _ = path_plugin.evaluate_path_alerts("c", raw, pcfg, st, t.timestamp() + 180, direction="to_ny")
        self.assertEqual(evs, [])  # same direction: asked once
        evs, _, _ = path_plugin.evaluate_path_alerts("c", raw, pcfg, st, t.timestamp() + 360, direction="to_nj")
        self.assertEqual(len(evs), 1)
        self.assertTrue(evs[0]["dedup_key"].endswith(":to_nj"))

    def test_origin_stations_pick_the_lines(self):
        self.assertEqual(path_plugin.normalize_station("grove st"), "GRV")
        self.assertEqual(path_plugin.normalize_station("Pavonia/Newport"), "NPT")
        self.assertEqual(path_plugin.normalize_station("Times Square"), "")
        pcfg = {**path_plugin.PLUGIN.defaults, "stations": ["Grove Street", "Newport"]}
        self.assertEqual(path_plugin.watched_lines(pcfg), ["NWK-WTC", "JSQ-33", "HOB-WTC"])
        self.assertEqual(path_plugin.watched_lines({**pcfg, "lines": ["JSQ-33", "HOB-33"]}), ["JSQ-33"])
        self.assertEqual(path_plugin.watched_lines(path_plugin.PLUGIN.defaults), [])  # all lines

        t = datetime.datetime(2026, 11, 24, 8, 15, tzinfo=TZ_NY)
        hob33 = [_alert(401, 1, t, "PATHAlert", "08:15 AM: HOB-33 suspended due to mechanical problem at Hoboken.")]
        nwk = [_alert(402, 2, t, "PATHAlert", "08:15 AM: NWK-WTC experiencing significant delays due to a signal problem.")]
        evs, _, snap = path_plugin.evaluate_path_alerts("jc", hob33, pcfg, {}, t.timestamp(), direction="to_ny")
        self.assertEqual((evs, snap["status"]), ([], "normal"))  # HOB-33 does not stop at Grove St or Newport
        evs, _, _ = path_plugin.evaluate_path_alerts("jc", nwk, pcfg, {}, t.timestamp(), direction="to_ny")
        self.assertEqual(len(evs), 1)

    def test_lines_named_as_running_are_not_affected(self):
        ex = path_plugin.extract_lines
        self.assertEqual(ex("08:15 AM: HOB-33 suspended. NWK-WTC, JSQ-33, HOB-WTC running."), ["HOB-33"])
        self.assertEqual(ex("HOB-33 delayed. NWK-WTC and JSQ-33 operating normally."), ["HOB-33"])
        self.assertEqual(ex("HOB-33 suspended. JSQ-33 service is running."), ["HOB-33"])
        self.assertEqual(ex("NWK-WTC operating with delays."), ["NWK-WTC"])  # "with delays" is not "running"
        self.assertEqual(ex("NWK-WTC running."), ["NWK-WTC"])  # names nothing else: keep what it names
        pcfg = {**path_plugin.PLUGIN.defaults, "stations": ["Grove Street", "Newport"]}
        t = datetime.datetime(2026, 11, 24, 8, 15, tzinfo=TZ_NY)
        raw = [_alert(601, 1, t, "PATHAlert", "08:15 AM: HOB-33 suspended. NWK-WTC, JSQ-33, HOB-WTC running.")]
        evs, _, snap = path_plugin.evaluate_path_alerts("jc", raw, pcfg, {}, t.timestamp(), direction="to_ny")
        self.assertEqual((evs, snap["status"]), ([], "normal"))

    def test_all_clear_after_an_incident_it_asked_about(self):
        pcfg = dict(path_plugin.PLUGIN.defaults)
        t = datetime.datetime(2026, 11, 24, 8, 5, tzinfo=TZ_NY)
        down = [_alert(200, 1, t, "PATHAlert", "08:05 AM: NWK-WTC suspended due to signal problem.")]
        _, st, _ = path_plugin.evaluate_path_alerts("c", down, pcfg, {}, t.timestamp(), direction="to_ny")
        t2 = t + datetime.timedelta(minutes=30)
        for state in ("Open", "Closed"):
            up = down + [_alert(200, 2, t2, "PATHAlert Final Update - NWK-WTC Resuming Normal Service",
                                "08:35 AM: NWK-WTC resuming normal service.", state=state)]
            evs, st2, snap = path_plugin.evaluate_path_alerts("c", up, pcfg, st, t2.timestamp(), direction="to_ny")
            self.assertEqual([e["dedup_key"] for e in evs], ["path:ebid:200:resolved:to_ny"], state)
            self.assertIn("path:ebid:200:suspended:to_ny", evs[0]["payload"]["resolves"])
            self.assertEqual(evs[0]["payload"]["severity_zh"],
                             "已恢复（官方已关闭该警报）" if state == "Closed" else "已恢复（官方恢复通知）")
            self.assertEqual(snap["status"], "normal")
            evs, _, _ = path_plugin.evaluate_path_alerts("c", up, pcfg, st2, t2.timestamp() + 180, direction="to_ny")
            self.assertEqual(evs, [], state)  # once
        # nothing asked in the evening direction, or never asked at all: no all-clear
        evs, _, _ = path_plugin.evaluate_path_alerts("c", up, pcfg, st, t2.timestamp(), direction="to_nj")
        self.assertEqual(evs, [])
        evs, _, _ = path_plugin.evaluate_path_alerts("c", up, pcfg, {}, t2.timestamp(), direction="to_ny")
        self.assertEqual(evs, [])

    def test_scheduler_all_clear_only_for_what_was_sent(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                chat = "ny_commute@chatroom"
                cfg = {
                    "reply": {"stop_file": os.path.join(d, "STOP")},
                    "llm": {"system_prompt": "sys", "web_search": False},
                    "proactive": {"timezone": "America/New_York", "quiet_hours": ["23:00", "06:00"]},
                    "plugins": {"path": dict(path_plugin.PLUGIN.defaults)},
                    "chat_profiles": {chat: {"proactive": True, "timezone": "America/New_York", "plugins": {"path": True}}},
                }
                sent, prompts = [], []
                sched = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (sent.append(t), "sent")[1],
                                           is_chat_on=lambda c: True)

                def fake_gen(lcfg, instructions, user_text, **kw):
                    prompts.append(instructions)
                    if "NWK-bound" in user_text:
                        return ""  # declined: only the other direction
                    return "PATH 已恢复正常。" if "恢复通知" in instructions else "PATH 停运了。"

                t1 = datetime.datetime(2026, 11, 24, 8, 5, tzinfo=TZ_NY)
                down = [_alert(301, 1, t1, "PATHAlert", "08:05 AM: JSQ-33 suspended due to signal problem."),
                        _alert(302, 1, t1, "PATHAlert", "08:05 AM: NWK-bound NWK-WTC trains suspended.")]
                with patch("wxbot.features.path.fetch_path_alerts", return_value=down), \
                     patch("wxbot.app.scheduler.prompts.generate", side_effect=fake_gen):
                    sched.tick_watchers(t1.timestamp())
                self.assertEqual(sent, ["PATH 停运了。"])

                t2 = t1 + datetime.timedelta(minutes=30)
                up = down + [_alert(301, 2, t2, "PATHAlert", "08:35 AM: JSQ-33 resuming normal service.", state="Closed"),
                             _alert(302, 2, t2, "PATHAlert", "08:35 AM: NWK-WTC resuming normal service.", state="Closed")]
                n = len(prompts)
                with patch("wxbot.features.path.fetch_path_alerts", return_value=up), \
                     patch("wxbot.app.scheduler.prompts.generate", side_effect=fake_gen):
                    sched.tick_watchers(t2.timestamp())
                self.assertEqual(sent, ["PATH 停运了。", "PATH 已恢复正常。"])
                self.assertEqual(len(prompts), n + 1)  # no all-clear drafted for the declined one
            finally:
                st.db.close()

    def test_window_label(self):
        self.assertEqual(path_plugin.window_label("07:00 - 10:30 to_ny"), "07:00-10:30 去曼哈顿")
        self.assertEqual(path_plugin.window_label("7:00-10:30"), "07:00-10:30 双向")

    def test_classification_real_panynj_messages(self):
        t = datetime.datetime(2026, 11, 24, 8, 15, tzinfo=TZ_NY)
        cases = [
            # Ignored / normal (rank 0)
            (_alert(1, 10, t, "JSQ elevator out of service",
                    "08:15 AM: PATH Journal Square elevator between mezzanine and tracks is out of service.",
                    template="PATH Elevator - Journal Square JSQ - ToNY"), "normal", 0),
            (_alert(2, 11, t, "Hoboken Elevators Severe Storm Shutdown",
                    "08:00 AM: Elevators at HOB & EX PL closed due to severe weather. HBLR will cross-honor riders who need elevator service.",
                    template="PATH Elevator - Hoboken HOB"), "normal", 0),
            (_alert(3, 12, t, "Friday Daytime Service",
                    "Friday Daytime Schedule: NWK-WTC 10min; JSQ-33 10min.",
                    template="PATH - Planned Service Advisory"), "normal", 0),
            (_alert(4, 13, t, "Overnight trains subject to delays of up to 10 minutes",
                    "12:00 AM: Overnight trains may leave up to 10 minutes late for construction.",
                    template="PATH - Overnight Service Advisory"), "normal", 0),
            (_alert(5, 14, t, "PATHAlert Final Update - NWK-WTC Resuming Normal Service",
                    "08:15 AM: NWK-WTC resuming normal service. We apologize for the inconvenience."), "normal", 0),
            (_alert(6, 15, t, "PATHAlert: Track Condition",
                    "08:10 AM: HOB-WTC, HOB-33 suspended.", state="Closed"), "normal", 0),
            # Minor delays (rank 1 -> silent by default!)
            (_alert(7, 16, t, "PATHAlert - NWK-WTC Delayed",
                    "08:15 AM: NWK-WTC delayed. Allow extra travel time.", template="PATH - General Delays"), "minor_delay", 1),
            (_alert(8, 17, t, "PATHAlert Update: Track Condition",
                    "08:15 AM: HOB-33 resuming with delays. Crews have corrected the track condition."), "minor_delay", 1),
            (_alert(9, 18, t, "PATHAlert - Delays",
                    "08:15 AM: JSQ-33 experiencing delays of up to 10 minutes due to signal issue."), "minor_delay", 1),
            # Significant delays (rank 2 -> NOTIFY!)
            (_alert(10, 19, t, "PATHAlert: Signal Problem",
                    "08:15 AM: NWK-WTC experiencing significant delays due to a signal problem at JSQ."), "significant_delay", 2),
            (_alert(11, 20, t, "PATHAlert: Switch Problem",
                    "08:15 AM: JSQ-33 delays of 25-30 minutes due to a switch problem near Newport."), "significant_delay", 2),
            (_alert(12, 21, t, "PATHAlert: Police Activity",
                    "08:15 AM: JSQ-33 trains are bypassing Grove St due to police activity."), "significant_delay", 2),
            (_alert(13, 22, t, "PATHAlert: Mechanical Problem",
                    "08:15 AM: NWK-WTC delayed. NJT Rail is cross-honoring PATH riders at Newark and NY Penn."), "significant_delay", 2),
            # Suspended / severe (rank 3 -> NOTIFY!)
            (_alert(14, 23, t, "PATHAlert Update: Track Condition",
                    "08:15 AM: HOB-WTC, HOB-33 suspended. Maintenance crew investigating a track condition at HOB."), "suspended", 3),
            (_alert(15, 24, t, "PATHAlert: Emergency",
                    "08:15 AM: Exchange Place station evacuated due to smoke condition; trains are halted."), "suspended", 3),
        ]
        for raw, want_sev, want_rank in cases:
            inc = path_plugin.normalize_incidents([raw])[0]
            sev, rank, _ = path_plugin.classify_incident(inc)
            self.assertEqual((sev, rank), (want_sev, want_rank), raw["SentMessage"])

    def test_incident_grouping_escalation_dedup_and_line_filter(self):
        pcfg = dict(path_plugin.PLUGIN.defaults)
        t0 = datetime.datetime(2026, 11, 24, 8, 0, tzinfo=TZ_NY)
        chat = "commute@chatroom"

        # 1) Plain minor delay -> silent
        raw1 = [_alert(9001, 100, t0, "PATHAlert: Track Condition", "08:00 AM: NWK-WTC delayed. Crew checking track.")]
        evs, st, snap = path_plugin.evaluate_path_alerts(chat, raw1, pcfg, {}, t0.timestamp())
        self.assertEqual(evs, [])
        self.assertEqual(snap["status"], "minor_delay")

        # 2) Same ebid escalates to significant_delay -> notifies once
        t1 = t0 + datetime.timedelta(minutes=5)
        raw2 = raw1 + [_alert(9001, 101, t1, "PATHAlert Update", "08:05 AM: NWK-WTC experiencing significant delays.")]
        evs, st, snap = path_plugin.evaluate_path_alerts(chat, raw2, pcfg, st, t1.timestamp())
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["dedup_key"], "path:ebid:9001:significant_delay:both")
        self.assertEqual(evs[0]["payload"]["lines"], ["NWK-WTC"])
        self.assertEqual(evs[0]["payload"]["update_count"], 2)

        # 3) A new update at the same severity is offered again under the same dedup key (the scheduler drops it
        #    since step 2 went out); polls without a new update stay silent
        t2 = t0 + datetime.timedelta(minutes=12)
        raw3 = raw2 + [_alert(9001, 102, t2, "PATHAlert Update", "08:12 AM: NWK-WTC continues with significant delays.")]
        evs, st, _ = path_plugin.evaluate_path_alerts(chat, raw3, pcfg, st, t2.timestamp())
        self.assertEqual([e["dedup_key"] for e in evs], ["path:ebid:9001:significant_delay:both"])
        evs, st, _ = path_plugin.evaluate_path_alerts(chat, raw3, pcfg, st, t2.timestamp() + 180)
        self.assertEqual(evs, [])

        # 4) Same ebid escalates to suspended -> notifies escalation!
        t3 = t0 + datetime.timedelta(minutes=20)
        raw4 = raw3 + [_alert(9001, 103, t3, "PATHAlert Update", "08:20 AM: NWK-WTC suspended. NJT Rail cross-honoring.")]
        evs, st, _ = path_plugin.evaluate_path_alerts(chat, raw4, pcfg, st, t3.timestamp())
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["dedup_key"], "path:ebid:9001:suspended:both")
        self.assertEqual(evs[0]["payload"]["escalated_from"], "significant_delay")

        # 5) Downgrade back to significant_delay -> silent (no redundant downgrade spam)
        t4 = t0 + datetime.timedelta(minutes=30)
        raw5 = raw4 + [_alert(9001, 104, t4, "PATHAlert Update", "08:30 AM: NWK-WTC resuming with significant delays.")]
        evs, st, _ = path_plugin.evaluate_path_alerts(chat, raw5, pcfg, st, t4.timestamp())
        self.assertEqual(evs, [])

        # 6) Line filtering: chat watching only NWK-WTC ignores HOB-33 suspension, catches system-wide suspension
        filtered_cfg = {**pcfg, "lines": ["NWK-WTC"]}
        raw_hob = [_alert(9002, 200, t4, "PATHAlert", "08:30 AM: HOB-33 suspended due to power loss.")]
        evs, _, snap = path_plugin.evaluate_path_alerts(chat, raw_hob, filtered_cfg, {}, t4.timestamp())
        self.assertEqual(evs, [])
        self.assertEqual((snap["status"], snap["active_alerts"]), ("normal", []))  # no HOB-33 card under 正常运行

        raw_sys = [_alert(9003, 201, t4, "PATHAlert", "08:30 AM: All PATH service temporarily suspended system-wide.")]
        evs, _, _ = path_plugin.evaluate_path_alerts(chat, raw_sys, filtered_cfg, {}, t4.timestamp())
        self.assertEqual(len(evs), 1)

    def test_scheduler_commute_hours_only_and_bypasses_global_min_gap(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                chat_commute = "ny_commute@chatroom"
                chat_other = "family_cn@chatroom"
                cfg = {
                    "reply": {"stop_file": os.path.join(d, "STOP")},
                    "llm": {"system_prompt": "sys", "web_search": False},
                    "proactive": {"timezone": "America/New_York", "quiet_hours": ["23:00", "06:00"], "min_gap_minutes": 30},
                    "plugins": {"path": dict(path_plugin.PLUGIN.defaults)},
                    "chat_profiles": {
                        chat_commute: {"proactive": True, "timezone": "America/New_York", "plugins": {"path": True}},
                        chat_other: {"proactive": True, "timezone": "Asia/Shanghai", "plugins": {"weather": False}},
                    },
                }
                sent = []
                sched = ProactiveScheduler(cfg, st, None, lambda c, t, **kw: (sent.append((c, kw.get("source"), t)), "sent")[1],
                                           is_chat_on=lambda c: True)

                # Outside commute hours (Tue 14:00 NY): zero HTTP fetches!
                t_off = datetime.datetime(2026, 11, 24, 14, 0, tzinfo=TZ_NY)
                with patch("wxbot.features.path.fetch_path_alerts") as mock_fetch:
                    sched.tick_watchers(t_off.timestamp())
                    mock_fetch.assert_not_called()

                # US federal holiday (Thanksgiving Thu 2026-11-26 08:15 NY): zero HTTP fetches when exclude_holidays=True!
                t_hol = datetime.datetime(2026, 11, 26, 8, 15, tzinfo=TZ_NY)
                with patch("wxbot.features.path.fetch_path_alerts") as mock_fetch:
                    sched.tick_watchers(t_hol.timestamp())
                    mock_fetch.assert_not_called()

                # The drafter is told the watched direction and declines incidents that only affect the other one
                seen_prompts = []
                def fake_gen(lcfg, instructions, user_text, **kw):
                    seen_prompts.append((instructions, user_text))
                    if ("去曼哈顿" in user_text and "NWK-bound" in user_text) or ("回新泽西" in user_text and "WTC-bound" in user_text):
                        return ""  # prompts.generate's "" = [不回]
                    return "PATH NWK-WTC 和 JSQ-33 线因信号故障停运，NJT 火车目前支持互认车票。"

                # Inside morning commute hours (Tue 08:15 NY -> to_ny): an NJ-bound-only alert is declined
                t_on = datetime.datetime(2026, 11, 24, 8, 15, tzinfo=TZ_NY)
                raw_nj_only = [_alert(7776, 500, t_on, "PATHAlert: Signal Failure",
                                      "08:15 AM: NWK-bound NWK-WTC trains suspended due to signal failure.")]
                with patch("wxbot.features.path.fetch_path_alerts", return_value=raw_nj_only), \
                     patch("wxbot.app.scheduler.prompts.generate", side_effect=fake_gen):
                    sched.tick_watchers(t_on.timestamp())
                self.assertEqual(sent, [])
                self.assertIn("只关心去曼哈顿方向", seen_prompts[0][0])
                self.assertIn("当前监控方向：去曼哈顿", seen_prompts[0][1])

                # Right after a weather push 5 min ago, bidirectional / NY-bound PATH suspension MUST go out!
                t_on2 = t_on + datetime.timedelta(minutes=4)
                st.log_proactive(chat_commute, "weather", "rain", "sent", "快下雨了", at=t_on2.timestamp() - 300)
                raw = [_alert(7777, 501, t_on2, "PATHAlert: Signal Failure",
                              "08:19 AM: NWK-WTC, JSQ-33 suspended due to signal failure at Journal Square. NJT Rail cross-honoring.")]
                with patch("wxbot.features.path.fetch_path_alerts", return_value=raw), \
                     patch("wxbot.app.scheduler.prompts.generate", side_effect=fake_gen):
                    sched.tick_watchers(t_on2.timestamp())
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0][0], chat_commute)
                self.assertEqual(sent[0][1], "path")
                self.assertIn("停运", sent[0][2])

                # Updates 4 min later: the sent incident is not said again (no LLM call); the declined NJ-bound
                # one now runs in both directions, so the drafter is asked again and it goes out
                t_upd = t_on2 + datetime.timedelta(minutes=4)
                raw_upd = raw_nj_only + raw + [
                    _alert(7776, 510, t_upd, "PATHAlert Update", "08:23 AM: NWK-WTC suspended in both directions."),
                    _alert(7777, 511, t_upd, "PATHAlert Update", "08:23 AM: NWK-WTC, JSQ-33 still suspended."),
                ]
                n_prompts = len(seen_prompts)
                with patch("wxbot.features.path.fetch_path_alerts", return_value=raw_upd), \
                     patch("wxbot.app.scheduler.prompts.generate", side_effect=fake_gen):
                    sched.tick_watchers(t_upd.timestamp())
                self.assertEqual(len(seen_prompts), n_prompts + 1)
                self.assertIn("both directions", seen_prompts[-1][1])
                self.assertEqual(len(sent), 2)

                # Evening commute window (Tue 17:30 NY -> to_nj): NY-bound-only ignored, NJ-bound goes out!
                t_eve = datetime.datetime(2026, 11, 24, 17, 30, tzinfo=TZ_NY)
                raw_eve = [
                    _alert(7778, 502, t_eve, "PATHAlert", "05:30 PM: WTC-bound NWK-WTC trains suspended."),
                    _alert(7779, 503, t_eve, "PATHAlert", "05:30 PM: JSQ-bound JSQ-33 trains suspended at 33 St."),
                ]
                with patch("wxbot.features.path.fetch_path_alerts", return_value=raw_eve), \
                     patch("wxbot.app.scheduler.prompts.generate", side_effect=fake_gen):
                    sched.tick_watchers(t_eve.timestamp())
                self.assertEqual(len(sent), 3)  # only the JSQ-bound one
                self.assertIn("当前监控方向：回新泽西", seen_prompts[-1][1])
            finally:
                st.db.close()

    def test_path_config_validation_rejects_bad_values(self):
        base = {"plugins": {"path": dict(path_plugin.PLUGIN.defaults)}}
        config.validate_config(base)
        config.validate_config({"plugins": {"path": {
            "windows": ["07:00-10:30 to_ny", "17:00-18:30 to_nj", "12:00-13:00"],
            "exclude_holidays": False,
            "stations": ["Grove Street", "Newport"],
        }}})
        for bad in (
            {"windows": ["10:30-07:00"]},
            {"windows": ["25:00-26:00"]},
            {"windows": ["07:00-10:30 to_mars"]},
            {"windows": ["07:00-10:30 去曼哈顿"]},
            {"lines": ["HOB-33"], "stations": ["Newark"]},  # no common line: nothing would be watched
            {"exclude_holidays": "yes"},
            {"exclude_holidays": 1},
            {"weekdays": [0, 1]},
            {"weekdays": [True]},
            {"stations": ["Times Square"]},
            {"lines": ["MTA-A"]},
            {"min_severity": "catastrophic"},
            {"timezone": "Mars/Phobos"},
            {"lookback_hours": 48},
        ):
            with self.assertRaises(ValueError, msg=str(bad)):
                config.validate_config({"plugins": {"path": bad}})
        # a chat's own `lines` is checked against the global `stations` it inherits
        with self.assertRaisesRegex(ValueError, "没有共同线路"):
            config.validate_config({"plugins": {"path": {"stations": ["Grove Street", "Newport"]}},
                                    "chat_profiles": {"g@chatroom": {"plugins": {"path": {"lines": ["HOB-33"]}}}}})


class TestPluginPanelAndHotReload(unittest.TestCase):
    """Per-chat plugin add / toggle / configure / remove / dry-run test via /agent API & UI."""

    def tearDown(self):
        close_panel_store()

    def _setup(self, d):
        base_p = os.path.join(d, "config.toml")
        local_p = os.path.join(d, "config.local.toml")
        dbp = os.path.join(d, "bot.db")
        with open(os.path.join(ROOT, "config.toml"), encoding="utf-8") as f:
            base_toml = f.read()
        with open(base_p, "w", encoding="utf-8") as f:
            f.write(base_toml)
        local_toml = """# Personal config
mention = ["commute@chatroom", "family@chatroom"]

[chat_profiles."commute@chatroom"]   # Commuters
memory = true
proactive = false
timezone = "America/New_York"

[chat_profiles."family@chatroom"]   # Family
memory = true
proactive = true
timezone = "Asia/Shanghai"

[chat_profiles."family@chatroom".plugins]
weather = true
market = { enabled = true, max_per_day = 5 }
"""
        with open(local_p, "w", encoding="utf-8") as f:
            f.write(local_toml)
        st = Store(dbp)
        st.set_state(PROFILE_IDS_KEY, {"commute@chatroom": ["commute@chatroom"], "family@chatroom": ["family@chatroom"]})
        st.set_state("chat_names", {"commute@chatroom": "通勤群", "family@chatroom": "亲友群"})
        st.db.close()
        return base_p, local_p, dbp

    def test_add_configure_toggle_remove_plugins_per_chat(self):
        with tempfile.TemporaryDirectory() as d:
            base_p, local_p, dbp = self._setup(d)
            known = {
                "commute@chatroom": {"chat": "commute@chatroom", "name": "通勤群", "is_group": True, "on": True},
                "family@chatroom": {"chat": "family@chatroom", "name": "亲友群", "is_group": True, "on": True},
            }
            cfg0 = config.load_config(base_p)
            with patch("panel.api.shared.chat_name_map", return_value=known):
                # Initial state: commute has no plugins attached; family has weather+market
                self.assertEqual(list(chats_api.get_chat_detail("commute@chatroom", cfg=cfg0, db_path=dbp)["plugins"]), [])
                self.assertEqual(list(chats_api.get_chat_detail("family@chatroom", cfg=cfg0, db_path=dbp)["plugins"]),
                                 ["weather", "market"])

                # 1) Add PATH plugin to commute@chatroom (with enable_proactive=True)
                r_add = config_api.mutate_chat_plugin({
                    "action": "add", "chat": "commute@chatroom", "plugin": "path", "enable_proactive": True,
                }, root=d, db_path=dbp)
                self.assertTrue(r_add["ok"] and r_add["detail"]["proactive_enabled"])
                self.assertEqual(list(r_add["detail"]["plugins"]), ["path"])
                cfg1 = config.load_config(base_p)
                profs1 = config.resolve_chat_profiles(cfg1)
                self.assertTrue(features.chat_plugin_cfg(cfg1, "commute@chatroom", "path", resolved=profs1)["enabled"])
                self.assertFalse(features.chat_plugin_cfg(cfg1, "family@chatroom", "path", resolved=profs1)["enabled"])

                # 2) Edit per-chat PATH parameters via save_chat_config
                r_upd = config_api.save_chat_config({
                    "chat": "commute@chatroom",
                    "updates": {
                        "plugins.path.windows": ["07:30-10:00 to_ny", "17:00-19:00 to_nj"],
                        "plugins.path.weekdays": [1, 2, 3, 4],
                        "plugins.path.exclude_holidays": False,
                        "plugins.path.stations": ["Grove Street", "Newport"],
                        "plugins.path.lines": ["NWK-WTC", "JSQ-33"],
                    },
                }, root=d, db_path=dbp)
                self.assertTrue(r_upd["ok"])
                cfg2 = config.load_config(base_p)
                p_eff = features.chat_plugin_cfg(cfg2, "commute@chatroom", "path", resolved=config.resolve_chat_profiles(cfg2))
                self.assertEqual((p_eff["windows"], p_eff["weekdays"], p_eff["exclude_holidays"],
                                  p_eff["stations"], p_eff["lines"]), (
                    ["07:30-10:00 to_ny", "17:00-19:00 to_nj"], [1, 2, 3, 4], False,
                    ["Grove Street", "Newport"], ["NWK-WTC", "JSQ-33"]))

                # 3) Pause (toggle false) keeps custom params & keeps plugin attached
                r_tog = config_api.mutate_chat_plugin({
                    "action": "toggle", "chat": "commute@chatroom", "plugin": "path", "enabled": False,
                }, root=d, db_path=dbp)
                self.assertTrue(r_tog["ok"] and not r_tog["detail"]["plugins"]["path"]["enabled"])
                disk = tomllib.loads(open(local_p, encoding="utf-8").read())
                self.assertEqual(disk["chat_profiles"]["commute@chatroom"]["plugins"]["path"]["lines"], ["NWK-WTC", "JSQ-33"])
                self.assertIn("# Personal config", open(local_p, encoding="utf-8").read())

                # 4) Remove PATH plugin from commute@chatroom
                r_rm = config_api.mutate_chat_plugin({
                    "action": "remove", "chat": "commute@chatroom", "plugin": "path",
                }, root=d, db_path=dbp)
                self.assertTrue(r_rm["ok"] and list(r_rm["detail"]["plugins"]) == [])
                self.assertNotIn("plugins", tomllib.loads(open(local_p, encoding="utf-8").read())["chat_profiles"]["commute@chatroom"])

                # 5) Removing a plain `weather = true` leaves the other plugins
                r_rm_leg = config_api.mutate_chat_plugin({
                    "action": "remove", "chat": "family@chatroom", "plugin": "weather",
                }, root=d, db_path=dbp)
                self.assertEqual(list(r_rm_leg["detail"]["plugins"]), ["market"])
                self.assertNotIn("weather", tomllib.loads(open(local_p, encoding="utf-8").read())["chat_profiles"]["family@chatroom"]["plugins"])

                # 6) Dry-run test_plugin for PATH works anytime (even outside commute hours)
                t_wknd = datetime.datetime(2026, 11, 28, 12, 0, tzinfo=TZ_NY)
                raw = [_alert(888, 99, t_wknd, "PATHAlert", "12:00 PM: HOB-WTC suspended due to signal issue.")]
                with patch("wxbot.features.path.fetch_path_alerts", return_value=raw), \
                     patch("wxbot.features.path.time.time", return_value=t_wknd.timestamp()):
                    tres = plugins_api.test_plugin("commute@chatroom", "path", cfg=config.load_config(base_p), db_path=dbp)
                self.assertEqual((tres["ok"], tres["in_window"], len(tres["matched_events"])), (True, False, 1))

    def test_chat_config_and_plugin_views_render(self):
        """A chat's 配置 and 插件 tabs in node: every field is a settings row with a known editor, switches for
        booleans, the chat's own values marked."""
        with tempfile.TemporaryDirectory() as d:
            base_p, local_p, dbp = self._setup(d)
            with open(local_p, "a", encoding="utf-8") as f:
                f.write("news = true\n")
            known = {"family@chatroom": {"chat": "family@chatroom", "name": "亲友群", "is_group": True, "on": True}}
            with patch("panel.api.shared.chat_name_map", return_value=known):
                detail = chats_api.get_chat_detail("family@chatroom", cfg=config.load_config(base_p), db_path=dbp)
                cfg = config_api.config_view(root=d, db_path=dbp)
        run_ui_js(self, f"""
state.config = {json.dumps(cfg, ensure_ascii=False)};
state.detail = {json.dumps(detail, ensure_ascii=False)};
state.sel = state.detail.chat;
const row = (html, path) => (html.match(new RegExp(`<div class="set-row [^"]*" data-scope="chat" data-path="${{path}}"`)) || [""])[0];
const viewPlugins = d => viewPluginCatalog(d) + Object.keys(d.plugins).map(p => viewPluginPage(d, p)).join("");
for (const [name, html] of [["配置", viewChatConfig(state.detail, state.config)], ["插件", viewPlugins(state.detail)]]) {{
  must(!/undefined|NaN/.test(html), name + ": undefined in the view");
  for (const [, t] of html.matchAll(/data-type="([a-z_]+)"/g)) must(EDITORS[t], name + ": no editor for " + t);
}}
const conf = viewChatConfig(state.detail, state.config);
for (const secTitle of ["基本开关", "背景与称呼", "回复与模型", "群聊规则"])
  must(conf.includes(secTitle), "配置: missing section " + secTitle);
for (const p of ["memory", "proactive", "timezone", "quiet_hours", "members", "search_location", "stt_terms",
                 "group.auto", "summary.min_voices"])
  must(row(conf, p), "配置: no row for " + p);
must(!conf.includes("恢复默认"), "zero-callout: no inline 恢复默认");
must(conf.includes("默认（开启）") || conf.includes("默认（关闭）"), "inheritable bool uses 默认（…） pop-up");
must(conf.includes('data-sub="chat_model"') && conf.includes('data-sub="chat_prompt:system_prompt"'), "model and prompt drill-downs");
must(conf.includes("resetAllChatOverrides"), "page-bottom reset appears when chat has overrides");
state.sub = "chat_model";
const cm = viewChatConfig(state.detail, state.config);
must(cm.includes("模型来源") && !/undefined|NaN/.test(cm), "chat_model sub-page");
state.sub = "chat_prompt:system_prompt";
const cp = viewChatConfig(state.detail, state.config);
must(cp.includes('data-path="system_prompt"') && !/undefined|NaN/.test(cp), "chat_prompt sub-page");
state.sub = null;
must(!conf.includes('data-path="location"'), "the weather place is in the weather plugin, not 配置");
must(conf.includes("stopWatching(this)") && !conf.includes('data-path="watch_list"'), "停止监听 instead of the watch lists");
must(conf.includes('data-path="memory" data-type="bool"'), "memory is a switch");
must(row(conf, "timezone").includes(" ov"), "timezone is set by this chat");
must(!row(conf, "memory").includes(" ov"), "a chat-only switch has no default to differ from");
must(!row(conf, "group.auto").includes(" ov"), "group.auto is inherited");
must(conf.includes('onchange="toggleChatSwitch(this)"'), "运行开关 is a switch");
// A brand-new chat with empty profile: chatOnly switches stay bool, no resetAll button, every data-orig valid JSON
state.detail = {{ ...state.detail, profile: {{}} }};
const fresh = viewChatConfig(state.detail, state.config);
must(fresh.includes('data-path="memory" data-type="bool"') && fresh.includes('data-path="proactive" data-type="bool"'), "empty profile switches");
must(!fresh.includes("resetAllChatOverrides"), "empty profile has no overrides to reset");
for (const [, p, orig] of fresh.matchAll(/data-path="([^"]+)"[^>]*data-orig="([^"]*)"/g)) {{
  const raw = orig.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">");
  try {{ JSON.parse(raw); }} catch (e) {{ throw new Error(`empty profile ${{p}}: invalid data-orig=${{raw}}`); }}
}}
state.detail = {json.dumps(detail, ensure_ascii=False)};
const plug = viewPlugins(state.detail);
must(plug.includes("toggleChatPlugin('weather', this)") && plug.includes("toggleChatPlugin('market', this)"), "plugin switches");
must(row(plug, "plugins.market.max_per_day").includes(" ov") && !row(plug, "plugins.weather.morning").includes(" ov"), "own vs inherited");
for (const p of ["market.symbols", "news.topics", "news.rss_urls"])
  must(!plug.includes(`data-path="plugins.${{p}}"`), p + ": the table is the one list");
pluginPage(state.config.available_plugins.find(p => p.id === "news"));
must(_folds.get("plugins|news").body.includes('data-path="plugins.news.rss_urls"'), "the feeds every chat reads: 系统设定");
const cards = pluginPage(state.config.available_plugins.find(p => p.id === "news")).split('<section class="ios-sec">');
must(cards.some(x => x.includes("模型选择") && x.includes("plugins.news.judge_model") && x.includes("news_threshold") && !x.includes("max_per_day")),
  "its model and what it has to reach in a card of their own");
// a plugin's own model: 系统设定 only, picked as in 模型与密钥
must(!plug.includes("judge_model"), "no chat has a judge model of its own");
const newsMeta = state.config.available_plugins.find(p => p.id === "news").param_meta.judge_model;
const judge = (value, source) => settingRow("sys", "plugins.news.judge_model", {{ value, source, default: "" }}, newsMeta);
must(judge("", "default").includes('value="follow" selected') && judge("", "default").includes("跟随「发言判断（评分）」")
  && /model-pair"[^>]* hidden>/.test(judge("", "default")) && !/model-now" hidden/.test(judge("", "default")), "follows 发言判断: " + judge("", "default"));
const ownJudge = judge("openai/gpt-x", "local");
must(ownJudge.includes('value="custom" selected') && ownJudge.includes('data-type="model"') && ownJudge.includes('value="gpt-x"')
  && !/model-pair"[^>]* hidden>/.test(ownJudge) && /model-now" hidden/.test(ownJudge)
  && !ownJudge.includes('type="text" class="ios-inline-in f-val"'), "its own: a provider and a model: " + ownJudge);
// back to following: what was typed for a model of its own is dropped, or no redraw comes and a later save sends it
const el = o => ({{ dataset: {{}}, classList: {{ add() {{}}, remove() {{}} }}, closest: () => null, querySelector: () => null, ...o }});
const pair = el({{ matches: q => q.includes(".model-pair"), hidden: false, dataset: {{ dirty: "1", retry: "1", note: "填上模型 ID" }} }});
const ctl = el({{ closest: () => el({{ nextElementSibling: pair }}) }});
const [realQuery, realWrite] = [document.querySelector, writeConfig];
document.querySelector = () => el({{}}); writeConfig = () => Promise.reject(new Error("x")); toast = () => {{}};
switchModel(ctl, false, "sys", {{}}, () => {{}});
must(pair.dataset.dirty === "0" && !("retry" in pair.dataset) && pair.hidden, "left behind: " + JSON.stringify(pair.dataset));
document.querySelector = realQuery; writeConfig = realWrite;
must(watchWhoHtml({{ is_group: true, members: [] }}, {{ id: 1, params: {{ who: [] }} }}) === "", "nobody to tell and nobody to pick");
must(judge("openai/gpt-x", "local").includes("直接返回概率") && !modelPairHtml("sys", "models.reply.use", "openai/x", {{ needs: "generate" }}).includes("直接返回概率"), "模拟打分 is explained");
must(plug.includes('data-path="plugins.weather.morning" data-type="time"'), "HH:MM is a time picker");
must(plug.includes('data-path="plugins.weather.alert_min_severity" data-type="enum"'), "param_meta enum");
must(row(plug, "location") && plug.includes('data-type="geo"'), "the weather card has its place");
// the 插件 list: 添加插件 first, then each plugin; the first plugin opens unless another was picked
const ids = Object.keys(state.detail.plugins);
must(plugSel(state.detail) === ids[0], "opens the first plugin: " + plugSel(state.detail));
state.plugSel = {{ chat: state.detail.chat, id: ids[1] }};
must(plugSel(state.detail) === ids[1], "keeps the picked plugin");
state.plugSel = {{ chat: "other@chatroom", id: ids[1] }};
must(plugSel(state.detail) === ids[0], "a pick in another chat doesn't carry over");
state.plugSel = {{ chat: state.detail.chat, id: "gone" }};
must(plugSel(state.detail) === ids[0], "a removed plugin falls back to the first");
must(plugSel({{ ...state.detail, plugins: {{}} }}) === PLUG_ADD, "no plugins: 添加插件");
const nav = plugNavHtml(state.detail, ids[0]);
must(nav.indexOf("添加插件") < nav.indexOf(state.detail.plugins[ids[0]].name), "添加插件 comes first");
must(ids.every(id => nav.includes(`data-plug="${{id}}"`)), "a nav item per plugin");
must(viewPluginPage(state.detail, ids[0]).includes(`toggleChatPlugin('${{ids[0]}}', this)`), "the page is the plugin's card");
must(viewPluginPage(state.detail, ids[0]).includes(`goSub('plugins', 'plugin:${{ids[0]}}')`), "links to the plugin's global defaults");
must(!viewPluginCatalog(state.detail).includes(`addChatPlugin('${{ids[0]}}'`), "the catalog leaves out attached plugins");
state.plugSel = null;
const empty = settingRow("sys", "stt.url", {{ value: "http://127.0.0.1:9/t", source: "local", default: "" }});
must(empty.includes("clear-x") && empty.includes("resetPath") && empty.includes("恢复默认（空）"), "an override of an empty default can go back to it");
// Inheritable editor readers emit {{ __inherit: true }} when cleared or switched back to 默认
const mkF = (dataset, map) => ({{ dataset, querySelector: s => map[s] ?? null, querySelectorAll: s => map[s] ?? [] }});
must(EDITORS.bool.read(mkF({{ inheritable: "1" }}, {{ "select.f-val": {{ value: "" }} }})).__inherit === true, "tri-state bool inherit");
must(EDITORS.bool.read(mkF({{ inheritable: "1" }}, {{ "select.f-val": {{ value: "false" }} }})) === false, "tri-state bool false");
must(EDITORS.enum.read(mkF({{ inheritable: "1" }}, {{ ".f-val": {{ value: INHERIT }} }})).__inherit === true, "tri-state enum inherit");
must(EDITORS.enum.read(mkF({{ inheritable: "1" }}, {{ ".f-val": {{ value: "" }} }})) === "", "an enum's own empty value is a value, not 默认");
// a role's 推理强度: 默认（低） resets to what is underneath; 不指定 ("" = no effort sent) can be chosen and shows as itself
const eff = (value, source, def) => settingRow("sys", "models.vision.effort", {{ value, source, default: def }},
  {{ label: "推理强度", enum: EFFORT_LABELS }}, {{ inheritable: true }});
const sel = html => (html.match(/<option value="([^"]*)" selected>([^<]*)/) || [])[2];
must(sel(eff("low", "default", "low")) === "默认（低）", "inherited low");
must(eff("low", "default", "low").includes('<option value="" >不指定'), "不指定 is offered");
must(sel(eff("", "local", "low")) === "不指定", "own empty effort shows 不指定");
must(!eff("", "default", "").includes('<option value="" >不指定'), "no second 不指定 when 默认 already is it");
// 深度思考 set nowhere: the model decides (nothing is sent), it is not 关闭
const think = def => settingRow("sys", "models.vision.thinking", {{ value: false, source: "default", default: def }},
  {{ label: "深度思考", kind: "bool" }}, {{ inheritable: true }});
must(sel(think(null)) === "默认（由模型决定）" && sel(think(false)) === "默认（关闭）" && sel(think(true)) === "默认（开启）", "thinking defaults");
must(EDITORS.float.read(mkF({{ inheritable: "1" }}, {{ ".f-val": {{ value: "" }} }}), {{ label: "x" }}).__inherit === true, "empty float inherits");
must(EDITORS.str.read(mkF({{ inheritable: "1" }}, {{ ".f-val": {{ value: "  " }} }})).__inherit === true, "empty str inherits");
must(EDITORS.quiet_hours.read(mkF({{ inheritable: "1" }}, {{ ".qh-mode": {{ value: "" }} }})).__inherit === true, "tri-state quiet_hours inherit");
must(JSON.stringify(EDITORS.quiet_hours.read(mkF({{ inheritable: "1" }}, {{ ".qh-mode": {{ value: "off" }} }}))) === '["00:00","00:00"]', "tri-state quiet_hours off");
must(panelAttrs("p", true).endsWith("open"), "a panel starts open when asked");
openPanels.set("p", false);
must(!panelAttrs("p", true).endsWith("open"), "a panel the user closed stays closed");
let said = "";
toast = m => {{ said = m; }};
syncToast({{ bot_running: true, applied_live: true }}, "已添加插件");
must(said === "已添加插件（已生效）", said);
syncToast({{ bot_running: false, applied_live: false, reload_error: "", sync_pending: false }});
must(said === "已保存（机器人没在运行，启动后生效）", said);
said = "";
const live = {{ bot_running: true, bot_synced: true }};
saved("已保存", false);
must(headerStatusHtml(live).includes("just-saved") && headerStatusHtml(live).includes("已保存") && !said, "saved in header");
_saved.at = 0;
must(headerStatusHtml(live).includes("已生效") && !headerStatusHtml(live).includes("just-saved"), "then back to 已生效");
saved("已保存", false);
must(headerStatusHtml({{ ...live, bot_reload_error: "x" }}).includes("加载失败"), "reload error never covered");
(async () => {{
  const fld = {{ dataset: {{ scope: "sys", path: "x.y", type: "int", orig: "1" }}, classList: {{ add() {{}}, remove() {{}} }},
                closest: () => null, querySelector: s => s === ".f-val" ? {{ value: "5" }} : null, isConnected: true }};
  let dirtyThen = null;
  writeConfig = async () => ({{ config: state.config }});
  applyConfigResult = () => {{ dirtyThen = fld.dataset.dirty; }};
  await saveFields([fld]);
  must(dirtyThen === "0", "saveFields: dirty = " + dirtyThen);
}})().catch(e => {{ console.error(e); process.exit(1); }});
""")

    def test_http_plugin_routes(self):
        from functools import partial

        from fake_http import request

        from panel.server import Handler

        _invoke = partial(request, Handler)

        with tempfile.TemporaryDirectory() as d:
            base_p, _, dbp = self._setup(d)
            orig_mut = config_api.mutate_chat_plugin
            orig_test = plugins_api.test_plugin
            with patch("panel.api.shared.chat_name_map", return_value={}), \
                 patch.object(config_api, "mutate_chat_plugin", lambda r: orig_mut(r, root=d, db_path=dbp)), \
                 patch.object(plugins_api, "test_plugin", lambda c, p: orig_test(c, p, cfg=config.load_config(base_p), db_path=dbp)):
                code, raw, _ = _invoke("GET", "/api/agent/plugins")
                self.assertEqual((code, [p["id"] for p in json.loads(raw)["plugins"]][:4]),
                                 (200, ["weather", "market", "news", "path"]))

                body = json.dumps({"action": "add", "chat": "commute@chatroom", "plugin": "path"}).encode()
                code, raw, _ = _invoke("POST", "/api/agent/config/chat/plugin", body)
                self.assertEqual(code, 200)
                self.assertIn("path", json.loads(raw)["detail"]["plugins"])

                tbody = json.dumps({"chat": "commute@chatroom", "plugin": "path"}).encode()
                with patch("wxbot.features.path.fetch_path_alerts", return_value=[]):
                    code, raw, _ = _invoke("POST", "/api/agent/plugin/test", tbody)
                self.assertEqual((code, json.loads(raw)["plugin"]), (200, "path"))


if __name__ == "__main__":
    unittest.main()
