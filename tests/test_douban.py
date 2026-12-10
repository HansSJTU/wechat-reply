"""Offline unit tests for Douban (豆瓣): subjects (movie/book/music), reviews, notes, group topics
with top replies, m.douban.com & dispatch URLs, HTML fallback, and sec/login wall errors."""
import json
import os
import unittest
from unittest.mock import patch

from wxbot.features import links
from wxbot.infra import net
from wxbot.readers import douban

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
MOVIE_JSON = open(os.path.join(FIXTURES, "douban_movie_rexxar.json"), encoding="utf-8").read()
BOOK_HTML = open(os.path.join(FIXTURES, "douban_book_web.html"), encoding="utf-8").read()
REVIEW_JSON = open(os.path.join(FIXTURES, "douban_review_rexxar.json"), encoding="utf-8").read()
NOTE_JSON = open(os.path.join(FIXTURES, "douban_note_rexxar.json"), encoding="utf-8").read()
TOPIC_BUNDLE = json.loads(open(os.path.join(FIXTURES, "douban_topic_rexxar.json"), encoding="utf-8").read())
SEC_WALL_HTML = open(os.path.join(FIXTURES, "douban_sec_wall.html"), encoding="utf-8").read()


class TestDoubanParsingAndExtraction(unittest.TestCase):
    def setUp(self):
        links._pages.clear()

    def test_url_parsing_desktop_mobile_and_dispatch(self):
        self.assertEqual(
            douban.parse_url("https://m.douban.com/movie/subject/1292052/"),
            {"kind": "subject", "subtype": "movie", "id": "1292052", "web_url": "https://movie.douban.com/subject/1292052/"},
        )
        self.assertEqual(
            douban.parse_url("https://m.douban.com/tv/subject/4922787/"),
            {"kind": "subject", "subtype": "tv", "id": "4922787", "web_url": "https://movie.douban.com/subject/4922787/"},
        )
        self.assertEqual(
            douban.parse_url("https://book.douban.com/review/1967305/"),
            {"kind": "review", "subtype": "book", "id": "1967305", "web_url": "https://book.douban.com/review/1967305/"},
        )
        self.assertEqual(
            douban.parse_url("https://m.douban.com/book/review/1967305/"),
            {"kind": "review", "subtype": "book", "id": "1967305", "web_url": "https://book.douban.com/review/1967305/"},
        )
        self.assertEqual(
            douban.parse_url("https://m.douban.com/note/510202311/"),
            {"kind": "note", "id": "510202311", "web_url": "https://www.douban.com/note/510202311/"},
        )
        self.assertEqual(
            douban.parse_url("https://m.douban.com/group/topic/506776461/"),
            {"kind": "topic", "id": "506776461", "web_url": "https://www.douban.com/group/topic/506776461/"},
        )
        self.assertEqual(
            douban.parse_url("https://www.douban.com/doubanapp/dispatch?uri=%2Fgroup%2Ftopic%2F506776461&_i=1"),
            {"kind": "topic", "id": "506776461", "web_url": "https://www.douban.com/group/topic/506776461/"},
        )
        self.assertEqual(
            douban.parse_url("https://www.douban.com/doubanapp/dispatch/review/1000369"),
            {"kind": "review", "subtype": "", "id": "1000369", "web_url": "https://www.douban.com/review/1000369/"},
        )
        self.assertIsNone(douban.parse_url("https://www.douban.com/"))

    def test_extract_movie_review_note_and_topic_from_rexxar_fixtures(self):
        movie = douban.extract_api_json(
            "https://movie.douban.com/subject/1292052/", json.loads(MOVIE_JSON),
            douban.parse_url("https://movie.douban.com/subject/1292052/"),
        )
        self.assertEqual(movie["title"], "肖申克的救赎")
        self.assertEqual(movie["source"], "豆瓣电影")
        self.assertEqual(movie["date"], "1994")
        self.assertIn("评分：9.7 / 10", movie["text"])
        self.assertIn("导演：弗兰克·德拉邦特", movie["text"])
        self.assertIn("蒂姆·罗宾斯", movie["text"])
        self.assertIn("肖申克监狱", movie["text"])
        self.assertEqual(movie["douban"]["rating"], 9.7)

        review = douban.extract_api_json(
            "https://movie.douban.com/review/1000369/", json.loads(REVIEW_JSON),
            douban.parse_url("https://movie.douban.com/review/1000369/"),
        )
        self.assertEqual(review["title"], "关于希望与自由的重看笔记")
        self.assertEqual(review["source"], "豆瓣影评：影迷甲")
        self.assertEqual(review["date"], "2024-05-12 20:44")
        self.assertIn("评《肖申克的救赎》（打分 5/5）", review["text"])
        self.assertIn("内在秩序", review["text"])

        note = douban.extract_api_json(
            "https://www.douban.com/note/510202311/", json.loads(NOTE_JSON),
            douban.parse_url("https://www.douban.com/note/510202311/"),
        )
        self.assertEqual(note["title"], "秋日书单与手账整理")
        self.assertEqual(note["source"], "豆瓣日记：读者乙")
        self.assertIn("卡片法整理核心论点", note["text"])

        topic = douban.extract_api_json(
            "https://www.douban.com/group/topic/506776461/",
            TOPIC_BUNDLE["topic"],
            douban.parse_url("https://www.douban.com/group/topic/506776461/"),
            comments=TOPIC_BUNDLE["comments"],
            n_replies=3,
        )
        self.assertEqual(topic["title"], "极简搬家复盘：一个人如何半天搞定")
        self.assertEqual(topic["source"], "豆瓣小组「租房生活指南」：楼主丙")
        self.assertIn("按房间贴编号", topic["text"])
        self.assertIn("【热门/前排回复】", topic["text"])
        # Popular comments come first and duplicate id `c1` is not repeated
        self.assertEqual(topic["text"].count("热心组员A"), 1)
        self.assertIn("热心组员A（128赞）", topic["text"])
        self.assertIn("热心组员B（64赞）", topic["text"])
        self.assertIn("路人C（3赞）", topic["text"])
        self.assertNotIn("路人D", topic["text"])  # capped at 3 replies
        self.assertEqual(topic["douban"]["replies"], 3)
        self.assertEqual(douban.read_label(topic), "读取链接 · 3/48 条回复")

    def test_extract_desktop_html_book_and_walls(self):
        url = "https://book.douban.com/subject/25838634/"
        res = links.extract(url, BOOK_HTML)
        self.assertEqual(res["title"], "城市漫步指南")
        self.assertEqual(res["source"], "豆瓣读书")
        self.assertEqual(res["date"], "2024")
        self.assertIn("评分：8.6 / 10（1240人评价）", res["text"])
        self.assertIn("林远", res["text"])
        self.assertIn("独立书店推荐", res["text"])

        with self.assertRaisesRegex(RuntimeError, "安全检测"):
            douban.extract("https://sec.douban.com/c?r=https://movie.douban.com/subject/1/", SEC_WALL_HTML)
        with self.assertRaisesRegex(RuntimeError, "安全检测"):
            douban.extract(url, SEC_WALL_HTML)
        with self.assertRaisesRegex(RuntimeError, "登录"):
            douban.extract("https://accounts.douban.com/passport/login", "<html><title>登录豆瓣</title></html>")
        with self.assertRaisesRegex(RuntimeError, "访问限制|登录"):
            douban.extract(url, "<html><title>没有访问权限</title><body>请登录</body></html>")

    def test_extract_desktop_html_review_note_and_topic(self):
        rev_html = (
            '<html><body><h1>影评标题</h1>'
            '<div class="main-hd"><a class="from">影评作者</a><span class="main-meta">2025-01-02 10:00:00</span></div>'
            '<div class="review-content"><p>第一段评价镜头语言。</p><p>第二段分析人物弧光。</p></div></body></html>'
        )
        rev = douban.extract("https://movie.douban.com/review/1000369/", rev_html)
        self.assertEqual(rev["title"], "影评标题")
        self.assertEqual(rev["source"], "豆瓣影评：影评作者")
        self.assertIn("镜头语言", rev["text"])

        note_html = (
            '<html><body><h1>冬日随笔</h1><a class="note-author">作者A</a><span class="pub-date">2025-12-01 08:30</span>'
            '<div id="link-report"><div class="note"><p>冬天的阳光很柔和。</p></div></div></body></html>'
        )
        note = douban.extract("https://www.douban.com/note/510202311/", note_html)
        self.assertEqual(note["source"], "豆瓣日记：作者A")
        self.assertIn("冬天的阳光很柔和", note["text"])

        topic_html = (
            '<html><body><h1>求助推荐台灯</h1><span class="from"><a>楼主X</a></span>'
            '<div id="link-report"><p>预算三百以内求推荐护眼台灯。</p></div>'
            '<ul><li class="comment-item"><div class="reply-doc"><h4><a>热心甲</a></h4>'
            '<p class="reply-content">选全光谱显色指数高的。</p></div></li></ul></body></html>'
        )
        topic = douban.extract("https://www.douban.com/group/topic/506776461/", topic_html, n_replies=3)
        self.assertIn("护眼台灯", topic["text"])
        self.assertIn("【热心甲】选全光谱显色指数高的。", topic["text"])


class TestDoubanFetch(unittest.TestCase):
    def setUp(self):
        links._pages.clear()

    def test_fetch_topic_via_rexxar_and_read_link(self):
        url = "https://www.douban.com/group/topic/506776461/"
        calls = []

        def fake_req(u, **kw):
            calls.append((u, kw.get("ua"), (kw.get("headers") or {}).get("Referer")))
            if "/comments" in u:
                return u, 200, "application/json", json.dumps(TOPIC_BUNDLE["comments"], ensure_ascii=False)
            return u, 200, "application/json", json.dumps(TOPIC_BUNDLE["topic"], ensure_ascii=False)

        with patch.object(net, "request_text", side_effect=fake_req):
            res = links.fetch(url, {"links": {"douban": {"topic_replies": 2}}})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], net.UA_IOS)
        self.assertIn("m.douban.com/group/topic/506776461/", calls[0][2])
        self.assertIn("热心组员A", res["text"])
        self.assertIn("热心组员B", res["text"])
        self.assertNotIn("路人C", res["text"])

        _, read = links.tool([url], {})
        out = read(url)
        self.assertEqual(out["title"], "极简搬家复盘：一个人如何半天搞定")
        self.assertNotIn("douban", out)

    def test_fetch_falls_back_to_desktop_html_with_referer_when_rexxar_fails(self):
        url = "https://book.douban.com/subject/25838634/"
        calls = []

        def fake_req(u, **kw):
            calls.append((u, kw.get("ua"), (kw.get("headers") or {}).get("Referer")))
            if "rexxar" in u:
                return u, 403, "application/json", "{}"
            return u, 200, "text/html", BOOK_HTML

        with patch.object(net, "request_text", side_effect=fake_req):
            res = links.fetch(url)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1], net.UA_DESKTOP)
        self.assertEqual(calls[1][2], "https://www.douban.com/")
        self.assertEqual(res["title"], "城市漫步指南")
        _, read = links.tool([url], {})
        out = read(url)
        self.assertEqual(out["rating"], 8.6)
        self.assertNotIn("douban", out)

    def test_fetch_404_and_sec_wall_errors(self):
        url = "https://movie.douban.com/subject/1292052/"
        with patch.object(net, "request_text", side_effect=[
            ("https://m.douban.com/rexxar/api/v2/movie/1292052", 403, "text/html", ""),
            ("https://sec.douban.com/c?r=x", 200, "text/html", SEC_WALL_HTML),
        ]):
            self.assertIn("安全检测", links.fetch(url)["error"])

        url404 = "https://movie.douban.com/subject/99999999/"
        with patch.object(net, "request_text", return_value=(url404, 404, "application/json", "{}")):
            self.assertIn("不存在或已被删除", links.fetch(url404)["error"])


if __name__ == "__main__":
    unittest.main()
