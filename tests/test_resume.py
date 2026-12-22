"""A restart loses no message: the inbox (Store.inbox_add), Pipeline.resume and what Delivery does to a turn."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fake_transport import fake_transport

from wxbot.app.pipeline import MAX_RESUMES, Pipeline
from wxbot.core.paths import ROOT
from wxbot.core.store import Store
from wxbot.transport import NotReady
from wxbot.transport.base import deliver_event

CHAT = "wxid_demo"
REPLY = "wxbot.app.pipeline.prompts.reply"

# A bot that takes three messages, hangs while it writes the reply to the first, and says so: it is then killed.
KILLED_BOT = """
import sys, tempfile, time
sys.path[:0] = [{root!r}, {root!r} + "/tests"]
from wxbot.core import paths
paths.DATA = tempfile.mkdtemp(dir={dir!r})
from wxbot.app import bootstrap, pipeline
bootstrap.load_all()
from fake_transport import fake_transport
from wxbot.core.store import Store
def reply(*a, **k):
    print("writing", flush=True)
    time.sleep(60)
pipeline.prompts.reply = reply
pipe = pipeline.Pipeline({cfg!r}, Store({db!r}), fake_transport())
for i, text in enumerate(("第一条", "第二条", "第三条"), 1):
    pipe.on_message(dict(chat={chat!r}, is_group=False, sender={chat!r}, time=time.time(), type="text", local_id=i,
                         text=text, reply="always"))
    time.sleep(0.3 if i == 1 else 0)
print("taken", flush=True)
time.sleep(60)
"""


def wait_until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
    return True


class TestResume(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.db = tmp.name, os.path.join(tmp.name, "bot.db")
        self.cfg = {"reply": {"debounce_seconds": 0.05, "typing": False, "max_age_seconds": 600, "max_per_minute": 60,
                              "stop_file": os.path.join(tmp.name, "STOP")},
                    "llm": {}, "group": {}, "summary": {"auto": False}}
        self.stores = []
        self.addCleanup(lambda: [st.db.close() for st in self.stores])

    def bot(self, sent, dry_run=False, **transport):
        """A bot started on this test's bot.db (again, for a restart)."""
        st = Store(self.db)
        self.stores.append(st)
        send = lambda chat, text, **kw: sent.append(text) or {"client_msg_id": len(sent), "detail": "ok"}
        return Pipeline(self.cfg, st, fake_transport(**{"send_text": send, **transport}), dry_run=dry_run)

    def msg(self, i, text="在吗", **kw):
        return {"chat": CHAT, "is_group": False, "sender": CHAT, "time": time.time(), "type": "text", "local_id": i,
                "text": text, "reply": "always", **kw}

    def inbox(self):
        with Store(self.db).db as db:
            return db.execute("select state from inbox order by id").fetchall()

    def heard(self, pipe):
        return [h["text"] for h in pipe.store.history(CHAT, 0) if h["role"] == "user"]

    def settled(self):
        self.assertTrue(wait_until(lambda: not self.inbox()), f"left in the inbox: {self.inbox()}")

    def stopped_while_writing(self, *events):
        """A bot that was stopped (SIGTERM) while it wrote the reply to `events`."""
        writing, go, sent = threading.Event(), threading.Event(), []
        pipe = self.bot(sent)
        with patch(REPLY, side_effect=lambda *a, **k: writing.set() or go.wait(5) and "没来得及发"):
            for ev in events:
                pipe.on_message(ev)
            self.assertTrue(writing.wait(5))
            pipe.close()
            go.set()
            self.assertTrue(wait_until(lambda: not pipe.workers[CHAT].qsize()))
            time.sleep(0.05)
        self.assertEqual(sent, [])

    def test_answered_messages_leave_the_inbox(self):
        sent = []
        pipe = self.bot(sent)
        with patch(REPLY, return_value="在"):
            pipe.on_message(self.msg(1))
            self.assertTrue(wait_until(lambda: sent))
        self.settled()
        again = self.bot(sent)
        with patch(REPLY, return_value="又一次") as reply:
            again.resume()
            time.sleep(0.15)
        reply.assert_not_called()

    def test_killed_bot_answers_after_the_restart_what_it_had_taken(self):
        child = subprocess.Popen(
            [sys.executable, "-c", KILLED_BOT.format(root=ROOT, dir=self.dir, cfg=self.cfg, db=self.db, chat=CHAT)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            said = set()
            while said != {"writing", "taken"}:  # the bot's log lines come in between
                line = child.stdout.readline()
                self.assertTrue(line, "the bot ended early")
                said |= {line.strip()} & {"writing", "taken"}
        finally:
            child.send_signal(signal.SIGKILL)
            child.wait(5)
            child.stdout.close()
        self.assertEqual(len(self.inbox()), 3)

        sent, asked = [], []
        pipe = self.bot(sent)
        with patch(REPLY, side_effect=lambda cfg, history, **k: asked.append([h["text"] for h in history]) or "都看到了"):
            pipe.resume()
            self.assertTrue(wait_until(lambda: sent))
            self.settled()
        self.assertEqual(sent, ["都看到了"])  # one reply for the burst
        self.assertEqual(asked, [["第一条", "第二条", "第三条"]])
        self.assertEqual(self.heard(pipe), ["第一条", "第二条", "第三条"])  # each once, in order

    def test_a_stopping_bot_sends_nothing_and_leaves_the_reply_to_the_next_start(self):
        self.stopped_while_writing(self.msg(1))
        self.assertEqual(self.inbox(), [("queued",)])
        sent = []
        pipe = self.bot(sent)
        with patch(REPLY, return_value="重启后回的"):
            pipe.resume()
            self.assertTrue(wait_until(lambda: sent))
        self.settled()
        self.assertEqual((sent, self.heard(pipe)), (["重启后回的"], ["在吗"]))

    def test_a_reply_already_going_out_is_not_sent_again(self):
        sending, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)
        first = self.bot([], send_text=lambda chat, text: sending.set() or go.wait(5) and {"client_msg_id": 1})
        with patch(REPLY, return_value="正在发"):
            first.on_message(self.msg(1))
            self.assertTrue(sending.wait(5))
        self.assertEqual(self.inbox(), [("sending",)])
        sent = []
        pipe = self.bot(sent)
        with patch(REPLY, return_value="第二遍") as reply:
            pipe.resume()
            time.sleep(0.15)
        reply.assert_not_called()
        self.assertEqual((sent, self.inbox()), ([], []))

    def test_a_held_reply_survives_a_restart(self):
        down = self.bot([], send_text=lambda chat, text: (_ for _ in ()).throw(NotReady("daemon down")))
        with patch(REPLY, return_value="发不出去"), patch("wxbot.app.delivery.notice"):
            down.on_message(self.msg(1))
            self.assertTrue(wait_until(lambda: self.inbox() == [("held",)]))
            down.on_message(self.msg(2, "还在吗"))  # its reply takes the first one's place, and its message along
            self.assertTrue(wait_until(lambda: self.inbox() == [("held",)] * 2))
        sent = []
        pipe = self.bot(sent)
        with patch(REPLY, return_value="重启后回的"):
            pipe.resume()
            self.assertTrue(wait_until(lambda: sent))
        self.settled()
        self.assertEqual((sent, self.heard(pipe)), (["重启后回的"], ["在吗", "还在吗"]))

    def test_a_held_reply_that_is_sent_or_dropped_leaves_the_inbox(self):
        for ttl, expected in ((300, ["等一等再发"]), (0, [])):
            with self.subTest(ttl=ttl):
                self.cfg["reply"]["pending_ttl_seconds"] = ttl
                up, sent = [], []

                def send(chat, text):
                    if not up:
                        raise NotReady("daemon down")
                    sent.append(text)
                    return {"client_msg_id": 1, "detail": "ok"}
                pipe = self.bot([], send_text=send)
                with patch(REPLY, return_value="等一等再发"), patch("wxbot.app.delivery.notice"):
                    pipe.on_message(self.msg(ttl + 1))
                    self.assertTrue(wait_until(lambda: self.inbox() == [("held",)] and pipe.delivery.pending))
                up.append(1)
                pipe.delivery.flush_pending()
                self.assertEqual((sent, self.inbox()), (expected, []))

    def test_too_old_to_answer_is_only_recorded(self):
        st = Store(self.db)
        st.inbox_add("k", CHAT, self.msg(1, "一小时前", time=time.time() - 3600))
        st.db.close()
        pipe = self.bot([])
        with patch(REPLY, return_value="x") as reply:
            pipe.resume()
            self.settled()
        reply.assert_not_called()
        self.assertEqual(self.heard(pipe), ["一小时前"])

    def test_the_same_message_given_twice_is_taken_once(self):
        """The bot stopped between taking a message and moving the transport's cursor: it comes again."""
        self.stopped_while_writing(self.msg(1))
        sent = []
        pipe = self.bot(sent)
        with patch(REPLY, return_value="一次"):
            pipe.resume()
            pipe.on_message(self.msg(1))
            self.assertTrue(wait_until(lambda: sent))
            self.settled()
        self.assertEqual((sent, self.heard(pipe)), (["一次"], ["在吗"]))

    def test_what_is_not_resumed(self):
        st = Store(self.db)
        for key, event in (("unwatched", self.msg(1, chat="wxid_gone")), ("fatal", self.msg(2)), ("bad", self.msg(3))):
            st.inbox_add(key, event["chat"], event)
        st.db.execute("update inbox set resumed = ? where key = 'fatal'", (MAX_RESUMES,))  # what it does may kill the bot
        st.db.execute("update inbox set event = '{' where key = 'bad'")
        st.db.close()
        pipe = self.bot([], mode={CHAT: "always"})
        with patch(REPLY, return_value="x") as reply:
            pipe.resume()
            time.sleep(0.15)
        reply.assert_not_called()
        self.assertEqual((self.inbox(), pipe.workers), ([], {}))

    def test_a_dry_run_leaves_the_inbox_alone(self):
        self.stopped_while_writing(self.msg(1))
        dry = self.bot([], dry_run=True)
        with patch(REPLY, return_value="x") as reply:
            dry.resume()
            time.sleep(0.15)
            reply.assert_not_called()
            dry.on_message(self.msg(2))
            self.assertTrue(wait_until(lambda: reply.called))
        self.assertEqual(self.inbox(), [("queued",)])

    def test_a_message_that_cannot_be_recorded_does_not_silence_the_chat(self):
        sent = []
        pipe = self.bot(sent)
        add, failed = pipe.store.add, []

        def busy_once(*a, **k):
            if not failed:
                failed.append(1)
                raise OSError("database is locked")
            return add(*a, **k)
        with patch.object(pipe.store, "add", side_effect=busy_once), patch(REPLY, return_value="在"):
            pipe.on_message(self.msg(1, "第一条"))
            self.assertTrue(wait_until(lambda: failed))
            time.sleep(0.15)
            pipe.on_message(self.msg(2, "第二条"))
            self.assertTrue(wait_until(lambda: sent))
        self.assertEqual(self.heard(pipe), ["第二条"])
        self.assertTrue(wait_until(lambda: self.inbox() == [("queued",)]))  # the first one is for the next start

    def test_reading_goes_on_where_it_stopped(self):
        """A voice is not transcribed again; a link is read again only when it has no 简介 yet."""
        voice = self.msg(1, type="voice", voice_path="/nowhere/1_voice.wav")
        with patch("wxbot.app.pipeline.understand", return_value=("[语音] 看看这个 https://example.com/a", None)):
            self.stopped_while_writing(voice)
        for brief, reads in (("", 1), ("一篇文章", 0)):
            with self.subTest(brief=brief):
                st = Store(self.db)
                if brief:
                    st.add_brief(1, brief)
                st.db.close()
                pipe = self.bot([])
                with patch("wxbot.app.pipeline.understand") as understand, patch(REPLY, return_value=""), \
                        patch.object(pipe, "_describe_links", return_value=None) as read:
                    # not settled, so that the second round finds it again
                    with patch.object(pipe.delivery, "settle"):
                        pipe.resume()
                        self.assertTrue(wait_until(lambda: not pipe.workers[CHAT].qsize()))
                        time.sleep(0.15)
                understand.assert_not_called()
                self.assertEqual(read.call_count, reads)

    def test_everything_about_a_message_is_kept_with_it(self):
        """The message as it came, how it was heard, the judge's verdict and its 简介: one row of events and the history
        row it points to, also when a restart came in between."""
        chat, heard = "g1@chatroom", {"key": "1_v.wav", "text": "看看这个", "steps": []}
        voice = self.msg(1, chat=chat, is_group=True, sender_name="甲", type="voice", voice_path="/nowhere/1_v.wav")
        self.cfg["group"] = {"auto": True, "wait_seconds": 0.05}
        first = self.bot([])

        def hear(ev, cfg, terms, on_heard):
            on_heard(heard)
            return "[语音] 看看这个", None
        with patch("wxbot.app.pipeline.understand", side_effect=hear), patch.object(first, "_respond"), \
                patch.object(first.delivery, "settle"):
            deliver_event(voice, first.on_message, first.store)
            self.assertTrue(wait_until(lambda: first._respond.called))
        verdict = {"to": "group", "kind": "chat", "rule": None, "reply": False, "reason": "no"}
        pipe = self.bot([])
        with patch("wxbot.app.pipeline.prompts.judge", return_value=verdict):
            pipe.resume()
            self.settled()
        (event, msg_id, stt, decision), = pipe.store.db.execute("select event, msg_id, stt, decision from events").fetchall()
        self.assertEqual(json.loads(event)["voice_path"], "/nowhere/1_v.wav")
        self.assertFalse([k for k in json.loads(event) if k.startswith("_")])
        self.assertEqual(json.loads(stt), heard)
        self.assertEqual((json.loads(decision)["ids"], json.loads(decision)["verdict"]), ([1], verdict))
        pipe.store.add_brief(msg_id, "一篇文章")
        pipe.store.add_brief(msg_id, "另一篇", about="https://b.example/2…")
        self.assertEqual(pipe.store.briefs(msg_id), ["一篇文章", "另一篇"])
        self.assertEqual(pipe.store.history(chat, 0)[0]["text"],
                         "甲：[语音] 看看这个\n简介：一篇文章\n简介（https://b.example/2…）：另一篇")

    def test_a_message_that_cannot_be_kept_for_the_chat_view_is_still_answered(self):
        sent = []
        pipe = self.bot(sent)
        with patch.object(pipe.store, "event_add", side_effect=OSError("database is locked")), patch(REPLY, return_value="在"):
            deliver_event(self.msg(1), pipe.on_message, pipe.store)
            self.assertTrue(wait_until(lambda: sent))

    def test_switching_off_is_confirmed_once(self):
        """The confirmation went out, and the bot was killed before it cleared the message."""
        sent = []
        first = self.bot(sent)
        with patch.object(first.delivery, "settle"):
            first.on_message(self.msg(1, "关闭"))
            self.assertTrue(wait_until(lambda: sent))
        self.assertEqual(self.inbox(), [("sending",)])
        pipe = self.bot(sent)
        pipe.resume()
        time.sleep(0.15)
        self.assertEqual((len(sent), self.inbox(), pipe.store.enabled(CHAT)), (1, [], False))


if __name__ == "__main__":
    unittest.main()
