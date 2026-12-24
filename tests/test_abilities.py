"""What the reply model is told it can do (features/abilities.py): the list follows the chat's switches and the turn,
agrees with the tools really given, and no feature can be added without saying what it does."""
import dataclasses
import os
import time
import tomllib
import unittest
from unittest.mock import patch

from helpers import temp_store

from wxbot import features
from wxbot.core import schema
from wxbot.core.config import chat_llm_cfg, resolve_chat_profiles
from wxbot.features import abilities
from wxbot.features.memory import MemoryManager

with open(os.path.join(os.path.dirname(__file__), "..", "config.toml"), "rb") as f:
    SHIPPED = tomllib.load(f)  # not the config.local.toml of whoever runs this

GROUP, DM = "g1@chatroom", "wxid_friend"
EVERYTHING = {"memory": True, "proactive": True, "red_packet": True, "location": {"location_id": "101010100"}, "plugins": {
    "weather": True, "market": True, "news": True, "path": True, "amap": True, "google_maps": True, "svg": True,
    "deep_analysis": True, "fortune": True}}


class TestAbilities(unittest.TestCase):
    def setUp(self):
        _, self.store = temp_store(self)
        self.watched = [self.store.upsert_watch_item(c, "market", "usAAPL") for c in (GROUP, DM)]
        p = patch("ai.keys.get", return_value="k")
        p.start()
        self.addCleanup(p.stop)

    def ctx(self, profile, chat=GROUP, **kw):
        cfg = {**SHIPPED, "chat_profiles": {chat: profile}, "summary": {**SHIPPED["summary"], "auto": True},
               "amap": {"enabled": True}, "google_maps": {"enabled": True}}
        profiles = resolve_chat_profiles(cfg)
        return features.TurnContext(**{**dict(
            cfg=cfg, lcfg=chat_llm_cfg(cfg, chat, resolved=profiles), chat=chat, profiles=profiles, history=[],
            is_group=chat == GROUP, now=time.time(), store=self.store, can_send_images=True, can_send_stickers=True), **kw})

    def cut_in(self, profile):
        return self.ctx(profile, addressed=False, unprompted=True)

    def turn(self, ctx):
        mem = MemoryManager(ctx.cfg, self.store, profiles=ctx.profiles, is_chat_on=lambda c: True)
        return features.assemble_turn([p.prepare_turn(ctx) for p in [mem, *features.reply_features()]])

    def parts(self, ctx):
        """The list as {"now" / "ask" / "auto" / "off" / "unset" / "quiet": text}, '' for a part it leaves out."""
        heads = {"now": "现在就能做：", "ask": "这一轮是你自己插话", "auto": "你会自己做", "off": "这里没开：", "unset": "这里开着，但还缺设置",
                 "quiet": "这里没开、不会主动做的："}
        out, cur = dict.fromkeys(heads, ""), None
        for line in abilities.guide(ctx).removesuffix(abilities.rules(ctx)).splitlines():
            cur = next((k for k, h in heads.items() if line.startswith(h)), cur)
            if cur:
                out[cur] += line + "\n"
        return out

    def test_the_list_agrees_with_the_tools_in_every_kind_of_turn(self):
        cut_in = self.cut_in(EVERYTHING)
        for profile in (EVERYTHING, {"memory": True}, {"proactive": True}, {}):
            for ctx in (self.ctx(profile), self.ctx(profile, chat=DM), self.cut_in(profile),
                        dataclasses.replace(self.cut_in(profile), to_bot=True), self.ctx(profile, dry_run=True)):
                got = {s["name"] for s in self.turn(ctx).specs}
                for a in features.all_abilities():
                    can = bool(a.on(ctx)) and (ctx.asked or not a.asked)
                    for t in a.tools:
                        self.assertEqual(t in got, can, f"{a.id}: {t}, asked={ctx.asked}, {profile}")
        # what only a request may start is a tool as soon as somebody speaks to the bot, @ or not
        asked = {"manage_reminder", "deep_analyze", "fortune"}
        self.assertFalse(asked & {s["name"] for s in self.turn(cut_in).specs})
        self.assertLessEqual(asked, {s["name"] for s in self.turn(dataclasses.replace(cut_in, to_bot=True)).specs})

    def test_what_is_on_off_automatic_or_needs_asking(self):
        p = self.parts(self.ctx(EVERYTHING))
        for word in ("上网搜索", "设提醒", "查国内外地图", "画示意图", "深度分析", "算命", "翻以前的聊天"):
            self.assertIn(word, p["now"])
        for word in ("抢", "气象预警", "股票", "重大的新闻", "PATH", "文字总结"):
            self.assertIn(word, p["auto"])
        self.assertEqual((p["ask"], p["off"].strip(), p["quiet"]), ("", "这里没开：发表情包", ""))  # no stickers yet

        p = self.parts(self.cut_in(EVERYTHING))
        self.assertIn("设提醒、深度分析、加减自选股、改天气提醒的位置、算命", p["ask"])
        self.assertNotIn("提醒", p["now"])
        off = abilities.guide(self.ctx({"memory": True}))
        self.assertNotIn("加减自选股", off)  # 股市异动 being off says it

        p = self.parts(self.ctx({"memory": True}))
        for word in ("设提醒", "查地图", "画图", "深度分析", "算命"):
            self.assertIn(word, p["off"])
        self.assertIn("天气", p["now"])  # it can still look the weather up: only the alerts are off
        self.assertNotIn("天气", p["off"])
        self.assertIn("和风天气", p["quiet"])

        dm = abilities.guide(self.ctx({"memory": True}, chat=DM))
        self.assertNotIn("语音总结", dm)  # groups only: neither on nor off in a 1:1 chat
        self.assertNotIn("技能", dm)  # none made for this chat: nothing to say

    def test_the_list_follows_keys_models_and_the_transport(self):
        ctx = self.ctx(EVERYTHING, can_send_images=False)
        p = self.parts(ctx)
        self.assertIn("画图", p["off"])
        self.assertIn("深度分析", p["off"])
        local = {**ctx.cfg, "wechat": {**(ctx.cfg.get("wechat") or {}), "transport": "local"}}
        self.assertNotIn("红包", abilities.guide(dataclasses.replace(ctx, cfg=local)))
        lcfg = {**ctx.lcfg, "web_search": False}
        self.assertIn("上网搜索", self.parts(dataclasses.replace(ctx, lcfg=lcfg))["off"])
        with patch("ai.keys.get", return_value=""):
            p = self.parts(ctx)
        self.assertIn("查地图", p["off"])
        self.assertIn("听语音", p["off"])
        self.assertIn("看视频", p["off"])
        self.assertIn("和风天气（还没填凭据，要机器人主人在面板里填）", p["unset"])
        self.assertNotIn("气象预警", p["auto"])

    def test_voice_and_video_follow_the_chats_own_models(self):
        def only(*names):  # these providers' keys are set
            return patch("ai.keys.get", side_effect=lambda k: "k" if k in names else "")
        own = {**EVERYTHING, "models": {"stt": {"use": "deepseek/some-asr"}, "video": {"use": "deepseek/some-video"}}}
        with only("deepseek_api_key"):
            now = self.parts(self.ctx(own))["now"]
            self.assertIn("听语音", now)
            self.assertIn("看视频", now)
        with only("openai_api_key", "ark_api_key", "gemini_api_key", "openrouter_api_key"):
            off = self.parts(self.ctx(own))["off"]
            self.assertIn("听语音", off)
            self.assertIn("看视频", off)
        broken = {**EVERYTHING, "models": {"video": {"use": "nobody/x"}}}
        self.assertIn("看视频", self.parts(self.ctx(broken))["off"])

    def test_what_is_off_never_promises_a_search_it_does_not_have(self):
        ctx = self.ctx({"memory": True})
        text = abilities.guide(dataclasses.replace(ctx, lcfg={**ctx.lcfg, "web_search": False}))
        self.assertIn("上网搜索", text.split("这里没开：")[1].splitlines()[0])
        self.assertNotIn("现查", text)
        only_packets = self.parts(self.ctx({**EVERYTHING, "red_packet": False}))["quiet"]
        self.assertIn("抢红包", only_packets)
        self.assertNotIn("天气", only_packets)

    def test_a_push_that_is_on_but_not_set_up_says_what_is_missing(self):
        self.store.delete_watch_item(self.watched[0])
        p = self.parts(self.ctx({**EVERYTHING, "location": {"name": "北京"}}))
        self.assertIn("和风天气（还没设这里的位置，有人说一声就能设）", p["unset"])  # a name alone is no place to ask QWeather about
        self.assertIn("股市异动（还没加自选股，有人说一声就能加）", p["unset"])
        self.assertIn("〔manage_watchlist〕", p["now"])  # and it can
        self.assertIn("〔set_weather_place〕", p["now"])
        self.assertEqual(p["quiet"], "")  # they are on
        self.assertNotIn("股票", p["auto"])
        self.store.upsert_watch_item(GROUP, "market", "sh600519", "茅台", {})
        self.assertIn("股票", self.parts(self.ctx(EVERYTHING))["auto"])

    def test_stickers_are_offered_once_there_are_some(self):
        self.assertIn("发表情包", self.parts(self.ctx(EVERYTHING))["off"])
        with patch.object(type(self.store), "list_stickers", return_value=[{"id": "a"}]):
            self.assertIn("发微信表情包", self.parts(self.ctx(EVERYTHING))["now"])

    def test_a_reply_turn_carries_the_list_once_and_first(self):
        guide = self.turn(self.ctx(EVERYTHING)).guide
        self.assertEqual(guide.count("【你在这个会话里会的】"), 1)
        self.assertLess(guide.index("【你在这个会话里会的】"), guide.index("send_svg"))
        self.assertIn(abilities.RULES, guide)

    def test_what_tools_share_is_said_once_and_each_tool_is_named_where_its_job_is(self):
        """Three tools set 提醒 of a kind (到点、股票、天气): one list says whose job is which, one set of rules covers them
        all, and no feature repeats either, or tells the time again (prompts._now does)."""
        self.store.add_fact(GROUP, "preference", "老张", subject="称呼:张三")
        history = [{"role": "user", "text": "看看 https://example.com/a", "time": time.time()},
                   {"role": "user", "text": "[文件] a.pdf", "time": time.time(), "file": {"name": "a.pdf", "size": 9}}]
        cut_in = dataclasses.replace(self.cut_in(EVERYTHING), history=history)
        for ctx, back_out in ((self.ctx(EVERYTHING, history=history), 0), (cut_in, 1), (dataclasses.replace(cut_in, to_bot=True), 1)):
            turn = self.turn(ctx)
            for once in ("用工具的规矩", "一律不理", "返回成功了再说办好了", "别大段照搬"):
                self.assertEqual(turn.guide.count(once), 1, once)
            self.assertEqual(turn.guide.count("[不回]"), back_out)  # only a turn that may back out is told how to
            self.assertNotIn(time.strftime("%Y-%m-%d", time.gmtime(ctx.now)), turn.guide)
            now = self.parts(ctx)["now"].splitlines()
            for a in features.all_abilities():
                if a.tools and a.on(ctx) and (ctx.asked or not a.asked):
                    self.assertEqual(sum(f"〔{'、'.join(a.tools)}〕" in line for line in now), 1, a.id)
        settings = {s["name"]: s["description"] for s in self.turn(self.ctx(EVERYTHING)).specs
                    if s["name"] in ("manage_reminder", "manage_watchlist", "set_weather_place")}
        self.assertEqual(len(settings), 3)
        for name, description in settings.items():
            self.assertTrue(description.startswith("有人明确要求"), name)
        self.assertIn("只管按时间的提醒", settings["manage_reminder"])

    def test_how_to_address_people_is_said_only_where_somebody_asked_for_it(self):
        self.assertNotIn("【称呼】", self.turn(self.ctx(EVERYTHING)).guide)
        self.store.add_fact(GROUP, "preference", "老张", subject="称呼:张三")
        self.assertIn("【称呼】", self.turn(self.ctx(EVERYTHING)).guide)

    def test_reminders_on_trial_say_so_where_they_are_offered(self):
        ctx = self.ctx(EVERYTHING)
        self.assertNotIn("试运行", abilities.guide(ctx))
        trial = {**ctx.cfg, "proactive": {**ctx.cfg["proactive"], "dry_run": True}}
        line = next(x for x in self.parts(dataclasses.replace(ctx, cfg=trial))["now"].splitlines() if "manage_reminder" in x)
        self.assertIn("不会真的发消息", line)

    def test_a_feature_that_says_nothing_of_itself_is_refused(self):
        def feature(**kw):
            return type("_F", (), {"id": "quiet", "order": 3, "tool_rounds": 0,
                                   "prepare_turn": lambda self, ctx: features.TurnContribution(),
                                   "tools": lambda self, cfg, chat, resolved=None: ([], {}, ""), **kw})()
        ok = features.Ability("quiet", "x", "x", on=lambda ctx: True)
        with patch.dict(features._REPLY_FEATURES), patch.dict(features._TOOLS), patch.dict(features._PUSHERS):
            for bad in ({}, {"abilities": ok}, {"abilities": ["x"]}, {"abilities": ("x",)}):
                for register in (features.register_reply_feature, features.register_tools):
                    with self.assertRaisesRegex(TypeError, "abilities"):
                        register(feature(**bad))
            features.register_reply_feature(feature(abilities=(ok,)))
            self.assertIn(ok, features.all_abilities())
            with self.assertRaisesRegex(TypeError, "ability"):
                features.register_pusher(type("_P", (features.Pusher,), {"id": "quiet_push"})())

    def test_a_config_table_or_chat_plugin_nobody_speaks_for_is_refused(self):
        features.check_slices()
        with patch.dict(schema._SECTIONS, {"new_thing": schema.Section("new_thing")}):
            with self.assertRaisesRegex(ValueError, "new_thing"):
                features.check_slices()
            with patch.dict(features._ABILITIES):
                features.register_ability(features.Ability("x", "x", "x", on=lambda ctx: True, covers=("new_thing",)))
                features.check_slices()
        plugin = type("_A", (features.ChatAttachable,), {"id": "new_plugin", "name": "新插件"})()
        with patch.dict(features._ATTACHABLE, {"new_plugin": plugin}), self.assertRaisesRegex(ValueError, "new_plugin"):
            features.check_slices()


if __name__ == "__main__":
    unittest.main()
