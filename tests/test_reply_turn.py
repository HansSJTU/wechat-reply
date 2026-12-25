"""Unit tests for the L4 reply-turn tool protocol (TurnContext, TurnContribution, TurnOutcome, ReplyFeature)."""
import dataclasses
import threading
import time
import unittest
from unittest.mock import patch

from fake_transport import fake_transport
from helpers import temp_store

from wxbot import features
from wxbot.app import prompts
from wxbot.app.pipeline import Pipeline
from wxbot.core.config import load_config
from wxbot.features import deep_analysis, emoji, memory
from wxbot.features.deep_analysis import common
from wxbot.features.deep_analysis import run as da_run
from wxbot.features.memory import MemoryManager
from wxbot.infra import webrender


class TestReplyTurnProtocol(unittest.TestCase):
    def test_builtin_reply_features_and_tool_provider_compatibility(self):
        registered = features.reply_features()
        self.assertEqual(
            [f.id for f in registered],
            ["abilities", "links", "files", "maps", "skills", "svg", "deep_analysis", "watchlist", "weather_place",
             "watch_page", "fortune", "emoji"],
        )
        for feat in registered:
            self.assertIs(type(feat.order), int, f"{feat.id} must declare an explicit int order")
        self.assertIs(type(MemoryManager.order), int)
        self.assertEqual([tp.id for tp in features.tool_providers()], ["maps", "skills"])
        self.assertIsNotNone(features.reply_feature("svg"))
        maps_feat = features.reply_feature("maps")
        self.assertIsNotNone(maps_feat)
        self.assertIs(features.reply_feature("maps"), maps_feat)
        self.assertIn(maps_feat, registered)
        self.assertIsNotNone(features.reply_feature("skills"))
        self.assertIsNone(features.reply_feature("nonexistent_feature"))

    def test_reply_features_order_is_explicit_and_finish_obeys_finish_order(self):
        class _Late:
            id = "late_feat"
            order = 90
            abilities = ()

            def prepare_turn(self, ctx):
                return features.TurnContribution()

        class _Early:
            id = "early_feat"
            order = 5
            abilities = ()

            def prepare_turn(self, ctx):
                return features.TurnContribution()

        with patch.dict(features._REPLY_FEATURES):
            features.register_reply_feature(_Late())
            features.register_reply_feature(_Early())
            ids = [f.id for f in features.reply_features()]
        self.assertLess(ids.index("early_feat"), ids.index("links"))
        self.assertGreater(ids.index("late_feat"), ids.index("emoji"))

        seen = []
        c_second = features.TurnContribution(finish=lambda o, d: seen.append("second"), finish_order=30)
        c_first = features.TurnContribution(finish=lambda o, d: seen.append("first"), finish_order=10)
        features.finish_turn([c_second, c_first], features.TurnOutcome(text="ok"), declined=False)
        self.assertEqual(seen, ["first", "second"])

    def test_tool_provider_is_transparently_adapted(self):
        class CustomToolProvider:
            id = "custom_tp"
            order = 35
            abilities = ()
            tool_rounds = 6

            def __init__(self, active: bool):
                self.active = active

            def tools(self, cfg, chat: str, resolved=None):
                if not self.active:
                    return [], {}, ""
                return (
                    [{"type": "function", "name": "ping"}],
                    {"ping": lambda: {"ok": True}},
                    "use ping when asked",
                )

        ctx = features.TurnContext(cfg={}, lcfg={}, chat="c1", profiles={}, history=[])
        with patch.dict(features._TOOLS), patch.dict(features._REPLY_FEATURES):
            features.register_tools(CustomToolProvider(True))
            feat = features.reply_feature("custom_tp")
            self.assertIsNotNone(feat)
            self.assertIs(features.reply_feature("custom_tp"), feat)
            self.assertEqual(feat.order, 35)
            all_feats = features.reply_features()
            self.assertIn(feat, all_feats)
            ids = [f.id for f in all_feats]
            self.assertLess(ids.index("maps"), ids.index("custom_tp"))
            self.assertLess(ids.index("custom_tp"), ids.index("skills"))
            c = feat.prepare_turn(ctx)
            self.assertEqual([s["name"] for s in c.specs], ["ping"])
            self.assertIn("ping", c.handlers)
            self.assertEqual(c.guide, "use ping when asked")
            self.assertTrue(c.shown_in_steps)
            self.assertEqual(c.tool_rounds, 6)

        with patch.dict(features._TOOLS), patch.dict(features._REPLY_FEATURES):
            features.register_tools(CustomToolProvider(False))
            c_off = features.reply_feature("custom_tp").prepare_turn(ctx)
            self.assertEqual(c_off.specs, [])
            self.assertEqual(c_off.tool_rounds, 0)

        self.assertNotIn("custom_tp", features._TOOLS)
        self.assertIsNone(features.reply_feature("custom_tp"))

    def test_register_requires_explicit_int_order(self):
        class _MissingFeatureOrder:
            id = "missing_feat_order"

            def prepare_turn(self, ctx):
                return features.TurnContribution()

        class _MissingToolOrder:
            id = "missing_tool_order"
            tool_rounds = 0

            def tools(self, cfg, chat: str, resolved=None):
                return [], {}, ""

        class _MissingHybridToolOrder:
            id = "missing_hybrid_order"
            tool_rounds = 0

            def tools(self, cfg, chat: str, resolved=None):
                return [], {}, ""

            def prepare_turn(self, ctx):
                return features.TurnContribution()

        with patch.dict(features._TOOLS), patch.dict(features._REPLY_FEATURES):
            with self.assertRaises(TypeError):
                features.register_reply_feature(_MissingFeatureOrder())
            self.assertNotIn("missing_feat_order", features._REPLY_FEATURES)

            with self.assertRaises(TypeError):
                features.register_tools(_MissingToolOrder())
            self.assertNotIn("missing_tool_order", features._TOOLS)
            self.assertNotIn("missing_tool_order", features._REPLY_FEATURES)

            with self.assertRaises(TypeError):
                features.register_tools(_MissingHybridToolOrder())
            self.assertNotIn("missing_hybrid_order", features._TOOLS)
            self.assertNotIn("missing_hybrid_order", features._REPLY_FEATURES)

            with self.assertRaises(TypeError):
                features._ToolProviderAdapter(_MissingToolOrder())

            for bad_order in (True, False, "50", 1.5, None):
                bad_feat = type("_BadFeature", (), {
                    "id": "bad_feat", "order": bad_order,
                    "prepare_turn": lambda self, ctx: features.TurnContribution(),
                })()
                with self.assertRaises(TypeError, msg=f"ReplyFeature order={bad_order!r} should fail"):
                    features.register_reply_feature(bad_feat)
                self.assertNotIn("bad_feat", features._REPLY_FEATURES)

                bad_tp = type("_BadToolProvider", (), {
                    "id": "bad_tp", "order": bad_order, "tool_rounds": 0,
                    "tools": lambda self, cfg, chat, resolved=None: ([], {}, ""),
                })()
                with self.assertRaises(TypeError, msg=f"ToolProvider order={bad_order!r} should fail"):
                    features.register_tools(bad_tp)
                self.assertNotIn("bad_tp", features._TOOLS)
                self.assertNotIn("bad_tp", features._REPLY_FEATURES)

                with self.assertRaises(TypeError, msg=f"_ToolProviderAdapter order={bad_order!r} should fail"):
                    features._ToolProviderAdapter(bad_tp)

            # Cross-type ID collisions between register_tools and register_reply_feature are rejected
            clash_feat = type("_ClashFeat", (), {
                "id": "maps", "order": 31,
                "prepare_turn": lambda self, ctx: features.TurnContribution(),
            })()
            with self.assertRaises(ValueError):
                features.register_reply_feature(clash_feat)

            clash_tp = type("_ClashTp", (), {
                "id": "svg", "order": 51, "tool_rounds": 0,
                "tools": lambda self, cfg, chat, resolved=None: ([], {}, ""),
            })()
            with self.assertRaises(ValueError):
                features.register_tools(clash_tp)

        # reply_features() also refuses to silently default a missing order to 50
        with patch.dict(features._REPLY_FEATURES, {"missing_feat_order": _MissingFeatureOrder()}):
            with self.assertRaises(AttributeError):
                features.reply_features()

    def test_assemble_and_finish_turn_semantics(self):
        wrapped_names = []
        order = []

        def wrap(fns: dict) -> dict:
            wrapped_names.extend(fns)
            return {k: (lambda fn=v: ("wrapped", fn())) for k, v in fns.items()}

        def f1(outcome: features.TurnOutcome, declined: bool):
            order.append(("f1", declined))
            outcome.text = outcome.text + " +1"

        def f2(outcome: features.TurnOutcome, declined: bool):
            order.append(("f2", declined))
            outcome.after_send.append(lambda: order.append(("after", outcome.text)))

        c_hidden = features.TurnContribution(
            specs=[{"name": "internal_tool"}],
            handlers={"internal_tool": lambda: "raw"},
            guide="hidden guide",
            context="ctx A",
            shown_in_steps=False,
            tool_rounds=2,
        )
        c_visible = features.TurnContribution(
            specs=[{"name": "public_tool"}],
            handlers={"public_tool": lambda: "pub"},
            guide="public guide",
            context="ctx B",
            shown_in_steps=True,
            tool_rounds=5,
            allow_silent_marker=True,
            finish=f1,
        )
        c_tail = features.TurnContribution(finish=f2)

        merged = features.assemble_turn([c_hidden, c_visible, c_tail], base_guide="base", wrap_handlers=wrap)
        self.assertEqual([s["name"] for s in merged.specs], ["internal_tool", "public_tool"])
        self.assertEqual(wrapped_names, ["public_tool"])
        self.assertEqual(merged.handlers["internal_tool"](), "raw")
        self.assertEqual(merged.handlers["public_tool"](), ("wrapped", "pub"))
        self.assertEqual(merged.guide, "base\n\nhidden guide\n\npublic guide")
        self.assertEqual(merged.context, "ctx A\n\nctx B")
        self.assertEqual(merged.tool_rounds, 5)
        self.assertTrue(merged.allow_silent_marker)

        outcome = features.finish_turn([c_hidden, c_visible, c_tail], features.TurnOutcome(text="hi"), declined=False)
        self.assertEqual(outcome.text, "hi +1")
        self.assertEqual(order, [("f1", False), ("f2", False)])
        for cb in outcome.after_send:
            cb()
        self.assertEqual(order[-1], ("after", "hi +1"))

    def test_custom_reply_feature_works_end_to_end_in_pipeline(self):
        _, st = temp_store(self)
        sent = []
        events = []

        class CustomReplyFeature:
            id = "custom_reply"
            order = 80
            abilities = ()

            def prepare_turn(self, ctx: features.TurnContext) -> features.TurnContribution:
                called = []

                def ping():
                    called.append(ctx.chat)
                    return {"ok": True}

                def finish(outcome: features.TurnOutcome, declined: bool):
                    events.append(("finish", declined, list(called)))
                    if not declined and outcome.text:
                        outcome.text = outcome.text + " [custom]"
                        outcome.after_send.append(lambda: events.append(("after_send", outcome.text)))

                return features.TurnContribution(
                    specs=[{"type": "function", "name": "custom_ping", "description": "ping",
                            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}],
                    handlers={"custom_ping": ping},
                    guide="CUSTOM_GUIDE",
                    context="CUSTOM_CONTEXT",
                    shown_in_steps=True,
                    tool_rounds=7,
                    allow_silent_marker=True,
                    finish=finish,
                )

        cfg = load_config()
        tr = fake_transport(send_text=lambda chat, text, **kw: (sent.append((chat, text)) or {
            "client_msg_id": f"m{len(sent)}", "task_id": 1, "detail": "ok"}))
        pipe = Pipeline(cfg, st, tr)
        seen_kw = {}

        def fake_reply(lcfg, history, **kw):
            seen_kw.update(kw)
            self.assertEqual(kw["tool_handlers"]["custom_ping"](), {"ok": True})
            return "收到"

        ev = {"chat": "wxid_c", "local_id": 1, "time": time.time(), "type": "text", "text": "测试",
              "is_group": False, "sender": "wxid_c", "sender_name": "测试", "reply": "always", "is_self": False}
        with patch.dict(features._REPLY_FEATURES), \
             patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply):
            features.register_reply_feature(CustomReplyFeature())
            pipe._ingest("wxid_c", ev)
            pipe._respond("wxid_c", [ev])

        self.assertIn("CUSTOM_GUIDE", seen_kw["extra"])
        self.assertIn("CUSTOM_CONTEXT", seen_kw["context"])
        self.assertEqual(seen_kw["max_tool_rounds"], 7)
        self.assertEqual(seen_kw["silent"], prompts.SILENT)
        self.assertEqual(sent, [("wxid_c", "收到 [custom]")])
        self.assertEqual(events, [("finish", False, ["wxid_c"]), ("after_send", "收到 [custom]")])

        # Declining ([不回]) notifies finish(..., declined=True) and sends nothing
        sent.clear()
        events.clear()
        ev2 = {**ev, "local_id": 2}
        with patch.dict(features._REPLY_FEATURES), \
             patch("wxbot.app.pipeline.prompts.reply", return_value=prompts.SILENT):
            features.register_reply_feature(CustomReplyFeature())
            pipe._ingest("wxid_c", ev2)
            pipe._respond("wxid_c", [ev2])
        self.assertEqual(sent, [])
        self.assertEqual(events, [("finish", True, [])])

    def test_memory_prepare_turn_and_emoji_always_cleans_text(self):
        _, st = temp_store(self)
        cfg = {
            **load_config(),
            "chat_profiles": {"g1@chatroom": {"memory": True, "proactive": True}},
        }
        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        now = time.time()
        st.add_fact("g1@chatroom", "fact", "周六聚餐", subject="安排", at=now)

        # A turn that cuts in cannot write reminders; one aimed at the bot can, @-ed or not
        ctx_auto = features.TurnContext(cfg=cfg, lcfg=cfg["llm"], chat="g1@chatroom", profiles=mem.profiles,
                                        history=[], is_group=True, addressed=False, unprompted=True, now=now)
        c_auto = mem.prepare_turn(ctx_auto)
        self.assertEqual([s["name"] for s in c_auto.specs], ["search_memory"])
        self.assertIn("周六聚餐", c_auto.context)
        self.assertFalse(c_auto.shown_in_steps)

        ctx_bot = dataclasses.replace(ctx_auto, to_bot=True)
        c_bot = mem.prepare_turn(ctx_bot)
        self.assertEqual({s["name"] for s in c_bot.specs}, {"search_memory", "manage_reminder"})
        self.assertEqual(c_bot.guide, "")  # when to use them is in the tools, what they share in features/abilities.py
        c_dry = mem.prepare_turn(dataclasses.replace(ctx_bot, dry_run=True))
        self.assertEqual([s["name"] for s in c_dry.specs], ["search_memory"])

        ctx_addr = features.TurnContext(cfg=cfg, lcfg=cfg["llm"], chat="g1@chatroom", profiles=mem.profiles,
                                        history=[], is_group=True, addressed=True, dry_run=False, now=now)
        c_addr = mem.prepare_turn(ctx_addr)
        self.assertEqual({s["name"] for s in c_addr.specs}, {"search_memory", "manage_reminder"})

        # Emoji feature still strips [表情包] echo and [仅表情] marker even when sending stickers is disabled
        ef = features.reply_feature("emoji")
        c_emo = ef.prepare_turn(features.TurnContext(
            cfg=cfg, lcfg=cfg["llm"], chat="g1@chatroom", profiles={}, history=[],
            store=st, can_send_stickers=False, now=now,
        ))
        self.assertEqual(c_emo.specs, [])
        out = features.finish_turn([c_emo], features.TurnOutcome(text="[表情包] 捂脸\n好嘞 " + emoji.EMOJI_ONLY), False)
        self.assertEqual(out.text, "好嘞")
        self.assertEqual(out.stickers, [])

    def test_a_reminder_weeks_away_can_be_moved_and_cancelled(self):
        _, st = temp_store(self)
        chat, day = "g1@chatroom", 86400
        cfg = {**load_config(), "chat_profiles": {chat: {"proactive": True, "timezone": "America/New_York"}}}
        mem = MemoryManager(cfg, st, is_chat_on=lambda c: True)
        now = time.time()
        far = st.add_reminder(chat, "implicit", "带护照", now + 28 * day)
        st.add_reminder(chat, "explicit", "交电费", now + 2 * day)
        st.add_reminder(chat, "anniversary", "结婚纪念日", now + 30 * day)
        st.add_reminder(chat, "weather", "降温", now + 9 * day)
        cut_in = features.TurnContext(cfg=cfg, lcfg=cfg["llm"], chat=chat, profiles=mem.profiles, history=[],
                                      is_group=True, addressed=False, unprompted=True, now=now)
        c_cut = mem.prepare_turn(cut_in)
        self.assertIn("交电费", c_cut.context)
        self.assertNotIn("带护照", c_cut.context)  # it could not change it
        self.assertNotIn("带护照", mem.memory_data(chat, now=now))  # nor do plugin messages see it

        c = mem.prepare_turn(dataclasses.replace(cut_in, to_bot=True))
        soon, later = c.context.split("【7天以后的提醒】")
        self.assertIn("交电费", soon)
        self.assertIn(f"#{far} [", later)
        self.assertNotIn("纪念日", c.context)
        self.assertNotIn("降温", c.context)

        moved = time.strftime("%Y-%m-%d 09:00", time.gmtime(now + 35 * day))
        call = c.handlers["manage_reminder"]
        self.assertEqual(call(action="update", reminder_id=far, trigger_local_iso=moved)["trigger_local"], moved)
        self.assertTrue(call(action="cancel", reminder_id=far)["ok"])
        self.assertNotIn("带护照", mem.memory_data(chat, now=now, later_reminders=True))

        for i in range(memory.LATER_REMINDERS_MAX + 3):
            st.add_reminder(chat, "explicit", f"远期{i:02d}", now + (40 + i) * day)
        data = mem.memory_data(chat, now=now, later_reminders=True)
        self.assertEqual(data.count("远期"), memory.LATER_REMINDERS_MAX)
        self.assertIn("还有 3 条更晚的没列出", data)

    def test_deep_analysis_launch_uses_callbacks_only(self):
        common._ACTIVE_CHATS.clear()
        self.addCleanup(common._ACTIVE_CHATS.clear)

        done = threading.Event()
        delivered_imgs = []
        delivered_txt = []

        def fake_run(req, cfg, lcfg, *, tz=None, live=False):
            return common.AnalysisOutcome(
                title="测试研报",
                draft="# 测试研报",
                images=[webrender.RenderedImage(png=b"\x89PNG", width=880, height=1600, title="测试研报", sha256="x")],
                history_text="[图片] 【深度分析】测试研报",
                progress=None,
            )

        def deliver_imgs(chat, pages, **kw):
            delivered_imgs.append((chat, len(pages), pages[0].deep_analysis, pages[0].in_set, pages[0].history_text))
            done.set()
            return len(pages)

        req = common.AnalysisRequest(chat="wxid_da", topic="测试", settings=common.settings(load_config()))
        with patch.object(da_run, "run_analysis", side_effect=fake_run), \
             patch.object(da_run, "set_live"):
            started = da_run.launch_analysis(
                req, load_config(), load_config()["llm"],
                deliver_images=deliver_imgs,
                deliver_text=lambda c, t, **kw: delivered_txt.append((c, t)),
                is_stopped=lambda: False,
                is_chat_on=lambda c: True,
            )
            self.assertTrue(started)
            self.assertTrue(done.wait(3.0))

        self.assertEqual(delivered_imgs, [("wxid_da", 1, True, False, "[图片] 【深度分析】测试研报")])
        self.assertEqual(delivered_txt, [])

    def test_finish_order_preserves_svg_emoji_and_deep_analysis_edge_cases(self):
        _, st = temp_store(self)
        now = time.time()
        st.upsert_sticker("a" * 32, source="wechat_fav", summary="大笑", tags="开心", file_len=1234, sendable=1)
        cfg = {
            **load_config(),
            "emoji": {**load_config().get("emoji", {}), "enabled": True, "send_enabled": True, "min_gap_seconds": 0},
            "chat_profiles": {"wxid_edge": {"plugins": {"svg": True, "deep_analysis": True}}},
        }
        simple_svg = '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80" viewBox="0 0 120 80"><rect width="120" height="80" fill="#fff"/><text x="10" y="40">ok</text></svg>'

        def run_case(raw_text: str, *, call_svg: bool, call_sticker: bool, call_da: bool, unprompted: bool = False,
                     to_bot: bool = False):
            hooks = features.DeliveryHooks(
                deliver_images=lambda *a, **kw: 1,
                deliver_text=lambda *a, **kw: None,
                is_stopped=lambda: False,
                is_chat_on=lambda c: True,
            )
            ctx = features.TurnContext(
                cfg=cfg, lcfg=cfg["llm"], chat="wxid_edge", profiles=cfg["chat_profiles"],
                history=[], live_batch=[], is_group=unprompted, addressed=not unprompted, unprompted=unprompted,
                to_bot=to_bot, now=now, store=st, can_send_images=True, can_send_stickers=True, delivery=hooks,
            )
            contribs = [f.prepare_turn(ctx) for f in features.reply_features()]
            assembled = features.assemble_turn(contribs)
            if call_svg:
                self.assertTrue(assembled.handlers["send_svg"](svg=simple_svg, title="草图")["ok"])
            if call_sticker:
                self.assertTrue(assembled.handlers["send_sticker"](sticker_id="a" * 8)["ok"])
            if call_da:
                with patch.object(deep_analysis, "_check_model_ready", return_value=(type("M", (), {"label": "m"})(), "", "")):
                    self.assertTrue(assembled.handlers["deep_analyze"](
                        url=None, file_name=None, video=None, topic="AI 架构对比", focus=None,
                    )["queued"])
            return features.finish_turn(contribs, features.TurnOutcome(text=raw_text), declined=False)

        # Case (b): empty text + send_svg + send_sticker -> SVG image sent, sticker skipped (matches pre-refactor)
        out_b = run_case("", call_svg=True, call_sticker=True, call_da=False)
        self.assertEqual(out_b.text, "")
        self.assertEqual(len(out_b.images), 1)
        self.assertEqual(out_b.stickers, [])

        # Case (c): [仅图片] + send_svg + deep_analyze -> SVG image sent without extra confirmation text, job queued
        out_c = run_case("[仅图片]", call_svg=True, call_sticker=False, call_da=True)
        self.assertEqual(out_c.text, "")
        self.assertEqual(len(out_c.images), 1)
        self.assertEqual(len(out_c.after_send), 1)

        # Unprompted edge case: [仅表情] + send_svg + send_sticker -> SVG kept (clean_text runs after finish hooks)
        out_u = run_case(emoji.EMOJI_ONLY, call_svg=True, call_sticker=True, call_da=False, unprompted=True)
        self.assertEqual(out_u.text, "")
        self.assertEqual(len(out_u.images), 1)
        self.assertEqual(len(out_u.stickers), 1)

        # Spoken to without an @: somebody waits for it, so a drawing with no text goes out and an analysis starts
        self.assertEqual(len(run_case("", call_svg=True, call_sticker=False, call_da=False, unprompted=True).images), 0)
        out_t = run_case("", call_svg=True, call_sticker=False, call_da=True, unprompted=True, to_bot=True)
        self.assertEqual((len(out_t.images), len(out_t.after_send)), (1, 1))


if __name__ == "__main__":
    unittest.main()
