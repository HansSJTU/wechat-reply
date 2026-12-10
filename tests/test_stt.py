"""Unit tests for wxbot/media/stt.py (gpt-transcribe, external HTTP STT, fallback, offline mode and its localhost
rule) and panel/chat_view.py + chatlog.js voice rendering."""
import json
import os
import tempfile
import unittest
import wave
from unittest.mock import patch

from fake_http import json_response, request
from helpers import run_ui_js

import ai
from ai import usage
from panel import chat_view, server
from wxbot.core import config
from wxbot.media import stt


def _make_wav_file(path: str, seconds: float = 0.2, rate: int = 16000) -> str:
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))
    return path


class _Stream:
    """What httpx.stream(...) opens for the HTTP STT service: a JSON answer, or `lines` of NDJSON (its steps as it
    goes, then the answer)."""
    def __init__(self, body=None, code=200, lines=None):
        self.status_code, self.lines = code, lines
        self.headers = {"content-type": "application/x-ndjson" if lines is not None else "application/json"}
        self.text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.text.encode()

    def json(self):
        return json.loads(self.text)

    def iter_lines(self):
        for x in self.lines:
            yield x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)


_GUARD = patch("httpx.stream", side_effect=AssertionError("a test reached a real STT service"))


def setUpModule():  # no test reaches a running STT service: one that talks to it patches httpx.stream itself
    _GUARD.start()


def tearDownModule():
    _GUARD.stop()


SVC = "http://127.0.0.1:9/transcribe"  # the discard port: nothing answers there


class TestSTT(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory()
        cls.wav = _make_wav_file(os.path.join(cls._td.name, "voice.wav"))

    @classmethod
    def tearDownClass(cls):
        cls._td.cleanup()

    def test_with_terms_strips_notes_and_deduplicates(self):
        self.assertEqual(ai.audio.with_terms("P。", ()), "P。")
        self.assertEqual(ai.audio.with_terms("P。", ["丽华：小名", "李晨", "丽华", "Lee: 表哥"]),
                         "P。可能提到的名字：丽华、李晨、Lee。")

    def test_openai_transcribe_default_and_terms(self):
        cfg = {"stt": {"provider": "openai", "prompt": "微信语音。", "languages": ["zh", "en"]},
               "models": {"stt": {"use": "openai/gpt-transcribe"}}}
        rows = []
        with usage.use_sink(rows.append), patch("ai.keys.get", return_value="sk"), \
             patch("httpx.post", return_value=json_response({"text": " 今天天气不错 ", "usage": {"input_tokens": 120, "output_tokens": 9}})) as post:
            r = stt.transcribe(self.wav, cfg, terms=("小助手", "丽华：小名"))
        self.assertEqual((r.provider, r.text, r.error), ("openai", "今天天气不错", ""))
        self.assertEqual((r.extra["steps"][0]["name"], r.extra["steps"][0]["state"]), ("语音转写", "ok"))
        sent = post.call_args.kwargs["data"]
        self.assertEqual((sent["model"], sent["languages[]"]), ("gpt-transcribe", ["zh", "en"]))
        self.assertIn("可能提到的名字：小助手、丽华。", sent["prompt"])
        self.assertEqual([(x["feature"], x["model"], x["input_tokens"]) for x in rows], [("stt", "gpt-transcribe", 120)])

    def test_http_transcribe_forwards_steps_meta_and_usage(self):
        cfg = {"stt": {"provider": "http", "url": SVC, "fallback": "openai"}}
        sidecar_reply = {
            "text": "晚上回家吃饭",
            "provider": "local",
            "steps": [
                {"name": "检测语言", "state": "ok", "seconds": 0.4, "note": "zh 0.92"},
                {"name": "本地识别", "state": "ok", "seconds": 0.9, "note": "local-asr"},
                {"name": "整理文字", "state": "ok", "seconds": 0.7, "note": ""},
            ],
            "candidates": {"local-asr": "晚上回家吃饭吧"},
            "meta": {"summary": "中文 → 本地识别 + 整理", "ok": True,
                     "scores": [{"label": "中文", "value": 0.92, "threshold": 0.7, "ok": True}]},
            "usage": [
                {"provider": "gemini", "api": "decisions", "model": "gemini-decision-1", "action": "detect_language",
                 "input_tokens": 350, "output_tokens": 0, "latency_ms": 400, "ok": True},
                {"provider": "deepseek", "api": "chat_completions", "model": "deepseek-flash", "action": "cleanup",
                 "input_tokens": 600, "output_tokens": 12, "latency_ms": 700, "ok": True},
            ],
        }
        rows = []
        with usage.use_sink(rows.append), usage.scope(chat="g1@chatroom"), \
             patch("httpx.stream", return_value=_Stream(sidecar_reply)) as post:
            r = stt.transcribe(self.wav, cfg, terms=("小助手",), meta={"chat": "g1@chatroom", "local_id": 2})
        self.assertEqual((r.provider, r.text, r.error), ("local", "晚上回家吃饭", ""))
        self.assertEqual(len(r.extra["steps"]), 3)
        self.assertEqual(r.extra["candidates"], {"local-asr": "晚上回家吃饭吧"})
        self.assertEqual(r.extra["meta"]["summary"], "中文 → 本地识别 + 整理")
        sent_meta = json.loads(post.call_args.kwargs["data"]["meta"])
        self.assertEqual((sent_meta["mode"], sent_meta["terms"], sent_meta["chat"]), ("full", ["小助手"], "g1@chatroom"))
        self.assertIsNone(post.call_args.kwargs["headers"])  # no progress callback: no stream asked for
        self.assertEqual([(x["provider"], x["model"], x["feature"], x["chat"], x["input_tokens"]) for x in rows], [
            ("gemini", "gemini-decision-1", "stt", "g1@chatroom", 350),
            ("deepseek", "deepseek-flash", "stt", "g1@chatroom", 600),
        ])

    def test_malformed_service_fields_are_mended_without_failing_transcript(self):
        cfg = {"stt": {"provider": "http", "url": SVC, "fallback": "openai"}}
        reply = {
            "text": "好的",
            "steps": [{"name": "识别"}, {"state": "weird", "seconds": "1.2s", "note": 3}, "junk"],
            "meta": {"summary": "x", "scores": [{"label": "a", "value": "0.9"}, 3]},
            "candidates": ["not", "a", "dict"],
            "usage": [{"provider": "funasr", "model": "paraformer", "latency_ms": "12ms", "input_tokens": "5"},
                      {"api": "x"}, "junk"],
        }
        rows = []
        with usage.use_sink(rows.append), patch("httpx.stream", return_value=_Stream(reply)) as post:
            r = stt.transcribe(self.wav, cfg)
        self.assertEqual((r.text, r.error, post.call_count), ("好的", "", 1))  # no fallback call
        self.assertEqual(r.extra["steps"], [{"name": "识别", "state": "ok", "seconds": 0, "note": ""},
                                            {"name": "转写", "state": "ok", "seconds": 0, "note": "3"}])
        self.assertEqual([s["name"] for s in chat_view.stt_chain({"steps": r.extra["steps"]})["steps"]], ["识别", "转写"])
        self.assertEqual(r.extra["meta"], {"summary": "x", "scores": [{"label": "a", "value": 0}]})
        self.assertNotIn("candidates", r.extra)
        self.assertEqual([(x["provider"], x["model"], x["api"], x["ok"], x["latency_ms"], x["input_tokens"]) for x in rows],
                         [("funasr", "paraformer", "http", True, 0, 0)])
        for bad in ({"text": "好的", "steps": "not a list", "meta": "verdict", "usage": 1}, {"text": "好的", "meta": [1]}):
            with patch("httpx.stream", return_value=_Stream(bad)):
                r2 = stt.transcribe(self.wav, cfg)
            self.assertEqual((r2.text, r2.error, "steps" in r2.extra, "meta" in r2.extra), ("好的", "", False, False))

    def test_a_blank_transcript_counts_as_heard_nothing(self):
        fb = {"stt": {"provider": "http", "url": SVC, "fallback": "openai"}}
        with patch("ai.keys.get", return_value="sk"), \
             patch("httpx.stream", return_value=_Stream({"text": "  ", "steps": []})), \
             patch("httpx.post", return_value=json_response({"text": "降级成功"})):
            r = stt.transcribe(self.wav, fb)
        self.assertEqual((r.provider, r.text, r.error), ("openai", "降级成功", ""))
        self.assertEqual([s["name"] for s in r.extra["steps"]], ["外部语音服务", "语音转写"])
        with patch("httpx.stream", return_value=_Stream({"text": " "})):
            r = stt.transcribe(self.wav, {"stt": {**fb["stt"], "fallback": ""}})
        self.assertEqual((r.text, r.error), ("", "empty transcript"))

    def test_http_failure_falls_back_to_openai_when_enabled(self):
        cfg = {"stt": {"provider": "http", "url": SVC, "fallback": "openai"}}
        with patch("ai.keys.get", return_value="sk"), \
             patch("httpx.stream", side_effect=ConnectionRefusedError("down")), \
             patch("httpx.post", return_value=json_response({"text": "降级成功"})):
            r = stt.transcribe(self.wav, cfg)
        self.assertEqual((r.provider, r.text, r.error), ("openai", "降级成功", ""))
        self.assertEqual([(s["name"], s["state"]) for s in r.extra["steps"]], [("外部语音服务", "bad"), ("语音转写", "ok")])

        # fallback disabled -> reports HTTP error without calling OpenAI
        cfg_nofb = {"stt": {"provider": "http", "url": SVC, "fallback": ""}}
        with patch("httpx.stream", side_effect=ConnectionRefusedError("down")), patch("httpx.post") as never:
            r2 = stt.transcribe(self.wav, cfg_nofb)
        never.assert_not_called()
        self.assertEqual(r2.text, "")
        self.assertIn("ConnectionRefusedError", r2.error)

    def test_offline_goes_to_the_service_only_and_never_falls_back(self):
        cfg = {"stt": {"provider": "http", "url": SVC, "offline": True, "fallback": "openai"}}
        with patch("httpx.stream", return_value=_Stream({"text": "开启", "provider": "local"})) as post:
            r = stt.transcribe(self.wav, cfg, terms=("小助",), offline=True, progress=lambda steps: 1 / 0)
        self.assertEqual((r.provider, r.text), ("local", "开启"))
        sent = json.loads(post.call_args.kwargs["data"]["meta"])
        self.assertEqual((sent["mode"], sent["terms"], sent["key"]), ("offline", [], "voice.wav"))
        self.assertIsNone(post.call_args.kwargs["headers"])  # offline: no steps asked for (progress unused)
        with patch("httpx.stream", side_effect=ConnectionRefusedError("down")) as post, \
             patch("httpx.post") as never:
            r = stt.transcribe(self.wav, cfg, offline=True)
        self.assertEqual(post.call_count, 1)
        never.assert_not_called()  # nothing went to OpenAI
        self.assertEqual(r.text, "")
        self.assertIn("ConnectionRefusedError", r.error)

    def test_a_streaming_service_reports_each_step_as_it_goes(self):
        cfg = {"stt": {"provider": "http", "url": SVC, "fallback": "openai"}}
        final = [{"name": "判断语种", "state": "ok", "seconds": 0.6, "note": "普通话 0.20"},
                 {"name": "本地识别", "state": "ok", "seconds": 3.0, "note": ""}]
        lines = [{"progress": [{"name": "判断语种", "state": "run", "seconds": 0}]},
                 "",
                 {"progress": [final[0], {"name": "本地识别", "state": "run", "seconds": 0.6}]},
                 {"progress": [final[0], {"name": "本地识别", "state": "run", "seconds": 2.0}]},
                 {"text": "晚上回来吃饭", "provider": "route", "steps": final}]
        seen = []
        with patch("httpx.stream", return_value=_Stream(lines=lines)) as post, patch("time.time", return_value=1000.0):
            r = stt.transcribe(self.wav, cfg, progress=lambda steps: seen.append([dict(x) for x in steps]))
        self.assertEqual((r.provider, r.text, r.extra["steps"]), ("route", "晚上回来吃饭", final))
        self.assertIn("application/x-ndjson", post.call_args.kwargs["headers"]["Accept"])
        self.assertEqual([[(x["name"], x["state"]) for x in st] for st in seen], [
            [("外部语音服务", "run")], [("判断语种", "run")], [("判断语种", "ok"), ("本地识别", "run")],
            [("判断语种", "ok"), ("本地识别", "run")]])
        # a running step's start: first seen, less the time the service says it spent on it already
        self.assertEqual([st[-1]["start"] for st in seen], [1000.0, 1000.0, 999.4, 999.4])

    def test_live_steps_without_a_streaming_service_and_with_openai(self):
        seen = []
        tell = lambda steps: seen.append([(x["name"], x["state"]) for x in steps])  # noqa: E731
        cfg = {"stt": {"provider": "http", "url": SVC, "fallback": "openai"}}
        with patch("httpx.stream", return_value=_Stream({"text": "好"})):
            self.assertEqual(stt.transcribe(self.wav, cfg, progress=tell).text, "好")
        self.assertEqual(seen, [[("外部语音服务", "run")]])

        seen.clear()
        with patch("ai.keys.get", return_value="sk"), patch("httpx.stream", side_effect=ConnectionRefusedError("down")), \
             patch("httpx.post", return_value=json_response({"text": "降级成功"})):
            self.assertEqual(stt.transcribe(self.wav, cfg, progress=tell).text, "降级成功")
        self.assertEqual(seen, [[("外部语音服务", "run")], [("外部语音服务", "bad"), ("语音转写", "run")]])

        with patch("ai.keys.get", return_value="sk"), patch("httpx.post", return_value=json_response({"text": "好"})):
            r = stt.transcribe(self.wav, {"stt": {"provider": "openai"}}, progress=lambda steps: 1 / 0)
        self.assertEqual((r.text, r.error), ("好", ""))  # a broken callback never fails the voice

    def test_a_stream_without_an_answer_or_a_bad_status_is_a_failure(self):
        cfg = {"stt": {"provider": "http", "url": SVC, "fallback": ""}}
        with patch("httpx.stream", return_value=_Stream(lines=[{"progress": []}])):
            r = stt.transcribe(self.wav, cfg, progress=lambda steps: None)
        self.assertEqual((r.text, r.error), ("", "ValueError: the stream ended without an answer"))
        with patch("httpx.stream", return_value=_Stream("model   not\nloaded", code=503)):
            r = stt.transcribe(self.wav, cfg)
        self.assertEqual(r.error, "RuntimeError: HTTP 503: model not loaded")
        self.assertEqual([(x["name"], x["state"]) for x in r.extra["steps"]], [("外部语音服务", "bad")])

    def test_config_validation(self):
        with self.assertRaisesRegex(ValueError, "stt.provider"):
            config.validate_config({"stt": {"provider": "local"}})
        with self.assertRaisesRegex(ValueError, "stt.url"):
            config.validate_config({"stt": {"provider": "http", "url": ""}})
        with self.assertRaisesRegex(ValueError, "stt.url"):
            config.validate_config({"stt": {"provider": "http", "url": "http://"}})
        for url in ("https://remote.example/stt", "http://192.168.1.5:8767/transcribe"):
            with self.assertRaisesRegex(ValueError, "本机地址"):
                config.validate_config({"stt": {"provider": "http", "url": url, "offline": True}})
        for url in ("", "ftp://127.0.0.1/stt", "file://localhost/tmp/x"):
            with self.assertRaisesRegex(ValueError, "stt.url"):
                config.validate_config({"stt": {"provider": "http", "url": url, "offline": True}})
        # offline acts only with the HTTP service: under 直接转写 it is off, whatever the url
        config.validate_config({"stt": {"provider": "openai", "url": "", "offline": True}})
        self.assertFalse(stt.settings({"stt": {"provider": "openai", "url": SVC, "offline": True}})["offline"])
        self.assertTrue(stt.settings({"stt": {"provider": "http", "url": SVC, "offline": True}})["offline"])
        with self.assertRaisesRegex(ValueError, "true 或 false"):
            config.validate_config({"stt": {"url": "http://127.0.0.1:8767/transcribe", "offline": "yes"}})
        config.validate_config({"stt": {"provider": "http", "url": "http://localhost:8767/transcribe",
                                        "offline": True, "fallback": "openai"}})


class TestChatViewVoice(unittest.TestCase):
    def test_chat_view_voice_switch_named_and_meta(self):
        chat = "g@chatroom"
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "messages.jsonl"), "w", encoding="utf-8") as f:
                for i, t in enumerate([100, 110, 120]):
                    wav = os.path.join(d, f"{i}_v.wav")
                    open(wav, "wb").close()
                    f.write(json.dumps({"chat": chat, "chat_name": "家", "is_group": True, "sender": "a",
                                        "sender_name": "阿姨", "is_self": False, "time": t, "type": "voice",
                                        "voice_path": wav, "voice_ms": 900, "local_id": i, "reply": "always"}) + "\n")
            meta = {"summary": "普通话 → GPT 转写", "ok": True,
                    "scores": [{"label": "普通话", "value": 0.85, "threshold": 0.7, "ok": True}]}
            with open(os.path.join(d, "voice_stt.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"chat": chat, "key": "0_v.wav", "text": "小助，今天天气怎么样", "meta": meta,
                                    "steps": [{"name": "语音转写", "state": "ok", "seconds": 1.1, "note": "OpenAI"}]}) + "\n")
                f.write(json.dumps({"chat": chat, "key": "1_v.wav", "text": "小助，关闭"}) + "\n")
            cfg = {"reply": {"on_words": ["开启"], "off_words": ["关闭"]}, "group": {"names": ["小助"]}}
            with patch.object(chat_view, "DATA", d), \
                 patch.object(chat_view, "VOICE_STT", os.path.join(d, "voice_stt.jsonl")), \
                 patch.object(chat_view, "load_config", lambda: cfg):
                res = chat_view.chat(chat)
        voices = {i["key"]: i for i in res["items"] if i.get("type") == "voice"}
        self.assertTrue(voices["0_v.wav"].get("named"))
        self.assertFalse(voices["1_v.wav"].get("named", False))
        self.assertEqual(voices["0_v.wav"]["stt_meta"], meta)
        self.assertEqual([(i["time"], i["on"]) for i in res["items"] if i["kind"] == "switch"], [(110, False)])

    def test_chat_view_shows_a_voice_on_its_way_and_the_stamp_moves(self):
        chat = "wxid_live"
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "messages.jsonl"), "w", encoding="utf-8") as f:
                for i in range(3):
                    wav = os.path.join(d, f"{i}_v.wav")
                    open(wav, "wb").close()
                    f.write(json.dumps({"chat": chat, "chat_name": "老友", "is_group": False, "sender": chat,
                                        "time": 100 + i, "type": "voice", "voice_path": wav, "voice_ms": 900,
                                        "local_id": i, "reply": "always"}) + "\n")
            with open(os.path.join(d, "voice_stt.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"chat": chat, "key": "0_v.wav", "text": "好", "latency": 1.0}) + "\n")
            live = {"0_v.wav": {"chat": chat, "since": 1, "at": 2, "steps": []},  # recorded already: the record wins
                    "1_v.wav": {"chat": chat, "since": 50.0, "at": 60.0, "steps": []},
                    "2_v.wav": {"chat": chat, "since": 50.0, "at": 61.0, "steps": [
                        {"name": "判断语种", "state": "ok", "seconds": 0.6, "note": "普通话 0.2"},
                        {"name": "本地识别", "state": "run", "seconds": 0, "note": "", "start": 55.5}]}}
            live_p = os.path.join(d, "voice_stt_live.json")
            with open(live_p, "w", encoding="utf-8") as f:
                json.dump(live, f)
            cfg = {"chats": ["老友"], "reply": {"on_words": ["开启"], "off_words": ["关闭"]}}
            with patch.object(chat_view, "DATA", d), patch.object(chat_view, "VOICE_LIVE", live_p), \
                 patch.object(chat_view, "VOICE_STT", os.path.join(d, "voice_stt.jsonl")), \
                 patch.object(chat_view, "load_config", lambda: cfg):
                res = chat_view.chat(chat)
                before = chat_view.stamp()
                with open(live_p, "w", encoding="utf-8") as f:
                    f.write("{}")
                after = chat_view.stamp()
                code, body, _ = request(server.Handler, "GET", "/api/chat/stamp")
                with open(live_p, "w", encoding="utf-8") as f:
                    f.write("not json")
                broken = chat_view.chat(chat)["items"]
        self.assertEqual(broken[0]["stt_chain"]["state"], "done")
        self.assertEqual([i["stt_chain"] for i in broken[1:]], [None, None])
        chains = {i["key"]: i["stt_chain"] for i in res["items"]}
        self.assertEqual(chains["0_v.wav"]["state"], "done")
        self.assertEqual(chains["1_v.wav"], {"state": "running", "at": 60.0, "steps": [
            {"name": "排队等转写", "state": "run", "start": 50.0, "note": ""}]})
        self.assertEqual(chains["2_v.wav"], {"state": "running", "at": 61.0, "steps": [
            {"name": "判断语种", "state": "ok", "start": 0, "end": 0.6, "note": "普通话 0.2"},
            {"name": "本地识别", "state": "run", "start": 55.5, "note": ""}]})
        self.assertNotEqual(before, after)
        self.assertEqual((code, json.loads(body)["stamp"]), (200, after))

    def test_chatlog_js_renders_voice_chains_notes_and_meta(self):
        run_ui_js(self, """
const now = Date.now() / 1000;
const on = { is_group: false, on: true, periods: [{ from: 0, to: null, on: true }] };
const off = { is_group: false, on: false, periods: [{ from: 0, to: null, on: false }] };
const v = x => ({ kind: "msg", sender: "甲", time: 1000, type: "voice", key: "1_v.wav", seconds: 4.3, ...x });
const running = { state: "running", at: now - 1, steps: [
  { name: "判断语种", state: "ok", start: 0, end: 0.6, note: "" }, { name: "本地识别", state: "run", start: now - 2, note: "" }] };
const h = msgHtml(v({ stt_chain: running }), on);
must(h.includes("正在转写…") && h.includes('class="st run"') && h.includes("本地识别") && h.includes("判断语种 <i>0.6s</i>"), "running: " + h);
must(!h.includes("没有转写"), "running says not transcribed: " + h);
const stale = msgHtml(v({ stt_chain: { ...running, at: now - 3600 } }), on);
must(stale.includes("没转写完：机器人中途停了") && stale.includes("本地识别 · 中断"), "stale: " + stale);
must(msgHtml(v({}), off).includes("机器人没有转写这条（当时是关闭的）"), "off");
must(msgHtml(v({}), on).includes("这条没有转写记录"), "on, no record");
must(msgHtml(v({ key: undefined }), on).includes("没取到这条语音的音频"), "no audio");
must(progressRunning(running) && !progressRunning({ ...running, at: now - 3600 }), "progressRunning");

const c = { is_group: false, bot_name: "小助", periods: [] };
const html = msgHtml(v({
  mandarin: "晚上早点回来",
  stt_chain: { state: "done", steps: [{ name: "语音转写", start: 0, end: 1.1, state: "ok", note: "OpenAI" }] },
  stt_meta: { summary: "普通话 → GPT 转写", ok: true, scores: [{ label: "普通话", value: 0.88, threshold: 0.7, ok: true }] },
  candidates: { openai: "晚上早点回来" },
}), c);
must(html.includes("晚上早点回来") && html.includes("普通话 → GPT 转写") && html.includes("识别明细"), "bad voice html: " + html);
for (const bad of ["verdict", { summary: "s", scores: "x" }, { scores: [null, { value: 7 }] }]) {
  const b = msgHtml(v({ key: "2_v.wav", seconds: 1, mandarin: "好", stt_meta: bad }), c);
  must(b.includes("好") && !/width:(-|[0-9]{4}|[2-9][0-9]{2}|1[1-9][0-9]|10[1-9])/.test(b), "bad meta html: " + b);
}
""")


if __name__ == "__main__":
    unittest.main()
