"""Unit tests for Bilibili (哔哩哔哩) video subtitle extraction, long-video no-download rule,
short-video Doubao fallback, columns/opus parsing, WeChat Mini Program cards, cookie scoping,
QR login, and automatic cookie refresh."""
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fake_http import StreamResponse
from helpers import MP4_BYTES, isolate_keys, temp_store

from ai import keys
from panel.api import sources
from wxbot.app.understand import understand
from wxbot.features import links
from wxbot.infra import net, runtime
from wxbot.media import videos
from wxbot.readers import bili
from wxbot.transport.local.source import Source

VIEW_LONG_NO_EMBED_SUBS = {
    "code": 0,
    "data": {
        "bvid": "BV1TestLong01",
        "aid": 123456789,
        "cid": 987654321,
        "title": "深度拆解分布式一致性协议",
        "desc": "一期 40 分钟系统设计讲解。",
        "pubdate": 1795574692,
        "duration": 2400,
        "owner": {"name": "技术大叔"},
        "pages": [
            {"cid": 987654321, "page": 1, "part": "上篇：Raft 基础", "duration": 1200},
            {"cid": 987654322, "page": 2, "part": "下篇：日志复制", "duration": 1200},
        ],
        "subtitle": {"list": [{"lan": "zh-CN", "subtitle_url": ""}]},  # empty URL -> must fall back to player/wbi/v2
    },
}

PLAYER_WITH_SUBS = {
    "code": 0,
    "data": {
        "need_login_subtitle": False,
        "subtitle": {
            "subtitles": [
                {"lan": "en-US", "subtitle_url": "//i0.hdslb.com/bfs/subtitle/en.json"},
                {"lan": "ai-zh", "subtitle_url": "//i0.hdslb.com/bfs/subtitle/ai_zh.json"},
                {"lan": "zh-Hans", "subtitle_url": "//i0.hdslb.com/bfs/subtitle/human_zh.json"},
            ]
        },
    },
}

BCC_JSON = {
    "body": [
        {"from": 1.2, "to": 4.0, "content": "大家好，今天我们讲 Raft 共识算法。"},
        {"from": 65.8, "to": 70.0, "content": "核心包含领导者选举和日志复制两部分。"},
        {"from": 3661.0, "to": 3665.0, "content": "最后总结一下工程落地注意点。"},
    ]
}

OPUS_DETAIL_RESP = {
    "code": 0,
    "data": {
        "item": {
            "id_str": "1265361021143351318",
            "modules": [
                {"module_type": "MODULE_TYPE_TITLE", "module_title": {"text": "Agent 系统架构笔记"}},
                {"module_type": "MODULE_TYPE_AUTHOR", "module_author": {"name": "工程团队", "pub_ts": "1793453221"}},
                {
                    "module_type": "MODULE_TYPE_CONTENT",
                    "module_content": {
                        "paragraphs": [
                            {"para_type": 1, "text": {"nodes": [{"type": "TEXT_NODE_TYPE_WORD", "word": {"words": "第一段介绍多任务协作。"}}]}},
                            {"para_type": 2, "pic": {"pics": [{"url": "http://i0.hdslb.com/bfs/opus/a.png"}]}},
                            {"para_type": 1, "list": {"items": [{"nodes": [{"word": {"words": "要点一：隔离状态"}}]}]}},
                        ]
                    },
                },
            ],
        }
    },
}


class TestBiliParsingAndSubtitles(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.MEDIA.clear()
        bili._buvid_cache = (time.time(), "buvid3_test", "buvid4_test")
        bili._wbi_cache = (time.time(), "7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45")

    def test_url_parsing_and_host_detection(self):
        self.assertTrue(bili.is_bili_url("https://www.bilibili.com/video/BV1ocq8Y5Eds?p=2"))
        self.assertTrue(bili.is_bili_url("https://b23.tv/abc123"))
        self.assertTrue(bili.is_bili_url("https://t.bilibili.com/933099353259638816"))
        self.assertFalse(bili.is_bili_url("https://evilbilibili.com/video/BV1xx"))

        self.assertEqual(
            bili.parse_url("https://m.bilibili.com/video/bv1ocq8Y5Eds?p=3&share_source=weixin"),
            {"kind": "video", "bvid": "BV1ocq8Y5Eds", "aid": "", "part": 3},
        )
        self.assertEqual(
            bili.parse_url("https://www.bilibili.com/video/av170001"),
            {"kind": "video", "bvid": "", "aid": "170001", "part": 1},
        )
        self.assertEqual(
            bili.parse_url("https://www.bilibili.com/read/cv53698541"),
            {"kind": "article", "cv_id": "53698541"},
        )
        self.assertEqual(
            bili.parse_url("https://www.bilibili.com/read/mobile?id=1000"),
            {"kind": "article", "cv_id": "1000"},
        )
        self.assertEqual(
            bili.parse_url("https://www.bilibili.com/opus/1265361021143351318"),
            {"kind": "opus", "opus_id": "1265361021143351318"},
        )
        self.assertEqual(
            bili.parse_url("https://t.bilibili.com/1265361021143351318"),
            {"kind": "opus", "opus_id": "1265361021143351318"},
        )
        self.assertEqual(bili.parse_url("https://live.bilibili.com/12345"), {"kind": "live"})

    def test_wbi_sign_and_subtitle_priority_and_formatting(self):
        signed = bili.wbi_sign(
            {"aid": 123, "cid": 456},
            "7cd084941338484aae1ad9425b84077c",
            "4932caff0ff746eab6f01bf08b70ac45",
            wts=1702204169,
        )
        self.assertEqual(signed["wts"], "1702204169")
        self.assertEqual(len(signed["w_rid"]), 32)

        # Priority: human zh > ai-zh > other
        t1 = bili.pick_subtitle_track([
            {"lan": "en-US", "subtitle_url": "//cdn/en.json"},
            {"lan": "ai-zh", "subtitle_url": "//cdn/ai.json"},
            {"lan": "zh-CN", "subtitle_url": ""},  # empty URL ignored
        ])
        self.assertEqual(t1["lan"], "ai-zh")
        t2 = bili.pick_subtitle_track([
            {"lan": "ai-zh", "subtitle_url": "//cdn/ai.json"},
            {"lan": "zh-Hans", "subtitle_url": "//cdn/zh.json"},
        ])
        self.assertEqual(t2["lan"], "zh-Hans")
        self.assertEqual(
            bili.format_bcc_subtitles(BCC_JSON),
            "[00:01] 大家好，今天我们讲 Raft 共识算法。\n"
            "[01:05] 核心包含领导者选举和日志复制两部分。\n"
            "[1:01:01] 最后总结一下工程落地注意点。",
        )

    def test_long_video_with_subtitles_extracts_and_never_downloads(self):
        calls = []

        def fake_json(url, **kw):
            calls.append((url, kw.get("cookie_header", ""), kw.get("cookie_hosts", ())))
            if "/x/web-interface/view" in url:
                return url, VIEW_LONG_NO_EMBED_SUBS
            if "/x/player/wbi/v2" in url:
                self.assertIn("cid=987654322", url)  # part 2 cid!
                self.assertIn("w_rid=", url)
                return url, PLAYER_WITH_SUBS
            if "human_zh.json" in url:
                # CDN request must NEVER send Bilibili cookies
                self.assertEqual(kw.get("cookie_header", ""), "")
                return url, BCC_JSON
            raise AssertionError(f"unexpected URL: {url}")

        url = "https://b23.tv/short123"
        got = []
        with patch.object(net, "resolve_url", return_value="https://www.bilibili.com/video/BV1TestLong01?p=2"), \
             patch.object(net, "request_json", side_effect=fake_json), \
             patch.object(bili.keys, "get", return_value="SESSDATA=secret_sess"), \
             patch.object(bili, "download_short_video") as dl_mock, \
             patch("wxbot.infra.llm.complete", return_value="讲解 Raft 共识算法的领导者选举、日志复制与落地要点。"):
            done = links.describe([url], {}, {}, lambda u, text, **k: got.append((u, text)))
            self.assertIsNotNone(done)
            self.assertTrue(done.wait(5))

        dl_mock.assert_not_called()
        self.assertEqual(got, [(url, "讲解 Raft 共识算法的领导者选举、日志复制与落地要点。")])
        # Verify SESSDATA was sent to bilibili.com API, scoped to BILI_COOKIE_HOSTS
        self.assertIn("SESSDATA=secret_sess", calls[1][1])
        self.assertEqual(calls[1][2], bili.BILI_COOKIE_HOSTS)

        _, read = links.tool([url], {})
        out = read(url)
        self.assertEqual(out["source"], "哔哩哔哩：技术大叔")
        self.assertIn("P2：下篇：日志复制", out["title"])
        self.assertEqual(out["subtitle_lan"], "zh-Hans")
        self.assertEqual(out["video_duration"], 1200)
        self.assertIn("Raft 共识算法", out["text"])
        self.assertNotIn("bili", out)
        self.assertNotIn("full_transcript", out)

    def test_long_video_without_subtitles_does_nothing_and_never_downloads(self):
        """Strict requirement: bilibili长视频别下载，抽取字幕，没字幕的就啥也别干。"""
        no_subs_player = {"code": 0, "data": {"need_login_subtitle": True, "subtitle": {"subtitles": []}}}

        def fake_json(url, **kw):
            if "/x/web-interface/view" in url:
                return url, VIEW_LONG_NO_EMBED_SUBS
            if "/x/player/wbi/v2" in url:
                return url, no_subs_player
            raise AssertionError(f"unexpected URL (must not call playurl!): {url}")

        url = "https://www.bilibili.com/video/BV1TestLong01"
        got = []
        # Even if [video] max_duration_seconds is 0 (unlimited), Bilibili long videos must NEVER download
        cfg = {"video": {"enabled": True, "max_duration_seconds": 0}, "links": {"bili": {"short_video": True}}}
        with patch.object(net, "request_json", side_effect=fake_json), \
             patch.object(bili.keys, "get", side_effect=lambda k: "video-key" if k in ("ark_api_key", "openrouter_api_key") else ""), \
             patch.object(bili, "download_short_video") as dl_mock, \
             patch.object(links, "summarize") as sm_mock:
            done = links.describe([url], {}, cfg, lambda *a, **k: got.append(a))
            self.assertIsNotNone(done)
            self.assertTrue(done.wait(5))

        dl_mock.assert_not_called()
        sm_mock.assert_not_called()
        self.assertEqual(got, [])

        # Direct call to download_short_video also refuses long videos
        with self.assertRaisesRegex(RuntimeError, "never downloaded"):
            bili.download_short_video({"bvid": "BV1TestLong01", "cid": 987654321, "duration": 1200}, "/tmp/x.mp4", cfg)

        # read_link reports missing subtitles cleanly without hallucinating
        _, read = links.tool([url], cfg)
        out = read(url)
        self.assertEqual(out["text"], "")
        self.assertIn("没有公开字幕", out["partial"])
        self.assertIn("未下载视频", out["partial"])

    def test_short_video_without_subtitles_falls_back_to_doubao(self):
        short_view = {
            "code": 0,
            "data": {
                "bvid": "BV1Short001", "aid": 111, "cid": 222,
                "title": "一分钟演示咖啡拉花", "desc": "日常练习",
                "pubdate": 1795574692, "duration": 55,
                "owner": {"name": "咖啡师"},
                "pages": [{"cid": 222, "page": 1, "part": "P1", "duration": 55}],
                "subtitle": {"list": []},
            },
        }
        no_subs = {"code": 0, "data": {"need_login_subtitle": False, "subtitle": {"subtitles": []}}}
        playurl_resp = {"code": 0, "data": {"durl": [{"size": 1040, "url": "https://upos.bilivideo.com/short.mp4"}]}}

        def fake_json(url, **kw):
            if "/x/web-interface/view" in url:
                return url, short_view
            if "/x/player/wbi/v2" in url:
                return url, no_subs
            if "/x/player/playurl" in url:
                return url, playurl_resp
            raise AssertionError(url)

        url = "https://www.bilibili.com/video/BV1Short001"
        got = []
        with tempfile.TemporaryDirectory() as d:
            mp4 = os.path.join(d, "bili_short.mp4")
            with patch.object(net, "request_json", side_effect=fake_json), \
                 patch.object(bili.keys, "get", side_effect=lambda k: "video-key" if k in ("ark_api_key", "openrouter_api_key") else ""), \
                 patch.object(runtime, "media_path", return_value=mp4), \
                 patch.object(net, "get_bytes", return_value=(MP4_BYTES, "video/mp4")) as gb, \
                 patch.object(videos, "summarize_video", return_value="咖啡师用奶泡拉出一颗心形图案。"):
                done = links.describe(
                    [url], {}, {},
                    lambda u, text, video_path=None: got.append((u, text, video_path)),
                    chat="wxid_u", local_id=8,
                )
                self.assertTrue(done.wait(5))
            self.assertEqual(got, [(url, "咖啡师用奶泡拉出一颗心形图案。", mp4)])
            self.assertEqual(gb.call_args.kwargs["headers"]["Referer"], "https://www.bilibili.com/")
            _, read = links.tool([url], {})
            out = read(url)
            self.assertEqual(out["video_summary"], "咖啡师用奶泡拉出一颗心形图案。")

    def test_bilibili_column_and_opus_article_extraction(self):
        url = "https://www.bilibili.com/read/cv53698541"
        with patch.object(net, "resolve_url", return_value="https://m.bilibili.com/opus/1265361021143351318"), \
             patch.object(net, "request_json", return_value=("", OPUS_DETAIL_RESP)):
            res = links.fetch(url)
        self.assertEqual(res["title"], "Agent 系统架构笔记")
        self.assertEqual(res["source"], "哔哩哔哩：工程团队")
        self.assertIn("第一段介绍多任务协作。", res["text"])
        self.assertIn("• 要点一：隔离状态", res["text"])

    def test_wechat_miniprogram_and_appinfo_card_parsing(self):
        src = object.__new__(Source)
        # Bilibili Mini Program card (app_type=33) with waerrpage placeholder <url>
        xml_mp = """<msg><appmsg>
            <title>深度拆解分布式一致性协议</title>
            <des>哔哩哔哩</des>
            <type>33</type>
            <url>https://mp.weixin.qq.com/mp/waerrpage?appid=wx7564fd5313d24844</url>
            <sourcedisplayname>哔哩哔哩</sourcedisplayname>
            <weappinfo>
                <appid>wx7564fd5313d24844</appid>
                <pagepath>pages/video/video.html?bvid=BV1TestLong01&amp;p=2</pagepath>
            </weappinfo>
        </appmsg></msg>"""
        ev = src.appmsg(xml_mp, 33)
        self.assertEqual(ev["url"], "https://www.bilibili.com/video/BV1TestLong01?p=2")
        self.assertEqual(ev["source_name"], "哔哩哔哩")
        line, _ = understand({**ev, "type": "app"}, None)
        self.assertEqual(line, "[链接] 深度拆解分布式一致性协议 — 哔哩哔哩（哔哩哔哩） https://www.bilibili.com/video/BV1TestLong01?p=2")

        # Unknown Mini Program with waerrpage stays [链接/文件] and unreadable
        xml_other_mp = """<msg><appmsg><title>某小程序</title><type>33</type>
            <url>https://mp.weixin.qq.com/mp/waerrpage?appid=wx000</url>
            <weappinfo><appid>wx000</appid><pagepath>pages/index/index</pagepath></weappinfo>
        </appmsg></msg>"""
        ev2 = src.appmsg(xml_other_mp, 33)
        self.assertFalse(net.readable(ev2["url"]))
        self.assertTrue(understand({**ev2, "type": "app"}, None)[0].startswith("[链接/文件]"))

        # Standard app_type=5 card with <appinfo><appname> instead of <sourcedisplayname>
        xml_card = """<msg><appmsg><title>视频标题</title><des>简介</des><type>5</type>
            <url>https://b23.tv/abc</url></appmsg>
            <appinfo><appname>哔哩哔哩</appname></appinfo></msg>"""
        ev3 = src.appmsg(xml_card, 5)
        self.assertEqual(ev3["source_name"], "哔哩哔哩")


class TestBiliReviewFixes(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        bili._buvid_cache = (time.time(), "buvid3_test", "buvid4_test")
        bili._wbi_cache = (time.time(), "7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45")
        bili._failed_at.update(spi=0.0, nav=0.0)

    def test_subtitle_download_failure_keeps_video_metadata(self):
        view = {"code": 0, "data": {
            "bvid": "BV1SubFail01", "aid": 5, "cid": 6, "title": "字幕下载失败的视频", "desc": "简介文字",
            "duration": 900, "owner": {"name": "某UP"},
            "pages": [{"cid": 6, "page": 1, "part": "P1", "duration": 900}],
            "subtitle": {"list": [{"lan": "ai-zh", "subtitle_url": "//aisubtitle.hdslb.com/x.json"}]},
        }}

        def fake_json(url, **kw):
            if "/x/web-interface/view" in url:
                return url, view
            if "aisubtitle.hdslb.com" in url:
                raise RuntimeError("HTTP 403")
            raise AssertionError(url)

        with patch.object(net, "request_json", side_effect=fake_json), \
             patch.object(bili.keys, "get", return_value=""):
            res = links.fetch("https://www.bilibili.com/video/BV1SubFail01")
        self.assertNotIn("error", res)
        self.assertEqual(res["title"], "字幕下载失败的视频")
        self.assertEqual(res["source"], "哔哩哔哩：某UP")
        self.assertFalse(res["bili"]["has_subtitles"])

    def test_spi_and_nav_failures_are_not_retried_every_fetch(self):
        bili._buvid_cache = (0.0, "", "")
        bili._wbi_cache = (0.0, "", "")
        calls = []

        def boom(url, **kw):
            calls.append(url)
            raise TimeoutError("slow")

        with patch.object(net, "request_json", side_effect=boom):
            self.assertEqual(bili._buvid_cookies(1.0), ("", ""))
            self.assertEqual(bili._buvid_cookies(1.0), ("", ""))
            self.assertEqual(bili._wbi_keys(1.0, ""), ("", ""))
            self.assertEqual(bili._wbi_keys(1.0, ""), ("", ""))
        self.assertEqual(len(calls), 2)  # one spi + one nav, the repeats are skipped

    def test_bili2233_short_links_resolve_to_the_bili_reader(self):
        self.assertTrue(bili.is_bili_url("https://bili2233.cn/abc"))
        with patch.object(net, "resolve_url", return_value="https://www.bilibili.com/video/BV1Short001") as rs, \
             patch.object(bili, "fetch", return_value={"url": "u", "title": "t", "source": "", "date": "",
                                                       "description": "", "text": "x"}) as bf:
            links.fetch("https://bili2233.cn/abc")
        rs.assert_called_once()
        self.assertEqual(bf.call_args.args[0], "https://www.bilibili.com/video/BV1Short001")


class TestBiliQrLoginAndRefresh(unittest.TestCase):
    OLD_COOKIE = (
        "SESSDATA=old_sess%2C123*abc; bili_jct=old_jct_111; "
        "DedeUserID=10086; DedeUserID__ckMd5=ckold111; sid=sidold1"
    )
    OLD_RT = "old_refresh_token_aaa"
    NEW_SET_COOKIES = [
        "SESSDATA=new_sess%2C456*xyz; Path=/; Domain=bilibili.com; Expires=Wed, 15 Nov 2027 07:34:10 GMT; HttpOnly; Secure",
        "bili_jct=new_jct_222; Path=/; Domain=bilibili.com; Expires=Wed, 15 Nov 2027 07:34:10 GMT",
        "DedeUserID=10086; Path=/; Domain=bilibili.com; Expires=Wed, 15 Nov 2027 07:34:10 GMT",
        "DedeUserID__ckMd5=cknew222; Path=/; Domain=bilibili.com; Expires=Wed, 15 Nov 2027 07:34:10 GMT",
        "sid=sidnew2; Path=/; Domain=bilibili.com; Expires=Wed, 15 Nov 2027 07:34:10 GMT",
    ]
    NEW_COOKIE = (
        "SESSDATA=new_sess%2C456*xyz; bili_jct=new_jct_222; "
        "DedeUserID=10086; DedeUserID__ckMd5=cknew222; sid=sidnew2"
    )
    NEW_RT = "new_refresh_token_bbb"

    def setUp(self):
        links._pages.clear()
        _, self.keys_file = isolate_keys(self, "BILIBILI_COOKIE", "BILIBILI_REFRESH_TOKEN")
        _, self.st = temp_store(self)
        runtime.set_store(self.st)
        self.addCleanup(runtime.set_store, None)
        bili.set_refresh_hook(None, None)
        self.addCleanup(bili.set_refresh_hook, None, None)

    def _seed_session(self):
        bili.save_session(self.OLD_COOKIE, self.OLD_RT)

    def _refresh_stream(self, *, info=None, correspond='<div id="1-name">csrf1</div>',
                        refresh=None, refresh_cookies=None, confirm=None, on_confirm=None, seen=None):
        info = info if info is not None else {"code": 0, "data": {"refresh": True, "timestamp": 1700000000123}}
        refresh = refresh if refresh is not None else {
            "code": 0, "data": {"status": 0, "message": "", "refresh_token": self.NEW_RT},
        }
        refresh_cookies = self.NEW_SET_COOKIES if refresh_cookies is None else refresh_cookies
        confirm = confirm if confirm is not None else {"code": 0, "message": "0", "ttl": 1}

        def stream(client, method, url, headers=None, data=None):
            if seen is not None:
                seen.append((method, url, dict(headers or {}), dict(data) if data else None))
            if "/cookie/info" in url:
                return StreamResponse(info, url=url)
            if "/correspond/1/" in url:
                return StreamResponse(correspond, url=url, ctype="text/html; charset=utf-8")
            if "/cookie/refresh" in url:
                return StreamResponse(refresh, url=url, set_cookies=refresh_cookies)
            if "/confirm/refresh" in url:
                if on_confirm:
                    on_confirm(method, url, headers, data)
                return StreamResponse(confirm, url=url)
            raise AssertionError(f"unexpected {method} {url}")

        return stream

    def test_cookie_assembly_from_set_cookie(self):
        hdrs = [
            "sid=sid_val; Path=/; Domain=bilibili.com",
            "DedeUserID__ckMd5=md5_val; Path=/",
            "SESSDATA=abc%2Cdef==*1; Path=/; Expires=Wed, 15 Nov 2027 07:34:10 GMT; HttpOnly; Secure",
            "bili_jct=jct_val; Path=/",
            "DedeUserID=424242; Path=/",
            "SESSDATA=deleted; Max-Age=0; Path=/",
            "empty_one=; Path=/",
            "extra_noise=ignore_me; Path=/",
        ]
        parsed = bili.cookies_from_set_cookie(hdrs)
        self.assertEqual(parsed["SESSDATA"], "abc%2Cdef==*1")
        self.assertNotIn("empty_one", parsed)
        self.assertEqual(
            bili.format_session_cookie(parsed),
            "SESSDATA=abc%2Cdef==*1; bili_jct=jct_val; DedeUserID=424242; DedeUserID__ckMd5=md5_val; sid=sid_val",
        )

    def test_qr_start_and_poll_states(self):
        gen_resp = {
            "code": 0, "message": "OK", "ttl": 1,
            "data": {
                "url": "https://account.bilibili.com/h5/account-h5/auth/scan-web?navhide=1&qrcode_key=0123456789abcdef0123456789abcdef&from=",
                "qrcode_key": "0123456789abcdef0123456789abcdef",
            },
        }
        with patch.object(net, "request_json", return_value=("", gen_resp)):
            out = bili.qr_start()
        self.assertEqual(out["token"], "0123456789abcdef0123456789abcdef")
        self.assertTrue(out["url"].startswith("https://account.bilibili.com/"))

        with patch.object(net, "request_json", return_value=("", {"code": -1, "message": "err"})), \
             self.assertRaises(RuntimeError):
            bili.qr_start()

        # Non-bilibili URL from a broken/tampered response is refused
        bad_url = {"code": 0, "data": {"url": "https://evil.example/scan", "qrcode_key": "0123456789abcdef0123456789abcdef"}}
        with patch.object(net, "request_json", return_value=("", bad_url)), self.assertRaises(RuntimeError):
            bili.qr_start()

        key = "0123456789abcdef0123456789abcdef"
        for code, want_state in ((86101, "waiting"), (86090, "scanned"), (86038, "expired")):
            payload = {"code": 0, "data": {"url": "", "refresh_token": "", "timestamp": 0, "code": code, "message": ""}}
            with patch.object(net, "request_json_cookies", return_value=("", payload, [])):
                r = bili.qr_poll(key)
            self.assertEqual(r["state"], want_state)
            self.assertEqual(keys.get("bilibili_cookie"), "")
            self.assertEqual(keys.get("bilibili_refresh_token"), "")

        # Success (code 0): saves full cookie + refresh_token atomically and never returns raw secrets
        ok_payload = {
            "code": 0,
            "data": {"url": "https://passport.biligame.com/crossDomain?x=1", "refresh_token": self.NEW_RT,
                     "timestamp": 1700000000000, "code": 0, "message": ""},
        }
        with patch.object(net, "request_json_cookies", return_value=("", ok_payload, self.NEW_SET_COOKIES)):
            r = bili.qr_poll(key)
        self.assertEqual(r["state"], "ok")
        self.assertNotIn("cookie", r)
        self.assertNotIn("refresh_token", r)
        self.assertNotIn("new_sess", repr(r))
        self.assertNotIn(self.NEW_RT, repr(r))
        self.assertEqual(keys.get("bilibili_cookie"), self.NEW_COOKIE)
        self.assertEqual(keys.get("bilibili_refresh_token"), self.NEW_RT)

        # Missing Set-Cookie or refresh_token raises without overwriting stored keys
        with patch.object(net, "request_json_cookies", return_value=("", ok_payload, [])), \
             self.assertRaisesRegex(RuntimeError, "Cookie"):
            bili.qr_poll(key)
        no_rt = {"code": 0, "data": {"code": 0, "refresh_token": ""}}
        with patch.object(net, "request_json_cookies", return_value=("", no_rt, self.NEW_SET_COOKIES)), \
             self.assertRaisesRegex(RuntimeError, "refresh_token"):
            bili.qr_poll(key)
        with self.assertRaises(ValueError):
            bili.qr_poll("bad key!")

    def test_correspond_path_encryption_shape_and_roundtrip(self):
        c1 = bili.correspond_path(1700000000123)
        c2 = bili.correspond_path(1700000000123)
        self.assertRegex(c1, r"^[0-9a-f]{256}$")
        self.assertRegex(c2, r"^[0-9a-f]{256}$")
        self.assertNotEqual(c1, c2)  # OAEP uses random seed

        # Round-trip against a generated RSA-1024 keypair proves exact plaintext + OAEP-SHA256-MGF1
        priv = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        pub_pem = priv.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        enc_hex = bili._encrypt_correspond(1700000000123, pub_pem)
        self.assertRegex(enc_hex, r"^[0-9a-f]{256}$")
        plain = priv.decrypt(
            bytes.fromhex(enc_hex),
            padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
        )
        self.assertEqual(plain, b"refresh_1700000000123")

    def test_refresh_sequence_happy_path_via_fake_transport(self):
        self._seed_session()
        runtime.record("bili", "bilibili_cookie 已失效：AI 字幕仍要求登录")
        seen = []

        def check_persisted(method, url, headers, data):
            # New credentials must ALREADY be persisted before retiring the old session
            self.assertEqual(keys.get("bilibili_cookie"), self.NEW_COOKIE)
            self.assertEqual(keys.get("bilibili_refresh_token"), self.NEW_RT)

        stream = self._refresh_stream(
            correspond='<!doctype html><html><body><div id="1-name">rc_csrf_999</div></body></html>',
            on_confirm=check_persisted,
            seen=seen,
        )
        with patch.object(net, "_public", return_value=True), \
             patch("httpx.Client.stream", stream):
            res = bili.maybe_refresh_cookie(self.st, now=1_700_000_000.0)

        self.assertEqual(res, {"status": "ok", "refreshed": True})
        self.assertEqual(len(seen), 4)
        self.assertEqual(seen[0][0], "GET")
        self.assertEqual(parse_qs(urlsplit(seen[0][1]).query).get("csrf"), ["old_jct_111"])
        self.assertEqual(seen[0][2].get("Cookie"), self.OLD_COOKIE)
        self.assertRegex(seen[1][1].rsplit("/correspond/1/", 1)[1], r"^[0-9a-f]{256}$")
        self.assertEqual(seen[1][2].get("Cookie"), self.OLD_COOKIE)
        self.assertEqual(seen[2][0], "POST")
        self.assertEqual(seen[2][2].get("Cookie"), self.OLD_COOKIE)
        self.assertEqual(seen[2][3], {
            "csrf": "old_jct_111", "refresh_csrf": "rc_csrf_999",
            "source": "main_web", "refresh_token": self.OLD_RT,
        })
        self.assertEqual(seen[3][0], "POST")
        self.assertEqual(seen[3][2].get("Cookie"), self.NEW_COOKIE)
        self.assertEqual(seen[3][3], {"csrf": "new_jct_222", "refresh_token": self.OLD_RT})

        self.assertEqual(keys.get("bilibili_cookie"), self.NEW_COOKIE)
        self.assertEqual(keys.get("bilibili_refresh_token"), self.NEW_RT)
        rs = self.st.get_state(bili.REFRESH_STATE_KEY)
        self.assertEqual(rs["checked_at"], 1_700_000_000.0)
        self.assertEqual(rs["refreshed_at"], 1_700_000_000.0)
        self.assertFalse(rs["needs_relogin"])
        self.assertFalse(sources.descriptor(sources.get("bili"), {}, self.st)["attention"])

    def test_transient_failure_retries_in_an_hour_not_a_day(self):
        self._seed_session()
        calls = []

        def down(client, method, url, headers=None, data=None):
            calls.append(url)
            raise httpx.ConnectError("network down")

        with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", down):
            self.assertEqual(bili.maybe_refresh_cookie(self.st, now=10_000.0)["status"], "error")
            st = self.st.get_state(bili.REFRESH_STATE_KEY)
            self.assertIn("network down", st["error"])
            self.assertFalse(st["needs_relogin"])
            self.assertEqual(bili.maybe_refresh_cookie(self.st, now=10_000.0 + 600)["reason"], "retry_later")
            self.assertEqual(len(calls), 1)

        ok = self._refresh_stream(info={"code": 0, "data": {"refresh": False, "timestamp": 1700000000123}})
        with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", ok):
            res = bili.maybe_refresh_cookie(self.st, now=10_000.0 + bili.REFRESH_RETRY + 1)
        self.assertEqual(res, {"status": "ok", "refreshed": False})
        self.assertEqual(self.st.get_state(bili.REFRESH_STATE_KEY)["error"], "")

    def test_refresh_both_or_neither_save_and_failure_paths(self):
        # 1. Incomplete refresh response (missing refresh_token): neither saved, confirm not called
        self._seed_session()
        confirm_called = []
        stream_missing_rt = self._refresh_stream(
            refresh={"code": 0, "data": {"status": 0, "refresh_token": ""}},
            on_confirm=lambda *a: confirm_called.append(a[1]),
        )
        with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", stream_missing_rt):
            r = bili.maybe_refresh_cookie(self.st, force=True, now=100.0)
        self.assertEqual(r["status"], "error")
        self.assertEqual(confirm_called, [])
        self.assertEqual(keys.get("bilibili_cookie"), self.OLD_COOKIE)
        self.assertEqual(keys.get("bilibili_refresh_token"), self.OLD_RT)

        # 2. Disk replace failure during atomic save: neither saved, no .tmp left, confirm not called
        stream_full = self._refresh_stream(on_confirm=lambda *a: confirm_called.append(a[1]))
        with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", stream_full), \
             patch("ai.keys.os.replace", side_effect=OSError("disk full")):
            r = bili.maybe_refresh_cookie(self.st, force=True, now=200.0)
        self.assertEqual(r["status"], "error")
        self.assertEqual(confirm_called, [])
        self.assertFalse(os.path.exists(self.keys_file + ".tmp"))
        self.assertEqual(keys.get("bilibili_cookie"), self.OLD_COOKIE)
        self.assertEqual(keys.get("bilibili_refresh_token"), self.OLD_RT)

        # 3. confirm/refresh failure AFTER save: new credentials stay saved
        stream_confirm_fails = self._refresh_stream(confirm={"code": -400, "message": "bad"})
        with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", stream_confirm_fails):
            r = bili.maybe_refresh_cookie(self.st, force=True, now=300.0)
        self.assertEqual(r["status"], "ok")
        self.assertTrue(r["refreshed"])
        self.assertIn("confirm_error", r)
        self.assertEqual(keys.get("bilibili_cookie"), self.NEW_COOKIE)
        self.assertEqual(keys.get("bilibili_refresh_token"), self.NEW_RT)

    def test_refresh_permanent_failures_mark_needs_relogin(self):
        for case, code in (("info_logout", -101), ("refresh_mismatch", 86095)):
            with self.subTest(case=case):
                self._seed_session()
                bili.clear_refresh_state(self.st)
                seen = []
                stream = self._refresh_stream(
                    info={"code": code, "message": "账号未登录"} if case == "info_logout" else None,
                    refresh={"code": code, "message": "mismatch"} if case == "refresh_mismatch" else None,
                    seen=seen,
                )
                with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", stream):
                    r = bili.maybe_refresh_cookie(self.st, now=5000.0)
                self.assertEqual(r["status"], "needs_relogin")
                self.assertIn("需要重新扫码登录", r["detail"])

                # Even after a later public Bilibili read succeeds, relogin stays flagged in the panel
                runtime.record("bili")
                desc = sources.descriptor(sources.get("bili"), {}, self.st)
                self.assertTrue(desc["attention"])
                self.assertIn("需要重新扫码登录", desc["relogin"])

                # Subsequent periodic ticks skip without hitting Bilibili again
                n_before = len(seen)
                with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", stream):
                    r2 = bili.maybe_refresh_cookie(self.st, force=True, now=5000.0 + 90_000.0)
                self.assertEqual(r2, {"status": "skipped", "reason": "needs_relogin"})
                self.assertEqual(len(seen), n_before)

    def test_once_a_day_gate_lock_and_guards(self):
        # Without refresh token: skips with zero network calls
        keys.set_value("bilibili_cookie", self.OLD_COOKIE)
        with patch("httpx.Client.stream", side_effect=AssertionError("must not call network")):
            self.assertEqual(bili.maybe_refresh_cookie(self.st, now=1000.0), {"status": "skipped", "reason": "no_token"})

        self._seed_session()
        # Disabled in config: skips
        with patch("httpx.Client.stream", side_effect=AssertionError):
            self.assertEqual(
                bili.maybe_refresh_cookie(self.st, {"links": {"bili": {"enabled": False}}}, now=1000.0),
                {"status": "skipped", "reason": "disabled"},
            )
        # Env-provided cookie or refresh token: skips
        for env_k in ("BILIBILI_COOKIE", "BILIBILI_REFRESH_TOKEN"):
            with patch.dict(os.environ, {env_k: "from_env"}), \
                 patch("httpx.Client.stream", side_effect=AssertionError):
                self.assertEqual(bili.maybe_refresh_cookie(self.st, now=1000.0), {"status": "skipped", "reason": "env"})

        # Lock prevents concurrent refresh
        with bili._refresh_lock:
            self.assertEqual(bili.maybe_refresh_cookie(self.st, now=1000.0), {"status": "busy"})

        # Once-a-day gate + refresh=false stops after /cookie/info without altering credentials
        seen = []
        ok_info = self._refresh_stream(info={"code": 0, "data": {"refresh": False, "timestamp": 1000}}, seen=seen)
        with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", ok_info):
            self.assertEqual(bili.maybe_refresh_cookie(self.st, now=100_000.0), {"status": "ok", "refreshed": False})
            self.assertEqual(len(seen), 1)
            self.assertEqual(keys.get("bilibili_cookie"), self.OLD_COOKIE)
            self.assertEqual(keys.get("bilibili_refresh_token"), self.OLD_RT)
            self.assertEqual(bili.maybe_refresh_cookie(self.st, now=100_000.0 + 3600.0),
                             {"status": "skipped", "reason": "recent"})
            self.assertEqual(bili.maybe_refresh_cookie(self.st, now=100_000.0 + 86_399.0),
                             {"status": "skipped", "reason": "recent"})
            self.assertEqual(bili.maybe_refresh_cookie(self.st, now=100_000.0 + 86_400.0),
                             {"status": "ok", "refreshed": False})
            self.assertEqual(bili.maybe_refresh_cookie(self.st, force=True, now=100_000.0 + 86_410.0),
                             {"status": "ok", "refreshed": False})
        self.assertEqual(len(seen), 3)

    def test_cookie_error_triggers_refresh_only_when_hooked(self):
        self._seed_session()
        bili.clear_refresh_state(self.st, checked_at=100_000.0)
        dead_res = {
            "url": "https://www.bilibili.com/video/BV1Dead01", "title": "t", "text": "", "description": "d",
            "bili": {"kind": "video", "need_login_subtitle": True, "has_cookie": True, "has_subtitles": False},
        }
        # Default (tests): hook not set -> never triggers refresh
        with patch.object(links, "_platform_fetch", return_value=dead_res):
            links.fetch("https://www.bilibili.com/video/BV1Dead01", {})
        self.assertFalse(bili._refresh_force.is_set())

        # Hooked (live bot): cookie_error wakes housekeeping and bypasses the 24h gate on the next tick
        seen = MagicMock()
        bili.set_refresh_hook(self.st, seen.wake)
        links._pages.clear()
        with patch.object(links, "_platform_fetch", return_value=dead_res), patch.object(runtime, "record", seen.record):
            links.fetch("https://www.bilibili.com/video/BV1Dead01", {})
        # recorded first: a refresh that works is then the newest word on the source
        self.assertEqual([c[0] for c in seen.mock_calls], ["record", "wake"])
        self.assertTrue(bili._refresh_force.is_set())

        seen = []
        ok_info = self._refresh_stream(info={"code": 0, "data": {"refresh": False, "timestamp": 1000}}, seen=seen)
        with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", ok_info):
            r = bili.maybe_refresh_cookie(self.st, now=100_010.0)
        self.assertEqual(r, {"status": "ok", "refreshed": False})
        self.assertEqual(len(seen), 1)
        self.assertFalse(bili._refresh_force.is_set())


if __name__ == "__main__":
    unittest.main()
