"""Unit tests for the L4 reply-turn tool protocol (TurnContext, TurnContribution, TurnOutcome, ReplyFeature)."""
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
from wxbot.features import deep_analysis, emoji
from wxbot.features.memory import MemoryManager
from wxbot.infra import webrender


class TestReplyTurnProtocol(unittest.TestCase):
    def test_builtin_reply_features_and_tool_provider_compatibility(self):
        self.assertEqual(
            [f.id for f in features.reply_features()],
            ["links", "files", "maps", "skills", "svg", "deep_analysis", "emoji"],
        )
        self.assertEqual([tp.id for tp in features.tool_providers()], ["maps", "skills"])
        self.assertIsNotNone(features.reply_feature("svg"))
        self.assertIsNotNone(features.reply_feature("maps"))
        self.assertIsNotNone(features.reply_feature("skills"))
        self.assertIsNone(features.reply_feature("nonexistent_feature"))

    def test_reply_features_order_is_explicit_and_finish_obeys_finish_order(self):
        class _Late:
            id = "late_feat"
            order = 90

            def prepare_turn(self, ctx):
                return features.TurnContribution()

        class _Early:
            id = "early_feat"
            order = 5

            def prepare_turn(self, ctx):
                return features.TurnContribution()

        with patch.dict(features._REPLY_FEATURES, {"late_feat": _Late(), "early_feat": _Early()}):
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
        with patch.dict(features._TOOLS, {"custom_tp": CustomToolProvider(True)}):
            feat = features.reply_feature("custom_tp")
            self.assertIsNotNone(feat)
            self.assertIn("custom_tp", [f.id for f in features.reply_features()])
            c = feat.prepare_turn(ctx)
            self.assertEqual([s["name"] for s in c.specs], ["ping"])
            self.assertIn("ping", c.handlers)
            self.assertEqual(c.guide, "use ping when asked")
            self.assertTrue(c.shown_in_steps)
            self.assertEqual(c.tool_rounds, 6)

        with patch.dict(features._TOOLS, {"custom_tp": CustomToolProvider(False)}):
            c_off = features.reply_feature("custom_tp").prepare_turn(ctx)
            self.assertEqual(c_off.specs, [])
            self.assertEqual(c_off.tool_rounds, 0)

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
        with patch.dict(features._REPLY_FEATURES, {"custom_reply": CustomReplyFeature()}), \
             patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply):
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
        with patch.dict(features._REPLY_FEATURES, {"custom_reply": CustomReplyFeature()}), \
             patch("wxbot.app.pipeline.prompts.reply", return_value=prompts.SILENT):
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

        # Unaddressed group turn cannot write reminders; addressed non-dry-run turn can
        ctx_auto = features.TurnContext(cfg=cfg, lcfg=cfg["llm"], chat="g1@chatroom", profiles=mem.profiles,
                                        history=[], is_group=True, addressed=False, unprompted=True, now=now)
        c_auto = mem.prepare_turn(ctx_auto)
        self.assertEqual([s["name"] for s in c_auto.specs], ["search_memory"])
        self.assertIn("周六聚餐", c_auto.context)
        self.assertFalse(c_auto.shown_in_steps)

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

    def test_deep_analysis_launch_uses_callbacks_only(self):
        deep_analysis._ACTIVE_CHATS.clear()
        self.addCleanup(deep_analysis._ACTIVE_CHATS.clear)

        done = threading.Event()
        delivered_imgs = []
        delivered_txt = []

        def fake_run(req, cfg, lcfg, *, tz=None, live=False):
            return deep_analysis.AnalysisOutcome(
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

        req = deep_analysis.AnalysisRequest(chat="wxid_da", topic="测试", settings=deep_analysis.settings(load_config()))
        with patch.object(deep_analysis, "run_analysis", side_effect=fake_run), \
             patch.object(deep_analysis, "set_live"):
            started = deep_analysis.launch_analysis(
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

        def run_case(raw_text: str, *, call_svg: bool, call_sticker: bool, call_da: bool, unprompted: bool = False):
            hooks = features.DeliveryHooks(
                deliver_images=lambda *a, **kw: 1,
                deliver_text=lambda *a, **kw: None,
                is_stopped=lambda: False,
                is_chat_on=lambda c: True,
            )
            ctx = features.TurnContext(
                cfg=cfg, lcfg=cfg["llm"], chat="wxid_edge", profiles=cfg["chat_profiles"],
                history=[], live_batch=[], is_group=unprompted, addressed=not unprompted, unprompted=unprompted,
                now=now, store=st, can_send_images=True, can_send_stickers=True, delivery=hooks,
            )
            contribs = [f.prepare_turn(ctx) for f in features.reply_features()]
            assembled = features.assemble_turn(contribs)
            if call_svg:
                self.assertTrue(assembled.handlers["send_svg"](svg=simple_svg, title="草图")["ok"])
            if call_sticker:
                self.assertTrue(assembled.handlers["send_sticker"](sticker_id="a" * 8, reason="开心")["ok"])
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


if __name__ == "__main__":
    unittest.main()
