"""Unit tests for wxbot (crypto, store, LLM policy, pipeline, source, native sender)."""
import hashlib
import json
import os
import queue
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fake_http import json_response
from fake_transport import fake_transport

from wxbot import transport
from wxbot.app import prompts
from wxbot.app.pipeline import Pipeline
from wxbot.core import notify
from wxbot.core.paths import ROOT
from wxbot.core.store import Store
from wxbot.infra import llm
from wxbot.transport.local import wxcrypto
from wxbot.transport.local.sender import NativeSender, _image_complete
from wxbot.transport.local.source import Source


class TestWxCrypto(unittest.TestCase):
    def test_v2_image_decrypt_and_pkcs7_validation(self):
        key = b"0123456789abcdef"
        plain_head = b"\xff\xd8\xff\xe0hello"
        pad = 16 - len(plain_head)
        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        aes_part = enc.update(plain_head + bytes([pad]) * pad) + enc.finalize()
        mid, xor_plain, xor_key = b"MID", b"TAIL", 0x5A
        v2 = (wxcrypto.V2_MAGIC + struct.pack("<II", len(plain_head), len(xor_plain)) + b"\x00"
              + aes_part + mid + bytes(b ^ xor_key for b in xor_plain))
        self.assertEqual(wxcrypto.decrypt_image(v2, key, xor_key), plain_head + mid + xor_plain)

        with self.assertRaisesRegex(ValueError, "aes_key"):
            wxcrypto.decrypt_image(v2, b"", xor_key)

        bad_enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        bad_aes = bad_enc.update(b"0123456789abcde\x00") + bad_enc.finalize()
        bad_v2 = wxcrypto.V2_MAGIC + struct.pack("<II", 15, 0) + b"\x00" + bad_aes
        with self.assertRaisesRegex(ValueError, "PKCS7"):
            wxcrypto.decrypt_image(bad_v2, key, xor_key)

    def test_wal_pages_committed_only_and_salt_stop(self):
        with tempfile.TemporaryDirectory() as d:
            wal_p = os.path.join(d, "test.db-wal")
            salt = b"\x01\x02\x03\x04\x05\x06\x07\x08"
            old_salt = b"\xff" * 8
            header = struct.pack(">IIII", 0x377F0682, 3007000, wxcrypto.PAGE, 1) + salt + b"\x00" * 8
            frame1 = struct.pack(">II", 1, 0) + salt + b"\x00" * 8 + b"A" * wxcrypto.PAGE
            frame2 = struct.pack(">II", 2, 2) + salt + b"\x00" * 8 + b"B" * wxcrypto.PAGE
            uncommitted = struct.pack(">II", 3, 0) + salt + b"\x00" * 8 + b"C" * wxcrypto.PAGE
            stale = struct.pack(">II", 1, 5) + old_salt + b"\x00" * 8 + b"X" * wxcrypto.PAGE
            with open(wal_p, "wb") as f:
                f.write(header + frame1 + frame2 + uncommitted + stale)
            pages, db_size = wxcrypto.wal_pages(wal_p)
            self.assertEqual(db_size, 2)
            self.assertEqual(set(pages), {1, 2})
            self.assertEqual(pages[1], b"A" * wxcrypto.PAGE)


class TestStore(unittest.TestCase):
    def test_is_on_history_order_and_checkpoint(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot.db")
            st = Store(p)
            try:
                self.assertTrue(st.is_on("c1", "always"))
                self.assertTrue(st.is_on("c1", "mention"))
                self.assertFalse(st.is_on("c1", "never"))
                st.set_enabled("c1", False, 100.0)
                self.assertFalse(st.is_on("c1", "always"))
                st.set_enabled("c2", True, 100.0)
                self.assertTrue(st.is_on("c2", "never"))

                # Causal ordering by id even if assistant clock > next user's server timestamp
                id1 = st.add("c1", "user", "u1", at=1000)
                id2 = st.add("c1", "assistant", "a1", at=1010)
                id3 = st.add("c1", "user", "u2", at=1003)
                hist = st.history("c1", 900)
                self.assertEqual([h["id"] for h in hist], [id1, id2, id3])

                # Checkpoint truncates WAL while leaving the connection usable
                st.checkpoint()
                wal = p + "-wal"
                self.assertTrue(not os.path.exists(wal) or os.path.getsize(wal) == 0)
                st.add("c1", "assistant", "after checkpoint", at=1020)
                self.assertEqual(len(st.history("c1", 900)), 4)
            finally:
                st.db.close()


class TestLLM(unittest.TestCase):
    def test_members_note_explains_sender_names(self):
        self.assertEqual(llm.members_note(""), "")
        note = llm.members_note("爸爸 = 张建国")
        self.assertTrue(note.endswith("：\n爸爸 = 张建国"), note)
        self.assertIn("微信名（群昵称）", note)

    def test_member_label(self):
        from wxbot.transport.base import member_label
        self.assertEqual(member_label("王芳", "小姨"), "王芳（小姨）")
        self.assertEqual(member_label("王芳", ""), "王芳")
        self.assertEqual(member_label("王芳", " 王芳 "), "王芳")
        self.assertEqual(member_label("", "小姨"), "小姨")
        self.assertEqual(member_label("", ""), "")

    def test_clean_and_missing_image(self):
        self.assertEqual(llm._clean("今天晴 ([天气网](https://example.com))，**注意保暖**"), "今天晴，注意保暖")
        self.assertEqual(llm._clean("详见[公告](https://example.com/a)"), "详见公告")
        self.assertIsNone(prompts._image_part("/nonexistent/wxbot_deleted.jpg"))
        inp = prompts.build_input([{"role": "user", "text": "[图片]", "image_path": "/nonexistent/deleted.jpg"}], 3)
        self.assertEqual(len(inp[0]["content"]), 1)

    def test_messages_carry_send_time_in_chat_timezone(self):
        t = 1765175520.0  # 2025-12-08 06:32 UTC
        hist = [{"role": "user", "text": "张三：在吗", "image_path": None, "time": t},
                {"role": "assistant", "text": "在的", "image_path": None, "time": t + 60}]
        inp = prompts.build_input(hist, 3, ZoneInfo("Asia/Shanghai"))
        self.assertEqual(inp[0]["content"][0]["text"], "[12-08 14:32] 张三：在吗")
        self.assertEqual(inp[1]["content"][0]["text"], "[12-08 14:33] 在的")
        ny = prompts.build_input(hist, 3, ZoneInfo("America/New_York"))  # the chat's zone, not the host's
        self.assertEqual(ny[0]["content"][0]["text"], "[12-08 01:32] 张三：在吗")
        self.assertEqual(prompts.build_input([{"role": "user", "text": "hi"}], 3)[0]["content"][0]["text"], "hi")
        body = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "[12-08 14:40] 八分钟前"}]}]}
        cfg = {"models": {"reply": {"use": "openai/gpt-6.2-sol"}}, "system_prompt": "x", "web_search": False}
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=json_response(body)) as post:
            self.assertEqual(prompts.reply(cfg, hist), "八分钟前")  # a copied stamp is not sent
            self.assertIn(prompts.STAMP_NOTE, post.call_args.kwargs["json"]["instructions"])

    def test_wechat_emoji(self):
        self.assertEqual(prompts.wechat_emoji("好的👍🏻 哈哈😂❤️"), "好的[强] 哈哈[破涕为笑][爱心]")
        self.assertEqual(prompts.wechat_emoji("🤦‍♂️ 🙏🏽"), "[捂脸] [合十]")
        self.assertEqual(prompts.wechat_emoji("🚀 不变"), "🚀 不变")
        body = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "辛苦了🙏"}]}]}
        cfg = {"models": {"reply": {"use": "openai/gpt-6.2-sol"}}, "system_prompt": "x", "web_search": False}
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=json_response(body)) as post:
            self.assertEqual(prompts.reply(cfg, [{"role": "user", "text": "hi"}]), "辛苦了[合十]")
            self.assertIn("[微笑]", post.call_args.kwargs["json"]["instructions"])
            self.assertEqual(prompts.reply({**cfg, "wechat_emoji": False}, [{"role": "user", "text": "hi"}]), "辛苦了🙏")

    def test_decisions_policy_thresholds(self):
        def mock_post(to, kind, facts):
            answers = [{"name": "to", "type": "choice", "choice": to, "confidence": 0.95},
                       {"name": "kind", "type": "choice", "choice": kind, "confidence": 0.95}]
            answers += [{"name": k, "type": "predicate", "probability": v} for k, v in facts.items()]
            return json_response({"answers": answers})

        gcfg = {"judge_api": "decisions", "judge_prompt": "名字{names}", "names": ["助手"],
                "reply_threshold": 0.75, "fact_thresholds": {"answerable": 0.4}, "voice_reply_threshold": 0.94}
        lcfg = {"timeout_seconds": 10, "models": {"decide": {"use": "openai/gpt-6-luna"}}}
        zeros = {k: 0.0 for k in prompts.FACTS}

        # to=member always stays quiet even with high facts
        with patch("httpx.post", return_value=mock_post("member", "question", {**zeros, "answerable": 0.99, "unanswered": 0.99})), \
             patch("ai.keys.get", return_value="sk-test"):
            d = prompts.judge(lcfg, gcfg, "transcript")
            self.assertFalse(d["reply"])

        # question with per-fact answerable=0.45 (>= 0.4) and unanswered=0.80 (>= 0.75) replies on text...
        qfacts = {**zeros, "answerable": 0.45, "unanswered": 0.80}
        with patch("httpx.post", return_value=mock_post("group", "question", qfacts)), \
             patch("ai.keys.get", return_value="sk-test"):
            d_txt = prompts.judge(lcfg, gcfg, "transcript", voice=False)
            d_voice = prompts.judge(lcfg, gcfg, "transcript", voice=True)
            self.assertTrue(d_txt["reply"] and d_txt["rule"] == "question")
            self.assertFalse(d_voice["reply"])  # voice requires >= 0.94

        # default voice_reply_threshold is 0.94 when omitted
        gcfg_default = {k: v for k, v in gcfg.items() if k != "voice_reply_threshold"}
        with patch("httpx.post", return_value=mock_post("group", "chat", {**zeros, "hot_topic": 0.94, "opening": 0.99})), \
             patch("ai.keys.get", return_value="sk-test"):
            d_ok = prompts.judge(lcfg, gcfg_default, "transcript", voice=True)
            self.assertTrue(d_ok["reply"] and d_ok["th"] == 0.94)
        with patch("httpx.post", return_value=mock_post("group", "chat", {**zeros, "hot_topic": 0.93, "opening": 0.99})), \
             patch("ai.keys.get", return_value="sk-test"):
            d_low = prompts.judge(lcfg, gcfg_default, "transcript", voice=True)
            self.assertFalse(d_low["reply"])

        # chat with hot_topic=0.80 and something said triggers the topic rule; a bare "[OK]" in a stock chat does not
        with patch("httpx.post", return_value=mock_post("group", "chat", {**zeros, "hot_topic": 0.80, "opening": 0.9})), \
             patch("ai.keys.get", return_value="sk-test"):
            d = prompts.judge(lcfg, gcfg, "transcript")
            self.assertTrue(d["reply"] and d["rule"] == "topic")
        with patch("httpx.post", return_value=mock_post("group", "chat", {**zeros, "hot_topic": 0.99, "opening": 0.2})), \
             patch("ai.keys.get", return_value="sk-test"):
            d = prompts.judge(lcfg, gcfg, "transcript")
            self.assertEqual((d["reply"], d["rule"], d["p"]), (False, "topic", 0.2))

        # life-oriented chat triggers chat rule when life_chat and can_comment both meet thresholds;
        # pure voice still requires >= voice_reply_threshold (0.94), and to=member stays quiet
        gcfg_life = {**gcfg, "fact_thresholds": {"answerable": 0.4, "life_chat": 0.65, "can_comment": 0.5}}
        lfacts = {**zeros, "life_chat": 0.72, "can_comment": 0.58, "opening": 0.9}
        with patch("httpx.post", return_value=mock_post("group", "chat", lfacts)), \
             patch("ai.keys.get", return_value="sk-test"):
            d_txt = prompts.judge(lcfg, gcfg_life, "transcript", voice=False)
            d_voice = prompts.judge(lcfg, gcfg_life, "transcript", voice=True)
            self.assertTrue(d_txt["reply"] and d_txt["rule"] == "chat")
            self.assertFalse(d_voice["reply"])
        with patch("httpx.post", return_value=mock_post("group", "chat", {**zeros, "life_chat": 0.90, "can_comment": 0.20})), \
             patch("ai.keys.get", return_value="sk-test"):
            self.assertFalse(prompts.judge(lcfg, gcfg_life, "transcript")["reply"])
        # a life chat that leaves no opening (people going back and forth) stays quiet
        with patch("httpx.post", return_value=mock_post("group", "chat", {**lfacts, "opening": 0.3})), \
             patch("ai.keys.get", return_value="sk-test"):
            d = prompts.judge(lcfg, gcfg_life, "transcript")
            self.assertEqual((d["reply"], d["rule"], d["p"]), (False, "chat", 0.3))
        with patch("httpx.post", return_value=mock_post("member", "chat", {**zeros, "life_chat": 0.99, "can_comment": 0.99})), \
             patch("ai.keys.get", return_value="sk-test"):
            self.assertFalse(prompts.judge(lcfg, gcfg_life, "transcript")["reply"])

        # kind=other has no way, even on a hot topic; a no-way verdict has no weakest fact
        with patch("httpx.post", return_value=mock_post("group", "other", {**zeros, "hot_topic": 0.99})), \
             patch("ai.keys.get", return_value="sk-test"):
            d = prompts.judge(lcfg, gcfg, "transcript")
            self.assertEqual((d["reply"], d["rule"], d["need"], d["p"], d["api"]), (False, None, [], None, "decisions"))
        # to=bot: only the bot way, which skips cooldowns in the pipeline
        with patch("httpx.post", return_value=mock_post("bot", "chat", {**zeros, "needs_response": 0.8, "hot_topic": 0.99})), \
             patch("ai.keys.get", return_value="sk-test"):
            d = prompts.judge(lcfg, gcfg, "transcript")
            self.assertTrue(d["reply"] and d["rule"] == "bot" and d["need"] == ["needs_response"])

    def test_policy_table(self):
        th = prompts.thresholds({"reply_threshold": 0.75, "fact_thresholds": {"answerable": 0.4}})
        self.assertEqual((th["answerable"], th["hot_topic"]), (0.4, 0.75))
        self.assertEqual(prompts.thresholds({"fact_thresholds": {"answerable": 0.4}}, voice=True)["answerable"], 0.94)
        self.assertEqual(prompts.ways_for("member", "question"), [])
        self.assertEqual(prompts.ways_for("bot", "share"), ["bot"])
        self.assertEqual(prompts.ways_for("none", "chat"), ["topic", "chat"])
        self.assertEqual(prompts.ways_for("group", "other"), [])
        zeros = {k: 0.0 for k in prompts.FACTS}
        # both chat ways pass: the one with the larger margin is the rule
        facts = {**zeros, "hot_topic": 0.8, "opening": 0.9, "life_chat": 0.95, "can_comment": 0.95}
        self.assertEqual(prompts.policy("group", "chat", facts, th), (True, "chat"))
        # none passes: the closest one is still named, so the panel can show what was missing
        self.assertEqual(prompts.policy("group", "question", {**zeros, "answerable": 0.39, "unanswered": 0.9}, th),
                         (False, "question"))

    def test_topics_fill_the_judge(self):
        """[group] topics reaches the judge prompt and the hot_topic fact; unset, the default list does."""
        from wxbot.core.config import validate_config
        seen = {}
        def decide(cfg, role, instructions, content, questions, timeout=None):
            seen.update(instructions=instructions, hot=questions["hot_topic"]["instructions"])
            return {"to": {"choice": "group"}, "kind": {"choice": "chat"}, **{k: {"p": 0.0} for k in prompts.FACTS}}
        gcfg = {"judge_prompt": "聊{topics}时插话", "names": ["助手"], "topics": "足球、篮球"}
        with patch("wxbot.app.prompts.ai.decide", side_effect=decide):
            prompts.judge({}, gcfg, "transcript")
            self.assertIn("聊足球、篮球时插话", seen["instructions"])
            self.assertIn("足球、篮球", seen["hot"])
            self.assertNotIn("{topics}", seen["hot"])
            prompts.judge({}, {**gcfg, "topics": ""}, "transcript")
            self.assertIn(prompts.TOPICS, seen["hot"])
        with self.assertRaisesRegex(ValueError, "group.topics 必须是非空字符串"):
            validate_config({"group": {"topics": " "}})

    def test_responses_judge_never_speaks_to_a_member(self):
        gcfg = {"judge_api": "responses", "judge_prompt": "名字{names}", "names": ["助手"]}
        for model, want in [({"to": "member", "kind": "question", "reply": True, "reason": "x"}, (False, None)),
                            ({"to": "bot", "kind": "chat", "reply": True, "reason": "x"}, (True, "bot")),
                            ({"to": "group", "kind": "share", "reply": True, "reason": "x"}, (True, "share")),
                            ({"to": "group", "kind": "chat", "reply": False, "reason": "x"}, (False, "chat"))]:
            with patch("wxbot.infra.llm.structured", return_value=model):
                d = prompts.judge({}, gcfg, "transcript")
            self.assertEqual((d["reply"], d["rule"], d["api"]), (*want, "responses"))


class TestPipeline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stop_file = os.path.join(tmp.name, "STOP")  # not the live bot's data/STOP

    def _make_pipe(self, st, sent, **group_overrides):
        cfg = {
            "reply": {"debounce_seconds": 0.08, "history_hours": 12, "max_age_seconds": 600, "max_per_minute": 6,
                      "stop_file": self.stop_file},
            "group": {"auto": True, "names": ["小助"], "wait_seconds": 0.15, "judge_context": 30, **group_overrides},
            "summary": {"auto": False},
            "llm": {"system_prompt": "sys"},
            "stt": {"provider": "openai"},
        }
        sender = fake_transport(send_text=lambda to, text: (
            sent.append((to, text)) or {"client_msg_id": len(sent), "task_id": len(sent), "detail": "ok"}
        ))
        return Pipeline(cfg, st, sender, dry_run=False)

    def test_summary_and_judge_times_use_chat_timezone(self):
        """Stamps follow the chat's timezone, not the host clock (a Shanghai group read on a machine in another timezone)."""
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                sent = []
                pipe = self._make_pipe(st, sent)
                pipe.cfg["proactive"] = {"timezone": "Asia/Shanghai"}
                chat = "g1@chatroom"
                t0 = 1764866340  # 2025-12-04 16:39 UTC = 12-05 00:39 Asia/Shanghai
                st.add(chat, "user", "甲：包了饺子", at=t0, local_id=1, type="text")
                st.add(chat, "user", "乙：点赞", at=t0 + 60, local_id=2, type="text")
                seen = []
                with patch("wxbot.app.pipeline.prompts.summarize", side_effect=lambda l, s, tr, m, tz: seen.append(tr) or "1. 饺子"):
                    pipe._summarize(chat, t0 + 120)
                self.assertTrue(sent[-1][1].startswith("【聊天总结】00:39–00:40，"), sent[-1][1])
                self.assertIn("[00:39] 甲：包了饺子", seen[0])
                hist = st.history(chat, t0 - 1)
                self.assertIn("[00:40] 乙：点赞", pipe._transcript(hist, [], pipe.cfg["group"], ZoneInfo("Asia/Shanghai")))
            finally:
                st.db.close()

    def test_nothing_goes_out_once_stopped_or_switched_off_while_the_model_writes(self):
        """STOP, 关闭 and dropping the chat are read again when the reply is ready: writing one can take minutes."""
        chat = "wxid_demo"
        modes = {chat: "always"}
        during = {
            "unchanged": lambda st: None,
            "stop file": lambda st: open(self.stop_file, "w").close(),
            "switched off": lambda st: st.set_enabled(chat, False),
            "no longer watched": lambda st: modes.clear(),
        }
        for name, change in during.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                modes[chat] = "always"
                st, sent, started = Store(os.path.join(d, "bot.db")), [], []
                try:
                    pipe = self._make_pipe(st, sent)
                    pipe.transport.mode = modes

                    def finish(contribs, outcome, declined):
                        outcome.after_send.append(lambda: started.append(1))  # as deep analysis queues its paid job
                        return outcome

                    def reply(*a, **k):
                        change(st)
                        return "写好的回复"
                    ev = {"chat": chat, "is_group": False, "sender": chat, "time": time.time(), "type": "text",
                          "local_id": 1, "text": "在吗", "reply": "always"}
                    with patch("wxbot.app.pipeline.prompts.reply", side_effect=reply), \
                            patch("wxbot.app.pipeline.features.finish_turn", side_effect=finish):
                        pipe._ingest(chat, ev)
                        pipe._respond(chat, [ev])
                    expected = 1 if name == "unchanged" else 0
                    self.assertEqual((len(sent), len(started)), (expected, expected))
                    self.assertEqual(len([h for h in st.history(chat, 0) if h["role"] == "assistant"]), expected)
                finally:
                    st.db.close()
                    if os.path.exists(self.stop_file):
                        os.unlink(self.stop_file)

    def test_the_word_about_being_off_still_goes_out(self):
        """allow_off passes 关闭 (its own confirmation is sent after the switch), never the STOP file."""
        chat = "wxid_demo"
        with tempfile.TemporaryDirectory() as d:
            st, sent = Store(os.path.join(d, "bot.db")), []
            try:
                pipe = self._make_pipe(st, sent)
                st.set_enabled(chat, False)
                pipe.delivery.deliver(chat, "普通回复")
                self.assertEqual(sent, [])
                pipe.delivery.deliver(chat, "好的，已关闭", allow_off=True)
                self.assertEqual(len(sent), 1)
                open(self.stop_file, "w").close()
                pipe.delivery.deliver(chat, "好的，已关闭", allow_off=True)
                self.assertEqual(len(sent), 1)
            finally:
                st.db.close()

    def test_failed_judge_is_recorded_for_the_chat_view(self):
        """A judge that raises is still written to group_decisions.jsonl (with its error), and the bot stays quiet."""
        import json
        from wxbot.app import pipeline
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe = self._make_pipe(st, [])
                path = os.path.join(d, "group_decisions.jsonl")
                ev = {"chat": "g1@chatroom", "local_id": 7, "type": "text", "_text": "大家好"}
                with patch.object(pipeline, "DECISIONS", path), \
                     patch("wxbot.app.pipeline.prompts.judge", side_effect=TimeoutError("slow")):
                    self.assertIsNone(pipe._judge("g1@chatroom", [ev], [], int(time.time())))
                with open(path, encoding="utf-8") as f:
                    rec = json.loads(f.readline())
                self.assertEqual((rec["ids"], rec["verdict"], rec["error"]), ([7], None, "TimeoutError: slow"))
            finally:
                st.db.close()

    def test_transcript_partition_and_command_burst(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                sent = []
                pipe = self._make_pipe(st, sent)
                now = int(time.time())
                chat = "g1@chatroom"
                st.add(chat, "user", "甲：旧消息", at=now - 10, local_id=1, type="text")
                st.add(chat, "assistant", "旧回复", at=now, client_msg_id=1)  # clock ahead of next msg
                ev2 = {"chat": chat, "local_id": 2, "time": now - 5, "type": "text", "text": "新消息",
                       "is_group": True, "sender": "u2", "sender_name": "乙", "reply": "mention", "is_self": False}
                pipe._ingest(chat, ev2)
                hist = st.history(chat, now - 3600)
                with self.assertRaises(TypeError):
                    pipe._transcript(hist, [ev2], pipe.cfg["group"])
                old_part, new_part = pipe._transcript(
                    hist, [ev2], pipe.cfg["group"], ZoneInfo("Asia/Shanghai")).split("\n\n新消息：\n")
                self.assertIn("旧回复", old_part)
                self.assertNotIn("旧回复", new_part)
                self.assertIn("新消息", new_part)

                # 开启 followed immediately in the same integer second by a question must not be swallowed
                chat2 = "wxid_u1"
                ev_on = {"chat": chat2, "local_id": 10, "time": now, "type": "text", "text": "开启",
                         "is_group": False, "sender": chat2, "sender_name": "友", "reply": "never", "is_self": False}
                ev_q = {"chat": chat2, "local_id": 11, "time": now, "type": "text", "text": "今天天气",
                        "is_group": False, "sender": chat2, "sender_name": "友", "reply": "never", "is_self": False}
                seen_hist = []
                with patch("wxbot.app.pipeline.prompts.reply", side_effect=lambda c, h, **kw: (seen_hist.append(h) or "晴")):
                    pipe.on_message(ev_on)
                    pipe.on_message(ev_q)
                    end = time.time() + 3.0
                    while len(sent) < 2 and time.time() < end:
                        time.sleep(0.03)
                self.assertEqual(len(sent), 2)
                self.assertIn("已开启", sent[0][1])
                self.assertEqual(sent[1][1], "晴")
                self.assertTrue(any("今天天气" in h["text"] for h in seen_hist[0]))
            finally:
                st.db.close()

    def test_group_sender_and_members_reach_the_reply_prompt(self):
        """A group message is stored as `原名（群昵称）：…` and the reply sees 群成员说明 with how to read those names."""
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                sent = []
                pipe = self._make_pipe(st, sent, auto=False)
                chat = "g2@chatroom"
                pipe.cfg["chat_profiles"] = {chat: {"members": "王芳 = 小姨"}}
                pipe.profiles = None
                now = int(time.time())
                ev = {"chat": chat, "local_id": 1, "time": now, "type": "text", "text": "@小助 明天下雨吗",
                      "is_group": True, "sender": "wxid_aunt", "sender_name": "王芳（小姨）", "reply": "mention",
                      "is_self": False, "mentions_me": True, "at_others": False}
                seen = []
                with patch("wxbot.app.pipeline.prompts.reply", side_effect=lambda c, h, **kw: (seen.append((h, kw)) or "不下")):
                    pipe.on_message(ev)
                    end = time.time() + 3.0
                    while not sent and time.time() < end:
                        time.sleep(0.03)
                self.assertEqual(sent[-1][1], "不下")
                hist, kw = seen[0]
                self.assertTrue(any(h["text"].startswith("王芳（小姨）：@小助 明天下雨吗") for h in hist), hist)
                self.assertIn(llm.MEMBERS_HEAD + "\n王芳 = 小姨", kw["extra"])
            finally:
                st.db.close()

    def test_a_group_reply_quotes_its_message_once_others_have_spoken(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe, now, chat = self._make_pipe(st, [], auto=False), int(time.time()), "g5@chatroom"
                sent = []
                pipe.transport.can_quote = True
                pipe.transport.send_text = lambda to, text, quote=None: (
                    sent.append(quote) or {"client_msg_id": len(sent), "detail": "ok", "quoted": bool(quote)})
                n = iter(range(1, 100))

                def ev(sender, text, me=False, **kw):
                    i = next(n)
                    return {"chat": chat, "local_id": i, "message_id": f"m{i}", "server_id": str(900 + i), "time": now,
                            "type": "text", "text": text, "is_group": True, "sender": sender, "sender_name": sender.upper(),
                            "reply": "mention", "is_self": False, "mentions_me": me, "at_others": False, **kw}

                def reply(batch, meanwhile=()):
                    pipe.workers[chat] = queue.Queue()
                    for e in batch:
                        pipe._ingest(chat, e)

                    def write(*a, **kw):
                        for e in meanwhile:
                            pipe.workers[chat].put(e)
                        return "七点"
                    with patch("wxbot.app.pipeline.prompts.reply", side_effect=write):
                        pipe._respond(chat, batch)
                    return sent[-1]

                ask = ev("u1", "@小助 几点", me=True)
                self.assertEqual(reply([ask, ev("u2", "哈哈")]),
                                 {"message_id": "m1", "server_id": "901", "sender": "U1", "text": "@小助 几点"})
                with st.lock:
                    meta = json.loads(st.db.execute("select meta from messages where role = 'assistant'").fetchone()[0])
                self.assertEqual(meta["quote"], {"sender": "U1", "text": "@小助 几点"})
                self.assertEqual(st.said(chat, "901"), "@小助 几点")
                self.assertEqual(reply([ev("u1", "@小助 在吗", me=True)], [ev("u2", "我在")])["text"], "@小助 在吗")
                # nobody else spoke; several people asked; someone else spoke before it; switched off
                for batch, meanwhile in (([ev("u1", "@小助 几点", me=True), ev("u1", "急")], [ev("u1", "人呢")]),
                                         ([ev("u1", "@小助 几点", me=True), ev("u2", "@小助 几号", me=True)], []),
                                         ([ev("u2", "哈哈"), ev("u1", "@小助 几点", me=True)], [])):
                    st.db.execute("delete from messages")  # the bot's replies above were sent after these
                    self.assertIsNone(reply(batch, meanwhile))
                st.db.execute("delete from messages")  # not the rate limit's business here
                nested = ev("u1", "", me=True, quote={"sender": "乙", "text": "几点"})
                nested.update(type="app", text="那明天呢")
                self.assertEqual(reply([nested, ev("u2", "哈哈")])["text"], "那明天呢")
                st.db.execute("delete from messages")
                unnamed = ev("wxid_x", "@小助 几点", me=True, sender_name="wxid_x")
                self.assertEqual(reply([unnamed, ev("u2", "哈哈")])["sender"], "")  # no bare id in the chat view
                self.assertIsNone(reply([ev("u1", "@小助 几点", me=True, server_id=None), ev("u2", "哈哈")]))
                pipe.cfg["group"]["quote_reply"] = False
                self.assertIsNone(reply([ev("u1", "@小助 几点", me=True), ev("u2", "哈哈")]))
            finally:
                st.db.close()

    def test_a_group_reply_quotes_a_message_that_crossed_the_bots_last_one(self):
        """Two people ask 5 s apart: the second question comes while the bot writes its first reply, so that reply
        stands between it and its own answer."""
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe, t0, sent = self._make_pipe(st, [], auto=False), int(time.time()) - 60, []
                pipe.transport.can_quote = True

                def send(to, text, quote=None):
                    sent.append(quote and quote["text"])
                    return {"client_msg_id": len(sent), "detail": "ok", "quoted": bool(quote)}
                pipe.transport.send_text = send

                def ask(i, chat, sender, text, at, sent_at):
                    group = chat.endswith("@chatroom")
                    ev = {"chat": chat, "local_id": i, "message_id": f"m{i}", "server_id": str(i), "time": t0 + at,
                          "type": "text", "text": text, "is_group": group, "sender": sender, "sender_name": sender,
                          "reply": "mention" if group else "always", "is_self": False, "mentions_me": group}
                    pipe._ingest(chat, ev)
                    with patch("wxbot.app.pipeline.prompts.reply", return_value=f"答{i}"):
                        pipe._respond(chat, [ev])
                    st.db.execute("update messages set time = ? where text = ?", (t0 + sent_at, f"答{i}"))
                    return sent[-1]
                g = "g8@chatroom"
                self.assertIsNone(ask(1, g, "u1", "上海天气", 0, 8.2))
                self.assertEqual(ask(2, g, "u2", "北京天气", 5, 16), "北京天气")
                self.assertIsNone(ask(3, g, "u1", "谢谢", 20, 22))  # after the bot's last reply: in order
                self.assertIsNone(ask(4, "wxid_mom", "wxid_mom", "1+1=", 0, 7.2))
                self.assertIsNone(ask(5, "wxid_mom", "wxid_mom", "3+3=", 6, 13))  # a 1:1 chat never quotes
            finally:
                st.db.close()

    def test_typing_shows_in_a_private_chat_while_the_model_writes(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe, shown, cleared = self._make_pipe(st, []), [], threading.Event()

                def set_typing(chat, active):
                    shown.append((chat, active))
                    if not active:
                        cleared.set()
                    return True
                pipe.transport.set_typing = set_typing
                with patch("wxbot.app.pipeline.TYPING_REFRESH_SECONDS", 0.02):
                    with self.assertRaises(RuntimeError), pipe._typing("wxid_mom", False):
                        time.sleep(0.15)
                        raise RuntimeError("the model failed")  # cleared all the same
                    self.assertTrue(cleared.wait(2))
                self.assertGreater(shown.count(("wxid_mom", True)), 1)  # refreshed
                self.assertEqual((shown[-1], shown.count(("wxid_mom", False))), (("wxid_mom", False), 1))
                shown.clear()
                with pipe._typing("g@chatroom", True):
                    pass
                pipe.cfg["reply"]["typing"] = False
                with pipe._typing("wxid_mom", False):
                    time.sleep(0.02)
                self.assertEqual(shown, [])
            finally:
                st.db.close()

    def test_a_quoted_message_still_in_the_queue_is_found_later(self):
        """The transport reads a sticker while the message it answers waits behind a reply being written: the pipeline
        looks it up again in its turn, for the model and (the row's `quoted`) the chat view."""
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe, chat, now = self._make_pipe(st, []), "g7@chatroom", int(time.time())

                def ev(i, **kw):
                    return {"chat": chat, "local_id": i, "server_id": str(700 + i), "time": now, "is_group": True,
                            "sender": "u1", "sender_name": "甲", "reply": "mention", "is_self": False, **kw}

                def sticker(i, sid):
                    return ev(i, type="image", quote={"sender": "甲", "text": "[消息]", "server_id": sid})

                def row(i):
                    r = st.db.execute("select text, meta from messages where json_extract(meta, '$.local_id') = ?", (i,))
                    text, meta = r.fetchone()
                    return text, json.loads(meta).get("quoted")
                pipe._ingest(chat, ev(1, type="text", text="周末聚餐"))
                pipe._ingest(chat, sticker(2, "701"))
                self.assertEqual(row(2), ("甲：[图片，无法查看]\n（引用 甲：周末聚餐）", "周末聚餐"))
                pipe._ingest(chat, sticker(3, "999"))  # not in the history at all
                self.assertEqual(row(3), ("甲：[图片，无法查看]\n（引用 甲：[消息]）", None))
                st.set_enabled(chat, False)
                pipe._ingest(chat, sticker(4, "701"))  # 关闭: not looked up
                self.assertEqual(row(4)[1], None)
                st.set_enabled(chat, True)
                st.set_history_floor(chat, now + 1)
                pipe._ingest(chat, {**sticker(5, "701"), "time": now + 2})  # said before the 开启
                self.assertEqual(row(5)[1], None)
            finally:
                st.db.close()

    def test_links_in_a_quoted_message_are_not_read_again(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe = self._make_pipe(st, [])
                ev = {"chat": "wxid_mom", "local_id": 1, "time": int(time.time()), "type": "image", "is_group": False,
                      "sender": "me", "sender_name": "我", "reply": "always",
                      "quote": {"sender": "妈妈", "text": "看 https://example.com/a"}}
                with patch("wxbot.app.pipeline.links.describe") as read:
                    pipe._ingest(ev["chat"], {**ev, "is_self": False})
                    pipe._ingest_self(ev["chat"], {**ev, "is_self": True})
                read.assert_not_called()
                self.assertEqual([h["text"].count("example.com") for h in st.history(ev["chat"], 0)], [1, 1])
            finally:
                st.db.close()

    def test_a_sticker_sent_as_a_reply_keeps_what_it_answers(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe, chat = self._make_pipe(st, []), "g6@chatroom"
                ev = {"chat": chat, "local_id": 1, "time": int(time.time()), "type": "emoji", "emoji": {}, "is_group": True,
                      "sender": "u1", "sender_name": "甲", "reply": "mention", "is_self": False,
                      "quote": {"sender": "乙", "text": "加班到十点"}}

                def described(ev, store, lcfg, cfg, on_done):
                    on_done({"md5": "a" * 32, "media_path": "", "summary": "摸摸头"})
                with patch("wxbot.app.pipeline.emoticons.describe_incoming", side_effect=described), \
                     patch("wxbot.app.pipeline.emoticons.display_text", return_value="[表情包] 摸摸头"):
                    pipe._ingest(chat, ev)
                self.assertEqual(st.history(chat, 0)[0]["text"], "甲：[表情包] 摸摸头\n（引用 乙：加班到十点）")
                self.assertEqual(ev["_text"], "[表情包] 摸摸头")
                self.assertTrue(pipe._eligible({**ev, "_emoji_ok": True}))
                self.assertFalse(pipe._eligible({**ev, "_emoji_ok": True, "at_others": True}))  # meant for somebody else
            finally:
                st.db.close()

    def test_follow_up_to_the_bot_skips_the_group_wait(self):
        """A group reply records whom it answers; that sender's next message, with nobody in between, is
        judged without the wait_seconds; anyone else, a later message or a mixed burst still waits."""
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                sent = []
                pipe = self._make_pipe(st, sent)
                chat = "g3@chatroom"
                now = int(time.time())
                n = iter(range(1, 100))

                def ev(sender, text, t=now, **kw):
                    return {"chat": chat, "local_id": next(n), "time": t, "type": "text", "text": text,
                            "is_group": True, "sender": sender, "sender_name": sender, "reply": "mention",
                            "is_self": False, **kw}

                ask = ev("u1", "@小助 去外婆家多久", t=now - 20, mentions_me=True, at_others=False)
                with patch("wxbot.app.pipeline.prompts.reply", return_value="你从哪儿出发？"):
                    pipe.on_message(ask)
                    end = time.time() + 3.0
                    while not sent and time.time() < end:
                        time.sleep(0.03)
                self.assertEqual(sent[-1][1], "你从哪儿出发？")

                def wait(*batch):
                    for e in batch:
                        pipe._ingest(chat, e)
                    return pipe._group_wait(chat, list(batch))

                # the asker answers right after the reply: stamped now, not at the test's start (the reply, sent by
                # the chat's worker, may already be in the next second, and an answer before it isn't a follow-up)
                answer = ev("u1", "城东", t=int(time.time()))
                self.assertEqual(wait(answer), 0)
                self.assertEqual(wait(ev("u1", "开车")), 0.15)  # the reply is no longer the message before
                last = max(r["id"] for r in st.history(chat, 0))
                self.assertEqual(st.previous(chat, last + 1)["role"], "user")

                pipe.delivery._record_sent(chat, "好的", {"client_msg_id": 9}, at=now, to="u1")
                self.assertEqual(wait(ev("u2", "我也去")), 0.15)  # someone else
                pipe.delivery._record_sent(chat, "好的", {"client_msg_id": 10}, at=now, to="u1")
                self.assertEqual(wait(ev("u1", "a"), ev("u2", "b")), 0.15)  # a burst of two senders
                pipe.delivery._record_sent(chat, "好的", {"client_msg_id": 11}, at=now - 200, to="u1")
                self.assertEqual(wait(ev("u1", "c")), 0.15)  # too long after the reply
                pipe.delivery._record_sent(chat, "好的", {"client_msg_id": 12}, at=now, to="u1", uncertain=True)
                self.assertEqual(wait(ev("u1", "d")), 0.15)  # the reply may not have gone out
                # sent after the reply, in whole seconds: one sent while the reply was being written (recorded after
                # it, sent 10 s before) still waits; the same second (the bot's time has a fraction) is a follow-up
                base = now - 130
                for gap, want in ((-10, 0.15), (0, 0), (120, 0), (121, 0.15)):
                    pipe.delivery._record_sent(chat, "好的", {"client_msg_id": 20 + gap}, at=base + 0.6, to="u1")
                    self.assertEqual(wait(ev("u1", f"gap {gap}", t=base + gap)), want, gap)
            finally:
                st.db.close()

    def test_off_voice_spots_command_only_with_stt_offline(self):
        """关闭: no STT by default; with [stt] offline (and the HTTP service) the local service hears it, to catch 开启."""
        from wxbot.app.understand import spot_offline
        from wxbot.media import stt
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe = self._make_pipe(st, [])
                ev = {"chat": "wxid_off", "local_id": 7, "type": "voice", "voice_path": os.path.join(d, "7_x_voice.wav"),
                      "is_group": False}
                with patch.object(stt, "transcribe") as never:
                    self.assertIsNone(spot_offline(ev, pipe.cfg))  # default: offline unset -> nothing called
                never.assert_not_called()

                pipe.cfg["stt"]["offline"] = True  # under 直接转写 it does nothing: only the HTTP service hears 关闭 chats
                with patch.object(stt, "transcribe") as never:
                    self.assertIsNone(spot_offline(ev, pipe.cfg))
                never.assert_not_called()

                pipe.cfg["stt"].update(provider="http", url="http://127.0.0.1:8767/transcribe")
                with patch.object(stt, "transcribe", return_value=stt.Result("local", text="开启")) as mock_off:
                    self.assertEqual(spot_offline(ev, pipe.cfg), "[语音] 开启")
                self.assertTrue(mock_off.call_args.kwargs["offline"])
            finally:
                st.db.close()

    def test_reopen_hint_offers_a_spoken_on_only_with_stt_offline(self):
        """The 关闭 confirmation and "没法总结" both say how to switch back on: by voice only if it is heard."""
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe = self._make_pipe(st, [])
                self.assertEqual(pipe._reopen_hint(True, ["小助"]), "@我 说「开启」。")
                self.assertEqual(pipe._reopen_hint(False, ["小助"]), "发「开启」再打开。")
                pipe.cfg["stt"].update(provider="http", url="http://127.0.0.1:8767/transcribe", offline=True)
                self.assertEqual(pipe._reopen_hint(True, ["小助"]), "@我 说「开启」，或者发语音说「小助 开启」。")
                self.assertEqual(pipe._reopen_hint(False, []), "发「开启」（文字或语音）再打开。")
            finally:
                st.db.close()

    def test_understand_records_voice_stt_and_passes_terms(self):
        import json

        from wxbot.app import understand as und
        from wxbot.media import stt
        with tempfile.TemporaryDirectory() as d:
            stt_p, live_p = os.path.join(d, "voice_stt.jsonl"), os.path.join(d, "voice_stt_live.json")
            seen = {}

            def live():
                with open(live_p, encoding="utf-8") as f:
                    return json.load(f)

            def fake_transcribe(path, cfg, *, terms=(), meta=None, progress=None):
                seen["provider"], seen["terms"], seen["meta"] = cfg["stt"]["provider"], terms, meta
                seen["waiting"] = live()["3_voice.wav"]["steps"]  # voice_waiting's entry, until the steps come
                progress([{"name": "语音转写", "state": "run", "seconds": 0, "note": "", "start": 99.0}])
                seen["live"] = live()["3_voice.wav"]
                return stt.Result("http", text="出师表你会背吗", latency=1.2,
                                  extra={"steps": [{"name": "语音转写", "state": "ok", "seconds": 1.2, "note": ""}],
                                         "candidates": {"openai": "出师表你会背吗"}})

            ev = {"chat": "wxid_a", "local_id": 3, "type": "voice", "voice_path": os.path.join(d, "3_voice.wav")}
            with patch.object(und, "VOICE_STT", stt_p), patch.object(und, "VOICE_LIVE", live_p), \
                 patch.object(stt, "transcribe", fake_transcribe), patch.object(und, "log", lambda *_: None):
                und.voice_waiting(ev)
                self.assertEqual(und.understand(ev, {"stt": {"provider": "http"}}, ["丽华"]), ("[语音] 出师表你会背吗", None))
                self.assertEqual(live(), {})  # recorded: no longer on its way
                und.voice_waiting(ev)
                self.assertEqual(und.understand(ev, None), ("[语音]", None))  # 关闭 by its turn: not transcribed
                self.assertEqual(live(), {})
            self.assertEqual((seen["provider"], seen["terms"], seen["waiting"]), ("http", ["丽华"], []))
            self.assertEqual((seen["live"]["chat"], seen["live"]["local_id"], seen["live"]["steps"][0]["start"]),
                             ("wxid_a", 3, 99.0))
            with open(stt_p, encoding="utf-8") as f:
                rec = json.loads(f.read())
            self.assertEqual(rec["candidates"], {"openai": "出师表你会背吗"})
            self.assertEqual(rec["steps"][0]["name"], "语音转写")

    def test_stt_terms_are_the_bot_names_then_the_chat_names(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe = self._make_pipe(st, [])
                pipe.profiles = {"g1@chatroom": {"stt_terms": ["丽华：王建国的小名", "李晨"]}}
                self.assertEqual(pipe._stt_terms("g1@chatroom"), ["小助", "丽华：王建国的小名", "李晨"])
                self.assertEqual(pipe._stt_terms("wxid_a"), ["小助"])  # 1:1 chats hear the bot's name too
            finally:
                st.db.close()

    def test_share_cooldown_checks_auto_kind_not_raw_kind(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                pipe = self._make_pipe(st, [], share_cooldown_minutes=30, cooldown_minutes=0)
                now = time.time()
                chat = "g1@chatroom"
                st.add(chat, "assistant", "好看", at=now - 60, auto="share")
                ev = {"chat": chat, "local_id": 5, "time": now, "type": "image", "_text": "[图片]",
                      "_row_id": 99, "is_group": True}
                # A share triggered by the "topic" rule (e.g. stock screenshot) must NOT be blocked by share_cooldown
                verdict = {"api": "decisions", "to": "group", "kind": "share", "rule": "topic", "reply": True, "reason": "hot_topic"}
                with patch("wxbot.app.pipeline.prompts.judge", return_value=verdict), \
                     patch.object(pipe, "_record"):
                    self.assertIsNotNone(pipe._judge(chat, [ev], [], now))
                # Whereas a share triggered by the "share" rule IS blocked by share_cooldown
                verdict_share = {"api": "decisions", "to": "group", "kind": "share", "rule": "share", "reply": True, "reason": "share"}
                with patch("wxbot.app.pipeline.prompts.judge", return_value=verdict_share), \
                     patch.object(pipe, "_record"):
                    self.assertIsNone(pipe._judge(chat, [ev], [], now))
                # The bot way (a message aimed at the bot) skips the cooldowns, whatever the kind
                verdict_bot = {"api": "decisions", "to": "bot", "kind": "share", "rule": "bot", "reply": True, "reason": "b"}
                pipe.cfg["group"]["cooldown_minutes"] = 30
                with patch("wxbot.app.pipeline.prompts.judge", return_value=verdict_bot), \
                     patch.object(pipe, "_record"):
                    self.assertIsNotNone(pipe._judge(chat, [ev], [], now))
            finally:
                st.db.close()


class TestSource(unittest.TestCase):
    def test_should_fetch_cursors_and_shard_sort(self):
        self.assertEqual(
            sorted(["/a/media_2.db", "/a/media_10.db", "/a/media_0.db"], key=Source._shard_no, reverse=True),
            ["/a/media_10.db", "/a/media_2.db", "/a/media_0.db"],
        )
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                src = object.__new__(Source)
                src.cfg = {"media": {"fetch_full": True}, "reply": {"max_age_seconds": 600}}
                src.store = st
                src.started = time.time()
                src.fetch_image = lambda *a: b""
                src.mode = {"listen_c": "never", "mention_c": "mention"}
                now = time.time()

                self.assertFalse(src.should_fetch("listen_c", now))
                self.assertTrue(src.should_fetch("mention_c", now))
                self.assertFalse(src.should_fetch("mention_c", now, is_self=True))
                st.set_enabled("listen_c", True, now)
                st.set_enabled("mention_c", False, now)
                self.assertTrue(src.should_fetch("listen_c", now))
                self.assertFalse(src.should_fetch("mention_c", now))

                # Cold-start torn read recovers without replaying old history
                chat = "wxid_test"
                tbl = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
                db_path = os.path.join(d, "message_0.db")
                open(db_path, "wb").close()

                class FakeDB:
                    fail_refresh = True
                    def refresh(self):
                        if self.fail_refresh:
                            raise RuntimeError("torn")
                        return False
                    def reset(self):
                        pass
                    def connect(self):
                        con = sqlite3.connect(":memory:")
                        con.execute("create table Name2Id (user_name text)")
                        con.execute("insert into Name2Id values (?)", (chat,))
                        con.execute(f"create table '{tbl}' (local_id int, server_id int, local_type int, "
                                    f"real_sender_id int, create_time int, message_content text, "
                                    f"WCDB_CT_message_content int, packed_info_data blob, source text, WCDB_CT_source int)")
                        con.execute(f"insert into '{tbl}' values (1, 1, 1, 1, ?, 'old', 0, ?, '', 0)", (int(now), b""))
                        return con

                fdb = FakeDB()
                src.targets, src.msgdbs, src.last = {chat}, {db_path: fdb}, {}
                src._pending_init, src._retry_dbs, src._added_at, src._reread = {db_path}, set(), {}, set()
                src.events = queue.Queue()
                src.message_dbs = lambda: [db_path]
                src.acc, src.keys = d, {}
                st.set_cursor(src._cursor_key((db_path, tbl)), 1)

                src.scan(initial=True)
                self.assertIn(db_path, src._pending_init)
                fdb.fail_refresh = False
                src.scan(initial=False)
                self.assertNotIn(db_path, src._pending_init)
                self.assertTrue(src.events.empty())
            finally:
                st.db.close()

    def test_quote_chatusr_and_decrypt_empty(self):
        src = object.__new__(Source)
        src.me = "wxid_bot"
        src.cfg = {"group": {"names": ["小助"]}}
        src.contacts = SimpleNamespace(by_user={"wxid_bot": {"nick": "小助"}}, name=lambda u: u)
        src.mode = {"g@chatroom": "mention"}
        src.img_key, src.img_xor = b"0123456789abcdef", 0x5A

        xml_me = "<msg><appmsg><title>hi</title><type>57</type><refermsg><type>1</type><chatusr>wxid_bot</chatusr><displayname>别称</displayname><content>x</content></refermsg></appmsg></msg>"
        xml_other = "<msg><appmsg><title>hi</title><type>57</type><refermsg><type>1</type><chatusr>wxid_other</chatusr><displayname>小助</displayname><content>x</content></refermsg></appmsg></msg>"
        self.assertTrue(src.build("g@chatroom", {1: "u"}, (1, 1, 49, 1, 1000, xml_me, 0, b"", "", 0))["quotes_me"])
        self.assertFalse(src.build("g@chatroom", {1: "u"}, (2, 2, 49, 1, 1000, xml_other, 0, b"", "", 0))["quotes_me"])

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "empty.dat")
            open(p, "wb").close()
            with patch("wxbot.transport.local.source.time.sleep", lambda _: None):
                self.assertIsNone(src._decrypt_file(p))


class TestNativeSender(unittest.TestCase):
    def test_close_no_deadlock_and_eternalize(self):
        sender = NativeSender()
        eternalized = []

        class FakeScript:
            exports_sync = SimpleNamespace(status=lambda: {"inFlight": 0})
            def eternalize(self):
                eternalized.append(True)

        class FakeSession:
            def detach(self):
                sender._on_detached(123, "application-requested")

        sender.session, sender.script, sender.pid = FakeSession(), FakeScript(), 123
        done = threading.Event()
        threading.Thread(target=lambda: (sender.close(), done.set()), daemon=True).start()
        self.assertTrue(done.wait(2.0), "NativeSender.close() deadlocked")
        self.assertEqual(eternalized, [])

        sender.session, sender.script, sender.pid = FakeSession(), FakeScript(), 123
        sender._active_downloads = 1
        sender.close()
        self.assertEqual(eternalized, [True])

    def test_attach_failure_detaches(self):
        sender = NativeSender()
        detached = []
        fake_script = SimpleNamespace(on=lambda *a: None, load=lambda: None,
                                      exports_sync=SimpleNamespace(initialize=MagicMock(side_effect=RuntimeError("not ready"))))
        fake_session = SimpleNamespace(create_script=lambda _: fake_script, on=lambda *a: None,
                                       detach=lambda: detached.append(True))
        fake_frida = SimpleNamespace(attach=MagicMock(return_value=fake_session))
        with patch("wxbot.transport.local.sender.debug_pid", return_value=99), \
             patch("wxbot.transport.local.sender.frida", fake_frida):
            with self.assertRaises(RuntimeError):
                sender.ensure()
        self.assertEqual(detached, [True])

    def test_missing_frida_raises_clear_error_and_module_imports_cleanly(self):
        sender = NativeSender()
        with patch("wxbot.transport.local.sender.frida", None):
            with self.assertRaisesRegex(RuntimeError, "未安装 frida"):
                sender.ensure()
            sender.seed_ready.set()
            sender.script = SimpleNamespace(exports_sync=SimpleNamespace(submit=MagicMock()))
            with self.assertRaisesRegex(RuntimeError, "未安装 frida"):
                sender.send_text("wxid_u1", "你好")
        code = ("import sys; sys.modules['frida'] = None; "
                "from wxbot.transport.local import sender; assert sender.frida is None")
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])

    def test_image_complete(self):
        self.assertTrue(_image_complete(b"\xff\xd8\xff\xe0x\xff\xd9"))
        self.assertFalse(_image_complete(b"\xff\xd8\xff\xe0trunc"))
        self.assertTrue(_image_complete(b"\x89PNG\r\n\x1a\nIEND\xaeB`\x82"))
        self.assertFalse(_image_complete(b"\x89PNG\r\n\x1a\ntrunc"))
        self.assertTrue(_image_complete(b"GIF89a\x3b"))
        body = b"WEBP" + b"0" * 16
        webp = b"RIFF" + struct.pack("<I", len(body)) + body
        self.assertTrue(_image_complete(webp))
        self.assertFalse(_image_complete(webp[:-4]))
        self.assertIsNone(_image_complete(b"wxgf\x10\x00\x00\x00data"))


class TestLinuxCompat(unittest.TestCase):
    def test_local_transport_rejected_on_linux(self):
        cfg = {"wechat": {"transport": "local"}}
        expected = 'local 原生客户端通道仅支持 macOS，Linux 请在 config.local.toml 中使用 transport = "agent-wechat"'
        with patch.object(transport.sys, "platform", "linux"):
            with self.assertRaises(SystemExit) as cm1:
                transport.create(cfg, None)
            self.assertEqual(str(cm1.exception), expected)
            with self.assertRaises(SystemExit) as cm2:
                transport.for_cli(cfg)
            self.assertEqual(str(cm2.exception), expected)
            with self.assertRaises(RuntimeError) as cm3:
                transport.chat_directory(cfg)
            self.assertEqual(str(cm3.exception), expected)

    def test_notify_logs_on_linux_and_when_osascript_unavailable(self):
        with patch.object(notify, "_last", 0.0), patch.object(notify.sys, "platform", "linux"), \
             patch.object(notify, "log") as mock_log, patch.object(notify.subprocess, "run") as mock_run:
            notify.notice("请扫码登录")
        mock_run.assert_not_called()
        mock_log.assert_called_once_with("notify: 请扫码登录")

        with patch.object(notify, "_last", 0.0), patch.object(notify.sys, "platform", "darwin"), \
             patch.object(notify, "log") as mock_log, \
             patch.object(notify.subprocess, "run", side_effect=FileNotFoundError("osascript")) as mock_run:
            notify.notice("缺少 osascript")
        mock_run.assert_called_once()
        mock_log.assert_called_once_with("notify: 缺少 osascript")

        with patch.object(notify, "_last", 0.0), patch.object(notify.sys, "platform", "darwin"), \
             patch.object(notify, "log") as mock_log, patch.object(notify.subprocess, "run") as mock_run:
            notify.notice("macOS 弹窗")
        mock_run.assert_called_once()
        mock_log.assert_not_called()
