"""Offline unit tests for Douyin (抖音): URL parsing, short links, SSR _ROUTER_DATA / RENDER_DATA extraction,
meta fallback, Argus / filtered / HTTP error paths, and text-only links.describe & read_link."""
import json
import os
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote

from wxbot.features import links
from wxbot.infra import net
from wxbot.readers import douyin

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
VIDEO_HTML = open(os.path.join(FIXTURES, "douyin_video_router.html"), encoding="utf-8").read()
ARGUS_HTML = open(os.path.join(FIXTURES, "douyin_argus_shell.html"), encoding="utf-8").read()


class TestDouyinParsingAndExtraction(unittest.TestCase):
    def setUp(self):
        links._pages.clear()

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
            "author": "咖啡实验员",
            "stats": {"digg_count": 12800, "comment_count": 342, "collect_count": 4100, "share_count": 890},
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

        rd_payload = quote(json.dumps({
            "app": {"aweme": {"detail": {
                "awemeId": "7300000000000000004", "desc": "一段来自 RENDER_DATA 的文案",
                "createTime": 1795574000, "author": {"nickname": "测试作者"},
            }}}
        }))
        rd_html = f'<html><body><script id="RENDER_DATA" type="application/json">{rd_payload}</script></body></html>'
        rd = douyin.extract("https://www.douyin.com/video/7300000000000000004", rd_html)
        self.assertEqual(rd["url"], "https://www.douyin.com/video/7300000000000000004")
        self.assertEqual(rd["source"], "抖音：测试作者")
        self.assertEqual(rd["text"], "一段来自 RENDER_DATA 的文案")

        empty_desc_html = (
            '<html><body><script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":{"videoInfoRes":'
            '{"item_list":[{"aweme_id":"7300000000000000005","item_title":"纯画面短片","desc":"",'
            '"author":{"nickname":"摄影师"}}]}}}}</script></body></html>'
        )
        empty = douyin.extract("https://www.iesdouyin.com/share/video/7300000000000000005/", empty_desc_html)
        self.assertEqual(empty["title"], "纯画面短片")
        self.assertEqual(empty["text"], "")
        self.assertIn("没有配文", empty["partial"])

    def test_error_paths_argus_shell_filtered_login_and_http(self):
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

        with patch.object(net, "request_text", return_value=(url, 404, "text/html", "")):
            res = links.fetch("https://www.douyin.com/video/7300000000000000003")
        self.assertIn("不存在或已被删除", res["error"])

        with patch.object(net, "request_text", return_value=(url, 403, "text/html", "")):
            self.assertIn("访问限制", links.fetch("https://www.douyin.com/video/7300000000000000006")["error"])

        with patch.object(net, "request_text", return_value=(url, 200, "text/html", ARGUS_HTML)):
            self.assertIn("未返回作品数据", links.fetch("https://www.douyin.com/video/7300000000000000007")["error"])

    def test_meta_fallback_for_non_generic_og_tags(self):
        url = "https://www.iesdouyin.com/share/video/7300000000000000009/"
        page = ('<html><head><meta property="og:title" content="手冲咖啡入门技巧 - 抖音">'
                '<meta property="og:description" content="分享家用手冲壶控水小技巧"></head><body></body></html>')
        res = douyin.extract(url, page)
        self.assertEqual(res["title"], "手冲咖啡入门技巧")
        self.assertEqual(res["text"], "")
        self.assertIn("只读到了标题和摘要", res["partial"])


class TestDouyinDescribeIntegration(unittest.TestCase):
    def setUp(self):
        links._pages.clear()

    def test_short_link_describe_is_text_only_and_read_link_keeps_stats(self):
        short_url = "https://v.douyin.com/iRNBho6u/"
        resolved = "https://www.iesdouyin.com/share/video/7300000000000000001/?region=CN"
        got = []
        done_cb = threading.Event()

        def on_summary(u, text):
            got.append((u, text))
            done_cb.set()

        with patch.object(net, "resolve_url", return_value=resolved) as rs, \
             patch.object(net, "request_text", return_value=(resolved, 200, "text/html", VIDEO_HTML)), \
             patch.object(net, "get_bytes", side_effect=AssertionError("must not download media")), \
             patch("wxbot.infra.llm.complete", return_value="介绍三分钟在家做手冲咖啡的控水要点。"):
            # Text-only reader does not block pipeline before replying (returns None, like 豆瓣 / 公众号)
            ev = links.describe([short_url], {}, {}, on_summary)
            self.assertIsNone(ev)
            self.assertTrue(done_cb.wait(5))
        rs.assert_called_once()
        self.assertEqual(got, [(short_url, "介绍三分钟在家做手冲咖啡的控水要点。")])

        _, read = links.tool([short_url], {})
        out = read(short_url)
        self.assertEqual(out["url"], "https://www.douyin.com/video/7300000000000000001")
        self.assertEqual(out["source"], "抖音：咖啡实验员")
        self.assertIn("点赞 1.3万", out["stats"])
        self.assertNotIn("douyin", out)
        self.assertNotIn("video_summary", out)
        self.assertNotIn("image_summary", out)


if __name__ == "__main__":
    unittest.main()
