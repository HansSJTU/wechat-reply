"""Offline unit tests for Douyin (抖音): URL parsing, short links, SSR _ROUTER_DATA / RENDER_DATA extraction,
WebKit aweme/detail fallback, compact H.264 video summarization, image note vision summarization, and webfetch."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

import httpx
from helpers import JPEG_BYTES, MP4_BYTES, isolate_keys

from ai import keys
from wxbot.core import paths
from wxbot.features import links
from wxbot.infra import native_helper, net, runtime, webfetch
from wxbot.media import videos
from wxbot.readers import douyin

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
VIDEO_HTML = open(os.path.join(FIXTURES, "douyin_video_router.html"), encoding="utf-8").read()
ARGUS_HTML = open(os.path.join(FIXTURES, "douyin_argus_shell.html"), encoding="utf-8").read()


def _detail_video_payload(aweme_id="7300000000000000010", *, duration_ms=13838, desc="一段街头独白 #街拍#日常"):
    return {
        "status_code": 0,
        "aweme_detail": {
            "aweme_id": aweme_id,
            "aweme_type": 0,
            "desc": desc,
            "item_title": "",
            "preview_title": desc,
            "create_time": 1794633387,
            "duration": duration_ms,
            "author": {"nickname": "测试作者甲"},
            "statistics": {"digg_count": 3802, "comment_count": 46, "collect_count": 429, "share_count": 304},
            "video": {
                "duration": duration_ms,
                "is_h265": 0,
                "bit_rate": [
                    {
                        "gear_name": "normal_720_0",
                        "is_h265": 0,
                        "is_bytevc1": 0,
                        "play_addr": {
                            "data_size": 1552965,
                            "width": 720,
                            "height": 1280,
                            "url_list": ["https://v26-webf.douyinvod.com/hd_h264.mp4"],
                        },
                    },
                    {
                        "gear_name": "720_4_1",
                        "is_h265": 1,
                        "is_bytevc1": 1,
                        "play_addr": {
                            "data_size": 447098,
                            "width": 720,
                            "height": 1280,
                            "url_list": ["https://v26-webf.douyinvod.com/tiny_hevc.mp4"],
                        },
                    },
                    {
                        "gear_name": "adapt_low_540_0",
                        "is_h265": 0,
                        "is_bytevc1": 0,
                        "play_addr": {
                            "data_size": 879010,
                            "width": 576,
                            "height": 1024,
                            "url_list": [
                                "http://v26-webf.douyinvod.com/compact_540.mp4",
                                "https://v26-web.douyinvod.com/compact_540_bak.mp4",
                            ],
                        },
                    },
                ],
                "play_addr": {
                    "url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=v0d00fg1"],
                },
            },
        },
    }


def _detail_note_payload(aweme_id="7300000000000000020"):
    return {
        "status_code": 0,
        "aweme_detail": {
            "aweme_id": aweme_id,
            "aweme_type": 68,
            "desc": "码住备用！#旅行 #攻略",
            "item_title": "周末散步路线",
            "create_time": 1796798778,
            "author": {"nickname": "散步爱好者"},
            "statistics": {"digg_count": 162390, "comment_count": 5569, "collect_count": 4391, "share_count": 13177},
            "images": [
                {
                    "url_list": [
                        "https://p3-pc-sign.douyinpic.com/slide1.webp?x-expires=1",
                        "https://p3-pc-sign.douyinpic.com/slide1.jpeg?x-expires=1",
                    ]
                },
                {
                    "url_list": [
                        "https://p3-pc-sign.douyinpic.com/slide2.webp?x-expires=1",
                    ]
                },
            ],
            # Douyin image notes attach background music under video.play_addr; must NOT be treated as an MP4 video
            "video": {
                "duration": 0,
                "play_addr": {"url_list": ["https://sf6-cdn-tos.douyinstatic.com/obj/tos-cn-ve-2774/bgm.mp3"]},
            },
        },
    }


class TestDouyinParsingAndExtraction(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.clear_media()
        isolate_keys(self, "DOUYIN_COOKIE")  # as a guest, whoever is logged in on this machine

    def test_short_host_and_parse_url(self):
        self.assertTrue(douyin.is_short_host("v.douyin.com"))
        self.assertFalse(douyin.is_short_host("www.douyin.com"))
        self.assertIsNone(douyin.parse_url("https://v.douyin.com/iRNBho6u/"))
        self.assertEqual(
            douyin.parse_url("https://www.douyin.com/video/7300000000000000001?extra=1"),
            {"kind": "video", "id": "7300000000000000001"},
        )
        self.assertEqual(
            douyin.parse_url("https://www.iesdouyin.com/share/video/7300000000000000001/"),
            {"kind": "video", "id": "7300000000000000001"},
        )
        self.assertEqual(
            douyin.parse_url("https://www.douyin.com/note/7300000000000000002"),
            {"kind": "note", "id": "7300000000000000002"},
        )
        self.assertEqual(
            douyin.parse_url("https://www.iesdouyin.com/share/slides/7300000000000000002/"),
            {"kind": "note", "id": "7300000000000000002"},
        )
        self.assertEqual(
            douyin.parse_url("https://www.douyin.com/discover?modal_id=7300000000000000009"),
            {"kind": "video", "id": "7300000000000000009"},
        )
        self.assertIsNone(douyin.parse_url("https://www.douyin.com/"))

    def test_extract_router_data_video_note_and_render_data(self):
        url = "https://www.iesdouyin.com/share/video/7300000000000000001/"
        res = links.extract(url, VIDEO_HTML)
        self.assertEqual(res["url"], "https://www.douyin.com/video/7300000000000000001")
        self.assertEqual(res["source"], "抖音：咖啡实验员")
        self.assertIn("手冲咖啡", res["title"])
        self.assertNotIn("#手冲咖啡", res["title"])
        self.assertIn("#手冲咖啡", res["text"])
        self.assertRegex(res["date"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}（北京时间）$")
        self.assertEqual(res["douyin"], {
            "aweme_id": "7300000000000000001",
            "note_type": "video",
            "author": "咖啡实验员",
            "stats": {"digg_count": 12800, "comment_count": 342, "collect_count": 4100, "share_count": 890},
            "image_urls": [],
            "video_urls": [],
            "video_duration": 0,
            "video_size": 0,
        })
        self.assertEqual(douyin.format_stats(res["douyin"]["stats"]), "点赞 1.3万 / 评论 342 / 收藏 4100 / 转发 890")

        note_html = (
            '<html><body><script>window._ROUTER_DATA = {"loaderData":{"note_(id)/page":{"videoInfoRes":'
            '{"item_list":[{"aweme_id":"7300000000000000002","aweme_type":68,"item_title":"京都赏枫三日路线",'
            '"desc":"照着走不绕路！#京都旅游","create_time":1795574000,"author":{"nickname":"旅行笔记君"},'
            '"statistics":{"digg_count":5600,"comment_count":120}}]}}}}</script></body></html>'
        )
        note = links.extract("https://www.iesdouyin.com/share/note/7300000000000000002/", note_html)
        self.assertEqual(note["url"], "https://www.douyin.com/note/7300000000000000002")
        self.assertEqual(note["title"], "京都赏枫三日路线")
        self.assertEqual(note["source"], "抖音：旅行笔记君")
        self.assertEqual(note["text"], "照着走不绕路！#京都旅游")
        self.assertEqual(note["douyin"]["note_type"], "note")

        rd_payload = quote(json.dumps({
            "app": {"aweme": {"detail": {
                "awemeId": "7300000000000000004", "desc": "一段来自 RENDER_DATA 的文案",
                "createTime": 1795574000, "authorInfo": {"nickname": "测试作者"},
                "stats": {"diggCount": 25000, "commentCount": 88},
            }}}
        }))
        rd_html = f'<html><body><script id="RENDER_DATA" type="application/json">{rd_payload}</script></body></html>'
        rd = douyin.extract("https://www.douyin.com/video/7300000000000000004", rd_html)
        self.assertEqual(rd["url"], "https://www.douyin.com/video/7300000000000000004")
        self.assertEqual(rd["source"], "抖音：测试作者")
        self.assertEqual(rd["text"], "一段来自 RENDER_DATA 的文案")
        self.assertEqual(rd["douyin"]["stats"], {"digg_count": 25000, "comment_count": 88})

        empty_desc_html = (
            '<html><body><script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":{"videoInfoRes":'
            '{"item_list":[{"aweme_id":"7300000000000000005","item_title":"纯画面短片","desc":"",'
            '"author":{"nickname":"摄影师"}}]}}}}</script></body></html>'
        )
        empty = douyin.extract("https://www.iesdouyin.com/share/video/7300000000000000005/", empty_desc_html)
        self.assertEqual(empty["title"], "纯画面短片")
        self.assertEqual(empty["text"], "")
        self.assertIn("没有配文", empty["partial"])

    def test_extract_detail_json_compact_h264_and_note_images(self):
        v = douyin.extract_detail_json("https://www.douyin.com/video/7300000000000000010", _detail_video_payload())
        self.assertEqual(v["url"], "https://www.douyin.com/video/7300000000000000010")
        self.assertEqual(v["title"], "一段街头独白")
        self.assertEqual(v["source"], "抖音：测试作者甲")
        dy_v = v["douyin"]
        self.assertEqual(dy_v["note_type"], "video")
        self.assertEqual(dy_v["video_duration"], 14)
        self.assertEqual(dy_v["video_size"], 879010)
        # Compact 540p H.264 stream comes first; HEVC is excluded when H.264 exists; /playwm/ is de-watermarked
        self.assertEqual(dy_v["video_urls"][:4], [
            "https://v26-webf.douyinvod.com/compact_540.mp4",
            "https://v26-web.douyinvod.com/compact_540_bak.mp4",
            "https://v26-webf.douyinvod.com/hd_h264.mp4",
            "https://aweme.snssdk.com/aweme/v1/play/?video_id=v0d00fg1",
        ])
        self.assertNotIn("https://v26-webf.douyinvod.com/tiny_hevc.mp4", dy_v["video_urls"])
        self.assertFalse(douyin.needs_image_summary(v))

        # Note requested via /video/<id> still normalizes to /note/<id>, prefers JPEG per slide, ignores BGM track
        n = douyin.extract_detail_json("https://www.douyin.com/video/7300000000000000020", _detail_note_payload())
        self.assertEqual(n["url"], "https://www.douyin.com/note/7300000000000000020")
        self.assertEqual(n["title"], "周末散步路线")
        dy_n = n["douyin"]
        self.assertEqual(dy_n["note_type"], "note")
        self.assertEqual(dy_n["video_urls"], [])
        self.assertEqual(dy_n["video_duration"], 0)
        self.assertEqual(dy_n["image_urls"], [
            "https://p3-pc-sign.douyinpic.com/slide1.jpeg?x-expires=1",
            "https://p3-pc-sign.douyinpic.com/slide2.webp?x-expires=1",
        ])
        self.assertTrue(douyin.needs_image_summary(n))

        with self.assertRaises(runtime.Gone):
            douyin.extract_detail_json(
                "https://www.douyin.com/video/1",
                {"status_code": 0, "aweme_detail": None, "filter_detail": {"detail_msg": "抱歉，作品不见了"}},
            )
        with self.assertRaisesRegex(RuntimeError, "私密"):
            douyin.extract_detail_json(
                "https://www.douyin.com/video/1",
                {"status_code": 0, "aweme_detail": None, "filter_detail": {"detail_msg": "作品已设为私密"}},
            )

    def test_error_paths_argus_shell_webkit_fallback_filtered_login_and_http(self):
        url = "https://www.iesdouyin.com/share/video/7300000000000000003/"
        with self.assertRaisesRegex(RuntimeError, "未返回作品数据"):
            douyin.extract(url, ARGUS_HTML)

        filtered = (
            '<html><body><script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":'
            '{"videoInfoRes":{"item_list":[],"filter_list":[{"detail_msg":"作品已设为私密"}]}}}}</script></body></html>'
        )
        with self.assertRaisesRegex(RuntimeError, "作品已设为私密"):
            douyin.extract(url, filtered)

        with self.assertRaisesRegex(RuntimeError, "登录"):
            douyin.extract("https://www.douyin.com/login", "<html></html>")

        with self.assertRaisesRegex(RuntimeError, "未能解析抖音页面内容"):
            douyin.extract(url, "<html><head><title>在抖音记录美好生活 - 抖音</title></head><body></body></html>")

        with patch.object(net, "request_text", return_value=(url, 404, "text/html", "")), \
             patch.object(webfetch, "fetch_api_json", side_effect=AssertionError("404 must not launch WebKit")):
            res = links.fetch("https://www.douyin.com/video/7300000000000000003")
        self.assertIn("不存在或已被删除", res["error"])

        # Filtered / private post on iesdouyin must not launch WebKit either
        with patch.object(net, "request_text", return_value=(url, 200, "text/html", filtered)), \
             patch.object(webfetch, "fetch_api_json", side_effect=AssertionError("private post must not retry")):
            self.assertIn("作品已设为私密", links.fetch("https://www.douyin.com/video/7300000000000000004")["error"])

        # Argus shell + WebKit unavailable -> surfaces original honest error
        with patch.object(net, "request_text", return_value=(url, 403, "text/html", "")), \
             patch.object(webfetch, "fetch_api_json", return_value={"status": "timeout"}):
            self.assertIn("访问限制", links.fetch("https://www.douyin.com/video/7300000000000000006")["error"])

        with patch.object(net, "request_text", return_value=(url, 200, "text/html", ARGUS_HTML)), \
             patch.object(webfetch, "fetch_api_json", return_value={"status": "timeout"}):
            self.assertIn("未返回作品数据", links.fetch("https://www.douyin.com/video/7300000000000000007")["error"])

        # Argus shell + WebKit aweme/detail succeeds -> full recovery!
        wk_ok = {"status": "ok", "http_status": 200, "body": json.dumps(_detail_video_payload("7300000000000000008"))}
        with patch.object(net, "request_text", return_value=(url, 200, "text/html", ARGUS_HTML)), \
             patch.object(webfetch, "fetch_api_json", return_value=wk_ok) as wf:
            recovered = links.fetch("https://www.douyin.com/video/7300000000000000008")
        wf.assert_called_once()
        self.assertNotIn("error", recovered)
        self.assertEqual(recovered["source"], "抖音：测试作者甲")
        self.assertIn("一段街头独白", recovered["text"])

    def test_meta_fallback_for_non_generic_og_tags(self):
        url = "https://www.iesdouyin.com/share/video/7300000000000000009/"
        page = ('<html><head><meta property="og:title" content="手冲咖啡入门技巧 - 抖音">'
                '<meta property="og:description" content="分享家用手冲壶控水小技巧"></head><body></body></html>')
        res = douyin.extract(url, page)
        self.assertEqual(res["title"], "手冲咖啡入门技巧")
        self.assertEqual(res["text"], "")
        self.assertIn("只读到了标题和摘要", res["partial"])

    def test_share_page_failure_still_tries_webkit(self):
        url = "https://www.douyin.com/video/7300000000000000008"
        wk_ok = {"status": "ok", "http_status": 200, "body": json.dumps(_detail_video_payload("7300000000000000008"))}
        for err in (httpx.ReadTimeout("slow"), RuntimeError("HTTP 429"), RuntimeError("HTTP 502")):
            with self.subTest(err=err), patch.object(net, "request_text", side_effect=err):
                with patch.object(webfetch, "fetch_api_json", return_value=wk_ok):
                    self.assertEqual(douyin.fetch(url)["source"], "抖音：测试作者甲")
                with patch.object(webfetch, "fetch_api_json", return_value={"status": "timeout"}), \
                     self.assertRaises(type(err)):
                    douyin.fetch(url)

    def test_another_post_is_never_taken_for_the_shared_one(self):
        url = "https://www.douyin.com/video/7300000000000000008"
        other = _detail_video_payload("7999999999999999999")
        with patch.object(net, "request_text", return_value=(url, 200, "text/html", ARGUS_HTML)):
            for out in ({"status": "ok", "http_status": 200, "body": json.dumps(other)},
                        {"status": "timeout", "render_data": json.dumps({"app": {"videoDetail": other["aweme_detail"]}})}):
                with patch.object(webfetch, "fetch_api_json", return_value=out) as wf, \
                     self.assertRaisesRegex(RuntimeError, "未返回作品数据"):
                    douyin.fetch(url)
                self.assertEqual(wf.call_args.kwargs["body_match"], "7300000000000000008")
        # the share page redirected to another post (the fixture's ...001)
        landed = "https://www.iesdouyin.com/share/video/7300000000000000001/"
        with patch.object(net, "request_text", return_value=(landed, 200, "text/html", VIDEO_HTML)), \
             patch.object(webfetch, "fetch_api_json", return_value={"status": "timeout"}), \
             self.assertRaisesRegex(RuntimeError, "另一条作品"):
            douyin.fetch(url)

    def test_partial_after_webkit_failure_is_not_cached(self):
        url = "https://www.douyin.com/video/7300000000000000008"
        page = ('<meta property="og:title" content="手冲咖啡入门 - 抖音">'
                '<meta property="og:description" content="控水小技巧">')
        wk_ok = {"status": "ok", "http_status": 200, "body": json.dumps(_detail_video_payload("7300000000000000008"))}
        with patch.object(net, "request_text", return_value=(url, 200, "text/html", page)), \
             patch.object(webfetch, "fetch_api_json", side_effect=[{"status": "timeout", "detail": "busy"}, wk_ok]) as wf:
            first = links.fetch(url)
            self.assertIn("只读到了标题和摘要", first["partial"])
            self.assertNotIn("retry", first)
            self.assertIn("一段街头独白", links.fetch(url)["text"])
            links.fetch(url)
        self.assertEqual(wf.call_count, 2)  # the full result is cached

    def test_logged_in_session_tries_a_post_the_guest_page_withholds(self):
        url = "https://www.douyin.com/video/7300000000000000008"
        filtered = ('<script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":'
                    '{"videoInfoRes":{"item_list":[],"filter_list":[{"detail_msg":"作品已设为私密"}]}}}}</script>')
        wk_ok = {"status": "ok", "http_status": 200, "body": json.dumps(_detail_video_payload("7300000000000000008"))}
        douyin.save_session("sessionid=sid_123")
        with patch.object(net, "request_text", return_value=(url, 200, "text/html", filtered)):
            with patch.object(webfetch, "fetch_api_json", return_value=wk_ok) as wf:
                self.assertEqual(douyin.fetch(url)["source"], "抖音：测试作者甲")
            wf.assert_called_once()  # no second guest read of what a guest was just refused
            self.assertEqual(wf.call_args.kwargs["cookie_header"], "sessionid=sid_123")
            with patch.object(webfetch, "fetch_api_json", return_value={"status": "timeout"}), \
                 self.assertRaisesRegex(runtime.Gone, "私密"):
                douyin.fetch(url)

    def test_filter_code_generic_title_and_video_candidates(self):
        with self.assertRaises(runtime.Gone) as cm:
            douyin.extract_detail_json("https://www.douyin.com/video/1", {
                "aweme_detail": None, "filter_detail": {"detail_msg": "", "notice": "", "filter_reason": "core_dep"}})
        self.assertEqual(str(cm.exception), "抖音作品不存在或无法查看")

        for t in ("", "抖音", "抖音短视频", "在抖音记录美好生活", "抖音-记录美好生活", "抖音，记录美好生活"):
            self.assertTrue(douyin._is_generic_title(t), t)
        for t in ("抖音电商新规解读", "抖音短视频怎么拍", "手冲咖啡"):
            self.assertFalse(douyin._is_generic_title(t), t)

        rates = [{"format": "mp4", "play_addr": {"data_size": n, "url_list": [f"https://cdn{h}.example/{n}.mp4" for h in range(3)]}}
                 for n in range(100, 106)]
        silent = {"format": "dash", "play_addr": {"data_size": 1, "url_list": ["https://cdn.example/silent.mp4"]}}
        urls, _, size = douyin._extract_video({"video": {"duration": 9000, "bit_rate": [silent, *rates]}})
        self.assertEqual(urls, [*(f"https://cdn{h}.example/100.mp4" for h in range(3)), "https://cdn0.example/101.mp4"])
        self.assertEqual(size, 100)


class TestDouyinDescribeIntegration(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.clear_media()
        isolate_keys(self, "DOUYIN_COOKIE")  # as a guest, whoever is logged in on this machine
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(paths, "DATA", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)

    def test_short_link_text_fallback_and_read_link_stats(self):
        short_url = "https://v.douyin.com/iRNBho6u/"
        resolved = "https://www.iesdouyin.com/share/video/7300000000000000001/?region=CN"
        got = []

        def on_summary(u, text, **kw):
            got.append((u, text, kw))

        with patch.object(net, "resolve_url", return_value=resolved) as rs, \
             patch.object(net, "request_text", return_value=(resolved, 200, "text/html", VIDEO_HTML)), \
             patch.object(net, "get_bytes", side_effect=AssertionError("text-only fixture has no media URLs")), \
             patch("wxbot.infra.llm.complete", return_value="介绍三分钟在家做手冲咖啡的控水要点。"):
            ev = links.describe([short_url], {}, {}, on_summary)
            self.assertIsNotNone(ev)
            self.assertTrue(ev.wait(5))
        rs.assert_called_once()
        self.assertEqual(got, [(short_url, "介绍三分钟在家做手冲咖啡的控水要点。", {})])

        _, read = links.tool([short_url], {})
        out = read(short_url)
        self.assertEqual(out["url"], "https://www.douyin.com/video/7300000000000000001")
        self.assertEqual(out["source"], "抖音：咖啡实验员")
        self.assertEqual(out["note_type"], "video")
        self.assertIn("点赞 1.3万", out["stats"])
        self.assertNotIn("douyin", out)

    def test_video_post_downloads_compact_mp4_and_summarizes_with_video_model(self):
        short_url = "https://v.douyin.com/VidTest1/"
        resolved = "https://www.iesdouyin.com/share/video/7300000000000000010/"
        wk_ok = {"status": "ok", "http_status": 200, "body": json.dumps(_detail_video_payload())}
        got = []
        dl_calls = []

        def fake_get_bytes(u, **kw):
            dl_calls.append((u, kw.get("headers") or {}))
            return MP4_BYTES, "video/mp4"

        with patch.object(net, "resolve_url", return_value=resolved), \
             patch.object(net, "request_text", return_value=(resolved, 200, "text/html", ARGUS_HTML)), \
             patch.object(webfetch, "fetch_api_json", return_value=wk_ok), \
             patch.object(net, "get_bytes", side_effect=fake_get_bytes), \
             patch.object(videos, "missing_key", return_value=False), \
             patch.object(videos, "summarize_video", return_value="画面中主角在街头独白，感叹城市的节奏。") as sv:
            ev = links.describe(
                [short_url], {}, {}, lambda u, s, **kw: got.append((u, s, kw)),
                chat="wxid_test", local_id=42,
            )
            self.assertIsNotNone(ev)
            self.assertTrue(ev.wait(5))

        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][0], short_url)
        self.assertEqual(got[0][1], "画面中主角在街头独白，感叹城市的节奏。")
        vpath = got[0][2].get("video_path")
        self.assertTrue(vpath and os.path.isfile(vpath))
        self.assertEqual(dl_calls[0][0], "https://v26-webf.douyinvod.com/compact_540.mp4")
        self.assertEqual(dl_calls[0][1].get("Referer"), "https://www.douyin.com/")
        # Local file upload path used (no Referer-gated video_url passed to remote pull)
        self.assertEqual(sv.call_args.kwargs.get("video_url", ""), "")

        _, read = links.tool([short_url], {})
        out = read(short_url)
        self.assertEqual(out["video_duration"], 14)
        self.assertEqual(out["video_summary"], "画面中主角在街头独白，感叹城市的节奏。")

    def test_long_video_skips_download_cleanly(self):
        dy = douyin.extract_detail_json(
            "https://www.douyin.com/video/7300000000000000010",
            _detail_video_payload(duration_ms=620_000),
        )["douyin"]
        self.assertEqual(dy["video_duration"], 620)
        with self.assertRaises(runtime.TooLong):
            douyin.download_video(dy, os.path.join(self.tmp.name, "out.mp4"), {"video": {"max_duration_seconds": 300}})

    def test_image_note_summarizes_with_vision_llm(self):
        short_url = "https://v.douyin.com/NoteTest1/"
        resolved = "https://www.iesdouyin.com/share/note/7300000000000000020/?from_ssr=1"
        wk_ok = {"status": "ok", "http_status": 200, "body": json.dumps(_detail_note_payload())}
        got = []
        img_urls = []

        def fake_get_bytes(u, **kw):
            img_urls.append((u, (kw.get("headers") or {}).get("Referer")))
            return JPEG_BYTES, "image/jpeg"

        with patch.object(net, "resolve_url", return_value=resolved), \
             patch.object(net, "request_text", return_value=(resolved, 200, "text/html", ARGUS_HTML)), \
             patch.object(webfetch, "fetch_api_json", return_value=wk_ok), \
             patch.object(net, "get_bytes", side_effect=fake_get_bytes), \
             patch("wxbot.infra.llm.complete", return_value="两张图展示了河畔散步地图与沿途咖啡馆推荐。"):
            ev = links.describe([short_url], {}, {}, lambda u, s, **kw: got.append((u, s, kw)))
            self.assertIsNotNone(ev)
            self.assertTrue(ev.wait(5))

        self.assertEqual(got, [(short_url, "两张图展示了河畔散步地图与沿途咖啡馆推荐。", {})])
        self.assertEqual(img_urls, [
            ("https://p3-pc-sign.douyinpic.com/slide1.jpeg?x-expires=1", "https://www.douyin.com/"),
            ("https://p3-pc-sign.douyinpic.com/slide2.webp?x-expires=1", "https://www.douyin.com/"),
        ])

        _, read = links.tool([short_url], {})
        out = read(short_url)
        self.assertEqual(out["note_type"], "note")
        self.assertEqual(out["image_count"], 2)
        self.assertEqual(out["image_summary"], "两张图展示了河畔散步地图与沿途咖啡馆推荐。")


class TestWebFetchHelper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_ensure_helper_and_url_allowlist(self):
        with patch.object(sys, "platform", "linux"), self.assertRaisesRegex(RuntimeError, "macOS"):
            webfetch.ensure_helper()

        with self.assertRaises(ValueError):
            webfetch.fetch_api_json(
                "http://www.douyin.com/video/1", api_match="/aweme/", allow_hosts=("douyin.com",),
            )
        with self.assertRaises(ValueError):
            webfetch.fetch_api_json(
                "https://evil.example.com/video/1", api_match="/aweme/", allow_hosts=("douyin.com",),
            )

        if sys.platform == "darwin" and shutil_which_clang():
            with patch.object(paths, "DATA", self.tmp.name):
                bin_path = webfetch.ensure_helper()
                self.assertTrue(os.path.isfile(bin_path))
                self.assertEqual(stat.S_IMODE(os.stat(bin_path).st_mode), 0o700)
                bad = subprocess.run([bin_path], capture_output=True, text=True, timeout=10)
                self.assertEqual(bad.returncode, 2)
                self.assertEqual(json.loads(bad.stdout.strip())["status"], "error")

    def test_fetch_api_json_keeps_stdin_open_for_watch_stdin_helper(self):
        # Regression test: proc.stdin must stay open while stdout is read so `--watch-stdin` does not
        # treat an immediate EOF (as `Popen.communicate()` would send) as parent termination.
        seen_closed_during_read = []

        class FakeFetchProc:
            def __init__(self):
                self.returncode = None
                self.stdin_closed = False
                self.stdin = self
                self.stdout = self

            def close(self):
                self.stdin_closed = True

            def read(self):
                seen_closed_during_read.append(self.stdin_closed)
                self.returncode = 0
                return '{"status":"ok","http_status":200,"body":"{\\"status_code\\":0}"}\n'

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return 0

        proc = FakeFetchProc()
        spawned = []

        def fake_popen(cmd, **kw):
            spawned.append((cmd, kw))
            return proc

        with patch.object(sys, "platform", "darwin"), \
             patch.object(net, "public_host", return_value="www.douyin.com"), \
             patch.object(webfetch, "ensure_helper", return_value="/fake/web-fetch"), \
             patch.object(native_helper.subprocess, "Popen", side_effect=fake_popen):
            out = webfetch.fetch_api_json(
                "https://www.douyin.com/video/1", api_match="/aweme/", allow_hosts=("douyin.com",), timeout=5.0,
                body_match="770",
                cookie_header="sessionid=secret_sid; ttwid=t1", cookie_domain="douyin.com",
            )
        self.assertEqual(out["status"], "ok")
        self.assertEqual(seen_closed_during_read, [False])
        self.assertTrue(proc.stdin_closed)
        # Cookie secret must NEVER appear in CLI argv; only in WEBFETCH_COOKIES env
        cmd, kw = spawned[0]
        self.assertNotIn("secret_sid", " ".join(cmd))
        self.assertIn("--cookie-domain", cmd)
        self.assertEqual(cmd[cmd.index("--body-match") + 1], "770")
        self.assertEqual(kw["env"]["WEBFETCH_COOKIES"], "sessionid=secret_sid; ttwid=t1")

    def test_douyin_optional_login_check_and_cookie_forwarding(self):
        isolate_keys(self, "DOUYIN_COOKIE")
        self.assertEqual(douyin.check_login()["ok"], True)
        self.assertIn("未登录", douyin.check_login()["detail"])

        with self.assertRaisesRegex(ValueError, "sessionid"):
            douyin.save_session("ttwid=only_guest")
        douyin.save_session("sessionid=sid_123; ttwid=tw_456")
        self.assertEqual(keys.get("douyin_cookie"), "sessionid=sid_123; ttwid=tw_456")

        # the check reads the login flag of douyin.com's own page
        def page(user):
            return {"status": "ok", "render_data": quote(json.dumps({"app": {"user": user}}))}

        with patch.object(webfetch, "fetch_render_data", return_value=page(
                {"isLogin": True, "info": {"nickname": "测试抖音号"}})) as rd:
            self.assertEqual(douyin.check_login(), {"ok": True, "detail": "已登录：测试抖音号"})
        self.assertEqual(rd.call_args.kwargs["cookie_header"], "sessionid=sid_123; ttwid=tw_456")
        with patch.object(webfetch, "fetch_render_data", return_value=page({"isLogin": False})):
            chk = douyin.check_login()
        self.assertEqual((chk["ok"], chk.get("unsure")), (False, None))
        self.assertIn("登录已失效", chk["detail"])
        for out in ({"status": "timeout"}, page({}), {"status": "ok", "render_data": "<html>"}):
            with patch.object(webfetch, "fetch_render_data", return_value=out):  # no answer: not "expired"
                chk = douyin.check_login()
            self.assertEqual((chk["ok"], chk["unsure"]), (False, True))

        url = "https://www.iesdouyin.com/share/video/7300000000000000008/"
        wk_ok = {"status": "ok", "http_status": 200, "body": json.dumps(_detail_video_payload("7300000000000000008"))}
        with patch.object(net, "request_text", return_value=(url, 200, "text/html", ARGUS_HTML)), \
             patch.object(webfetch, "fetch_api_json", side_effect=[
                 {"status": "ok", "http_status": 403, "body": "Forbidden"}, wk_ok, wk_ok]) as wf:
            # a guest read first; the login only when that was refused
            douyin.fetch("https://www.douyin.com/video/7300000000000000008")
            sent = [(c.kwargs["cookie_header"], c.kwargs["cookie_domain"]) for c in wf.call_args_list]
            self.assertEqual(sent, [("", ""), ("sessionid=sid_123; ttwid=tw_456", "douyin.com")])
            douyin.fetch("https://www.douyin.com/video/7300000000000000008")
            self.assertEqual((wf.call_count, wf.call_args.kwargs["cookie_header"]), (3, ""))
        gone = {"status": "ok", "http_status": 200, "body": json.dumps(
            {"aweme_detail": None, "filter_detail": {"aweme_id": "7300000000000000008", "detail_msg": "作品已设为私密"}})}
        with patch.object(net, "request_text", return_value=(url, 200, "text/html", ARGUS_HTML)), \
             patch.object(webfetch, "fetch_api_json", side_effect=[gone, wk_ok]):  # withheld from guests only
            self.assertEqual(douyin.fetch("https://www.douyin.com/video/7300000000000000008")["source"], "抖音：测试作者甲")


def shutil_which_clang() -> bool:
    return bool(shutil.which("clang"))


if __name__ == "__main__":
    unittest.main()
