"""A message's background reading reports its steps (runtime.Steps) and a final note, shown as a chain in the
/agent chat view; a video over a cap is a skipped step, not a failure."""
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fake_http import json_response
from helpers import MP4_BYTES, run_ui_js, temp_store

import ai
from wxbot import sources
from wxbot.features import links
from wxbot.infra import net, runtime
from wxbot.media import videos
from wxbot.pipeline import Pipeline
from wxbot.readers import bili

URL = "https://www.bilibili.com/video/BV12g14zJE4e"
XHS = "https://www.xiaohongshu.com/discovery/item/6b053ede000000002501e480"


def run_describe(res, cfg=None, url=None):
    """(summaries, the last saved picture) of links.describe on one fetched `res`."""
    got, saved = [], []
    url = url or (URL if "bili" in res else XHS if "xhs" in res else "https://example.com/a")
    with patch.object(links, "fetch", return_value=res), patch.object(links, "summarize", return_value="一段简介。"):
        done = links.describe([url], {"model": "m"}, cfg or {}, lambda u, text, video_path=None: got.append(text),
                              chat="c", local_id=1, steps=runtime.Steps(saved.append))
        deadline = time.time() + 5
        while (done and not done.wait(0.05)) or not (saved and saved[-1]["state"] != "running"):
            if time.time() > deadline:
                raise AssertionError(f"never finished: {saved}")
    return got, saved[-1]


def chain(pic):
    return [(s["name"], s["state"]) for s in pic["steps"]]


class TestSteps(unittest.TestCase):
    def test_each_step_is_timed(self):
        saved, now = [], [100.0]
        steps = runtime.Steps(saved.append, clock=lambda: now[0])
        steps.start("下载视频")
        now[0] = 112.4
        steps.start("视频理解")
        self.assertEqual(saved[-1], {"state": "running", "at": 112.4,
                                     "steps": [{"name": "下载视频", "start": 100.0, "state": "ok", "end": 112.4},
                                               {"name": "视频理解", "start": 112.4, "state": "run"}]})
        now[0] = 114.2
        steps.fail("Ark HTTP 400")
        steps.finish("视频处理失败：Ark HTTP 400", failed=True)
        self.assertEqual((saved[-1]["state"], saved[-1]["at"], saved[-1]["note"]), ("failed", 114.2, "视频处理失败：Ark HTTP 400"))
        self.assertEqual(saved[-1]["steps"][1], {"name": "视频理解", "start": 112.4, "state": "bad", "end": 114.2,
                                                 "note": "Ark HTTP 400"})

    def test_a_note_rides_on_the_running_step(self):
        saved, now = [], [10.0]
        steps = runtime.Steps(saved.append, clock=lambda: now[0])
        steps.note("nobody running")  # no step yet: nothing to note, nothing saved
        self.assertEqual(saved, [])
        steps.start("压缩视频")
        steps.note("46.5 MB → 2.0 MB")
        steps.note("46.5 MB → 2.0 MB")  # unchanged: no extra save
        self.assertEqual(len(saved), 2)
        now[0] = 11.5
        steps.start("视频理解")  # the note stays on the step that ended as done
        self.assertEqual(saved[-1]["steps"][0], {"name": "压缩视频", "start": 10.0, "state": "ok", "end": 11.5,
                                                 "note": "46.5 MB → 2.0 MB"})
        steps.note("OpenRouter · bytedance-seed/seed-2.0-lite")
        steps.fail("OpenRouter HTTP 402: balance")  # a failure's reason replaces the note
        self.assertEqual(saved[-1]["steps"][1]["note"], "OpenRouter HTTP 402: balance")
        runtime.NO_STEPS.start("x")
        runtime.NO_STEPS.note("x")
        runtime.NO_STEPS.finish("y")
        self.assertEqual(runtime.NO_STEPS.steps, [])

    def test_a_step_skipped_at_once(self):
        saved = []
        steps = runtime.Steps(saved.append)
        steps.start("读取链接")
        steps.skip("长视频不下载", name="下载视频")
        steps.finish("长视频不下载")
        self.assertEqual(chain(saved[-1]), [("读取链接", "ok"), ("下载视频", "skip")])
        self.assertEqual((saved[-1]["steps"][1]["note"], saved[-1]["state"]), ("长视频不下载", "done"))
        solo = []
        runtime.Steps(solo.append).skip("长视频不下载", name="下载视频")
        self.assertEqual(len(solo), 1)
        self.assertEqual(chain(solo[0]), [("下载视频", "skip")])

    def test_length_header(self):
        with self.assertRaises(runtime.TooBig):
            runtime.check_length_header({"content-length": "80000000"}, 50_000_000)
        for odd in ({"content-length": "123, 123"}, {"content-length": "abc"}, {}):
            runtime.check_length_header(odd, 50)  # left to the streaming check
        runtime.check_length_header({"content-length": "80000000"}, 0)  # no cap


class TestDescribeSteps(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.MEDIA.clear()

    def test_long_bili_video_without_subtitles_says_why(self):
        res = {"url": URL, "title": "中国航展30年", "text": "", "bili": {"kind": "video", "duration": 370, "has_subtitles": False}}
        _, pic = run_describe(res)
        why = "没有字幕，视频 370 秒超过短视频上限 300 秒，长视频不下载"
        self.assertEqual(chain(pic), [("读取链接", "ok"), ("下载视频", "skip")])
        self.assertEqual((pic["state"], pic["note"]), ("done", why))

    def test_bili_cap_is_the_one_the_download_uses(self):
        res = {"url": URL, "title": "t", "text": "", "bili": {"kind": "video", "duration": 200, "has_subtitles": False}}
        _, pic = run_describe(res, {"video": {"max_duration_seconds": 120}, "links": {"bili": {"short_video_max_seconds": 300}}})
        self.assertEqual(pic["note"], "没有字幕，视频 200 秒超过短视频上限 120 秒，长视频不下载")

    def test_skipped_bili_video_has_one_reason(self):
        res = {"url": URL, "title": "t", "text": "", "bili": {"kind": "video", "duration": 60, "has_subtitles": False}}
        with patch.object(bili, "is_short_video_eligible", return_value=True), \
             patch.object(bili, "summarize_short_video", side_effect=runtime.TooBig(80_000_000, 50_000_000)):
            _, pic = run_describe(res)
        self.assertEqual(pic["note"], "视频没有处理：80 MB，超过下载上限 50 MB")  # not also "没能总结出内容"

    def test_page_steps_then_done(self):
        got, pic = run_describe({"url": "https://example.com/a", "title": "t", "text": "正文" * 50})
        self.assertEqual(chain(pic), [("读取链接", "ok"), ("写简介", "ok")])
        self.assertEqual((got, pic["state"], pic.get("note")), (["一段简介。"], "done", None))

    def test_failed_read_fails_its_step(self):
        _, pic = run_describe({"url": "https://example.com/a", "error": "HTTP 403"})
        self.assertEqual(chain(pic), [("读取链接", "bad")])
        self.assertEqual((pic["state"], pic["note"]), ("failed", "读取失败：HTTP 403"))

    def test_video_switched_off_shows_no_video_step(self):
        res = {"url": XHS, "title": "t", "text": "一段足够长的笔记正文，讲了很多细节。" * 3,
               "xhs": {"note_type": "video", "video_urls": ["https://v.xhscdn.com/a.mp4"], "image_urls": []}}
        _, pic = run_describe(res, {"links": {"xhs": {"video": False}}})
        self.assertEqual(chain(pic), [("读取链接", "ok"), ("写简介", "ok")])  # no "下载并理解视频 ✓ 0.0s"

    def test_xhs_video_steps_come_from_the_download(self):
        res = {"url": XHS, "title": "t", "text": "短", "xhs": {"note_type": "video", "note_id": "6b05", "image_urls": [],
                                                              "video_urls": ["https://v.xhscdn.com/a.mp4"], "video_duration": 30}}
        # OpenRouter gets the downloaded copy inline (no CDN link); a small video has no 压缩视频 step
        with patch.object(videos.keys, "get", return_value="or-key"), \
             patch.object(net, "get_bytes", return_value=(MP4_BYTES, "video/mp4")), \
             patch.object(videos.ai, "generate", return_value=SimpleNamespace(text="视频简介")) as ors, \
             tempfile.TemporaryDirectory() as d, patch.object(runtime, "DATA", d):
            got, pic = run_describe(res, {"models": {"video": {"use": "openrouter/bytedance-seed/seed-2.0-lite"}}})
        self.assertEqual(got, ["视频简介"])
        self.assertEqual(chain(pic), [("读取链接", "ok"), ("下载视频", "ok"), ("视频理解", "ok")])
        self.assertEqual(pic["steps"][2]["note"], "OpenRouter · bytedance-seed/seed-2.0-lite，内嵌上传 1 KB")
        self.assertEqual(pic["state"], "done")
        ors.assert_called_once()
        self.assertTrue(ors.call_args.args[3][0]["content"][0]["video_url"].startswith("data:video/mp4;base64,"))

        # Ark: the CDN link goes first; when Ark can't pull it, ✗ on that step and the local copy goes up
        runtime.MEDIA.clear()
        links._pages.clear()
        with patch.object(videos.keys, "get", return_value="ark-key"), \
             patch.object(net, "get_bytes", return_value=(MP4_BYTES, "video/mp4")), \
             patch.object(videos.ai, "generate", side_effect=[RuntimeError("火山方舟 HTTP 400: no fetch"),
                                                              SimpleNamespace(text="视频简介")]), \
             tempfile.TemporaryDirectory() as d, patch.object(runtime, "DATA", d):
            got, pic = run_describe(res, {"models": {"video": {"use": "ark/doubao-seed-2-1-lite-260915"}}})
        self.assertEqual(chain(pic), [("读取链接", "ok"), ("下载视频", "ok"), ("视频理解（直链）", "bad"),
                                      ("视频理解", "ok")])
        self.assertEqual(pic["steps"][2]["note"], "拉取失败，改为上传本地文件：火山方舟 HTTP 400: no fetch")

    def test_no_ark_key_is_the_reason_given(self):
        xres = {"url": XHS, "title": "t", "text": "短", "xhs": {"note_type": "video", "note_id": "6b05", "image_urls": [],
                                                               "video_urls": ["https://v.xhscdn.com/a.mp4"], "video_duration": 30}}
        bres = {"url": URL, "title": "t", "text": "", "bili": {"kind": "video", "duration": 60, "has_subtitles": False,
                                                              "bvid": "BV1", "cid": 2}}
        with patch.object(videos.keys, "get", return_value=""):
            _, xpic = run_describe(xres)
            _, bpic = run_describe(bres)
        for pic in (xpic, bpic):  # not "配文太短" nor "视频没能总结出内容"
            self.assertEqual(chain(pic), [("读取链接", "ok"), ("视频理解", "skip")])
            self.assertEqual(pic["note"], "视频没有处理：没有配置视频理解的 API key")

    def test_failed_images_do_not_also_say_the_caption_is_short(self):
        res = {"url": XHS, "title": "t", "text": "#好物",
               "xhs": {"note_type": "normal", "image_urls": ["https://sns-img.xhscdn.com/a.jpg"] * 3}}
        with patch("wxbot.readers.xhs.summarize_images", side_effect=RuntimeError("vision down")):
            _, pic = run_describe(res)
        self.assertEqual(chain(pic), [("读取链接", "ok"), ("看图总结", "bad")])
        self.assertEqual(pic["note"], "看图总结失败：vision down")


class TestVideoSteps(unittest.TestCase):
    def setUp(self):
        runtime.MEDIA.clear()
        keyed = patch.object(videos, "missing_key", return_value=False)  # not the real secrets file
        keyed.start()
        self.addCleanup(keyed.stop)

    def run_work(self, work, key):
        saved = []
        done = videos._in_background("videos", key, videos.settings({}), lambda s, p: None, work,
                                     runtime.Steps(saved.append))
        self.assertTrue(done.wait(5))
        return saved[-1]

    def test_download_then_failure(self):
        def work():
            raise RuntimeError("CDN HTTP 404")
        pic = self.run_work(work, "vid:k1")
        self.assertEqual(chain(pic), [("下载视频", "bad")])
        self.assertEqual((pic["state"], pic["note"]), ("failed", "视频处理失败：CDN HTTP 404"))

    def test_no_key_skips_before_the_download(self):
        work = MagicMock()
        with patch.object(videos, "missing_key", return_value=True):
            pic = self.run_work(work, "vid:k3")
        work.assert_not_called()  # nothing downloaded
        self.assertEqual(chain(pic), [("视频理解", "skip")])
        self.assertEqual((pic["state"], pic["note"]), ("done", "视频没有处理：没有配置视频理解的 API key"))
        self.assertIsNone(runtime.MEDIA.claim("vid:k3", 60, 60)[1])  # the claim was let go, nothing cached

    def test_too_long_is_a_skip_not_a_failure(self):
        def work():
            raise runtime.TooLong(900, 600)
        pic = self.run_work(work, "vid:k2")
        self.assertEqual(chain(pic), [("下载视频", "skip")])
        self.assertEqual((pic["state"], pic["note"]), ("done", "视频没有处理：视频 900 秒，超过时长上限 600 秒"))

    def test_a_skip_is_not_a_source_failure(self):
        recorded = []
        with patch.object(runtime, "record", side_effect=lambda src, err="", url="": recorded.append(err)):
            with self.assertRaises(runtime.TooBig), runtime.tracking("finder"):
                raise runtime.TooBig(1, 0)
            with self.assertRaises(RuntimeError), runtime.tracking("finder"):
                raise RuntimeError("CDN HTTP 500")
            with runtime.tracking("finder"):
                pass
        self.assertEqual(recorded, ["RuntimeError: CDN HTTP 500", ""])


class TestAttention(unittest.TestCase):
    def test_only_fixable_errors_ask_for_the_user(self):
        zh = sources.SOURCES["zhihu"]
        self.assertFalse(sources._attention(zh, {"ok_at": 1, "error_at": 2, "error": "HTTP 404"}, None))
        self.assertFalse(sources._attention(zh, {"error_at": 2, "error": "ReadTimeout: timed out"}, None))
        self.assertTrue(sources._attention(zh, {"ok_at": 1, "error_at": 2, "error": "知乎触发访问限制或 zhihu_cookie 已失效"}, None))
        self.assertFalse(sources._attention(sources.SOURCES["weibo"], {"error_at": 2, "error": "微博访客 Cookie 获取失败"}, None))
        self.assertTrue(sources._attention(sources.SOURCES["video"], {"error_at": 2, "error": "Ark HTTP 400: InvalidParameter x"}, None))
        self.assertFalse(sources._attention(sources.SOURCES["xhs"], {"error_at": 2, "error": "小红书要求登录"}, None))  # no cookie to fix

    def test_a_new_key_forgets_the_old_error(self):
        _, st = temp_store(self)
        st.set_state(runtime.HEALTH_KEY + "video", {"ok_at": 1, "error_at": 2, "error": "Ark HTTP 401"})
        runtime.forget_error("video", st)
        self.assertEqual(st.get_state(runtime.HEALTH_KEY + "video"), {"ok_at": 1})


class TestErrorsAndChatView(unittest.TestCase):
    def test_ark_error_is_readable(self):
        err_resp = json_response(
            {"error": {"code": "InvalidParameter", "message": "Unsupported thinking type for the current model: auto Request id: 0217"}},
            status=400,
        )
        with patch("ai.usage.post", return_value=err_resp), patch("ai.keys.get", return_value="k"), \
             self.assertRaisesRegex(RuntimeError, r"^火山方舟 HTTP 400: InvalidParameter Unsupported thinking type for the current model: auto$"):
            ai.generate({}, "ark/m", "", [])

    def test_pipeline_keeps_progress_and_chat_view_shows_it(self):
        from panel import chat_view

        cid = "wxid_demo"
        d, st = temp_store(self)
        mid = st.add(cid, "user", f"[链接] 中国航展30年 {URL}", at=100, local_id=42, type="app")
        steps = Pipeline._steps(SimpleNamespace(store=st), mid)
        steps.start("读取链接")
        steps.finish("没有字幕，视频没有下载")
        with open(os.path.join(d, "messages.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"chat": cid, "chat_name": "甲", "is_group": False, "sender": cid, "sender_name": "甲",
                                "is_self": False, "time": 100, "type": "app", "app_type": 5, "local_id": 42,
                                "title": "中国航展30年", "url": URL, "reply": "always"}, ensure_ascii=False) + "\n")
        with patch.object(chat_view, "DATA", d), \
             patch.object(chat_view, "VOICE_STT", os.path.join(d, "voice_stt.jsonl")), \
             patch.object(chat_view, "load_config", lambda: {"reply": {}, "group": {}}):
            msg = [i for i in chat_view.chat(cid)["items"] if i["kind"] == "msg"][0]
        self.assertEqual({k: msg["progress"].get(k) for k in ("state", "note")}, {"state": "done", "note": "没有字幕，视频没有下载"})
        self.assertEqual([(s["name"], s["state"]) for s in msg["progress"]["steps"]], [("读取链接", "ok")])

    def test_chat_view_renders_the_chain(self):
        now = time.time()
        run_ui_js(self, f"""
const c = {{ is_group: false, bot_name: "机器人", periods: [] }};
const base = {{ kind: "msg", sender: "甲", time: {now}, type: "app", text: "[链接]" }};
const failSteps = [{{ name: "下载视频", start: {now - 11}, end: {now - 2}, state: "ok" }}, {{ name: "视频理解", start: {now - 2}, end: {now}, state: "bad", note: "Ark HTTP 400" }}];
const bad = msgHtml({{ ...base, progress: {{ state: "failed", at: {now}, note: "视频处理失败：Ark HTTP 400", steps: failSteps }} }}, c);
must(bad.includes("st bad") && bad.includes("✗") && bad.includes("失败</b>"), "failed: " + bad);
const none = msgHtml({{ ...base, progress: {{ state: "done", at: {now}, note: "没有字幕，视频没有下载",
  steps: [{{ name: "读取链接", start: {now - 1}, end: {now}, state: "ok" }}] }} }}, c);
must(none.includes("没有简介"), "done without 简介: " + none);
const stale = msgHtml({{ ...base, progress: {{ state: "running", at: {now - 3600},
  steps: [{{ name: "下载视频", start: {now - 3600}, state: "run" }}] }} }}, c);
must(stale.includes("下载视频 · 中断") && !stale.includes("spin"), "stale: " + stale);
for (const h of [msgHtml(base, c), msgHtml({{ ...base, progress: {{ state: "done", at: {now} }} }}, c)])
  must(!h.includes("chain"), "no steps, no chain or status: " + h);
const steps = [{{ name: "下载视频", start: {now - 20}, end: {now - 8}, state: "ok" }}, {{ name: "视频理解", start: {now - 8}, state: "run" }}];
const live = msgHtml({{ ...base, progress: {{ state: "running", at: {now - 8}, steps }} }}, c);
must(live.includes('class="chain"') && live.includes("12s") && live.includes('class="ptick"'), "live chain: " + live);
const fin = msgHtml({{ ...base, briefs: ["一段简介"], progress: {{ state: "done", at: {now}, steps: [
  {{ name: "读取链接", start: {now - 20}, end: {now - 19}, state: "ok" }}, {{ name: "下载视频", start: {now - 19}, end: {now - 19}, state: "skip", note: "太大" }}] }} }}, c);
must(fin.includes("读取链接 <i>1.0s</i>") && fin.includes("下载视频 · 跳过"), "finished chain: " + fin);
const noted = msgHtml({{ ...base, progress: {{ state: "done", at: {now}, steps: [
  {{ name: "压缩视频", start: {now - 3}, end: {now - 1.5}, state: "ok", note: "46.5 MB → 2.0 MB" }}] }} }}, c);
must(noted.includes('title="46.5 MB → 2.0 MB"><span class="mk">✓</span>压缩视频'), "done step note: " + noted);
must(!fin.includes('class="st" title='), "no note, no title: " + fin);
must(fin.indexOf('class="chain"') < fin.indexOf("简介</b>"), "chain goes above the 简介: " + fin);
must(fmtDur(65) === "1分05秒" && fmtDur(0.84) === "0.8s" && fmtDur(119.6) === "2分00秒", "fmtDur");
""")


class TestVoiceChain(unittest.TestCase):
    """A voice's chain comes from its voice_stt.jsonl record (panel.chat_view.stt_chain): generic steps from
    built-in or external HTTP STT providers, or a synthesized single step."""

    def chain_of(self, rec):
        from panel.chat_view import stt_chain
        c = stt_chain(rec)
        return [(s["name"], s["state"], s["end"]) for s in c["steps"]], c

    def test_generic_steps_and_failures(self):
        rec = {
            "provider": "http",
            "steps": [
                {"name": "判断语种", "state": "ok", "seconds": 0.71, "note": "普通话 0.16"},
                {"name": "本地识别", "state": "ok", "seconds": 2.1, "note": "local"},
                {"name": "整理", "state": "ok", "seconds": 0.9, "note": ""},
            ],
        }
        steps, c = self.chain_of(rec)
        self.assertEqual(steps, [("判断语种", "ok", 0.71), ("本地识别", "ok", 2.1), ("整理", "ok", 0.9)])
        self.assertEqual((c["state"], c["steps"][0]["note"]), ("done", "普通话 0.16"))

        failed = {"provider": "openai", "error": "ReadTimeout",
                  "steps": [{"name": "语音转写", "state": "bad", "seconds": 10.0, "note": "ReadTimeout"}]}
        steps, c = self.chain_of(failed)
        self.assertEqual(steps, [("语音转写", "bad", 10.0)])
        self.assertEqual((c["state"], c["steps"][0]["note"]), ("failed", "ReadTimeout"))

    def test_simple_and_missing_records(self):
        self.assertEqual(self.chain_of({"provider": "openai", "latency": 2.3})[0], [("转写（openai）", "ok", 2.3)])
        self.assertEqual(self.chain_of({"latency": 1.2})[0], [("转写", "ok", 1.2)])
        from panel.chat_view import stt_chain
        self.assertIsNone(stt_chain(None))


if __name__ == "__main__":
    unittest.main()
