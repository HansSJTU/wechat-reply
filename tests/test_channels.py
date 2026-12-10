"""Unit tests for WeChat Channels (视频号) parsing, decryption, CGI, Ark summary, and pipeline wiring."""
import base64
import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from fake_http import json_response
from fake_http import request as panel_request
from fake_transport import fake_transport
from helpers import MP4_BYTES, temp_store

from ai.registry import ROLES
from wxbot import channels
from wxbot.core.store import Store
from wxbot.infra import runtime
from wxbot.pipeline import Pipeline
from wxbot.transport import NotReady, Refused
from wxbot.transport.local import channels_cdn
from wxbot.transport.local.sender import NativeSender
from wxbot.transport.local.source import Source
from wxbot.understand import understand

VIDEO_XML = """<?xml version="1.0"?>
<msg>
  <videomsg aeskey="0123456789abcdef0123456789abcdef"
            cdnvideourl="3057020100044b3049020100020400000000020300abcd"
            length="2522313" playlength="12"
            md5="11111111111111111111111111111111"
            newmd5="22222222222222222222222222222222"
            cdnrawvideourl="" cdnrawvideoaeskey="" rawlength="0" />
</msg>"""

FINDER_XML = """<msg>
  <appmsg appid="" sdkver="0">
    <title>当前微信版本不支持展示该内容，请升级至最新版本。</title>
    <type>51</type>
    <url>https://support.weixin.qq.com/update/</url>
    <finderFeed>
      <objectId><![CDATA[15061099739276512496]]></objectId>
      <feedType><![CDATA[4]]></feedType>
      <nickname><![CDATA[南太湖号]]></nickname>
      <bizNickname><![CDATA[湖州发布]]></bizNickname>
      <username><![CDATA[v2_abc@finder]]></username>
      <desc><![CDATA[这种“洗碗神器”别再用了！
每磨损1克就释放650万个微塑料。]]></desc>
      <objectNonceId><![CDATA[10000000000000000001_4_20_13_1_1700000000000000_abcd1234]]></objectNonceId>
      <mediaList>
        <media>
          <videoPlayDuration><![CDATA[41]]></videoPlayDuration>
          <mediaType><![CDATA[4]]></mediaType>
        </media>
      </mediaList>
    </finderFeed>
  </appmsg>
</msg>"""


def _h5auth_resp(ret=0, token="tok_123", expires=None):
    exp = int(time.time() + 7200) if expires is None else expires
    return channels_cdn._field(1, channels_cdn._field(1, ret)) + channels_cdn._field(2, token) + channels_cdn._field(3, exp)


def _transfer_resp(base_ret=0, js_ret=0, js_msg="", body_obj=None):
    body = json.dumps(body_obj, ensure_ascii=False) if body_obj is not None else ""
    js = channels_cdn._field(1, js_ret) + channels_cdn._field(2, js_msg) + channels_cdn._field(3, body)
    return channels_cdn._field(1, channels_cdn._field(1, base_ret)) + channels_cdn._field(2, js)


class TestFinderParsing(unittest.TestCase):
    def test_appmsg_and_understand(self):
        src = object.__new__(Source)
        parsed = src.appmsg(FINDER_XML, 51)
        self.assertEqual(parsed["app_type"], 51)
        f = parsed["finder"]
        self.assertEqual(f["object_id"], "15061099739276512496")
        self.assertEqual(f["nonce_id"], "10000000000000000001_4_20_13_1_1700000000000000_abcd1234")
        self.assertEqual(f["biz_nickname"], "湖州发布")
        self.assertEqual(f["nickname"], "南太湖号")
        self.assertEqual(f["duration"], 41)
        self.assertEqual(f["media_type"], 4)

        text, img = understand({"type": "app", **parsed}, None)
        self.assertIsNone(img)
        self.assertEqual(text, "[视频号（湖州发布，41秒）] 这种“洗碗神器”别再用了！ 每磨损1克就释放650万个微塑料。")
        self.assertNotIn("support.weixin.qq.com", text)

        # Fallback when biz_nickname / duration / desc are absent
        text2, _ = understand({"type": "app", "finder": {"object_id": "1", "nickname": "小柒Q友"}}, None)
        self.assertEqual(text2, "[视频号（小柒Q友）]")

    def test_quoted_finder_feed(self):
        q = Source.quoted("49", "wxid_alice:\n" + FINDER_XML)
        self.assertTrue(q.startswith("[视频号] 湖州发布：这种“洗碗神器”别再用了！"))
        self.assertNotIn("当前微信版本不支持", q)


class TestIsaac64AndUrls(unittest.TestCase):
    def test_decrypt_video_roundtrip_and_passthrough(self):
        plain = b"\x00\x00\x00\x1cftypisom" + os.urandom(140_000)
        key = "461005207"
        enc = channels_cdn.decrypt_video(plain, key)
        self.assertNotEqual(enc[:16], plain[:16])
        # Tail beyond 131072 bytes is never touched
        self.assertEqual(enc[131072:], plain[131072:])
        self.assertEqual(channels_cdn.decrypt_video(enc, key), plain)
        # Empty / "0" / None key passes through unchanged
        for empty in ("", "0", None):
            self.assertEqual(channels_cdn.decrypt_video(plain, empty), plain)

    def test_pick_video_urls_prefers_compact_h264(self):
        media = {
            "url": "http://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=abc&hy=SH",
            "url_token": "&token=tok123",
            "spec": [
                {"file_format": "xWT111", "bit_rate": 139, "coding_format": "h264", "width": 1080, "height": 1920},
                {"file_format": "xWT113", "bit_rate": 67, "coding_format": "h264", "width": 576, "height": 1024},
                {"file_format": "xWT114", "bit_rate": 40, "coding_format": "h265", "width": 576, "height": 1024},
            ],
        }
        urls = channels_cdn._pick_video_urls(media)
        self.assertEqual(len(urls), 2)
        self.assertTrue(urls[0].startswith("https://finder.video.qq.com/"))
        self.assertIn("&token=tok123", urls[0])
        self.assertTrue(urls[0].endswith("&X-snsvideoflag=xWT113"))
        self.assertIn("wxapp.tc.qq.com", urls[1])

    def test_extract_media_attachment_or_desc(self):
        self.assertEqual(
            channels_cdn._extract_media({"object_desc": {"media": [{"url": "u1"}]}}),
            {"url": "u1"},
        )
        att_obj = {"attachment_list": {"attachments": [{"type": 1, "video": {"video": {"desc": {"media": [{"url": "u2"}]}}}}]}}
        self.assertEqual(channels_cdn._extract_media(att_obj), {"url": "u2"})


class TestCgiAndDownload(unittest.TestCase):
    def setUp(self):
        channels_cdn._auth_token = ""
        channels_cdn._auth_expires = 0.0
        runtime.MEDIA.clear()

    def test_fetch_detail_caches_token_and_refreshes_on_timeout(self):
        calls = []
        tc = self

        class FakeSender:
            def uin(self):
                return 12345678

            def call_cgi(self, cgi_id, uri, req_bytes, timeout=15.0):
                calls.append((cgi_id, uri, req_bytes))
                if cgi_id == channels_cdn.H5AUTH_CGI:
                    # Verify h5_version = 0xe1001000 is encoded in field 2
                    fields = {fn: val for fn, _, val in channels_cdn._parse_pb(req_bytes)}
                    tc.assertEqual(fields[2], channels_cdn.H5AUTH_VERSION)
                    return _h5auth_resp(0, f"tok_{len(calls)}")
                # First transfer call returns token-expired (-262); second succeeds
                if len([c for c in calls if c[0] == channels_cdn.H5TRANSFER_CGI]) == 1:
                    return _transfer_resp(base_ret=0, js_ret=-262, js_msg="timeout")
                return _transfer_resp(body_obj={"BaseResponse": {"Ret": 0}, "object": {"id": "123"}})

        sender = FakeSender()
        data = channels_cdn.fetch_detail(sender, "123", "nonce_x")
        self.assertEqual(data["object"]["id"], "123")
        # 5805 -> 6673(-262) -> 5805(refresh) -> 6673(ok)
        self.assertEqual([c[0] for c in calls], [5805, 6673, 5805, 6673])

        # Subsequent call reuses cached token (no extra 5805)
        data2 = channels_cdn.fetch_detail(sender, "123", "nonce_x")
        self.assertEqual(data2["object"]["id"], "123")
        self.assertEqual([c[0] for c in calls], [5805, 6673, 5805, 6673, 6673])

    def test_fetch_detail_raises_on_nonzero_ret(self):
        sender = MagicMock()
        sender.uin.return_value = 12345
        sender.call_cgi.side_effect = [
            _h5auth_resp(0, "tok"),
            _transfer_resp(body_obj={"BaseResponse": {"Ret": -4036}}),
        ]
        with self.assertRaisesRegex(RuntimeError, "Ret=-4036"):
            channels_cdn.fetch_detail(sender, "108", "nonce")

    def test_download_decrypts_falls_back_and_enforces_limits(self):
        mp4_plain = b"\x00\x00\x00\x1cftypisom" + b"\x11" * 2048
        mp4_enc = channels_cdn.decrypt_video(mp4_plain, "987654321")
        detail = {
            "BaseResponse": {"Ret": 0},
            "object": {
                "object_desc": {
                    "media": [{
                        "url": "https://wxapp.tc.qq.com/v?a=1",
                        "url_token": "&token=t",
                        "decode_key": "987654321",
                        "media_type": 4,
                        "video_play_len": 35,
                        "spec": [{"file_format": "xWT113", "bit_rate": 60, "coding_format": "h264"}],
                    }]
                }
            },
        }
        finder = {"object_id": "999", "nonce_id": "n", "duration": 35, "media_type": 4}
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "1_ch_999.mp4")
            tried = []

            def fake_dl(url, max_bytes, timeout):
                tried.append(url)
                if len(tried) == 1:
                    raise RuntimeError("CDN HTTP 400")
                return mp4_enc, "video/mp4"

            with patch.object(channels_cdn, "fetch_detail", return_value=detail), \
                 patch.object(channels_cdn.net, "get_bytes", side_effect=fake_dl):
                info = channels_cdn.download(MagicMock(), finder, out, {})
            self.assertEqual(len(tried), 2)
            self.assertEqual(info["size"], len(mp4_plain))
            self.assertEqual(info["duration"], 35)
            with open(out, "rb") as f:
                self.assertEqual(f.read(), mp4_plain)
            self.assertFalse(os.path.exists(out + ".part"))

            # Duration and media_type guards reject before hitting CGI
            with self.assertRaises(runtime.TooLong):
                channels_cdn.download(MagicMock(), {**finder, "duration": 999}, out, {"channels": {"max_duration_seconds": 300}})
            with self.assertRaisesRegex(RuntimeError, "not a video"):
                channels_cdn.download(MagicMock(), {**finder, "media_type": 2}, out, {})


ARK = "ark/doubao-seed-2-1-lite-260915"


def _ark_ok(text: str):
    return json_response({"output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]})


def _write_mp4(d: str, name: str = "v.mp4", data: bytes = MP4_BYTES) -> str:
    p = os.path.join(d, name)
    with open(p, "wb") as f:
        f.write(data)
    return p


class TestArkSummarizeAndDescribe(unittest.TestCase):
    def setUp(self):
        runtime.MEDIA.clear()
        keyed = patch.object(channels, "missing_key", return_value=False)  # not the real secrets file
        keyed.start()
        self.addCleanup(keyed.stop)
        ark = patch.dict(ROLES, {"video": ROLES["video"]._replace(default={"use": ARK, "thinking": False})})
        ark.start()
        self.addCleanup(ark.stop)

    def test_summarize_inline_and_file_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write_mp4(d)
            finder = {"biz_nickname": "湖州发布", "desc": "纳米海绵提醒", "duration": 120}

            # Inline path: fps scales down from 1.0 to 60/120 = 0.5
            ok_resp = _ark_ok("**注意**：别用纳米海绵。")
            with patch.object(channels.keys, "get", return_value="ark-test-key"), \
                 patch("httpx.post", return_value=ok_resp) as post:
                s = channels.summarize(p, finder, {"channels": {"fps": 1.0, "max_frames": 60, "inline_max_mb": 20}})
            self.assertEqual(s, "注意：别用纳米海绵。")
            sent_body = post.call_args.kwargs["json"]
            vpart = sent_body["input"][0]["content"][0]
            self.assertEqual(vpart["type"], "input_video")
            self.assertTrue(vpart["video_url"].startswith("data:video/mp4;base64,"))
            self.assertEqual(vpart["fps"], 0.5)
            self.assertEqual(sent_body["thinking"], {"type": "disabled"})

            # File fallback path when size > inline_max_mb: sets audio preprocess model & deletes uploaded file
            up_resp, st_resp = json_response({"id": "file-1"}), json_response({"status": "active"})
            with patch.object(channels.keys, "get", return_value="ark-test-key"), \
                 patch("httpx.post", side_effect=[up_resp, ok_resp]) as post, \
                 patch("httpx.get", return_value=st_resp), \
                 patch("httpx.delete") as delete:
                s2 = channels.summarize(p, finder, {"channels": {"inline_max_mb": 0.0001, "compress_above_mb": 0}})
            self.assertEqual(s2, "注意：别用纳米海绵。")
            self.assertEqual(post.call_count, 2)
            model = ARK.split("/", 1)[1]
            self.assertTrue(post.call_args_list[0].args[0].endswith("/files"))
            self.assertEqual(post.call_args_list[0].kwargs["data"]["preprocess_configs[video][model]"], model)
            self.assertEqual(post.call_args_list[1].kwargs["json"]["input"][0]["content"][0]["file_id"], "file-1")
            delete.assert_called_once()

            # Auto-compression shrinks a large video back under inline_max_mb so inline (with audio) is used
            big = _write_mp4(d, "big.mp4", b"\x00\x00\x00\x1cftypisom" + b"0" * 5000)
            small_mp4 = b"\x00\x00\x00\x1cftypisom" + b"1" * 200

            def fake_compress(src, dst, cfg=None, duration=0):
                with open(dst, "wb") as f:
                    f.write(small_mp4)
                return True

            with patch.object(channels.keys, "get", return_value="ark-test-key"), \
                 patch.object(channels, "compress_video", side_effect=fake_compress) as comp, \
                 patch("httpx.post", return_value=ok_resp) as post:
                s3 = channels.summarize(
                    big, finder,
                    {"channels": {"compress_above_mb": 0.001, "inline_max_mb": 0.001}},
                )
            self.assertEqual(s3, "注意：别用纳米海绵。")
            comp.assert_called_once()
            self.assertEqual(post.call_count, 1)
            self.assertIn("data:video/mp4;base64,", post.call_args.kwargs["json"]["input"][0]["content"][0]["video_url"])

            # Custom summary_prompt and max_summary_chars from config are honored
            with patch.object(channels.keys, "get", return_value="ark-test-key"), \
                 patch("httpx.post", return_value=_ark_ok("详" * 400)) as post:
                s4 = channels.summarize(p, finder, {"channels": {"summary_prompt": "自定义提示词", "max_summary_chars": 300}})
            self.assertEqual(len(s4), 300)
            self.assertIn("自定义提示词", post.call_args.kwargs["json"]["input"][0]["content"][1]["text"])

    def test_ark_inline_uses_short_connect_timeout_and_retries_once(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write_mp4(d)
            with patch.object(channels.keys, "get", return_value="ark-test-key"), \
                 patch("httpx.post", side_effect=[httpx.ConnectTimeout("bad ip"), _ark_ok("提了吉利星愿。")]) as post:
                s = channels.summarize_video(p, "p", {"channels": {"compress_above_mb": 0, "timeout_seconds": 90}})
            self.assertEqual(s, "提了吉利星愿。")
            self.assertEqual(post.call_count, 2)
            to = post.call_args.kwargs["timeout"]
            self.assertEqual((to.connect, to.read), (10.0, 90.0))

    def test_summarize_video_direct_url_and_fallback(self):
        ok_resp, err_resp, fb_resp = _ark_ok("直连URL总结。"), json_response({}, 400, "cannot fetch url"), _ark_ok("回退上传总结。")
        with tempfile.TemporaryDirectory() as d:
            p = _write_mp4(d)
            # 1. Direct URL succeeds without compressing or uploading local bytes
            with patch.object(channels.keys, "get", return_value="ark-test-key"), \
                 patch.object(channels, "compress_video") as comp, \
                 patch("httpx.post", return_value=ok_resp) as post:
                s = channels.summarize_video(p, "p", {"channels": {"compress_above_mb": 0}}, duration=93,
                                             video_url="https://f.video.weibocdn.com/a.mp4")
            self.assertEqual(s, "直连URL总结。")
            comp.assert_not_called()
            vpart = post.call_args.kwargs["json"]["input"][0]["content"][0]
            self.assertEqual((vpart["video_url"], vpart["fps"]), ("https://f.video.weibocdn.com/a.mp4", 0.65))

            # 2. Direct URL fails (HTTP 400) -> falls back to local inline base64 upload
            with patch.object(channels.keys, "get", return_value="ark-test-key"), \
                 patch("httpx.post", side_effect=[err_resp, fb_resp]) as post:
                s2 = channels.summarize_video(p, "p", {"channels": {"compress_above_mb": 0}}, duration=93,
                                              video_url="https://cdn.example/blocked.mp4")
            self.assertEqual(s2, "回退上传总结。")
            self.assertTrue(post.call_args.kwargs["json"]["input"][0]["content"][0]["video_url"].startswith("data:video/mp4;base64,"))

            # 3. Ark hangs on the URL: it gets url_timeout_seconds (not timeout_seconds), then the upload runs
            with patch.object(channels.keys, "get", return_value="ark-test-key"), \
                 patch("httpx.post", side_effect=[httpx.ReadTimeout("hung"), fb_resp]) as post:
                s3 = channels.summarize_video(p, "p", {"channels": {"compress_above_mb": 0}}, duration=93,
                                              video_url="https://cdn.example/slow.mp4")
            self.assertEqual(s3, "回退上传总结。")
            self.assertEqual((post.call_args_list[0].kwargs["timeout"].read, post.call_args_list[1].kwargs["timeout"].read),
                             (30.0, 90.0))

    def test_describe_dedups_and_appends_to_store(self):
        d, store = temp_store(self)
        line = "[视频号（湖州发布，41秒）] 纳米海绵"
        mid1 = store.add("c1", "user", line, at=1.0)
        store.add_memory_raw(mid1, "c1", 1.0, "user", line)
        mid2 = store.add("c2", "user", line, at=2.0)
        finder = {"object_id": "555", "nonce_id": "n555", "duration": 41, "media_type": 4}
        mp4 = os.path.join(d, "555.mp4")

        with patch.object(runtime, "media_path", return_value=mp4), \
             patch.object(channels, "summarize", return_value="提醒停用纳米海绵。") as sm:
            dl = MagicMock(return_value={"path": mp4, "size": 2048, "duration": 41, "media_type": 4})
            self.assertTrue(channels.describe(dl, "c1", 1, finder, {}, lambda s, _p: store.append_text(mid1, f"\n简介：{s}")).wait(5))
            self.assertTrue(channels.describe(dl, "c2", 2, finder, {}, lambda s, _p: store.append_text(mid2, f"\n简介：{s}")).wait(5))
        dl.assert_called_once()
        sm.assert_called_once()
        want = line + "\n简介：提醒停用纳米海绵。"
        self.assertEqual(store.history("c1", 0)[0]["text"], want)
        self.assertEqual(store.history("c2", 0)[0]["text"], want)
        self.assertEqual(store.db.execute("select text from memory_raw_docs where msg_id = ?", (mid1,)).fetchone()[0], want)


class TestOpenRouterSummarize(unittest.TestCase):
    """The default provider: Seed 2.0 Lite on OpenRouter Chat Completions."""

    @staticmethod
    def _ok(text, usage_=None):
        return json_response({"choices": [{"message": {"role": "assistant", "content": text}}],
                              "usage": usage_ or {"prompt_tokens": 7725, "completion_tokens": 183}})

    def test_inline_body_thinking_switch_key_and_usage(self):
        from ai import usage
        seen = []
        OR_CFG = {"models": {"video": {"use": "openrouter/bytedance-seed/seed-2.0-lite"}}}
        with tempfile.TemporaryDirectory() as d:
            p = _write_mp4(d)
            with usage.use_sink(seen.append), \
                 patch.object(channels.keys, "get", side_effect=lambda k: "or-key" if k == "openrouter_api_key" else ""), \
                 patch("httpx.post", return_value=self._ok("**博主**探访蛋饼摊。")) as post:
                s = channels.summarize_video(p, "总结", {**OR_CFG, "channels": {"compress_above_mb": 0}}, duration=120)
            self.assertEqual(s, "博主探访蛋饼摊。")
            self.assertEqual(post.call_args.args[0], "https://openrouter.ai/api/v1/chat/completions")
            self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": "Bearer or-key"})
            self.assertEqual(post.call_args.kwargs["timeout"].read, 90.0)
            body = post.call_args.kwargs["json"]
            self.assertEqual(body["model"], "bytedance-seed/seed-2.0-lite")
            self.assertEqual(body["reasoning"], {"enabled": False})  # thinking = false (the default)
            vpart, tpart = body["messages"][0]["content"]
            self.assertEqual(vpart["type"], "video_url")
            self.assertTrue(vpart["video_url"]["url"].startswith("data:video/mp4;base64,"))
            self.assertEqual(tpart, {"type": "text", "text": "总结"})
            self.assertEqual([(e["provider"], e["api"], e["model"], e["input_tokens"], e["output_tokens"], e["ok"])
                              for e in seen],
                             [("openrouter", "chat_completions", "bytedance-seed/seed-2.0-lite", 7725, 183, True)])

            # thinking = true turns reasoning on; a custom model is passed through
            with patch.object(channels.keys, "get", return_value="or-key"), \
                 patch("httpx.post", return_value=self._ok("好。")) as post:
                channels.summarize_video(p, "总结", {"channels": {"compress_above_mb": 0}, "models": {"video": {
                    "use": "openrouter/bytedance-seed/seed-2.0-mini", "thinking": True}}})
            self.assertEqual(post.call_args.kwargs["json"]["reasoning"], {"enabled": True})
            self.assertEqual(post.call_args.kwargs["json"]["model"], "bytedance-seed/seed-2.0-mini")

            # Only the OpenRouter key counts when OpenRouter is configured: an Ark key alone is "not configured"
            with patch.object(channels.keys, "get", side_effect=lambda k: "ark" if k == "ark_api_key" else ""):
                self.assertTrue(channels.missing_key(OR_CFG))
                self.assertFalse(channels.missing_key({"models": {"video": {"use": ARK}}}))
            with patch.object(channels.keys, "get", side_effect=lambda k: "ark" if k == "ark_api_key" else ""), \
                 self.assertRaisesRegex(RuntimeError, "openrouter_api_key"):
                channels.summarize_video(p, "总结", OR_CFG)
            with self.assertRaisesRegex(ValueError, "供应商 nope"):
                channels.summarize_video(p, "总结", {"models": {"video": {"use": "nope/x"}}})

    def test_errors_compression_and_direct_url_fallback(self):
        OR_MODEL = {"models": {"video": {"use": "openrouter/bytedance-seed/seed-2.0-lite"}}}
        r402 = json_response({"error": {"code": 402, "message": "This request requires at least $1.00 in balance for video."}}, 402)
        with tempfile.TemporaryDirectory() as d:
            p = _write_mp4(d)
            with patch.object(channels.keys, "get", return_value="or-key"):
                with patch("httpx.post", return_value=r402), \
                     self.assertRaisesRegex(RuntimeError, r"^OpenRouter HTTP 402: This request requires at least \$1\.00"):
                    channels.summarize_video(p, "p", {**OR_MODEL, "channels": {"compress_above_mb": 0}})

                # A big video is transcoded and the compact copy is what goes inline (never Ark's /files)
                small = b"\x00\x00\x00\x1cftypisom" + b"1" * 200

                def fake_compress(src, dst, cfg=None, duration=0):
                    with open(dst, "wb") as f:
                        f.write(small)
                    return True

                with patch.object(channels, "compress_video", side_effect=fake_compress) as comp, \
                     patch("httpx.post", return_value=self._ok("压缩后总结。")) as post:
                    s = channels.summarize_video(p, "p", {**OR_MODEL, "channels": {"compress_above_mb": 0.0001}}, duration=362)
                self.assertEqual(s, "压缩后总结。")
                comp.assert_called_once()
                self.assertEqual(post.call_count, 1)  # no Ark /files upload on OpenRouter
                url = post.call_args.kwargs["json"]["messages"][0]["content"][0]["video_url"]["url"]
                self.assertEqual(url, "data:video/mp4;base64," + base64.b64encode(small).decode())

                # A 小红书 / 微博 CDN URL is not handed to OpenRouter: the local copy goes up inline
                with patch("httpx.post", return_value=self._ok("本地上传。")) as post:
                    s2 = channels.summarize_video(p, "p", {**OR_MODEL, "channels": {"compress_above_mb": 0}},
                                                  video_url="https://sns-video.xhscdn.com/a.mp4")
                self.assertEqual(s2, "本地上传。")
                self.assertEqual(post.call_count, 1)
                self.assertTrue(post.call_args.kwargs["json"]["messages"][0]["content"][0]["video_url"]["url"]
                                .startswith("data:video/mp4;base64,"))
                self.assertEqual(post.call_args.kwargs["timeout"].read, 90.0)

                # Over inline_max_mb (compression off or ffmpeg failed): a clear error, nothing sent
                with patch("httpx.post") as post, \
                     self.assertRaisesRegex(RuntimeError, r"^视频 1 KB 超过内嵌上传上限 0.0001 MB（OpenRouter 只能内嵌上传）"):
                    channels.summarize_video(p, "p", {**OR_MODEL, "channels": {"compress_above_mb": 0, "inline_max_mb": 0.0001}})
                post.assert_not_called()

    def test_200_bodies_that_are_errors_and_list_content(self):
        from ai import usage
        choice_err = {"choices": [{"error": {"code": 502, "message": "Upstream provider error"}, "finish_reason": "error",
                                   "message": {"content": ""}}]}
        finish_err = {"choices": [{"finish_reason": "error", "message": {"content": "半截"}}]}
        top_err = {"error": {"message": "upstream overloaded"}}
        parts = {"choices": [{"message": {"content": [{"type": "text", "text": "第一段，"}, {"type": "image"},
                                                       {"type": "text", "text": "第二段。"}]}}],
                 "usage": {"prompt_tokens": 10, "completion_tokens": 3}}
        seen = []
        with tempfile.TemporaryDirectory() as d:
            p = _write_mp4(d)
            cfg = {"channels": {"compress_above_mb": 0}, "models": {"video": {"use": "openrouter/bytedance-seed/seed-2.0-lite"}}}
            with usage.use_sink(seen.append), patch.object(channels.keys, "get", return_value="or-key"):
                for body, want in ((choice_err, "^OpenRouter HTTP 200: Upstream provider error$"),
                                   (finish_err, "^OpenRouter HTTP 200: "), (top_err, "^OpenRouter HTTP 200: upstream overloaded$")):
                    with patch("httpx.post", return_value=json_response(body)), self.assertRaisesRegex(RuntimeError, want):
                        channels.summarize_video(p, "p", cfg)
                with patch("httpx.post", return_value=json_response(parts)):
                    self.assertEqual(channels.summarize_video(p, "p", cfg), "第一段，第二段。")
        # the usage table counts those 200s as failed calls; a null "error" (OpenAI Responses) is no error
        self.assertEqual([e["ok"] for e in seen], [False, False, False, True])
        self.assertFalse(usage.body_error({"error": None, "output": []}))


class TestSummarizeSteps(unittest.TestCase):
    """summarize_video's own steps in the /agent chain: 压缩视频 (sizes / why skipped), 上传文件, 视频理解."""

    def _run(self, cfg, size, *, compress=None, posts=(), gets=(), video_url=""):
        saved = []
        steps = runtime.Steps(lambda pic: saved.append(pic))
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "v.mp4")
            with open(p, "wb") as f:
                f.write(b"\x00\x00\x00\x1cftypisom" + b"0" * (size - 12))
            with patch.object(channels.keys, "get", return_value="k"), \
                 patch.object(channels, "compress_video", side_effect=compress or (lambda *a, **k: False)), \
                 patch("httpx.post", side_effect=list(posts)), \
                 patch("httpx.get", side_effect=list(gets)), \
                 patch("httpx.delete"):
                out = channels.summarize_video(p, "p", cfg, duration=60, video_url=video_url, steps=steps)
        steps.finish()
        return out, [(x["name"], x["state"], x.get("note")) for x in saved[-1]["steps"]]

    def test_compress_sizes_skip_reasons_and_ark_files(self):
        OR_M = {"models": {"video": {"use": "openrouter/bytedance-seed/seed-2.0-lite"}}}
        ok = json_response({"choices": [{"message": {"content": "好。"}}]})

        def shrink(src, dst, cfg=None, duration=0):
            with open(dst, "wb") as f:
                f.write(b"\x00" * 300_000)
            return True

        out, got = self._run({**OR_M, "channels": {"compress_above_mb": 1}}, 3_000_000, compress=shrink, posts=[ok])
        self.assertEqual(out, "好。")
        self.assertEqual(got, [("压缩视频", "ok", "3 MB → 300 KB"),
                               ("视频理解", "ok", "OpenRouter · bytedance-seed/seed-2.0-lite，内嵌上传 300 KB")])

        # ffmpeg fails (or doesn't shrink it): a ✗ with the reason, the original goes up
        _, got = self._run({"channels": {"compress_above_mb": 1}, "models": {"video": {
            "use": "openrouter/bytedance-seed/seed-2.0-lite", "thinking": True}}}, 3_000_000, posts=[ok])
        self.assertEqual(got, [("压缩视频", "bad", "压缩失败或没变小（见日志），原样上传 3 MB"),
                               ("视频理解", "ok", "OpenRouter · bytedance-seed/seed-2.0-lite（深度思考），内嵌上传 3 MB")])

        # compression switched off, or a video under compress_above_mb: no 压缩视频 step at all
        for cfg in ({**OR_M, "channels": {"compress_above_mb": 0}}, {**OR_M, "channels": {}}):
            _, got = self._run(cfg, 2048, posts=[ok])
            self.assertEqual([n for n, *_ in got], ["视频理解"])

        # Ark, over inline_max_mb: 上传文件 (/files) then 视频理解
        ark_ok = _ark_ok("方舟。")
        out, got = self._run({"channels": {"compress_above_mb": 0, "inline_max_mb": 0.001}, "models": {"video": {"use": ARK}}}, 4096,
                             posts=[json_response({"id": "file-1"}), ark_ok], gets=[json_response({"status": "active"})])
        self.assertEqual(out, "方舟。")
        self.assertEqual(got, [("上传文件", "ok", "火山方舟 /files，4 KB"),
                               ("视频理解", "ok", "火山方舟 · doubao-seed-2-1-lite-260915")])

        # no key: the failure lands on 视频理解, not on the download that came before it
        steps = runtime.Steps(lambda pic: None)
        steps.start("下载视频")
        with patch.object(channels.keys, "get", return_value=""), \
             self.assertRaisesRegex(RuntimeError, "ark_api_key"):
            channels.summarize_video("/nonexistent.mp4", "p", {}, steps=steps)
        steps.fail("no key")
        self.assertEqual([(x["name"], x["state"]) for x in steps.steps], [("下载视频", "ok"), ("视频理解", "bad")])

        # a CDN link: Ark pulls it itself (one 视频理解（直链） step, no upload); OpenRouter gets the local copy
        out, got = self._run({"models": {"video": {"use": ARK}}}, 2048, posts=[ark_ok],
                             video_url="https://f.video.weibocdn.com/a.mp4")
        self.assertEqual(got, [("视频理解（直链）", "ok", "火山方舟 · doubao-seed-2-1-lite-260915，由接口自己下载视频链接")])
        out, got = self._run({**OR_M, "channels": {}}, 2048, posts=[ok], video_url="https://f.video.weibocdn.com/a.mp4")
        self.assertEqual(got, [("视频理解", "ok", "OpenRouter · bytedance-seed/seed-2.0-lite，内嵌上传 2 KB")])


class TestPipelineChannels(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stop_file = os.path.join(tmp.name, "STOP")

    def _make_pipe(self, st, sent):
        cfg = {
            "reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600, "max_per_minute": 6,
                      "stop_file": self.stop_file},
            "group": {"auto": True, "names": ["小助"], "wait_seconds": 0.1, "judge_context": 30},
            "summary": {"auto": False},
            "llm": {"system_prompt": "sys"},
            "channels": {"enabled": True, "wait_seconds": 5},
        }
        sender = fake_transport(send_text=lambda to, text: (
            sent.append((to, text)) or {"client_msg_id": len(sent), "task_id": len(sent), "detail": "ok"}
        ))
        return Pipeline(cfg, st, sender, dry_run=False)

    def test_1to1_waits_for_summary_and_off_chat_stays_offline(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                sent = []
                pipe = self._make_pipe(st, sent)
                now = int(time.time())
                finder = {"object_id": "109", "nonce_id": "n109", "biz_nickname": "湖州发布",
                          "desc": "别用纳米海绵", "duration": 41, "media_type": 4}

                # 关闭 chat: never triggers channels.describe
                ev_off = {"chat": "wxid_off", "local_id": 1, "time": now, "type": "app", "app_type": 51,
                          "finder": finder, "is_group": False, "sender": "wxid_off", "sender_name": "关",
                          "reply": "never", "is_self": False}
                with patch("wxbot.pipeline.channels.describe") as desc_mock:
                    pipe._ingest("wxid_off", ev_off)
                    desc_mock.assert_not_called()

                # Group bare video: not eligible for unprompted reply
                ev_grp = {"chat": "g@chatroom", "local_id": 2, "time": now, "type": "app", "app_type": 51,
                          "finder": finder, "is_group": True, "sender": "u1", "sender_name": "甲",
                          "reply": "mention", "is_self": False}
                with patch("wxbot.pipeline.channels.describe", return_value=threading.Event()):
                    pipe._ingest("g@chatroom", ev_grp)
                self.assertFalse(pipe._eligible(ev_grp))

                # 1:1 开启 chat: waits on _channel_done so prompts.reply sees appended 简介
                def fake_describe(sender, chat, lid, f, cfg, on_summary, **kw):
                    ev = threading.Event()
                    def work():
                        time.sleep(0.15)
                        on_summary("纳米海绵会释放微塑料，建议停用。", "/tmp/v.mp4")
                        ev.set()
                    threading.Thread(target=work, daemon=True).start()
                    return ev

                seen_hist = []
                ev_on = {"chat": "wxid_on", "local_id": 3, "time": now, "type": "app", "app_type": 51,
                         "finder": finder, "is_group": False, "sender": "wxid_on", "sender_name": "友",
                         "reply": "always", "is_self": False}
                with patch("wxbot.pipeline.channels.describe", side_effect=fake_describe), \
                     patch("wxbot.pipeline.prompts.reply", side_effect=lambda c, h, **kw: (seen_hist.append(h) or "收到，确实别用了")):
                    pipe.on_message(ev_on)
                    end = time.time() + 3.0
                    while not sent and time.time() < end:
                        time.sleep(0.03)
                self.assertEqual(sent, [("wxid_on", "收到，确实别用了")])
                self.assertIn("简介：纳米海绵会释放微塑料，建议停用。", seen_hist[0][-1]["text"])
            finally:
                st.db.close()


class TestNativeSenderCgi(unittest.TestCase):
    def test_call_cgi_ok_error_detach_and_timeout(self):
        sender = NativeSender()

        def fake_call_cgi(cid, cgi_id, uri, payload):
            if cgi_id == 5805:
                threading.Thread(
                    target=lambda: sender._on_message(
                        {"type": "send", "payload": {"type": "cgi_done", "id": cid, "errType": 0, "errCode": 0}},
                        b"\x08\x00\x12\x02ok",
                    ),
                    daemon=True,
                ).start()
            elif cgi_id == 6673:
                threading.Thread(
                    target=lambda: sender._on_message(
                        {"type": "send", "payload": {"type": "cgi_done", "id": cid, "errType": 4, "errCode": -1}},
                        b"",
                    ),
                    daemon=True,
                ).start()
            elif cgi_id == 9999:
                threading.Thread(target=lambda: sender._on_detached(123, "process-terminated"), daemon=True).start()
            elif cgi_id == 8888:  # rejected by CgiManager: no cgi_done will ever come
                return {"id": cid, "result": (1 << 32) - 1, "taskId": None}
            return {"id": cid, "result": 0, "taskId": 1}

        fake_exports = SimpleNamespace(call_cgi=fake_call_cgi, uin=lambda: 12345678)
        sender.script = SimpleNamespace(exports_sync=fake_exports)
        sender.pid = 123

        self.assertEqual(sender.uin(), 12345678)
        self.assertEqual(sender.call_cgi(5805, "/cgi-bin/micromsg-bin/h5auth", b"\x01"), b"\x08\x00\x12\x02ok")
        with self.assertRaisesRegex(RuntimeError, "errType=4, errCode=-1"):
            sender.call_cgi(6673, "/cgi-bin/micromsg-bin/transfer/h5exttransfer", b"\x02")
        with self.assertRaises(TimeoutError):
            sender.call_cgi(7777, "/cgi-bin/micromsg-bin/slow", b"\x03", timeout=0.05)
        self.assertEqual(sender._cgi_waiters, {})
        t0 = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "not submitted: result=-1"):
            sender.call_cgi(8888, "/cgi-bin/micromsg-bin/rejected", b"\x05", timeout=5.0)
        self.assertLess(time.monotonic() - t0, 1.0)  # fails at once, not after the timeout
        self.assertEqual(sender._cgi_waiters, {})
        with self.assertRaises(NotReady):
            sender.call_cgi(9999, "/cgi-bin/micromsg-bin/detach", b"\x04")

    def test_download_video_success_refused_and_size_limit(self):
        sender = NativeSender()
        mp4 = b"\x00\x00\x00\x20ftypisom" + b"\x22" * 512

        with tempfile.TemporaryDirectory() as d:
            def fake_dl(me, url, key, ftype, out_path):
                self.assertEqual(ftype, 4)
                if key == "0" * 32:
                    return {"fileId": "f", "result": (1 << 32) - 20003}
                with open(out_path, "wb") as f:
                    f.write(mp4)
                return {"fileId": "f", "result": 0}

            sender.script = SimpleNamespace(exports_sync=SimpleNamespace(download=fake_dl))
            sender.pid = 123

            with patch("wxbot.transport.local.sender.WECHAT_TMP", channels.os.path.join(d) and __import__("pathlib").Path(d)):
                got = sender.download_video("wxid_me", "a" * 40, "b" * 32, expected_size=len(mp4), timeout=5.0)
                self.assertEqual(got, mp4)
                self.assertEqual(os.listdir(d), [])  # temp file cleaned up

                with self.assertRaises(Refused):
                    sender.download_video("wxid_me", "a" * 40, "0" * 32, expected_size=len(mp4), timeout=5.0)

                with self.assertRaises(runtime.TooBig):
                    sender.download_video("wxid_me", "a" * 40, "b" * 32, expected_size=9999, max_bytes=100)


class TestUserChatVideos(unittest.TestCase):
    def setUp(self):
        runtime.MEDIA.clear()
        keyed = patch.object(channels, "missing_key", return_value=False)  # not the real secrets file
        keyed.start()
        self.addCleanup(keyed.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stop_file = os.path.join(tmp.name, "STOP")

    def test_source_video_parse_and_understand(self):
        src = object.__new__(Source)
        src.acc = "/tmp/fake_acc/"
        src.me = "wxid_bot"
        src.cfg = {"group": {"names": []}}
        src.contacts = SimpleNamespace(by_user={}, name=lambda u: u)
        src.mode = {"g@chatroom": "mention"}
        packed = b"\x08\x05B aaaabbbbccccddddeeeeffff00001111X\x00"
        ev = src.build("g@chatroom", {1: "u1"}, (283, 999, 43, 1, 1795512667, VIDEO_XML, 0, packed, "", 0))
        self.assertEqual(ev["type"], "video")
        v = ev["video"]
        self.assertEqual(v["file_id"], "aaaabbbbccccddddeeeeffff00001111")
        self.assertEqual(v["duration"], 12)
        self.assertEqual(v["length"], 2522313)
        self.assertEqual(v["aes_key"], "0123456789abcdef0123456789abcdef")
        self.assertTrue(v["local_path"].endswith("/aaaabbbbccccddddeeeeffff00001111.mp4"))

        self.assertEqual(understand(ev, None), ("[视频（12秒）]", None))
        self.assertEqual(understand({"type": "video"}, None), ("[视频]", None))

    def test_download_chat_video_local_cdn_retry_and_limits(self):
        mp4 = b"\x00\x00\x00\x1cftypisom" + b"\x33" * 1024
        with tempfile.TemporaryDirectory() as d:
            # 1. Local file already exists: no CDN call
            local_mp4 = os.path.join(d, "abc.mp4")
            with open(local_mp4, "wb") as f:
                f.write(mp4)
            out1 = os.path.join(d, "out1.mp4")
            sender = MagicMock()
            info = channels_cdn.download_chat_video(sender, {"local_path": local_mp4, "duration": 10}, out1, {})
            self.assertEqual(info["origin"], "local")
            sender.download_video.assert_not_called()

            # 2. Missing locally -> CDN download with Refused retry
            out2 = os.path.join(d, "out2.mp4")
            calls = [0]

            def fake_dl(*a, **kw):
                calls[0] += 1
                if calls[0] == 1:
                    raise Refused("-20003")
                return mp4

            sender.download_video.side_effect = fake_dl
            video = {"me": "wxid_bot", "local_path": os.path.join(d, "missing", "x.mp4"),
                     "cdn_url": "a" * 40, "aes_key": "b" * 32, "length": len(mp4), "duration": 12}
            with patch("wxbot.transport.local.channels_cdn.time.sleep", lambda _: None):
                info2 = channels_cdn.download_chat_video(sender, video, out2, {})
            self.assertEqual(info2["origin"], "cdn")
            self.assertEqual(calls[0], 2)
            with open(out2, "rb") as f:
                self.assertEqual(f.read(), mp4)

            # 3. Duration and max_bytes limits reject early
            with self.assertRaises(runtime.TooLong):
                channels_cdn.download_chat_video(sender, {**video, "duration": 500}, out2, {"channels": {"max_duration_seconds": 300}})
            with self.assertRaisesRegex(runtime.TooBig, "100 MB，超过下载上限 1 KB"):
                channels_cdn.download_chat_video(sender, {**video, "length": 100_000_000}, out2, {"channels": {"max_bytes": 1000}})

    def test_describe_video_dedups_and_respects_toggle(self):
        video = {"me": "wxid_bot", "cdn_url": "a" * 40, "aes_key": "b" * 32, "md5": "m1", "duration": 12}
        self.assertIsNone(channels.describe_video(MagicMock(), "c1", 1, video, {"channels": {"chat_videos": False}}, lambda *a: None))
        self.assertIsNone(channels.describe_video(None, "c1", 1, video, {}, lambda *a: None))  # the transport can't

        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                mid1 = st.add("c1", "user", "[视频（12秒）]", at=1.0)
                st.add_memory_raw(mid1, "c1", 1.0, "user", "[视频（12秒）]")
                mid2 = st.add("c2", "user", "[视频（12秒）]", at=2.0)
                mp4 = os.path.join(d, "v.mp4")
                with patch.object(runtime, "media_path", return_value=mp4), \
                     patch.object(channels, "summarize_video", return_value="小朋友在客厅骑平衡车。") as sm:
                    dl = MagicMock(return_value={"path": mp4, "size": 2048, "duration": 12, "origin": "cdn"})
                    e1 = channels.describe_video(dl, "c1", 1, video, {}, lambda s, _p: st.append_text(mid1, f"\n简介：{s}"))
                    self.assertTrue(e1.wait(5))
                    e2 = channels.describe_video(dl, "c2", 2, video, {}, lambda s, _p: st.append_text(mid2, f"\n简介：{s}"))
                    self.assertTrue(e2.wait(5))
                dl.assert_called_once()
                sm.assert_called_once()
                want = "[视频（12秒）]\n简介：小朋友在客厅骑平衡车。"
                self.assertEqual(st.history("c1", 0)[0]["text"], want)
                self.assertEqual(st.history("c2", 0)[0]["text"], want)
                self.assertEqual(st.db.execute("select text from memory_raw_docs where msg_id = ?", (mid1,)).fetchone()[0], want)
            finally:
                st.db.close()

    def test_pipeline_user_video_1to1_group_auto_and_off_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                sent = []
                cfg = {
                    "reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600,
                              "max_per_minute": 6, "stop_file": self.stop_file},
                    "group": {"auto": True, "names": ["小助"], "wait_seconds": 0.08, "judge_context": 30},
                    "summary": {"auto": False},
                    "llm": {"system_prompt": "sys"},
                    "channels": {"enabled": True, "chat_videos": True, "wait_seconds": 5},
                }
                sender = fake_transport(send_text=lambda to, text: (
                    sent.append((to, text)) or {"client_msg_id": len(sent), "task_id": len(sent), "detail": "ok"}
                ))
                pipe = Pipeline(cfg, st, sender, dry_run=False)
                now = int(time.time())
                video = {"me": "wxid_bot", "cdn_url": "a" * 40, "aes_key": "b" * 32, "md5": "m2", "duration": 12}

                # 关闭 chat: never triggers describe_video
                ev_off = {"chat": "wxid_off", "local_id": 1, "time": now, "type": "video", "video": video,
                          "is_group": False, "sender": "wxid_off", "sender_name": "关", "reply": "never", "is_self": False}
                with patch("wxbot.pipeline.channels.describe_video") as dv:
                    pipe._ingest("wxid_off", ev_off)
                    dv.assert_not_called()

                # 1:1 开启 chat: waits on video summary and passes 简介 to prompts.reply
                def fake_dv(sender, chat, lid, v, cfg, on_summary, **kw):
                    ev = threading.Event()
                    def work():
                        time.sleep(0.1)
                        on_summary("小猫在沙发上打呼噜。", "/tmp/cat.mp4")
                        ev.set()
                    threading.Thread(target=work, daemon=True).start()
                    return ev

                seen_hist = []
                ev_on = {"chat": "wxid_u", "local_id": 2, "time": now, "type": "video", "video": video,
                         "is_group": False, "sender": "wxid_u", "sender_name": "友", "reply": "always", "is_self": False}
                with patch("wxbot.pipeline.channels.describe_video", side_effect=fake_dv), \
                     patch("wxbot.pipeline.prompts.reply", side_effect=lambda c, h, **kw: (seen_hist.append(h) or "好可爱的小猫")):
                    pipe.on_message(ev_on)
                    end = time.time() + 3.0
                    while not sent and time.time() < end:
                        time.sleep(0.03)
                self.assertEqual(sent, [("wxid_u", "好可爱的小猫")])
                self.assertIn("简介：小猫在沙发上打呼噜。", seen_hist[0][-1]["text"])

                # Group 开启 auto: waits on video summary, then judge sees 简介 and becomes eligible
                judged = []
                ev_grp = {"chat": "g@chatroom", "local_id": 3, "time": now, "type": "video", "video": video,
                          "is_group": True, "sender": "u1", "sender_name": "张三", "reply": "mention", "is_self": False}
                verdict = {"api": "decisions", "to": "group", "kind": "share", "rule": "share", "reply": True, "reason": "share"}
                with patch("wxbot.pipeline.channels.describe_video", side_effect=fake_dv), \
                     patch("wxbot.pipeline.prompts.judge", side_effect=lambda l, g, tr, *a, **kw: (judged.append(tr) or verdict)), \
                     patch.object(pipe, "_record"), \
                     patch("wxbot.pipeline.prompts.reply", return_value="小猫睡得真香"):
                    pipe.on_message(ev_grp)
                    end = time.time() + 3.0
                    while len(sent) < 2 and time.time() < end:
                        time.sleep(0.03)
                self.assertEqual(len(judged), 1)
                self.assertIn("简介：小猫在沙发上打呼噜。", judged[0])
                self.assertEqual(sent[-1], ("g@chatroom", "小猫睡得真香"))

                # Group video where download failed: stays ineligible, judge is NOT called
                def fake_fail(*a, **kw):
                    ev = threading.Event()
                    ev.set()
                    return ev

                ev_fail = {"chat": "g2@chatroom", "local_id": 4, "time": now, "type": "video", "video": video,
                           "is_group": True, "sender": "u1", "sender_name": "甲", "reply": "mention", "is_self": False}
                with patch("wxbot.pipeline.channels.describe_video", side_effect=fake_fail), \
                     patch("wxbot.pipeline.prompts.judge") as jm:
                    pipe._ingest("g2@chatroom", ev_fail)
                    pipe._respond("g2@chatroom", [ev_fail])
                    jm.assert_not_called()
            finally:
                st.db.close()


class TestWebVideoView(unittest.TestCase):
    def test_media_endpoint_serves_mp4_with_range_and_rejects_bad_paths(self):
        from panel import server

        def call(path, headers=None):
            code, body, hdrs = panel_request(server.Handler, "GET", path, headers=headers)
            return code, hdrs, body

        with tempfile.TemporaryDirectory() as d:
            mdir = os.path.join(d, "media")
            os.makedirs(mdir)
            mp4 = b"\x00\x00\x00\x1cftypisom0123456789"
            with open(os.path.join(mdir, "109_ch.mp4"), "wb") as f:
                f.write(mp4)
            with open(os.path.join(mdir, "tmp.mp4.part"), "wb") as f:
                f.write(b"partial")
            with patch.object(server, "DATA", d):
                code, hdrs, body = call("/media/109_ch.mp4")
                self.assertEqual((code, hdrs["Content-Type"], hdrs["Accept-Ranges"], body),
                                 (200, "video/mp4", "bytes", mp4))
                code, hdrs, body = call("/media/109_ch.mp4", {"Range": "bytes=0-7"})
                self.assertEqual((code, hdrs["Content-Range"], body),
                                 (206, f"bytes 0-7/{len(mp4)}", mp4[:8]))
                code, hdrs, body = call("/media/109_ch.mp4", {"Range": "bytes=-4"})
                self.assertEqual((code, body), (206, mp4[-4:]))
                code, _, _ = call("/media/109_ch.mp4", {"Range": "bytes=9999-"})
                self.assertEqual(code, 416)
                self.assertEqual(call("/media/tmp.mp4.part")[0], 404)
                self.assertEqual(call("/media/../bot.db")[0], 404)

    def test_chat_view_renders_finder_and_user_videos_with_briefs(self):
        from panel import chat_view

        chat = "12345678901@chatroom"
        with tempfile.TemporaryDirectory() as d:
            mdir = os.path.join(d, "media")
            os.makedirs(mdir)
            with patch.object(runtime, "DATA", d):
                ch_mp4 = runtime.media_path(chat, 109, "ch", "15061099739276512496")
            vid_mp4 = os.path.join(mdir, "shared_cached_vid.mp4")
            for p in (ch_mp4, vid_mp4):
                with open(p, "wb") as f:
                    f.write(b"\x00\x00\x00\x1cftypisom")

            st = Store(os.path.join(d, "bot.db"))
            try:
                m1 = st.add(chat, "user", "甲：[视频号（湖州发布，41秒）] 纳米海绵", at=100, local_id=109, type="app")
                st.append_text(m1, "\n简介：提醒停用纳米海绵。")
                m2 = st.add(chat, "user", "甲：[视频（12秒）]", at=110, local_id=283, type="video")
                st.append_text(m2, "\n简介：老奶奶在厨房炒小鱼。", video_path=vid_mp4)
            finally:
                st.db.close()

            with open(os.path.join(d, "messages.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "chat": chat, "chat_name": "测试群", "is_group": True, "sender": "u1", "sender_name": "甲",
                    "is_self": False, "time": 100, "type": "app", "app_type": 51, "local_id": 109, "reply": "mention",
                    "title": "当前微信版本不支持展示该内容",
                    "finder": {"object_id": "15061099739276512496", "biz_nickname": "湖州发布",
                               "desc": "别用纳米海绵", "duration": 41},
                }, ensure_ascii=False) + "\n")
                f.write(json.dumps({
                    "chat": chat, "chat_name": "测试群", "is_group": True, "sender": "u1", "sender_name": "甲",
                    "is_self": False, "time": 110, "type": "video", "local_id": 283, "reply": "mention",
                    "xml": VIDEO_XML,  # tests historical row without ev["video"] too
                }, ensure_ascii=False) + "\n")
                f.write(json.dumps({
                    "chat": chat, "chat_name": "测试群", "is_group": True, "sender": "u1", "sender_name": "甲",
                    "is_self": False, "time": 120, "type": "app", "app_type": 51, "local_id": 110, "reply": "mention",
                    "title": "当前微信版本不支持展示该内容",
                }, ensure_ascii=False) + "\n")

            with patch.object(chat_view, "DATA", d), \
                 patch.object(chat_view, "VOICE_STT", os.path.join(d, "voice_stt.jsonl")), \
                 patch.object(chat_view, "load_config", lambda: {"reply": {}, "group": {}}):
                res = chat_view.chat(chat)

            msgs = [i for i in res["items"] if i["kind"] == "msg"]
            self.assertEqual(msgs[0]["finder"], {"author": "湖州发布", "desc": "别用纳米海绵", "duration": 41})
            self.assertEqual(msgs[0]["video"], os.path.basename(ch_mp4))
            self.assertEqual(msgs[0]["briefs"], ["提醒停用纳米海绵。"])
            self.assertEqual(msgs[1]["duration"], 12)
            self.assertEqual(msgs[1]["text"], "[视频（12秒）]")
            self.assertEqual(msgs[1]["video"], "shared_cached_vid.mp4")
            self.assertEqual(msgs[1]["briefs"], ["老奶奶在厨房炒小鱼。"])
            # Historical app_type=51 without finder metadata no longer shows WeChat's unsupported placeholder
            self.assertEqual(msgs[2]["finder"], {"author": "", "desc": "", "duration": 0})
            self.assertEqual(msgs[2]["text"], "[视频号]")
            self.assertEqual(chat_view._preview({"type": "app", "app_type": 51, "finder": {"object_id": "1", "biz_nickname": "湖州发布", "desc": "测试"}}), "[视频号] 湖州发布：测试")


class TestReviewFixes(unittest.TestCase):
    def setUp(self):
        keyed = patch.object(channels, "missing_key", return_value=False)  # not the real secrets file
        keyed.start()
        self.addCleanup(keyed.stop)

    def test_cgi_done_does_not_take_sender_lock(self):
        # cgi_done arrives on Frida's message thread, which also delivers the RPC replies a self.lock holder
        # waits for: it must complete while another thread holds self.lock
        sender = NativeSender()
        done, slot = threading.Event(), []
        sender._cgi_waiters[7] = (done, slot)
        with sender.lock:
            t = threading.Thread(target=sender._on_message, args=(
                {"type": "send", "payload": {"type": "cgi_done", "id": 7, "errType": 0, "errCode": 0}}, b"x"))
            t.start()
            t.join(1.0)
            self.assertFalse(t.is_alive())
        self.assertTrue(done.is_set())
        self.assertEqual(slot, [("ok", 0, 0, b"x")])

    def test_claim_does_not_take_over_busy_worker(self):
        cache = runtime.Cache()
        key = "review:busy"
        busy = cache.inflight[key] = threading.Event()
        self.assertEqual(cache.claim(key, 3600, 0.02), (None, None))  # still busy after the wait: give up
        self.assertIs(cache.inflight[key], busy)  # the running worker keeps its slot
        mine, _ = cache.claim(key, 3600, 0.02, take_over=True)  # a page fetch takes over instead
        self.assertIsNot(mine, busy)
        cache.finish(key, mine, {"summary": "简介", "path": "/p.mp4"})
        self.assertNotIn(key, cache.inflight)
        self.assertEqual(cache.claim(key, 3600, 0.02), (None, {"summary": "简介", "path": "/p.mp4"}))
        self.assertEqual(cache.claim(key, 0, 0.02)[1], None)  # expired: computed again

    def test_empty_summary_is_not_cached(self):
        finder = {"object_id": "777", "nonce_id": "n777", "duration": 10, "media_type": 4}
        got = []
        try:
            dl = MagicMock(return_value={"path": "/x/777.mp4", "size": 1024, "duration": 10, "media_type": 4})
            with patch.object(runtime, "media_path", return_value="/x/777.mp4"), \
                 patch.object(channels, "summarize", side_effect=["", "第二次有了。"]) as sm:
                self.assertTrue(channels.describe(dl, "c1", 1, finder, {}, lambda *a: got.append(a)).wait(5))
                self.assertNotIn("777", runtime.MEDIA.data)
                self.assertTrue(channels.describe(dl, "c2", 2, finder, {}, lambda *a: got.append(a)).wait(5))
            self.assertEqual(dl.call_count, 2)
            self.assertEqual(sm.call_count, 2)
            self.assertEqual(got, [("第二次有了。", "/x/777.mp4")])
        finally:
            runtime.MEDIA.clear()

    def test_video_file_id_prefers_tagged_field(self):
        src = Source.__new__(Source)
        src.acc, src.me = "/acc/", "wxid_me"
        packed = b"\x12\x20" + b"f" * 32 + bytes.fromhex("0805100222224220") + b"33334444555566667777888899990000"
        info = src.video(1_763_000_000, packed, "<msg/>")["video"]
        self.assertEqual(info["file_id"], "33334444555566667777888899990000")


if __name__ == "__main__":
    unittest.main()
