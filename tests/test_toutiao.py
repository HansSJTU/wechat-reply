"""Offline unit tests for Toutiao (今日头条): short links (`m.toutiao.com/is/...`), articles, 微头条 (`/w/`),
videos (title + description only, never downloaded), and mostly-image vision gating."""
import os
import unittest
from unittest.mock import patch

from helpers import JPEG_BYTES

from wxbot.features import links
from wxbot.infra import net, runtime
from wxbot.readers import toutiao

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
ARTICLE_INFO_JSON = open(os.path.join(FIXTURES, "toutiao_article_info.json"), encoding="utf-8").read()
VIDEO_INFO_JSON = open(os.path.join(FIXTURES, "toutiao_video_info.json"), encoding="utf-8").read()
ARTICLE_SSR_HTML = open(os.path.join(FIXTURES, "toutiao_article_ssr.html"), encoding="utf-8").read()
WEITOUTIAO_SSR_HTML = open(os.path.join(FIXTURES, "toutiao_weitoutiao_ssr.html"), encoding="utf-8").read()


class TestToutiaoParsingAndExtraction(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.MEDIA.clear()

    def test_short_url_and_parse_url(self):
        self.assertTrue(toutiao.is_short_url("https://m.toutiao.com/is/iAbCdEf123/"))
        self.assertFalse(toutiao.is_short_url("https://m.toutiao.com/article/7713860968706785834/"))
        self.assertIsNone(toutiao.parse_url("https://m.toutiao.com/is/iAbCdEf123/"))

        self.assertEqual(
            toutiao.parse_url("https://www.toutiao.com/article/7713860968706785834/?channel="),
            {"kind": "article", "id": "7713860968706785834"},
        )
        self.assertEqual(
            toutiao.parse_url("https://toutiao.com/group/7713860968706785834/"),
            {"kind": "article", "id": "7713860968706785834"},
        )
        self.assertEqual(
            toutiao.parse_url("https://www.toutiao.com/a7713860968706785834/"),
            {"kind": "article", "id": "7713860968706785834"},
        )
        self.assertEqual(
            toutiao.parse_url("https://www.toutiao.com/w/1810000000000001/"),
            {"kind": "weitoutiao", "id": "1810000000000001"},
        )
        self.assertEqual(
            toutiao.parse_url("https://www.toutiao.com/video/7690664555134861866/"),
            {"kind": "video", "id": "7690664555134861866"},
        )
        self.assertIsNone(toutiao.parse_url("https://www.toutiao.com/"))

    def test_extract_ssr_article_strips_video_box_and_skips_images_for_long_text(self):
        url = "https://m.toutiao.com/article/7713844361796108800/"
        res = links.extract(url, ARTICLE_SSR_HTML)
        self.assertEqual(res["title"], "城市轨道交通客流创新高")
        self.assertEqual(res["source"], "今日头条：交通观察")
        self.assertRegex(res["date"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}（北京时间）$")
        self.assertIn("加开区间车缩短候车时间", res["text"])
        self.assertNotIn("视频加载中...", res["text"])
        self.assertEqual(res["toutiao"]["image_urls"], ["https://p3.toutiaoimg.example/subway/1.jpeg"])
        # Long prose article with decorative image: NOT mostly images, so skip vision summary by default
        self.assertFalse(toutiao.needs_image_summary(res))
        self.assertTrue(toutiao.needs_image_summary(res, {"links": {"toutiao": {"image_text_threshold": 0}}}))

    def test_extract_weitoutiao_mostly_images_triggers_image_summary(self):
        url = "https://m.toutiao.com/w/1810000000000001/"
        res = links.extract(url, WEITOUTIAO_SSR_HTML)
        self.assertEqual(res["url"], "https://www.toutiao.com/w/1810000000000001/")
        self.assertEqual(res["source"], "微头条：户外日记")
        self.assertIn("周末露营装备清单", res["text"])
        self.assertEqual(len(res["toutiao"]["image_urls"]), 3)
        self.assertTrue(toutiao.needs_image_summary(res))

    def test_extract_acrawler_and_404_errors(self):
        url = "https://www.toutiao.com/article/7713860968706785834/"
        acrawler = "<html><head><meta charset='utf-8'></head><body></body><script>var glb;acrawler()</script></html>"
        with self.assertRaisesRegex(RuntimeError, "风控"):
            toutiao.extract(url, acrawler)

        not_found = (
            '<html><body><script id="RENDER_DATA">'
            '{"type":404,"sessionConfig":{"pageType":"error"}}</script></body></html>'
        )
        with self.assertRaisesRegex(RuntimeError, "不存在或已被删除"):
            toutiao.extract(url, not_found)


class TestToutiaoFetchDescribeAndSources(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.MEDIA.clear()

    def test_short_link_resolves_and_fetches_article_info(self):
        short_url = "https://m.toutiao.com/is/iTestShort/"
        resolved = "https://www.toutiao.com/article/7713860968706785834/"
        with patch.object(net, "resolve_url", return_value=resolved) as rs, \
             patch.object(net, "request_text", return_value=("", 200, "application/json", ARTICLE_INFO_JSON)):
            res = links.fetch(short_url)
        rs.assert_called_once()
        self.assertEqual(res["title"], "多部门推动“人工智能+交通运输”典型应用场景落地")
        self.assertEqual(res["source"], "今日头条：示例快讯")
        self.assertIn("首批354个典型应用场景项目", res["text"])
        _, read = links.tool([short_url], {})
        out = read(short_url)
        self.assertNotIn("toutiao", out)

    def test_video_post_returns_title_only_and_never_downloads(self):
        url = "https://www.toutiao.com/video/7690664555134861866/"
        got = []
        with patch.object(net, "request_text", return_value=("", 200, "application/json", VIDEO_INFO_JSON)), \
             patch.object(net, "get_bytes", side_effect=AssertionError("must not download video or cover")), \
             patch.object(links, "summarize") as sm:
            done = links.describe([url], {}, {}, lambda *a, **k: got.append(a))
            self.assertIsNotNone(done)
            self.assertTrue(done.wait(5))
        sm.assert_not_called()
        self.assertEqual(got, [])
        _, read = links.tool([url], {})
        out = read(url)
        self.assertEqual(out["title"], "实拍秋季山谷延时摄影：云海翻涌全过程")
        self.assertEqual(out["video_duration"], 185)
        self.assertIn("未下载视频", out["partial"])
        self.assertNotIn("toutiao", out)

    def test_mostly_image_weitoutiao_uses_vision_summary_while_text_article_uses_text_summary(self):
        # 1. Mostly-image 微头条 -> vision summary
        w_url = "https://www.toutiao.com/w/1810000000000001/"
        got_w = []
        with patch.object(net, "request_text", return_value=(w_url, 200, "text/html", WEITOUTIAO_SSR_HTML)), \
             patch.object(net, "get_bytes", return_value=(JPEG_BYTES, "image/jpeg")), \
             patch("wxbot.infra.llm.complete", return_value="清单包含帐篷、睡袋、防潮垫和营地灯。"):
            done = links.describe([w_url], {}, {}, lambda u, text: got_w.append((u, text)))
            self.assertIsNotNone(done)
            self.assertTrue(done.wait(5))
        self.assertEqual(got_w, [(w_url, "清单包含帐篷、睡袋、防潮垫和营地灯。")])
        _, read = links.tool([w_url], {})
        out = read(w_url)
        self.assertEqual(out["image_count"], 3)
        self.assertEqual(out["image_summary"], "清单包含帐篷、睡袋、防潮垫和营地灯。")

        # 2. Long text article with an image -> text summary only (no image download)
        a_url = "https://www.toutiao.com/article/7713844361796108800/"
        got_a = []
        with patch.object(net, "request_text", side_effect=[
                ("", 404, "application/json", ""),
                (a_url, 200, "text/html", ARTICLE_SSR_HTML),
             ]), \
             patch.object(toutiao, "summarize_images", side_effect=AssertionError("should not summarize decorative images")), \
             patch.object(links, "summarize", return_value="多城轨道交通客流创新高，运营方将加密直达快线。"):
            done = links.describe([a_url], {}, {}, lambda u, text: got_a.append((u, text)))
            self.assertTrue(done.wait(5))
        self.assertEqual(got_a, [(a_url, "多城轨道交通客流创新高，运营方将加密直达快线。")])


if __name__ == "__main__":
    unittest.main()
