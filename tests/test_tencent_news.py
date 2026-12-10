"""Offline unit tests for Tencent News (腾讯新闻): URL parsing, `rain` SSR `window.DATA` and `CollectionPage`
hot-event topics, videos (title + description only, never downloaded), and image-only vision gating."""
import json
import os
import unittest
from unittest.mock import patch

from helpers import JPEG_BYTES

from wxbot.features import links
from wxbot.infra import markup, net, runtime
from wxbot.readers import tencent_news

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
ARTICLE_RAIN_HTML = open(os.path.join(FIXTURES, "tencent_news_article_rain.html"), encoding="utf-8").read()
TOPIC_RAIN_HTML = open(os.path.join(FIXTURES, "tencent_news_topic_rain.html"), encoding="utf-8").read()
VIDEO_RAIN_HTML = open(os.path.join(FIXTURES, "tencent_news_video_rain.html"), encoding="utf-8").read()


def _rain_html(data: dict) -> str:
    return f"<!DOCTYPE html><html><head><script>window.DATA = {json.dumps(data, ensure_ascii=False)};</script></head></html>"


class TestTencentNewsParsingAndExtraction(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.MEDIA.clear()

    def test_host_and_parse_url(self):
        cases = (
            ("https://view.inews.qq.com/a/20261122A07R6C00?shareto=wx&uid=abc&devid=123",
             {"kind": "article", "id": "20261122A07R6C00"}),
            ("https://news.qq.com/rain/a/20261122A07R6C00",
             {"kind": "article", "id": "20261122A07R6C00"}),
            ("https://new.qq.com/rain/a/20261122A07R6C00?from=share",
             {"kind": "article", "id": "20261122A07R6C00"}),
            ("https://view.inews.qq.com/k/20261122A07R6C00",
             {"kind": "article", "id": "20261122A07R6C00"}),
            ("https://view.inews.qq.com/w/20261122A07R6C00",
             {"kind": "article", "id": "20261122A07R6C00"}),
            ("https://view.inews.qq.com/wxn/20261122A07R6C00",
             {"kind": "article", "id": "20261122A07R6C00"}),
            ("https://xw.qq.com/cmsid/20261122A07R6C00",
             {"kind": "article", "id": "20261122A07R6C00"}),
            ("https://news.qq.com/omn/20261122A07R6C00.html",
             {"kind": "article", "id": "20261122A07R6C00"}),
            ("https://view.inews.qq.com/a/UTR2026113031376300?shareto=wx",
             {"kind": "topic", "id": "UTR2026113031376300"}),
            ("https://view.inews.qq.com/hotEvent/UTR2026113031376300?id=UTR2026113031376300&path=a",
             {"kind": "topic", "id": "UTR2026113031376300"}),
            ("https://news.qq.com/rain/a/20261201V05OLU00",
             {"kind": "article", "id": "20261201V05OLU00"}),
        )
        for u, want in cases:
            self.assertEqual(tencent_news.parse_url(u), want, u)

        # Other qq.com products, lookalike hosts, and non-article pages return None
        for non_article in (
            "https://mp.weixin.qq.com/s/abcdef",
            "https://v.qq.com/x/page/v1411um3szs.html",
            "https://evilnews.qq.com.example/rain/a/20261122A07R6C00",
            "https://news.qq.com/",
            "https://news.qq.com/ch/tech",
            "https://news.qq.com/omn/author/8QMd3Hld74cbujbY",
            "https://view.inews.qq.com/a/download",
        ):
            self.assertIsNone(tencent_news.parse_url(non_article), non_article)

    def test_extract_rain_article(self):
        url = "https://news.qq.com/rain/a/20261201A04LQM00"
        res = tencent_news.extract(url, ARTICLE_RAIN_HTML)
        self.assertEqual(res["url"], url)
        self.assertEqual(res["title"], "C919距离用上国产发动机，又近了一步")
        self.assertEqual(res["source"], "腾讯新闻：观察者网")
        self.assertEqual(res["date"], "2026-12-01 07:40")
        self.assertIn("长江-1000A", res["text"])
        self.assertNotIn("VERTICAL_CARD", res["text"])
        self.assertEqual(
            res["tencent"]["image_urls"],
            ["https://inews.gtimg.com/om_bt/O98LWbM95vlKtloyyL_d89Wr4uHelWy3_Zyb7UUj0NTN8AA/641"],
        )
        # Prose article with an inline image: NOT image-only, so skip vision summary by default
        self.assertFalse(tencent_news.needs_image_summary(res))
        self.assertTrue(tencent_news.needs_image_summary(res, {"links": {"tencent": {"image_text_threshold": 0}}}))

    def test_extract_rain_topic(self):
        url = "https://news.qq.com/rain/a/UTR2026113031376300"
        res = tencent_news.extract(url, TOPIC_RAIN_HTML)
        self.assertEqual(res["url"], url)
        self.assertEqual(res["title"], "金正恩对中国进行国事访问")
        self.assertEqual(res["source"], "腾讯新闻专题")
        self.assertRegex(res["date"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}（北京时间）$")
        self.assertIn("【工人日报 · 2026-12-01 08:56】现场画面：金正恩乘专列启程访问中国", res["text"])
        self.assertIn("【央视新闻 · 2026-11-30 15:17】", res["text"])
        self.assertEqual(res["tencent"]["kind"], "topic")

    def test_extract_rain_video(self):
        url = "https://news.qq.com/rain/a/20261201V05OLU00"
        res = tencent_news.extract(url, VIDEO_RAIN_HTML)
        self.assertEqual(res["url"], url)
        self.assertEqual(res["title"], "甘肃一保护区拍到雪豹一家三口：成年雪豹缓步走在碎石坡上 两只幼豹来回奔跑")
        self.assertEqual(res["source"], "腾讯新闻视频：新京报我们视频")
        self.assertEqual(res["date"], "2026-12-01 09:42")
        self.assertIn("红外相机拍到雪豹一家三口", res["text"])
        self.assertIn("未下载视频", res["partial"])
        self.assertEqual(res["tencent"]["kind"], "video")
        self.assertEqual(res["tencent"]["image_urls"], [])

    def test_deleted_and_404_errors(self):
        with self.assertRaisesRegex(RuntimeError, "不存在或已被删除"):
            tencent_news.extract("https://news.qq.com/rain/a/20261122A0000000", _rain_html({"cms_id": "20261122A0000000", "isDeleted": 1}))
        with self.assertRaisesRegex(RuntimeError, "不存在或已被删除"):
            tencent_news.extract("https://h5.news.qq.com/static/babyhome.htm", "<title>404 您访问的页面找不到了_腾讯网</title>")
        self.assertEqual(markup.ld_json('<script type="application/ld+json">{bad</script><script type="application/ld+json">{"@type":"NewsArticle"}</script>'),
                         {"@type": "NewsArticle"})
        self.assertEqual(markup.ld_json("<html></html>"), {})


class TestTencentNewsFetchDescribeAndSources(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.MEDIA.clear()

    def test_fetch_article_and_topic_rain_endpoint(self):
        art_url = "https://view.inews.qq.com/a/20261201A04LQM00?shareto=wx&foo=bar"
        with patch.object(net, "request_text", return_value=(
            "https://news.qq.com/rain/a/20261201A04LQM00", 200, "text/html", ARTICLE_RAIN_HTML,
        )) as req:
            res = links.fetch(art_url)
        self.assertEqual(req.call_args.args[0], "https://news.qq.com/rain/a/20261201A04LQM00")
        self.assertEqual(res["source"], "腾讯新闻：观察者网")
        self.assertEqual(res["date"], "2026-12-01 07:40")
        _, read = links.tool([art_url], {})
        out = read(art_url)
        self.assertNotIn("tencent", out)

        topic_url = "https://view.inews.qq.com/a/UTR2026113031376300"
        with patch.object(net, "request_text", return_value=(
            "https://news.qq.com/rain/a/UTR2026113031376300", 200, "text/html", TOPIC_RAIN_HTML,
        )) as req2:
            res2 = links.fetch(topic_url)
        self.assertEqual(req2.call_args.args[0], "https://news.qq.com/rain/a/UTR2026113031376300")
        self.assertEqual(res2["title"], "金正恩对中国进行国事访问")
        self.assertIn("金正恩乘专列启程访问中国", res2["text"])

    def test_video_post_returns_title_and_desc_only_and_never_downloads(self):
        # 1. Video with description: summarizes description text, never downloads video or cover
        url = "https://view.inews.qq.com/a/20261201V05OLU00?shareto=wx"
        got = []
        with patch.object(net, "request_text", return_value=(
                "https://news.qq.com/rain/a/20261201V05OLU00", 200, "text/html", VIDEO_RAIN_HTML,
             )), \
             patch.object(net, "get_bytes", side_effect=AssertionError("must not download video or cover")), \
             patch.object(links, "summarize", return_value="祁连山保护区红外相机拍到雪豹母子一家三口。"):
            done = links.describe([url], {}, {}, lambda *a, **k: got.append(a))
            self.assertIsNotNone(done)
            self.assertTrue(done.wait(5))
        self.assertEqual(got, [(url, "祁连山保护区红外相机拍到雪豹母子一家三口。")])
        _, read = links.tool([url], {})
        out = read(url)
        self.assertEqual(out["source"], "腾讯新闻视频：新京报我们视频")
        self.assertEqual(out["date"], "2026-12-01 09:42")
        self.assertIn("未下载视频", out["partial"])
        self.assertNotIn("tencent", out)

        # 2. Title-only video (no description, VIDEO_0 duration): does not call summarize or download anything
        v2_url = "https://news.qq.com/rain/a/20261201V05XV200"
        v2_html = _rain_html({
            "cms_id": "20261201V05XV200", "article_type": "56", "isDeleted": 0,
            "title": "西方都叫“宇航员”，为何钱学森坚持中国要叫“航天员”？",
            "abstract": "西方都叫“宇航员”，为何钱学森坚持中国要叫“航天员”？",
            "source": "硅基科展", "pubtime": "2026-12-01 10:00:47",
            "originAttribute": {"VIDEO_0": {"duration": "00:31"}},
        })
        got2 = []
        with patch.object(net, "request_text", return_value=(v2_url, 200, "text/html", v2_html)), \
             patch.object(net, "get_bytes", side_effect=AssertionError("must not download video or cover")), \
             patch.object(links, "summarize") as sm:
            done2 = links.describe([v2_url], {}, {}, lambda *a, **k: got2.append(a))
            self.assertTrue(done2.wait(5))
        sm.assert_not_called()
        self.assertEqual(got2, [])
        _, read2 = links.tool([v2_url], {})
        out2 = read2(v2_url)
        self.assertEqual(out2["video_duration"], 31)
        self.assertIn("仅读到了标题，未下载视频", out2["partial"])

    def test_image_only_article_uses_vision_while_prose_ignores_images(self):
        # 1. Image-only article (numeric ordering of IMG_0, IMG_2, IMG_10 preserved) -> vision summary
        img_url = "https://view.inews.qq.com/k/20261201A0999900"
        img_html = _rain_html({
            "cms_id": "20261201A0999900", "atype": "0", "isDeleted": 0,
            "title": "一图看懂年度科技大事件", "source": "科技图解", "pubtime": "2026-12-01 09:00:00",
            "originContent": {"text": "<p><!--IMG_0--></p><p><!--IMG_2--></p><p><!--IMG_10--></p>"},
            "originAttribute": {
                "IMG_10": {"origUrl": "http://inews.gtimg.example/img10.jpg"},
                "IMG_0": {"origUrl": "https://inews.gtimg.example/img0.jpg"},
                "IMG_2": {"origUrl": "https://inews.gtimg.example/img2.jpg"},
            },
        })
        fetched_imgs = []

        def fake_get_bytes(u, **kw):
            fetched_imgs.append(u)
            return JPEG_BYTES, "image/jpeg"

        got_img = []
        with patch.object(net, "request_text", return_value=("https://news.qq.com/rain/a/20261201A0999900", 200, "text/html", img_html)), \
             patch.object(net, "get_bytes", side_effect=fake_get_bytes), \
             patch("wxbot.infra.llm.complete", return_value="长图按时间线梳理了今年三项关键芯片与大模型突破。"):
            done = links.describe([img_url], {}, {}, lambda u, text: got_img.append((u, text)))
            self.assertIsNotNone(done)
            self.assertTrue(done.wait(5))
        self.assertEqual(
            fetched_imgs,
            ["https://inews.gtimg.example/img0.jpg", "https://inews.gtimg.example/img2.jpg", "https://inews.gtimg.example/img10.jpg"],
        )
        self.assertEqual(got_img, [(img_url, "长图按时间线梳理了今年三项关键芯片与大模型突破。")])
        _, read = links.tool([img_url], {})
        out = read(img_url)
        self.assertEqual(out["image_count"], 3)
        self.assertEqual(out["image_summary"], "长图按时间线梳理了今年三项关键芯片与大模型突破。")

        # 2. Prose article with inline image -> text summary only
        prose_url = "https://news.qq.com/rain/a/20261201A04LQM00"
        got_prose = []
        with patch.object(net, "request_text", return_value=(prose_url, 200, "text/html", ARTICLE_RAIN_HTML)), \
             patch.object(tencent_news, "summarize_images", side_effect=AssertionError("should not summarize decorative images")), \
             patch.object(links, "summarize", return_value="长江-1000A国产发动机验证取得新进展，C919距换装国产动力更近一步。"):
            done = links.describe([prose_url], {}, {}, lambda u, text: got_prose.append((u, text)))
            self.assertTrue(done.wait(5))
        self.assertEqual(got_prose, [(prose_url, "长江-1000A国产发动机验证取得新进展，C919距换装国产动力更近一步。")])


if __name__ == "__main__":
    unittest.main()
