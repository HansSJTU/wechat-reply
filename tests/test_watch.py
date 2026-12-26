"""盯消息 (features/watch.py): a page is tried before anything is promised, an unchanged one costs no model call, and each
task speaks once. Also what came with it: 到点先查 reminders, and gold, currencies and coins in 股市异动."""
import datetime
import os
import time
import unittest
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from fake_transport import fake_transport
from helpers import close_panel_store, temp_store

import ai
from panel.api import reminders as reminders_api
from wxbot import features
from wxbot.app.delivery import Delivery
from wxbot.app.scheduler import ProactiveScheduler
from wxbot.core.config import chat_llm_cfg, resolve_chat_profiles
from wxbot.features import market, people, watch
from wxbot.features.memory import MemoryManager
from wxbot.transport import Unsupported

REAL_FETCH_HTML = watch.jina.fetch_html
CHAT = "g1@chatroom"
URL = "https://example.org/list"
TZ = ZoneInfo("Asia/Shanghai")
NOON = datetime.datetime(2026, 12, 24, 12, 0, tzinfo=TZ).timestamp()
HOUR = 3600.0
OLD = "报名名单\n十一月名单已经公布\n十二月名单尚未公布，请留意本页"
NEW = "报名名单\n十一月名单已经公布\n十二月名单已经公布，共三十人"


def config(**plugins):
    return {
        "llm": {"system_prompt": "sys", "web_search": True}, "models": {"reply": {"use": "openai/gpt-x"}, "decide": {"use": "openai/gpt-y"}},
        "proactive": {"timezone": "Asia/Shanghai", "quiet_hours": ["23:00", "06:00"]}, "reply": {"stop_file": "/nonexistent"},
        "chat_profiles": {CHAT: {"proactive": True, "plugins": plugins or {"watch": True}}},
    }


RAIN, MING = {"id": "wxid_rain", "name": "小雨"}, {"id": "wxid_ming", "name": "陈明（小明）"}


def verdict(visible=True, met=False, quote="十二月名单尚未公布", answer="还没公布"):
    return {"visible": visible, "met": met, "quote": quote, "answer": answer}


class _Case(unittest.TestCase):
    def setUp(self):
        self.dir, self.store = temp_store(self)
        self.cfg = config()
        self.profiles = resolve_chat_profiles(self.cfg)
        self.page = {"text": OLD}
        self.verdict, self.p = verdict(), 0.9
        self.fetch = self.start(patch.object(watch.links, "fetch", side_effect=lambda url, cfg, **kw: {"url": url, **self.page}))
        self.structured = self.start(patch.object(watch.llm, "structured", side_effect=lambda *a, **kw: self.verdict))
        self.decide = self.start(patch.object(watch.llm, "decide_predicates", side_effect=lambda *a, **kw: {"met": self.p}))
        self.start(patch("ai.keys.get", return_value="k"))
        self.jina = self.start(patch.object(watch.jina, "fetch_html", side_effect=RuntimeError("HTTP 403")))  # on by default
        self.start(patch("wxbot.infra.net._public", return_value=True))
        self.sent = []

    def start(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def add(self, what="十二月名单公布", url=URL, now=NOON, **kw):
        wcfg = features.chat_plugin_cfg(self.cfg, CHAT, "watch", resolved=self.profiles)
        lcfg = chat_llm_cfg(self.cfg, CHAT, resolved=self.profiles)
        return watch.add_watch(self.cfg, lcfg, self.store, CHAT, wcfg, what, url, shared=[URL], now=now, **kw)

    def check(self, now, on=True, store=None):
        self.assertEqual(watch.check_watch(self.cfg, store or self.store, self.profiles, lambda c: on, now=now), [])

    def items(self):
        return self.store.list_watch_items(CHAT, "watch")

    def queued(self):
        return [r["payload"]["text"] for r in self.store.list_reminders(CHAT) if r["kind"] == "watch"]

    def scheduler(self, **kw):
        def deliver(chat, text, **meta):
            self.sent.append(text)
            self.told = meta.get("mentions")
            return "sent"
        return ProactiveScheduler(self.cfg, self.store, None, deliver, profiles=self.profiles, **kw)


class TestTrial(_Case):
    def test_a_page_that_shows_how_it_stands_is_kept(self):
        res = self.add(who=[RAIN], days=7)
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["url"], res["now"], res["days"]), (URL, "还没公布", 7))
        item, = self.items()
        self.assertEqual((item["label"], item["params"]["who"], item["params"]["until"]), ("十二月名单公布", [RAIN], NOON + 7 * 86400))

    def test_what_cannot_be_seen_is_refused_and_nothing_is_kept(self):
        cases = [({"error": "RuntimeError: HTTP 403"}, verdict(), "不让程序打开"), ({"text": ""}, verdict(), "读不到"),
                 ({"text": OLD}, verdict(visible=False, answer="要登录"), "要登录"),
                 ({"text": OLD}, verdict(quote="网页上没有的一句话"), "看不出")]
        for page, says, why in cases:
            self.page, self.verdict = page, says
            res = self.add()
            self.assertFalse(res["ok"])
            self.assertIn(why, res["error"])
        self.assertEqual(self.items(), [])

    def test_what_is_there_already_is_told_and_not_watched(self):
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人", answer="公布了，共 30 人")
        res = self.add()
        self.assertTrue(res["already"])
        self.assertEqual(res["now"], "公布了，共 30 人")
        self.assertEqual(self.items(), [])

    def test_only_addresses_the_chat_shared_or_its_own_search_found(self):
        self.assertIn("聊天里出现过", self.add(url="https://evil.example/?q=1")["error"])
        self.fetch.assert_not_called()
        bad, good = "https://a.example/x", "https://b.example/y"
        self.fetch.side_effect = lambda url, cfg, **kw: {"error": "HTTP 403"} if url == bad else {"text": OLD}
        with patch.object(watch.ai, "generate", return_value=MagicMock(text=f"{bad}\n{good}")) as gen:
            res = self.add(url=None)
        self.assertEqual(res["url"], good)  # the first could not be read
        self.assertEqual(gen.call_args.args[3], watch.llm._user("十二月名单公布"))  # the search is told nothing else of the chat
        with patch.object(watch.ai, "generate", return_value=MagicMock(text="无")):
            self.assertIn("没找到", self.add(url=None)["error"])
        self.cfg["llm"]["web_search"] = False
        self.assertIn("不能上网搜", self.add(url=None)["error"])

    def test_limits(self):
        for days in (0, 181):
            self.assertIn("天", self.add(days=days)["error"])
        self.assertIn("要说清", self.add(what="  ")["error"])
        self.cfg["chat_profiles"][CHAT]["plugins"]["watch"] = {"max_items": 1}
        self.profiles = resolve_chat_profiles(self.cfg)
        self.assertTrue(self.add()["ok"])
        self.assertIn("最多同时盯 1 件", self.add(what="另一件")["error"])

    def test_the_tool_removes_and_the_reply_is_told_what_is_watched(self):
        wid = self.add()["id"]
        ctx = features.TurnContext(cfg=self.cfg, lcfg={}, chat=CHAT, profiles=self.profiles, history=[], is_group=True, store=self.store)
        turn = features.reply_feature("watch_page").prepare_turn(ctx)
        self.assertIn(f"#{wid} 十二月名单公布（example.org）", turn.context)
        self.assertFalse(turn.handlers["watch_page"](action="remove", id=wid + 1)["ok"])
        self.assertTrue(turn.handlers["watch_page"](action="remove", id=wid)["ok"])
        self.assertEqual((self.items(), self.store.state_keys("watch:item:")), ([], []))


class TestChecks(_Case):
    def setUp(self):
        super().setUp()
        self.add(who=[RAIN])
        for m in (self.fetch, self.structured, self.decide):
            m.reset_mock()

    def test_an_unchanged_page_asks_no_model_and_is_fetched_once_an_hour(self):
        for minutes in (1, 30, 61, 90, 122):
            self.check(NOON + minutes * 60)
        self.assertEqual(self.fetch.call_count, 2)
        self.structured.assert_not_called()
        self.decide.assert_not_called()

    def test_the_changes_can_have_a_judge_of_their_own(self):
        judge = lambda: ai.resolve(self.decide.call_args.kwargs["cfg"], "decide")
        self.cfg["models"]["decide"]["thinking"] = False
        for own, name in (("", "openai/gpt-y"), (" openai/gpt-z ", "openai/gpt-z")):
            self.cfg["plugins"] = {"watch": {"judge_model": own, "looks_per_day": 9}}
            self.profiles = resolve_chat_profiles(self.cfg)
            self.page = {"text": f"{OLD}\n改动 {name}"}
            self.check(NOON + (HOUR if not own else 2 * HOUR))
            m = judge()
            self.assertEqual((f"{m.provider}/{m.name}", m.params["thinking"]), (name, False))
        for bad in ("gpt-6-luna", "openai/", 3):
            for plugin in ("watch", "news"):
                with self.assertRaisesRegex(ValueError, "供应商/模型"):
                    features.attachables()[plugin].validate_config({"judge_model": bad}, "plugins.x")
        self.cfg["chat_profiles"][CHAT]["plugins"]["watch"] = {"judge_model": "openai/gpt-z"}
        with self.assertRaisesRegex(ValueError, "不能按会话设"):
            features.check_config(self.cfg)

    def test_how_sure_the_judge_must_be_can_be_set(self):
        self.p = 0.3
        for i, (threshold, read) in enumerate(((0.3, 1), (0.35, 1), (0, 2)), 1):
            self.cfg["plugins"] = {"watch": {"judge_threshold": threshold, "looks_per_day": 9}}
            self.profiles = resolve_chat_profiles(self.cfg)
            self.page = {"text": f"{OLD}\n第 {i} 次改动"}
            self.check(NOON + i * HOUR)
            self.assertEqual(self.structured.call_count, read, threshold)
        with self.assertRaises(ValueError):
            watch.PLUGIN.validate_config({"judge_threshold": 1.5}, "plugins.watch")

    def test_an_unrelated_change_costs_the_cheap_look_once(self):
        self.page, self.p = {"text": OLD + "\n今日访问 128 人"}, 0.05
        self.check(NOON + 1 * HOUR)
        self.check(NOON + 2 * HOUR)
        self.assertEqual((self.decide.call_count, self.structured.call_count), (1, 0))
        self.assertIn("+今日访问 128 人", self.decide.call_args.args[1])
        self.assertEqual(len(self.items()), 1)

    def test_a_list_whose_every_row_changes_does_not_hide_the_new_one(self):
        rows = lambda hours: "\n".join(f"{i + hours}小时前 · 第 {i} 条公告：关于办理有关事项的通知，请按时完成并反馈" for i in range(150))
        diff = watch.changes(rows(1), rows(2) + "\n十二月名单已经公布")
        self.assertIn("+十二月名单已经公布", diff)
        self.assertNotIn("\n-", diff)
        self.assertIn("-" + OLD.splitlines()[2], watch.changes(OLD, NEW))  # a short one goes with what is gone

    def test_it_came_is_said_once_and_the_task_goes(self):
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人", answer="公布了，共 30 人")
        self.check(NOON + HOUR)
        self.assertEqual(self.items(), [])
        self.assertEqual(self.queued(), [f"之前让我盯的「十二月名单公布」有结果了：公布了，共 30 人\n{URL}"])
        s = self.scheduler()
        s.tick_reminders(NOON + HOUR + 30)
        s.tick_reminders(NOON + HOUR + 60)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.add()["already"])

    def test_the_same_thing_can_be_asked_for_again(self):
        """sqlite gives the row's id out again: the new task is not taken for the old one, already told, however fast the
        clock's next reading is."""
        self.start(patch("wxbot.core.store.time.time", return_value=NOON))
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人")
        self.check(NOON + HOUR)
        self.page, self.verdict = {"text": OLD}, verdict()
        self.assertTrue(self.add(now=NOON + 2 * HOUR)["ok"])
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人")
        self.check(NOON + 4 * HOUR)
        self.assertEqual(len(self.queued()), 2)

    def test_a_yes_without_its_quote_on_the_page_is_not_said(self):
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="恭喜以下三十位同学")
        for d in range(1, 6):
            self.check(NOON + d * 24 * HOUR)
        self.assertEqual(self.structured.call_count, watch.MAX_UNQUOTED)  # looked at again, then left until it changes
        self.assertEqual((self.queued(), len(self.items())), ([], 1))

    def test_the_page_is_read_by_the_large_model_once_a_day_and_a_later_change_waits(self):
        self.page = {"text": OLD + "\n十二月名单即将公布"}
        self.check(NOON + HOUR)  # it might be: read, and it is not
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人")
        for h in range(2, 12):  # until 23:00
            self.check(NOON + h * HOUR)
        self.assertEqual((self.decide.call_count, self.structured.call_count, self.queued()), (1, 1, []))
        self.check(NOON + 12 * HOUR)  # midnight in the chat's timezone
        self.assertEqual((self.structured.call_count, len(self.queued())), (2, 1))

    def test_how_often_a_day_can_be_set_and_the_last_check_is_never_held_back(self):
        self.cfg["chat_profiles"][CHAT]["plugins"]["watch"] = {"looks_per_day": 2}
        self.profiles = resolve_chat_profiles(self.cfg)
        for h in range(1, 5):
            self.page = {"text": f"{OLD}\n第 {h} 次改动"}
            self.check(NOON + h * HOUR)
        self.assertEqual(self.structured.call_count, 2)
        item, = self.items()
        self.store.upsert_watch_item(CHAT, "watch", item["item_key"], label=item["label"], params={**item["params"], "until": NOON + 5 * HOUR})
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人", answer="公布了")
        self.check(NOON + 5 * HOUR)
        self.assertIn("有结果了", self.queued()[0])
        for bad in (0, "1"):
            with self.assertRaises(ValueError):
                watch.PLUGIN.validate_config({"looks_per_day": bad}, "plugins.watch")

    def test_a_failed_model_call_is_tried_again_at_the_next_check(self):
        self.page = {"text": NEW}
        self.decide.side_effect = RuntimeError("HTTP 500")
        self.check(NOON + HOUR)
        self.check(NOON + HOUR + 60)
        self.assertEqual(self.decide.call_count, 1)
        self.decide.side_effect = lambda *a, **kw: {"met": 0.9}
        self.verdict = verdict(met=True, quote="十二月名单已经公布，共三十人")
        self.check(NOON + 2 * HOUR + 60)
        self.assertEqual(len(self.queued()), 1)

    def test_at_night_it_waits_for_the_morning_and_a_lost_weekend_does_not_lose_it(self):
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人")
        night = datetime.datetime(2026, 12, 25, 2, 0, tzinfo=TZ).timestamp()
        self.check(night)
        s = self.scheduler()
        s.tick_reminders(night)
        self.assertEqual(self.sent, [])
        s.tick_reminders(night + 5 * HOUR + 39 * HOUR)
        self.assertEqual(len(self.sent), 1)

    def test_switched_off_before_the_morning_it_is_not_said(self):
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人")
        night = datetime.datetime(2026, 12, 25, 2, 0, tzinfo=TZ).timestamp()
        self.check(night)
        for on, sent in ((False, 0), (True, 1)):  # on again while it is still news: said after all
            self.cfg["chat_profiles"][CHAT]["plugins"]["watch"] = on
            self.profiles = resolve_chat_profiles(self.cfg)
            self.scheduler().tick_reminders(night + 5 * HOUR)
            self.assertEqual(len(self.sent), sent)

    def test_unreadable_for_days_and_out_of_time_are_said(self):
        self.page = {"error": "HTTP 500"}
        for h in range(1, 71):
            self.check(NOON + h * HOUR)
        self.assertEqual(len(self.items()), 1)
        self.assertEqual(watch.PLUGIN.snapshot(self.store, CHAT, self.cfg, self.profiles)[str(self.items()[0]["id"])]["error"], "HTTP 500")
        for h in range(71, 75):
            self.check(NOON + h * HOUR)
        self.assertEqual(self.items(), [])
        self.assertIn("读不到了", self.queued()[0])
        self.page = {"text": OLD}
        self.add(what="第二件", days=1)
        self.check(NOON + 25 * HOUR)
        self.assertEqual(self.items(), [])
        self.assertTrue(any("还没等到" in t for t in self.queued()))

    def test_a_login_page_in_its_place_is_a_failure_not_a_change(self):
        self.store.delete_watch_item(self.items()[0]["id"])
        self.page = {"text": OLD + "\n" + "往期名单 " * 200}
        self.add(what="长页面")
        self.decide.reset_mock()
        self.page = {"text": "请先登录"}
        self.check(NOON + HOUR)
        self.decide.assert_not_called()
        self.assertIn("登录", watch.PLUGIN.snapshot(self.store, CHAT, self.cfg, self.profiles)[str(self.items()[0]["id"])]["error"])
        self.structured.reset_mock()
        self.check(NOON + 2 * HOUR)
        self.structured.assert_not_called()  # the same page in its place: read once

    def test_a_list_begun_anew_is_read_though_it_is_much_shorter(self):
        self.store.delete_watch_item(self.items()[0]["id"])
        self.page = {"text": OLD + "\n" + "往期名单 " * 200}
        self.add(what="长页面")
        self.page = {"text": "报名名单\n十二月名单尚未公布，旧名单已归档"}
        self.check(NOON + HOUR)
        self.assertEqual(self.store.get_state(watch._state_key(self.items()[0]))["error"], "")
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人")
        self.check(NOON + 24 * HOUR)
        self.assertEqual(len(self.queued()), 1)

    def test_a_short_page_not_read_for_want_of_looks_is_read_the_next_day(self):
        self.store.delete_watch_item(self.items()[0]["id"])
        self.page = {"text": OLD + "\n" + "往期名单 " * 200}
        self.add(what="长页面")
        self.page = {"text": self.page["text"] + "\n即将公布"}
        self.check(NOON + HOUR)
        self.structured.reset_mock()
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人")
        self.check(NOON + 2 * HOUR)
        self.structured.assert_not_called()
        self.check(NOON + 24 * HOUR)
        self.assertEqual(len(self.queued()), 1)

    def test_the_new_list_may_be_the_news(self):
        self.store.delete_watch_item(self.items()[0]["id"])
        self.page = {"text": OLD + "\n" + "往期名单 " * 200}
        self.add(what="长页面")
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人")
        self.check(NOON + HOUR)
        self.assertEqual(len(self.queued()), 1)

    def test_nothing_is_fetched_where_it_is_off(self):
        self.check(NOON + HOUR, on=False)
        self.store.update_watch_item(self.items()[0]["id"], enabled=False)
        self.check(NOON + HOUR)
        self.store.update_watch_item(self.items()[0]["id"], enabled=True)
        self.cfg["links"] = {"enabled": False}
        self.check(NOON + HOUR)
        self.fetch.assert_not_called()

    def test_a_dry_run_changes_nothing(self):
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人")
        before = self.store.get_state(watch._state_key(self.items()[0]))
        s = self.scheduler(dry_run=True)
        self.check(NOON + HOUR, store=s.store)
        self.assertEqual(len(s.store.list_reminders(CHAT, status="pending")), 1)
        self.assertEqual((self.queued(), len(self.items())), ([], 1))
        self.assertEqual(self.store.get_state(watch._state_key(self.items()[0])), before)


class TestWho(_Case):
    def turn(self, *batch, **kw):
        names = {"wxid_rain": ["小雨"], "wxid_ming": ["陈明（小明）", "陈明"], "wxid_hua": ["小华"], "wxid_hua2": ["小华"]}
        ctx = features.TurnContext(cfg=self.cfg, lcfg=chat_llm_cfg(self.cfg, CHAT, resolved=self.profiles), chat=CHAT, profiles=self.profiles,
                                   history=[{"role": "user", "text": f"看 {URL}"}], is_group=True, store=self.store,
                                   live_batch=[{"sender": "wxid_rain", "sender_name": "小雨", **b} for b in batch or ({},)],
                                   member_names=lambda u: names.get(u, ()), group_members=lambda: list(names), **kw)
        return features.reply_feature("watch_page").prepare_turn(ctx)

    def call(self, turn, **kw):
        return turn.handlers["watch_page"](**{"action": "add", "what": "十二月名单公布", "url": URL, "days": None, "who": [], "id": None, **kw})

    def who(self):
        return self.items()[0]["params"]["who"]

    def test_who_asked_and_whom_else_to_tell(self):
        res = self.call(self.turn(), who=["小雨", "@小明"])
        self.assertEqual(res["will_tell"], ["小雨", "陈明（小明）"])
        self.assertEqual(self.who(), [RAIN, MING])
        self.assertIn("要告诉：小雨、陈明（小明）", self.turn().context)

    def test_nobody_named_is_the_one_who_speaks_and_everybody_is_nobody(self):
        self.call(self.turn())
        self.assertEqual(self.who(), [RAIN])
        self.call(self.turn(), what="另一件", who=["大家"])
        self.assertEqual(self.items()[1]["params"]["who"], [])

    def test_a_name_two_have_is_kept_as_a_name_unless_one_of_them_is_here(self):
        res = self.call(self.turn(), who=["小华"])
        self.assertIn("小华", res["note_who"])
        self.assertEqual(self.who(), [{"id": "", "name": "小华"}])
        self.call(self.turn({"mentioned_ids": ["wxid_hua2"]}), action="who", id=self.items()[0]["id"], who=["小华"])
        self.assertEqual(self.who(), [{"id": "wxid_hua2", "name": "小华"}])

    def test_two_with_one_nickname_are_told_apart_by_their_whole_name(self):
        both = [MING, {"id": "wxid_wang", "name": "王明（小明）"}]
        wang = {"sender": "wxid_wang", "sender_name": "王明（小明）"}
        ming = {"sender": "wxid_ming", "sender_name": "陈明（小明）"}
        find = lambda names, *batch: people.find(MagicMock(
            live_batch=batch, group_members=lambda: ["wxid_ming", "wxid_wang", "wxid_li"],
            member_names=lambda u: {"wxid_ming": ["陈明（小明）", "陈明", "小明"], "wxid_wang": ["王明（小明）", "王明", "小明"],
                                    "wxid_li": ["李明（小明）", "李明", "小明"]}[u]), names)
        self.assertEqual(find(["陈明（小明）", "王明（小明）"], wang), both)  # 王明 says 也告诉我: 陈明 stays
        self.assertEqual(find(["陈明（明明）"], wang), [MING])  # under a 群昵称 since changed
        self.assertEqual(find(["小明"], wang), both[1:])
        self.assertEqual(find(["小明"], wang, ming), [{"id": "", "name": "小明"}])  # either: not the third, who is not here

    def test_somebody_joins_and_leaves(self):
        self.call(self.turn())
        wid = self.items()[0]["id"]
        self.assertTrue(self.call(self.turn(), action="who", id=wid, who=["小雨", "陈明"])["ok"])
        self.assertEqual(self.who(), [RAIN, MING])
        self.call(self.turn(), action="who", id=wid, who=["小明"])
        self.assertEqual(self.who(), [MING])
        self.assertFalse(self.call(self.turn(), action="who", id=999, who=["小明"])["ok"])

    def test_they_are_told_as_the_list_is_then(self):
        self.add(who=[RAIN])
        self.page, self.verdict = {"text": NEW}, verdict(met=True, quote="十二月名单已经公布，共三十人", answer="公布了")
        real = watch._maybe

        def meanwhile(*a):  # changed in the panel while the page is read
            self.addCleanup(close_panel_store)
            reminders_api.mutate_watch({"action": "who", "id": self.items()[0]["id"], "who": [RAIN, MING]}, db_path=os.path.join(self.dir, "bot.db"))
            return real(*a)
        with patch.object(watch, "_maybe", side_effect=meanwhile):
            self.check(NOON + HOUR)
        self.scheduler().tick_reminders(NOON + HOUR + 1)
        self.assertEqual(self.told, [RAIN, MING])
        self.assertTrue(self.sent[0].startswith("之前让我盯的"))

    def test_the_panel_takes_no_nonsense(self):
        self.add()
        self.addCleanup(close_panel_store)
        for bad in (None, ["小雨"], [{"id": "a b", "name": "x"}], [{"id": "x", "name": ""}], [RAIN] * 21):
            with self.assertRaises(ValueError):
                reminders_api.mutate_watch({"action": "who", "id": self.items()[0]["id"], "who": bad}, db_path=os.path.join(self.dir, "bot.db"))

    def test_two_at_once_are_two_messages_each_for_its_own(self):
        for i, who in enumerate(([RAIN], [MING, {"id": "", "name": "老王"}])):
            self.store.upsert_source_reminder(CHAT, "watch", f"k{i}", f"事{i}", NOON, {"text": f"结果{i}", "who": who}, at=NOON)
        said = []

        def deliver(chat, text, **meta):
            said.append((text, [p["name"] for p in meta["mentions"]]))
            return "sent"
        s = ProactiveScheduler(self.cfg, self.store, None, deliver, profiles=self.profiles)
        s.tick_reminders(NOON + 5)
        s.tick_reminders(NOON + 60)
        self.assertEqual(said, [("结果0", ["小雨"]), ("结果1", ["陈明（小明）", "老王"])])

    def test_who_asked_is_not_who_only_spoke_last(self):
        asked, chatter = {"mentions_me": True}, {"sender": "wxid_ming", "sender_name": "陈明（小明）", "text": "哈哈"}
        for who in ([], ["我"]):
            self.call(self.turn(asked, chatter), who=who)
            self.assertEqual(self.who(), [RAIN], who)
        self.assertEqual(people.speaker(MagicMock(live_batch=[{"sender": "a"}, {"sender": "b", "sender_name": "乙"}])), {"id": "b", "name": "乙"})

    def test_asked_for_again_by_somebody_else_is_for_both(self):
        self.cfg["plugins"] = {"watch": {"max_items": 1}}
        self.profiles = resolve_chat_profiles(self.cfg)
        self.call(self.turn())
        res = self.call(self.turn({"sender": "wxid_ming", "sender_name": "陈明（小明）"}))
        self.assertEqual((res["ok"], res["will_tell"]), (True, ["小雨", "陈明（小明）"]))
        self.assertEqual(self.who(), [RAIN, MING])
        self.assertIn("最多同时盯 1 件", self.call(self.turn(), what="另一件")["error"])

    def test_everybody_however_it_is_written(self):
        self.assertEqual(people.find(MagicMock(live_batch=[], group_members=None, member_names=None), ["All", "ALL", "大家"]), [])


class TestMentions(unittest.TestCase):
    """Delivery @s them, or names them where it can't."""

    def deliver(self, chat=CHAT, refuse=False, **kw):
        sent, _, store = [], *temp_store(self)

        def send_text(c, text, **more):
            sent.append((text, more))
            if refuse and more.get("mentions"):
                raise Unsupported("mention_member_unavailable")
            return {"client_msg_id": 1, "task_id": 1, "detail": "ok"}
        t = fake_transport(send_text=send_text, supports_idempotency_key=True, **kw)
        d = Delivery(store, t, dict, lambda: False, lambda *a, **k: None)
        self.assertEqual(d.deliver_proactive(chat, "公布了", "watch", idempotency_key="k", mentions=[RAIN, MING, {"id": "", "name": "小华"}]), "sent")
        return sent, store.history(chat, 0)[-1]["text"]

    def test_each_way(self):
        self.assertEqual(self.deliver(can_mention=True), (
            [("小华，公布了", {"mentions": ["wxid_rain", "wxid_ming"], "idempotency_key": "k"})], "@小雨 @小明 小华，公布了"))
        plain = "小雨、小明、小华，公布了"
        self.assertEqual(self.deliver(), ([(plain, {"idempotency_key": "k"})], plain))
        sent, said = self.deliver(can_mention=True, refuse=True)  # one of them has left the group
        self.assertEqual((sent[1:], said), ([(plain, {"idempotency_key": "k-named"})], plain))


class TestJina(_Case):
    def setUp(self):
        super().setUp()
        self.jina.side_effect = lambda url: f"<p>{OLD}</p>"
        self.start(patch.object(watch.links, "extract", side_effect=lambda url, html: {"text": html[3:-4]}))

    def off(self):
        self.cfg["chat_profiles"][CHAT]["plugins"]["watch"] = {"jina": False}
        self.profiles = resolve_chat_profiles(self.cfg)

    def test_only_when_we_are_turned_away_and_it_is_on(self):
        self.assertTrue(self.add()["ok"])
        self.jina.assert_not_called()
        self.page = {"error": "RuntimeError: HTTP 403"}
        self.assertTrue(self.add(what="另一件")["ok"])
        self.jina.assert_called_once_with(URL)
        self.off()
        self.assertIn("不让程序打开", self.add(what="第三件")["error"])
        self.assertEqual(self.jina.call_count, 1)

    def test_an_address_that_looks_personal_is_not_told(self):
        for url, ok in {URL: True, "https://a.example/visa-bulletin-for-january-2027-page?month=2027-01&lang=zh": True,
                        "https://a.example/x?token=abc": False, "https://a.example/x?a=me@b.example": False,
                        "https://me:pw@a.example/x": False, "https://a.example/d/1aB2cD3eF4gH5iJ6kL7mN8": False,
                        "https://a.example/x?v=9f8e7d6c5b4a39281706f5e4": False, "ftp://a.example/x": False,
                        "https://a.example/orders/550e8400-e29b-41d4-a716-446655440000": False,
                        "https://a.example/s/aB3-xY7_kL9mN2-pQ4rS8": False,
                        "https://a.example/orders/550e8400%2De29b%2D41d4%2Da716%2D446655440000": False,
                        "https://a.example/u/me@b.example": False, "https://a.example/u/me%40b.example/list": False,
                        "https://a.example/@somebody/list": True,  # a public account's page
                        "https://a.example/Org/SomeVeryLongRepositoryName/releases": True, "https://a.example/GraduateAdmissionsNoticeBoard": True,
                        "https://a.example/s/aBcDkXyZqRtLmNoPwVuTs": False,
                        **{f"https://a.example/x?{q}": False for q in (
                            "accessToken=1", "api_key=1", "apikey=1", "user_id=1", "userid=1", "sessionid=1", "code=1", "order_no=1",
                            "orderNumber=12345678", "trackingNumber=12345678", "tracknum=1", "trknbr=1",
                            "next=%2Faccount%3Ftoken%3Dabc", "q=a%3D1%26sid%3Dabc", "u=%2Fa%3Fnext%3D%252Fb%253Ftoken%253Dabc")},
                        **{f"https://a.example/x?{q}": True for q in (
                            "keyword=名单", "author=教务处", "design=1", "assign=2", "sort_order=desc", "orderby=time",
                            "city_code=310000", "stock_code=600519", "page=2", "categoryId=12", "next=%2Flist%3Fpage%3D2")},
                        "https://a.example/iphone-17-pro-max-256gb-5g-a3258-silver": True}.items():
            self.assertEqual(watch.jina.shareable(url), ok, url)
        with patch("wxbot.infra.net._public", return_value=False):
            self.assertFalse(watch.jina.shareable("http://192.168.1.1/"))

    def test_a_task_found_through_jina_keeps_to_it_until_it_is_switched_off(self):
        self.page = {"error": "RuntimeError: HTTP 403"}
        self.add()
        self.fetch.reset_mock()
        self.check(NOON + HOUR)
        self.fetch.assert_not_called()
        self.decide.assert_not_called()  # the same text
        self.assertTrue(watch.PLUGIN.snapshot(self.store, CHAT, self.cfg, self.profiles)[str(self.items()[0]["id"])]["jina"])
        self.off()
        self.check(NOON + 2 * HOUR)
        self.assertEqual((self.fetch.call_count, self.jina.call_count), (1, 2))

    def test_a_page_read_before_goes_to_jina_after_some_failures_in_a_row(self):
        self.add()
        self.page = {"error": "RuntimeError: HTTP 403"}
        for h in range(1, watch.JINA_AFTER_FAILS):
            self.check(NOON + h * HOUR)
        self.jina.assert_not_called()
        self.check(NOON + watch.JINA_AFTER_FAILS * HOUR)
        self.jina.assert_called_once()
        self.assertEqual(self.store.get_state(watch._state_key(self.items()[0]))["error"], "")

    def test_so_does_a_login_page_in_its_place(self):
        self.cfg["chat_profiles"][CHAT]["plugins"]["watch"] = {"looks_per_day": 9}
        self.profiles = resolve_chat_profiles(self.cfg)
        long = OLD + "\n" + "往期名单 " * 200
        self.page = {"text": long}
        self.add()
        state = lambda: self.store.get_state(watch._state_key(self.items()[0]))
        self.page, self.verdict = {"text": "请先登录"}, verdict(visible=False)
        self.jina.side_effect = lambda url: "<p>请完成验证</p>"  # no better there: both are read by the model once only
        self.structured.reset_mock()
        for h in range(1, watch.JINA_AFTER_FAILS + 3):
            self.check(NOON + h * HOUR)
        self.assertEqual((self.jina.call_count, self.structured.call_count), (3, 2))
        self.assertEqual((state()["fails"], state()["jina"]), (watch.JINA_AFTER_FAILS + 2, False))
        self.assertIn("登录", state()["error"])
        self.jina.side_effect = lambda url: f"<p>{long}</p>"
        self.check(NOON + 9 * HOUR)
        self.assertEqual((state()["error"], state()["jina"], state()["text"]), ("", True, "\n".join(" ".join(x.split()) for x in long.splitlines())))

    def test_a_page_that_is_gone_is_not_tried_there_and_the_sites_own_error_stays(self):
        self.page = {"error": "RuntimeError: HTTP 404"}
        self.assertIn("HTTP 404", self.add()["error"])
        self.jina.assert_not_called()
        self.page = {"error": "RuntimeError: HTTP 403"}
        self.jina.side_effect = RuntimeError("Jina 暂时读不了（429）")
        self.assertIn("这个网站不让程序打开", self.add()["error"])

    def test_what_is_sent_and_a_refusal_there_is_a_failure(self):
        answer = lambda **data: MagicMock(status_code=200, json=lambda: {"data": data})
        self.jina.side_effect = None
        with patch.object(watch.jina.httpx, "post", return_value=answer(html="<p>x</p>", httpStatus=200)) as post, \
             patch("ai.keys.get", return_value=""):
            self.assertEqual(REAL_FETCH_HTML(URL + "#me"), "<p>x</p>")
            self.assertEqual(post.call_args.kwargs["json"], {"url": URL})
            self.assertNotIn("Authorization", post.call_args.kwargs["headers"])
            post.return_value = answer(html="<p>Just a moment...</p>", httpStatus=403)
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                REAL_FETCH_HTML(URL)
            # a short address: the site refuses the page it leads to, and names it; asked for by its own address it opens
            denied = lambda to: answer(httpStatus=403, html="<h1>Access Denied</h1>You don't have permission to access "
                                       f"\"{to.replace(':', '&#58;').replace('/', '&#47;')}\" on this server.")
            post.reset_mock()
            post.side_effect = [denied("http://example.org/long/page"), answer(html="<p>y</p>", httpStatus=200)]
            self.assertEqual(REAL_FETCH_HTML(URL), "<p>y</p>")
            self.assertEqual([c.kwargs["json"]["url"] for c in post.call_args_list], [URL, "https://example.org/long/page"])
            for to, error, asked in ((URL, RuntimeError, 1), ("https://evil.example/x", RuntimeError, 1),
                                     ("https://example.org/x?token=abc", PermissionError, 1), ("https://example.org/other", RuntimeError, 2)):
                post.reset_mock()
                post.side_effect = [denied(to), denied("https://example.org/third")]
                with self.assertRaises(error):
                    REAL_FETCH_HTML(URL)
                self.assertEqual(post.call_count, asked, to)
            post.reset_mock(side_effect=True)
            with self.assertRaises(PermissionError):  # whoever calls it
                REAL_FETCH_HTML(URL + "?token=abc")
            post.assert_not_called()


class TestLookUpReminders(_Case):
    def tool(self):
        mem = MemoryManager(self.cfg, self.store, profiles=self.profiles, is_chat_on=lambda c: True)
        return mem.build_tools(CHAT, allow_write_reminders=True, now=NOON)[1]["manage_reminder"]

    def test_it_searches_when_due_and_says_so_when_it_could_not(self):
        rid = self.tool()(action="add", title="今天的金价", repeat_type="daily", trigger_local_iso="2027-01-05 08:00", look_up=True)["id"]
        rem = self.store.get_reminder(rid)
        self.assertEqual(rem["payload"], {"look_up": True})
        s = self.scheduler()
        with patch("wxbot.app.prompts.generate", return_value="金价 900") as gen:
            s.tick_reminders(rem["trigger_at"] + 5)
        self.assertTrue(gen.call_args.kwargs["web_search"])
        with patch("wxbot.app.prompts.generate", side_effect=RuntimeError("down")) as gen:
            s.tick_reminders(rem["trigger_at"] + 86400 + 5)
            s.tick_reminders(rem["trigger_at"] + 86400 + 35)
        self.assertEqual(gen.call_count, 1)
        self.assertEqual(self.sent[0], "金价 900")
        self.assertIn("没查成", self.sent[1])
        self.assertEqual(len(self.sent), 2)

    def test_at_most_twice_a_day_and_only_with_a_search(self):
        add = lambda expr: self.tool()(action="add", title="金价", repeat_type="cron", cron_expr=expr, look_up=True)
        self.assertTrue(add("0 8,20 * * *")["ok"])
        self.assertIn("最多两次", add("0 8-20/2 * * *")["error"])
        rid = self.tool()(action="add", title="喝水", repeat_type="cron", cron_expr="0 8-20/2 * * *")["id"]
        self.assertIn("最多两次", self.tool()(action="update", reminder_id=rid, look_up=True)["error"])
        self.cfg["llm"]["web_search"] = False
        self.assertIn("不能联网", add("0 8 * * *")["error"])

    def test_the_panel_has_the_same_limits(self):
        self.addCleanup(close_panel_store)
        add = lambda expr, **kw: reminders_api.mutate_reminder(
            {"action": "add", "chat": CHAT, "title": "金价", "repeat_type": "cron", "cron_expr": expr, **kw},
            cfg=self.cfg, db_path=os.path.join(self.dir, "bot.db"))
        with self.assertRaisesRegex(ValueError, "最多两次"):
            add("*/30 * * * *", look_up=True)
        self.assertTrue(add("*/30 * * * *")["ok"])
        self.assertEqual(self.store.get_reminder(add("0 8,20 * * *", look_up=True)["id"])["payload"], {"look_up": True})


class TestMoreQuotes(_Case):
    def test_symbols_and_hours(self):
        for raw, want in {"GC=F": ("FX", "GC=F"), "usdcny=x": ("FX", "CNY=X"), "EURUSD=X": ("FX", "EURUSD=X"),
                          "btc-usd": ("COIN", "BTC-USD"), "BRK-B": ("US", "usBRK-B")}.items():
            self.assertEqual(market.normalize_symbol(raw), want, raw)
        at = lambda d, h: datetime.datetime(2026, 12, d, h, 0, tzinfo=market.TZ_US).timestamp()
        self.assertEqual([market.is_market_open("FX", at(d, h)) for d, h in ((18, 16), (18, 17), (19, 12), (20, 12), (20, 18), (21, 3))],
                         [True, False, False, False, True, True])
        self.assertTrue(market.is_market_open("COIN", at(19, 12)))
        self.assertIsNone(market.session_day("FX", {"day": "2026-12-24", "at": NOON - 7 * HOUR}, NOON))
        self.assertEqual(market.session_day("FX", {"day": "2026-12-23", "at": NOON - 60}, NOON), "2026-12-23")

    def test_a_target_speaks_once_until_it_is_set_again(self):
        self.cfg = config(market={"max_per_day": 9})
        self.profiles = resolve_chat_profiles(self.cfg)
        quote = {"GC=F": {"symbol": "GC=F", "name": "Gold", "price": 4010.0, "prev_close": 3990.0, "change_pct": 0.5}}
        now = NOON
        with patch.object(market, "fetch_quotes", return_value=quote), \
             patch("wxbot.app.prompts.generate", side_effect=lambda *a, **kw: "到价了"):
            market.change_watchlist(self.store, CHAT, {}, "set", "GC=F", target_above=4000)
            s = self.scheduler()
            for day in range(4):  # from Thursday over the weekend: above the line all the time
                s.tick_watchers(now + day * 86400)
                s.tick_watchers(now + day * 86400 + 2 * HOUR)
            self.assertEqual(len(self.sent), 1)
            with patch.object(market.time, "time", return_value=time.time() + 100):
                market.change_watchlist(self.store, CHAT, {}, "set", "GC=F", target_above=4000)
            s.tick_watchers(now + 4 * 86400)
            self.assertEqual(len(self.sent), 2)

    def test_a_target_reached_at_night_is_told_in_the_morning(self):
        self.cfg = config(market=True)
        self.profiles = resolve_chat_profiles(self.cfg)
        self.store.upsert_watch_item(CHAT, "market", "BTC-USD", label="比特币", params={"target_above": 50000})
        night = datetime.datetime(2026, 12, 25, 2, 0, tzinfo=TZ).timestamp()
        q = {"symbol": "BTC-USD", "name": "BTC", "price": 50100.0, "prev_close": 49900.0, "change_pct": 0.4}
        for i, later in enumerate((49000.0, 50200.0)):  # back below the line by the morning, or still above it
            night += i * 86400
            morning = night + 4 * HOUR + 3
            self.sent.clear()
            self.store.upsert_watch_item(CHAT, "market", "BTC-USD", params={"target_above": 50000, "armed": {"target_above": int(later)}})
            quote = {"BTC-USD": dict(q)}
            with patch.object(market, "fetch_quotes", return_value=quote), patch("wxbot.app.prompts.generate") as gen:
                s = self.scheduler()

                def draft(*a, **kw):  # it takes seconds, and the watchers' thread comes by meanwhile
                    if gen.call_count == 1:
                        s.tick_watchers(morning + 5)
                    return "夜里到价了"
                gen.side_effect = draft
                s.tick_watchers(night)
                self.assertEqual(self.sent, [])
                quote["BTC-USD"]["price"] = later
                s.tick_watchers(morning)
                s.tick_reminders(morning)
                s.tick_watchers(morning + 400)
            self.assertEqual((self.sent, gen.call_count), (["夜里到价了"], 1), later)
            self.assertIn(f"12-{25 + i} 02:00", gen.call_args.args[2])
            self.assertIn("50100", gen.call_args.args[2])  # what it was then

    def test_a_target_reached_at_night_outlives_a_late_start_and_a_lost_week(self):
        self.cfg = config(market=True)
        self.profiles = resolve_chat_profiles(self.cfg)
        self.store.upsert_watch_item(CHAT, "market", "BTC-USD", label="比特币", params={"target_above": 50000})
        night = datetime.datetime(2026, 12, 25, 2, 0, tzinfo=TZ).timestamp()
        quote = {"BTC-USD": {"symbol": "BTC-USD", "name": "BTC", "price": 50100.0, "prev_close": 49900.0, "change_pct": 0.4}}
        with patch.object(market, "fetch_quotes", return_value=quote), \
             patch("wxbot.app.prompts.generate", side_effect=lambda *a, **kw: a[2]):
            s = self.scheduler()
            s.tick_watchers(night)
            quote["BTC-USD"]["price"] = 49000.0
            s.tick_reminders(night + 7 * 86400)  # a week later it is no news any more
            self.assertEqual(self.sent, [])
            quote["BTC-USD"]["price"] = 50300.0
            s.tick_watchers(night + 8 * 86400)  # and there it is again, at night
            quote["BTC-USD"]["price"] = 49000.0
            s.tick_reminders(night + 8 * 86400 + 12 * HOUR)  # the computer was asleep until the afternoon
        self.assertEqual(len(self.sent), 1)
        self.assertIn("50300", self.sent[0])
        self.assertIn("01-02 02:00", self.sent[0])

    def test_a_futures_move_is_told_once_for_each_close_it_is_measured_from(self):
        def key(sym, day, prev):
            ev, = market.evaluate_quote(CHAT, {"symbol": sym, "label": ""}, {"name": sym, "price": prev * 1.03, "prev_close": prev, "change_pct": 3.0},
                                        {"default_change_pct": 2.0}, day)
            return ev["dedup_key"]
        self.assertEqual(key("GC=F", "2026-12-21", 4000.0), key("GC=F", "2026-12-22", 4000.0))  # over midnight in New York
        self.assertNotEqual(key("GC=F", "2026-12-22", 4000.0), key("GC=F", "2026-12-22", 4120.0))  # the evening after the close
        for sym in ("CNY=X", "BTC-USD", "usNVDA"):  # measured from midnight, or from the day before
            self.assertNotEqual(key(sym, "2026-12-21", 4000.0), key(sym, "2026-12-22", 4000.0))

    def test_only_the_price_that_changed_or_is_asked_for_again_speaks_again(self):
        old = {"target_above": 200.0, "target_below": 100.0, "armed": {"target_above": 1, "target_below": 2}}
        now = int(time.time())
        armed = lambda params, **kw: market.arm(params, old, **kw)["armed"]
        self.assertEqual(armed({"target_above": 200.0, "target_below": 100.0, "change_pct": 5}), {"target_above": 1, "target_below": 2})
        got = armed({"target_above": 200.0, "target_below": 150.0})
        self.assertEqual(got["target_above"], 1)
        self.assertGreaterEqual(got["target_below"], now)
        self.assertGreaterEqual(armed({"target_above": 200.0}, again=["target_above"])["target_above"], now)
        self.assertNotIn("armed", market.arm({"change_pct": 5}, old))
        # the panel: a new short name wakes nothing
        self.addCleanup(close_panel_store)
        save = lambda label, **params: reminders_api.mutate_watch(
            {"action": "upsert", "chat": CHAT, "watcher": "market", "item_key": "NVDA", "label": label, "params": params},
            db_path=os.path.join(self.dir, "bot.db"))
        row = lambda: self.store.list_watch_items(CHAT, "market")[0]["params"]["armed"]["target_above"]
        with patch.object(market.time, "time", return_value=1000.0):
            save("英伟达", target_above=200)
        save("NV", target_above=200, change_pct=5)
        self.assertEqual(row(), 1000)
        save("NV", target_above=210)
        self.assertGreaterEqual(row(), now)


if __name__ == "__main__":
    unittest.main()
