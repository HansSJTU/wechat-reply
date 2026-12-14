"""Unit tests for `[red_packet]`: config schema, per-chat inheritance, agent-wechat endpoints, delayed
grabbing / filtering / rate limits, pipeline integration, and `/agent` panel settings & sidebar."""
import datetime
import json
import os
import random
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fake_transport import fake_transport
from helpers import close_panel_store, run_ui_js, temp_store

from panel import chat_view
from panel.api import chats as chats_api
from panel.api import config as config_api
from panel.api import shared
from wxbot.app.pipeline import Pipeline
from wxbot.app.understand import understand
from wxbot.core import config
from wxbot.core.paths import ROOT
from wxbot.features import red_packet
from wxbot.transport import Unsupported
from wxbot.transport.agent_wechat import messages as aw_messages
from wxbot.transport.agent_wechat import send as aw_send
from wxbot.transport.agent_wechat.client import ApiError

TZ_SH = ZoneInfo("Asia/Shanghai")


class _FakeContacts:
    by_user = {}

    @staticmethod
    def name(u):
        return {"fam@chatroom": "一家人", "wxid_uncle": "大舅", "wxid_alice": "Alice"}.get(u, u)

    @staticmethod
    def member_name(chat, u):
        return {"wxid_uncle": "大舅（家族群大舅）"}.get(u, u)


class TestRedPacketConfig(unittest.TestCase):
    def test_defaults_and_per_chat_merging(self):
        base = config.load_config()
        self.assertFalse(base["red_packet"]["enabled"])
        self.assertFalse(base["red_packet"]["when_chat_off"])

        # Default off everywhere
        c0 = config.chat_red_packet_cfg(base, "fam@chatroom")
        self.assertFalse(c0["enabled"])
        self.assertEqual(c0["min_delay_seconds"], 1.5)
        self.assertEqual(c0["max_delay_seconds"], 6.0)
        self.assertEqual(c0["distribution"], "lognormal")
        self.assertFalse(red_packet.chat_active(base, "fam@chatroom", is_chat_on=True))

        # Global off, single group turned on via bool shorthand
        cfg1 = {**base, "chat_profiles": {"fam@chatroom": {"red_packet": True}}}
        config.validate_config(cfg1)
        self.assertTrue(config.chat_red_packet_cfg(cfg1, "fam@chatroom")["enabled"])
        self.assertFalse(config.chat_red_packet_cfg(cfg1, "other@chatroom")["enabled"])
        self.assertTrue(red_packet.chat_active(cfg1, "fam@chatroom", is_chat_on=True))
        # Paused chat respects when_chat_off
        self.assertFalse(red_packet.chat_active(cfg1, "fam@chatroom", is_chat_on=False))
        cfg_off_ok = {**base, "chat_profiles": {"fam@chatroom": {"red_packet": {"enabled": True, "when_chat_off": True}}}}
        self.assertTrue(red_packet.chat_active(cfg_off_ok, "fam@chatroom", is_chat_on=False))
        # Local transport never activates red_packet
        self.assertFalse(red_packet.chat_active(cfg_off_ok, "fam@chatroom", is_chat_on=True, transport_kind="local"))

        # Global on, single group turned off
        cfg2 = {**base, "red_packet": {**base["red_packet"], "enabled": True},
                "chat_profiles": {"work@chatroom": {"red_packet": False},
                                  "fam@chatroom": {"red_packet": {"min_delay_seconds": 3.0, "max_delay_seconds": 8.0}}}}
        config.validate_config(cfg2)
        self.assertTrue(red_packet.chat_active(cfg2, "wxid_alice", is_chat_on=True))
        self.assertFalse(red_packet.chat_active(cfg2, "work@chatroom", is_chat_on=True))
        fam_cfg = config.chat_red_packet_cfg(cfg2, "fam@chatroom")
        self.assertTrue(fam_cfg["enabled"])
        self.assertEqual((fam_cfg["min_delay_seconds"], fam_cfg["max_delay_seconds"]), (3.0, 8.0))

    def test_validation_rejects_bad_ranges_and_cross_level_delay_inversion(self):
        with self.assertRaisesRegex(ValueError, "最短延迟.*不能大于最长延迟"):
            config.validate_config({"red_packet": {"min_delay_seconds": 8, "max_delay_seconds": 3}})
        # Global max is 6.0; per-chat min=10 without overriding max must fail merged validation
        with self.assertRaisesRegex(ValueError, r"chat_profiles\.g\.red_packet: 最短延迟.*不能大于最长延迟"):
            config.validate_config({"red_packet": {"max_delay_seconds": 6},
                                    "chat_profiles": {"g": {"red_packet": {"min_delay_seconds": 10}}}})
        with self.assertRaisesRegex(ValueError, "red_packet.distribution 必须是"):
            config.validate_config({"red_packet": {"distribution": "exponential"}})
        with self.assertRaisesRegex(ValueError, "red_packet.reply_after 必须是"):
            config.validate_config({"red_packet": {"reply_after": "shout"}})
        with self.assertRaisesRegex(ValueError, "red_packet.probability 不能大于 100"):
            config.validate_config({"red_packet": {"probability": 120}})
        with self.assertRaisesRegex(ValueError, "red_packet.quiet_hours"):
            config.validate_config({"red_packet": {"quiet_hours": ["25:00", "07:00"]}})


class TestRedPacketPrimitivesAndTransport(unittest.TestCase):
    def test_delay_sampling_and_quiet_hours(self):
        rng = random.Random(42)
        for dist in ("lognormal", "uniform", "normal"):
            samples = [red_packet.sample_delay(1.5, 5.5, dist, rng=rng) for _ in range(80)]
            self.assertTrue(all(1.5 <= s <= 5.5 for s in samples), dist)
        self.assertEqual(red_packet.sample_delay(3.0, 3.0, "lognormal", rng=rng), 3.0)

        t_3am = datetime.datetime(2026, 12, 14, 3, 30, tzinfo=TZ_SH).timestamp()
        t_9am = datetime.datetime(2026, 12, 14, 9, 0, tzinfo=TZ_SH).timestamp()
        t_2330 = datetime.datetime(2026, 12, 14, 23, 30, tzinfo=TZ_SH).timestamp()
        self.assertTrue(red_packet.in_quiet_hours(t_3am, TZ_SH, ["01:00", "07:00"]))
        self.assertFalse(red_packet.in_quiet_hours(t_9am, TZ_SH, ["01:00", "07:00"]))
        self.assertTrue(red_packet.in_quiet_hours(t_2330, TZ_SH, ["23:00", "06:00"]))
        self.assertTrue(red_packet.in_quiet_hours(t_3am, TZ_SH, ["23:00", "06:00"]))
        self.assertFalse(red_packet.in_quiet_hours(t_3am, TZ_SH, ["00:00", "00:00"]))

    def test_agent_wechat_message_mapping_and_endpoints(self):
        msg = {
            "id": "msg_hb_1",
            "threadId": "fam@chatroom",
            "senderId": "wxid_uncle",
            "direction": "incoming",
            "createdAt": "2026-12-14T12:00:00Z",
            "type": 49,
            "appMessageType": 2001,
            "body": "[Red packet] 恭喜发财，大吉大利",
            "summary": {"kind": "red_packet", "scene": "ordinary", "status": "unopened"},
        }
        ev = aw_messages.build_message(
            msg, contacts=_FakeContacts(), me="wxid_bot", mode={"fam@chatroom": "mention"},
            my_names=lambda: {"小助"}, fetch_image=lambda e: {}, fetch_voice=lambda e: {},
            fetch_sticker=lambda e: {}, fetch_file_info=lambda m, b: {},
        )
        self.assertEqual(ev["red_packet"]["message_id"], "msg_hb_1")
        self.assertEqual(ev["red_packet"]["scene"], "ordinary")
        self.assertEqual(understand(ev), ("[红包] 恭喜发财，大吉大利", None))
        self.assertEqual(chat_view._preview(ev), "[红包] 恭喜发财，大吉大利")

        calls = []

        class _FakeClient:
            def get(self, path, *, timeout=None):
                calls.append(("GET", path))
                if len(calls) == 1:
                    raise ApiError(401, "unauthorized", "token rotated")
                return {"redPacket": {"messageId": "m/1", "canOpen": True, "wishing": "大吉大利"}}

            def post(self, path, body=None, *, timeout=None):
                calls.append(("POST", path, body))
                return {"result": {"outcome": "done", "redPacketStatus": "opened", "detail": {"amountCents": 666}}}

        reloaded = []
        fc = _FakeClient()
        view = aw_send.inspect_red_packet(fc, "acc1", "m/1", on_auth_error=lambda: (reloaded.append(1) or True))
        self.assertEqual(view["wishing"], "大吉大利")
        self.assertEqual(len(reloaded), 1)
        opened = aw_send.open_red_packet(fc, "acc1", "m/1")
        self.assertEqual(opened["outcome"], "done")
        self.assertEqual(opened["detail"]["amountCents"], 666)
        self.assertEqual(calls[-1], ("POST", "/accounts/acc1/messages/m%2F1/red-packet/open", {}))

        class _NestedClient:  # a cover nested in the result must not hide its outcome
            def post(self, path, body=None, *, timeout=None):
                return {"result": {"outcome": "done", "detail": {"amountCents": 50},
                                   "redPacket": {"redPacketStatus": "opened", "wishing": "恭喜"}}}
        nested = aw_send.open_red_packet(_NestedClient(), "acc1", "m2")
        self.assertEqual((nested["outcome"], nested["detail"]["amountCents"], nested["wishing"]),
                         ("done", 50, "恭喜"))


class TestRedPacketManagerAndPipeline(unittest.TestCase):
    def _event(self, mid="hb1", chat="fam@chatroom", sender="wxid_uncle", sender_name="大舅（家族群大舅）",
               wishing="", at=None, is_group=True, reply="mention"):
        return {
            "chat": chat, "chat_name": "一家人" if is_group else "Alice", "is_group": is_group,
            "sender": sender, "sender_name": sender_name, "is_self": False,
            "time": at if at is not None else 1_797_240_000.0,
            "type": "app", "app_type": 2001, "local_id": mid, "message_id": mid, "reply": reply,
            "title": wishing,
            "red_packet": {"message_id": mid, "scene": "ordinary", "status": "unopened", "wishing": wishing},
        }

    def test_filters_skip_before_network_and_cover_keywords_stop_before_open(self):
        _, st = temp_store(self)
        now = datetime.datetime(2026, 12, 14, 14, 0, tzinfo=TZ_SH).timestamp()
        inspected, opened, claimed, delays, results = [], [], [], [], {}
        done_ev = threading.Event()

        def fake_inspect(mid):
            inspected.append(mid)
            if mid == "hb_cover_trap":
                return {"messageId": mid, "canOpen": True, "wishing": "给老王专属红包", "redPacketStatus": "unopened"}
            return {"messageId": mid, "canOpen": True, "wishing": "新年快乐", "redPacketStatus": "unopened"}

        def fake_open(mid):
            opened.append(mid)
            res = {"outcome": "done", "redPacketStatus": "opened", "wishing": "新年快乐",
                   "detail": {"amountCents": 888}}
            done_ev.set()
            return res

        tr = fake_transport(can_open_red_packets=True, inspect_red_packet=fake_inspect, open_red_packet=fake_open)
        cfg = {
            "red_packet": {
                **red_packet.DEFAULTS,
                "enabled": True,
                "min_delay_seconds": 2.0,
                "max_delay_seconds": 4.0,
                "distribution": "uniform",
                "skip_words": ["专属", "测试"],
                "skip_senders": ["老板"],
                "max_per_day": 1,
            }
        }
        mgr = red_packet.RedPacketManager(
            lambda: cfg, lambda: {}, st, tr,
            on_claimed=lambda ev, **kw: claimed.append((ev["message_id"], kw["yuan"])),
            on_result=lambda ev, result: results.__setitem__(ev["message_id"], result),
            rng=random.Random(7),
            sleep_fn=lambda d: (delays.append(d), False)[1],
            clock=lambda: now,
        )

        # 1. Known wishing keyword skipped locally -> zero network calls
        self.assertFalse(mgr.consider(self._event("hb_local_kw", wishing="测挂测试包", at=now), is_chat_on=True))
        # 2. Excluded sender skipped locally -> zero network calls
        self.assertFalse(mgr.consider(self._event("hb_boss", sender_name="老板（王总）", at=now), is_chat_on=True))
        # 3. Paused chat skipped when when_chat_off=False
        self.assertFalse(mgr.consider(self._event("hb_off", at=now), is_chat_on=False))
        # 4. Quiet hours skipped locally
        night = datetime.datetime(2026, 12, 14, 2, 30, tzinfo=TZ_SH).timestamp()
        mgr._clock = lambda: night
        ev_night = self._event("hb_night", at=night)
        self.assertFalse(mgr.consider(ev_night, is_chat_on=True))
        self.assertEqual((inspected, opened), ([], []))
        # rule skips are recorded for the card and taken over (no ordinary reply); a paused chat is not
        self.assertEqual(results, {
            "hb_local_kw": {"state": "skipped", "why": "跳过关键词「测试」", "wishing": "测挂测试包"},
            "hb_boss": {"state": "skipped", "why": "跳过发送人「老板」"},
            "hb_night": {"state": "skipped", "why": "夜间休眠"},
        })
        self.assertTrue(ev_night["_rp_handled"])
        results.clear()

        # 5. Empty initial wishing -> inspects cover after delay, sees "专属", refuses to call open_red_packet!
        mgr._clock = lambda: now
        self.assertTrue(mgr.consider(self._event("hb_cover_trap", wishing="", at=now), is_chat_on=True))
        deadline = time.monotonic() + 2.0
        while ("fam@chatroom", "hb_cover_trap") in mgr._inflight and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(inspected, ["hb_cover_trap"])
        self.assertEqual(opened, [])

        # 6. Legitimate packet -> delayed, inspected, opened, claimed ¥8.88
        self.assertTrue(mgr.consider(self._event("hb_ok", wishing="", at=now), is_chat_on=True))
        self.assertTrue(done_ev.wait(2.0))
        while ("fam@chatroom", "hb_ok") in mgr._inflight and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(opened, ["hb_ok"])
        self.assertEqual(claimed, [("hb_ok", "8.88")])
        # the cover's real wishing (from inspect / open) rides along for the card
        self.assertEqual(results, {
            "hb_cover_trap": {"state": "skipped", "why": "跳过关键词「专属」", "wishing": "给老王专属红包"},
            "hb_ok": {"state": "claimed", "yuan": "8.88", "wishing": "新年快乐"},
        })
        self.assertTrue(all(2.0 <= d <= 4.0 for d in delays))

        # 7. Next packet same day hits max_per_day=1 locally -> not scheduled
        self.assertFalse(mgr.consider(self._event("hb_cap", wishing="恭喜", at=now), is_chat_on=True))
        self.assertEqual(results["hb_cap"], {"state": "skipped", "why": "已达今日上限", "wishing": "恭喜"})

    def test_refused_lucky_draw_reports_the_refusal_not_the_cover_label(self):
        _, st = temp_store(self)
        now = datetime.datetime(2026, 12, 14, 14, 0, tzinfo=TZ_SH).timestamp()
        results = {}
        tr = fake_transport(can_open_red_packets=True, open_red_packet=lambda mid: {
            "outcome": "refused", "refusal": "real_name_required", "kind": "lucky_draw",
            "redPacketStatus": "unopened", "statusMessage": "Red Packet with random amount"})
        cfg = {"red_packet": {**red_packet.DEFAULTS, "enabled": True, "skip_words": [],
                              "quiet_hours": ["00:00", "00:00"]}}
        mgr = red_packet.RedPacketManager(lambda: cfg, lambda: {}, st, tr, sleep_fn=lambda d: None, clock=lambda: now,
                                          on_result=lambda ev, r: results.__setitem__(ev["message_id"], r))
        self.assertTrue(mgr.consider(self._event("hb_lucky", at=now), is_chat_on=True))
        deadline = time.monotonic() + 2.0
        while "hb_lucky" not in results and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(results["hb_lucky"], {"state": "failed", "why": "机器人账号未实名认证"})
        card = run_ui_js(self, """
const c = { is_group: true, on: true, periods: [] };
console.log(msgHtml({ kind: "msg", sender: "Hans", time: 100, type: "app",
  red_packet: { wishing: "", state: "failed", why: "机器人账号未实名认证" } }, c));""")
        self.assertIn("没抢成 · 机器人账号未实名认证", card)

    def test_daily_cap_counts_packets_still_waiting_and_unknown_outcomes(self):
        _, st = temp_store(self)
        now = datetime.datetime(2026, 12, 14, 14, 0, tzinfo=TZ_SH).timestamp()
        gate, opened = threading.Event(), []

        def fake_open(mid):
            opened.append(mid)
            return {"outcome": "unknown", "errorMessage": "timeout after openwxhb"}

        tr = fake_transport(can_open_red_packets=True, open_red_packet=fake_open)
        cfg = {"red_packet": {**red_packet.DEFAULTS, "enabled": True, "skip_words": [], "max_per_day": 1,
                              "quiet_hours": ["00:00", "00:00"]}}
        mgr = red_packet.RedPacketManager(lambda: cfg, lambda: {}, st, tr, rng=random.Random(1),
                                          sleep_fn=lambda d: gate.wait(2.0), clock=lambda: now)
        # the first packet is still waiting out its delay: it holds the day's only slot
        self.assertTrue(mgr.consider(self._event("hb_a", at=now), is_chat_on=True))
        self.assertFalse(mgr.consider(self._event("hb_b", at=now), is_chat_on=True))
        gate.set()
        deadline = time.monotonic() + 2.0
        while mgr._inflight and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(opened, ["hb_a"])
        # an `unknown` open (openwxhb may have gone out) uses up the slot too
        self.assertFalse(mgr.consider(self._event("hb_c", at=now), is_chat_on=True))
        self.assertEqual(st.get_state(red_packet.STATE_PREFIX + "fam@chatroom")["count"], 1)

    def _pipe(self, st, rp, **tkw):
        cfg = {
            **config.load_config(),
            "reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600, "max_per_minute": 6},
            "group": {**config.load_config().get("group", {}), "auto": True, "wait_seconds": 20},
            "red_packet": {**red_packet.DEFAULTS, "enabled": True, "min_delay_seconds": 0.0, "max_delay_seconds": 0.0,
                           "quiet_hours": ["00:00", "00:00"], "skip_words": [], **rp},
        }
        pipe = Pipeline(cfg, st, fake_transport(can_open_red_packets=True, **tkw))
        pipe.red_packets._sleep = lambda d: None
        return pipe

    def test_group_wait_does_not_hold_a_grabbed_packets_thanks(self):
        _, st = temp_store(self)
        sent = threading.Event()

        def fake_send(chat, text):
            sent.set()
            return {"client_msg_id": 1, "task_id": 1, "detail": "ok"}

        pipe = self._pipe(st, {"reply_after": "llm"}, send_text=fake_send,
                          open_red_packet=lambda mid: {"outcome": "done", "detail": {"amountCents": 520}})
        ev = self._event("grp_hb", at=time.time())  # 一家人, mention mode, nobody @-ed the bot
        with patch("wxbot.app.prompts.reply", return_value="谢谢大舅") as llm_reply:
            pipe.on_message(ev)
            t0 = time.monotonic()
            self.assertTrue(sent.wait(3.0), "the thanks waited out group.wait_seconds")
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual(llm_reply.call_count, 1)  # the thanks only: the packet itself never reached a reply burst

    def test_rule_skip_in_a_dm_is_recorded_and_gets_no_reply(self):
        _, st = temp_store(self)
        live_before = os.stat(red_packet.LIVE).st_mtime_ns if os.path.exists(red_packet.LIVE) else 0
        pipe = self._pipe(st, {"probability": 0}, open_red_packet=lambda mid: self.fail("opened a skipped packet"))
        ev = self._event("dm_skip", chat="wxid_alice", sender="wxid_alice", sender_name="Alice", wishing="发财",
                         at=time.time(), is_group=False, reply="always")
        with patch("wxbot.app.prompts.reply", return_value="谢谢红包！") as llm_reply:
            pipe.on_message(ev)
            deadline, meta = time.monotonic() + 2.0, None
            while meta is None and time.monotonic() < deadline:
                row = st.db.execute("select meta from messages where chat = ?", ("wxid_alice",)).fetchone()
                meta = json.loads(row[0] or "{}") if row and "red_packet" in (row[0] or "") else None
                time.sleep(0.01)
            time.sleep(0.1)  # the debounce: a burst would have been answered by now
        self.assertEqual(meta["red_packet"], {"state": "skipped", "why": "随机放过", "wishing": "发财"})
        self.assertEqual(llm_reply.call_count, 0)
        self.assertGreater(os.stat(red_packet.LIVE).st_mtime_ns, live_before)  # the open chat view redraws

    def test_pipeline_silent_in_dm_by_default_and_thanks_when_configured(self):
        td, st = temp_store(self)
        sent = []
        thanked = threading.Event()

        def fake_send(chat, text):
            sent.append((chat, text))
            thanked.set()
            return {"client_msg_id": len(sent), "task_id": 1, "detail": "ok"}

        opened_ev = threading.Event()

        def fake_open(mid):
            res = {"outcome": "done", "redPacketStatus": "opened", "wishing": "发财", "detail": {"amountCents": 1280}}
            opened_ev.set()
            return res

        cfg = {
            **config.load_config(),
            "reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600, "max_per_minute": 6},
            "red_packet": {
                **red_packet.DEFAULTS,
                "enabled": True,
                "min_delay_seconds": 0.0,
                "max_delay_seconds": 0.0,
                "quiet_hours": ["00:00", "00:00"],
                "skip_words": [],
                "reply_after": "off",
            },
        }
        tr = fake_transport(can_open_red_packets=True, open_red_packet=fake_open, send_text=fake_send)
        pipe = Pipeline(cfg, st, tr)
        pipe.red_packets._sleep = lambda d: None

        # 1:1 chat with reply_after="off": claims packet, annotates bot.db row, sends NO premature LLM reply
        now = time.time()
        ev1 = self._event("dm_hb1", chat="wxid_alice", sender="wxid_alice", sender_name="Alice",
                          wishing="发财", at=now, is_group=False, reply="always")
        with open(os.path.join(td, "messages.jsonl"), "w", encoding="utf-8") as f:  # as the source logs it
            f.write(json.dumps(ev1, ensure_ascii=False) + "\n")
        with patch("wxbot.app.prompts.reply", return_value="不该发出的回复") as mock_llm:
            pipe.on_message(ev1)
            self.assertTrue(opened_ev.wait(2.0))
            deadline = time.monotonic() + 2.0  # the chat worker has recorded the packet (and the claim note)
            while (not any("（已抢到 ¥12.80）" in h["text"] for h in st.history("wxid_alice", 0))
                   and time.monotonic() < deadline):
                time.sleep(0.01)
            time.sleep(0.1)  # the debounce: a burst would have been answered by now
            self.assertEqual(mock_llm.call_count, 0)
            self.assertEqual(sent, [])

        hist = st.history("wxid_alice", 0)
        self.assertTrue(any("（已抢到 ¥12.80）" in h["text"] for h in hist), hist)
        deadline = time.monotonic() + 2.0
        while pipe.red_packets._inflight and time.monotonic() < deadline:
            time.sleep(0.01)
        with patch.object(chat_view, "DATA", td), patch.object(chat_view, "load_config", return_value=cfg):
            items = [i for i in chat_view.chat("wxid_alice")["items"] if i.get("kind") == "msg"]
        self.assertEqual(items[0]["red_packet"], {"wishing": "发财", "state": "claimed", "yuan": "12.80"})
        self.assertEqual(items[0]["text"], "[红包] 发财")

        # Switch reply_after="llm": claiming triggers one in-character thank-you reply knowing the ¥12.80 amount
        opened_ev.clear()
        cfg2 = {**cfg, "red_packet": {**cfg["red_packet"], "reply_after": "llm"}}
        pipe.reload_config(cfg2, {})
        seen_prompts = []

        def fake_reply(lcfg, history, **kw):
            seen_prompts.append((history, kw.get("extra") or ""))
            return "谢谢老板红包[呲牙]"

        ev2 = self._event("dm_hb2", chat="wxid_alice", sender="wxid_alice", sender_name="Alice",
                          wishing="发财", at=time.time(), is_group=False, reply="always")
        with patch("wxbot.app.prompts.reply", side_effect=fake_reply):
            pipe.on_message(ev2)
            self.assertTrue(thanked.wait(2.0))

        self.assertEqual(sent, [("wxid_alice", "谢谢老板红包[呲牙]")])
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn("12.80 元", seen_prompts[0][1])


class TestRedPacketPanelConfigAndUI(unittest.TestCase):
    def tearDown(self):
        close_panel_store()

    def test_panel_saves_system_and_per_chat_red_packet_and_sidebar_meta(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(ROOT, "config.toml"), "rb") as src, \
                 open(os.path.join(root, "config.toml"), "wb") as dst:
                dst.write(src.read())
            db_path = os.path.join(root, "bot.db")

            with patch("panel.api.shared.chat_name_map", return_value={
                "fam@chatroom": {"chat": "fam@chatroom", "name": "青林湾1号", "is_group": True, "on": True},
                "lurk@chatroom": {"chat": "lurk@chatroom", "name": "潜水大群", "is_group": True, "on": False},
                "wxid_alice": {"chat": "wxid_alice", "name": "Alice", "is_group": False, "on": True},
            }), patch("panel.api.shared.wait_for_bot_sync", return_value={"bot_running": False, "applied_live": False,
                                                                           "reload_error": "", "sync_pending": False}):
                # Watch the three chats + give 青林湾1号 a location
                config_api.save_chat_config({
                    "chat": "fam@chatroom", "watch_list": "mention",
                    "updates": {"location": {"name": "宁波青林湾", "lat": 29.89, "lon": 121.52}},
                }, root=root, db_path=db_path)
                config_api.save_chat_config({"chat": "lurk@chatroom", "watch_list": "listen"}, root=root, db_path=db_path)
                config_api.save_chat_config({"chat": "wxid_alice", "watch_list": "chats"}, root=root, db_path=db_path)

                # Initially global red_packet is off -> no chat has red_packet=True
                cfg0 = config.load_config(os.path.join(root, "config.toml"))
                rows0 = {r["chat"]: r for r in chats_api.list_chats(cfg=cfg0, db_path=db_path)}
                self.assertFalse(rows0["fam@chatroom"]["red_packet"])
                self.assertFalse(rows0["wxid_alice"]["red_packet"])

                # Enable only on 青林湾1号 -> writes `red_packet = true` bool shorthand
                config_api.save_chat_config({
                    "chat": "fam@chatroom", "updates": {"red_packet.enabled": True},
                }, root=root, db_path=db_path)
                local1 = tomllib.loads(open(os.path.join(root, "config.local.toml"), encoding="utf-8").read())
                self.assertIs(local1["chat_profiles"]["fam@chatroom"]["red_packet"], True)

                # Add per-chat delay override -> expands bool shorthand to table
                config_api.save_chat_config({
                    "chat": "fam@chatroom", "updates": {"red_packet.min_delay_seconds": 0.8},
                }, root=root, db_path=db_path)
                local2 = tomllib.loads(open(os.path.join(root, "config.local.toml"), encoding="utf-8").read())
                self.assertEqual(local2["chat_profiles"]["fam@chatroom"]["red_packet"],
                                 {"enabled": True, "min_delay_seconds": 0.8})

                # Reset delay override -> collapses back to `red_packet = true`
                config_api.save_chat_config({
                    "chat": "fam@chatroom", "resets": ["red_packet.min_delay_seconds"],
                }, root=root, db_path=db_path)
                local3 = tomllib.loads(open(os.path.join(root, "config.local.toml"), encoding="utf-8").read())
                self.assertIs(local3["chat_profiles"]["fam@chatroom"]["red_packet"], True)

                # Turn on global red_packet, turn off Alice, check lurk@chatroom needs when_chat_off
                res_sys = config_api.save_system_config({"updates": {"red_packet.enabled": True}},
                                                        root=root, db_path=db_path)
                config_api.save_chat_config({"chat": "wxid_alice", "updates": {"red_packet.enabled": False}},
                                            root=root, db_path=db_path)
                cfg4 = config.load_config(os.path.join(root, "config.toml"))
                rows4 = {r["chat"]: r for r in chats_api.list_chats(cfg=cfg4, db_path=db_path)}
                self.assertTrue(rows4["fam@chatroom"]["red_packet"])
                self.assertFalse(rows4["wxid_alice"]["red_packet"])
                self.assertFalse(rows4["lurk@chatroom"]["red_packet"])  # on=False and when_chat_off=False

                # Enable when_chat_off on lurk@chatroom -> now active even while paused!
                res_chat = config_api.save_chat_config(
                    {"chat": "lurk@chatroom", "updates": {"red_packet.when_chat_off": True}},
                    root=root, db_path=db_path,
                )
                cfg5 = config.load_config(os.path.join(root, "config.toml"))
                rows5 = {r["chat"]: r for r in chats_api.list_chats(cfg=cfg5, db_path=db_path)}
                self.assertTrue(rows5["lurk@chatroom"]["red_packet"])

                view = res_chat["config"]
                fam_detail = chats_api.get_chat_detail("fam@chatroom", cfg=cfg5, db_path=db_path)
                alice_detail = chats_api.get_chat_detail("wxid_alice", cfg=cfg5, db_path=db_path)
                chats_list = list(rows5.values())

            # Verify UI rendering in Node:
            # 1. 系统设定 → 提醒与插件 includes 抢红包 and 高级抢红包设置
            # 2. Group & 1:1 配置 both include 抢红包 with tri-state inheritance
            # 3. Contact sidebar formats "插件 X · 待办 Y · 抢红包 · 宁波青林湾" when red_packet is on
            run_ui_js(self, f"""
state.config = {json.dumps(view, ensure_ascii=False)};
state.chats = {json.dumps(chats_list, ensure_ascii=False)};
state.recent = [
  {{ chat: "fam@chatroom", name: "青林湾1号", is_group: true, on: true, last_time: 200, last_preview: "[语音]" }},
  {{ chat: "wxid_alice", name: "Alice", is_group: false, on: true, last_time: 100, last_preview: "你好" }},
];
state.view = "system";
state.sysTab = "proactive";

const sysHtml = viewSystemProactive(state.config);
must(sysHtml.includes("抢红包") && sysHtml.includes("自动抢红包") && sysHtml.includes("最短延迟") && sysHtml.includes("随机节奏"), "proactive page shows red_packet settings");
must(sysHtml.includes("高级抢红包设置"), "proactive page shows folded advanced red_packet settings");

state.view = "chat";
state.sel = "fam@chatroom";
state.detail = {json.dumps(fam_detail, ensure_ascii=False)};
const famCfgHtml = viewChatConfig(state.detail, state.config);
must(famCfgHtml.includes("自动抢红包") && famCfgHtml.includes("抢包概率"), "group chat config renders red_packet card");
must(chatOverriddenPaths(state.detail).includes("red_packet.enabled"), "bool shorthand counts as overridden path");

state.sel = "wxid_alice";
state.detail = {json.dumps(alice_detail, ensure_ascii=False)};
const aliceCfgHtml = viewChatConfig(state.detail, state.config);
must(aliceCfgHtml.includes("自动抢红包"), "1:1 chat config also renders red_packet switch");
// the WeChat-style red packet card in the chat log
const rpChat = {{ is_group: true, on: true, periods: [] }};
const rpMsg = rp => msgHtml({{ kind: "msg", sender: "大舅", time: 100, type: "app", text: "[红包] 发财", red_packet: rp }}, rpChat);
const got = rpMsg({{ wishing: "发财", state: "claimed", yuan: "12.80" }});
must(got.includes('class="bub rp done"') && got.includes("已领取 ¥12.80") && got.includes("微信红包"), "claimed card: " + got);
must(rpMsg({{ wishing: "", state: "gone", why: "手慢了，已派完" }}).includes("已被领完"), "gone card");
const skipped = rpMsg({{ wishing: "专属红包", state: "skipped", why: "跳过关键词「专属」" }});
must(skipped.includes('class="bub rp"') && skipped.includes("未抢 · 跳过关键词「专属」"), "skipped card stays orange");
must(rpMsg({{ wishing: "" }}).includes("恭喜发财，大吉大利") && !rpMsg({{ wishing: "x" }}).includes("rp-st"), "untouched card: default wishing, no status");
const findable = {{ kind: "msg", sender: "大舅", time: 100, type: "app", text: "[红包]",
                   red_packet: {{ wishing: "", state: "claimed", yuan: "12.80" }} }};
const parts = msgSearchParts(findable).join(" ");
must(parts.includes("恭喜发财，大吉大利") && parts.includes("微信红包") && parts.includes("已领取 ¥12.80"), "search sees the card: " + parts);
must(msgMatches(findable, rpChat, ["12.80"]) && msgTypeTag(findable) === "红包", "card is findable and tagged 红包");
const sharedAw = state.config.shared;
state.config.shared = {{ ...sharedAw, wechat: {{ ...(sharedAw.wechat || {{}}), transport: "local" }} }};
must(!viewChatConfig(state.detail, state.config).includes("自动抢红包"), "local transport hides the chat's 抢红包 section");
state.config.shared = sharedAw;

const sbList = {{ children: [], innerHTML: "" }};
const sysBar = {{ children: [], innerHTML: "" }};
const origQS = document.querySelector;
document.querySelector = sel => sel === "#chatList" ? sbList : sel === "#sysBar" ? sysBar : origQS(sel);
renderSidebar();
const normalized = sbList.innerHTML.replace(/\\s+/g, " ");
must(normalized.includes("插件 0 · 待办 0 · 抢红包 · 宁波青林湾"), "active red_packet shows between 待办 and 位置: " + normalized);
must(!normalized.includes("Alice</span> </span> <span class=\\"row\\">") || !sbList.innerHTML.split("Alice")[1].includes("抢红包"), "disabled chat Alice does not show 抢红包");
""")


if __name__ == "__main__":
    unittest.main()
