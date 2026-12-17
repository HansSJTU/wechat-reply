import os
import threading
import unittest
from unittest.mock import patch

from fake_http import StreamResponse
from helpers import temp_store

from wxbot.app.understand import understand
from wxbot.features import links
from wxbot.infra import markup, net
from wxbot.readers import sites, web, zhihu

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

WX_PAGE = """<html><head><meta property="og:title" content="“汉菜姑”下肚，嘴唇紫了！">
<meta property="og:description" content="og desc"></head><body>
<div class="rich_media_content" id="js_content"><p>霉苋菜梗是杭州常见的腌制菜。</p><p>亚硝酸盐会让血红蛋白失去携氧能力。</p></div>
<script>var nickname = htmlDecode("西湖医院 杭州市人民医院");
var createTime = '2026-11-23 16:27';
var msg_desc = htmlDecode("了解腌菜才能更放心吃腌菜。");</script></body></html>"""


class LinksTest(unittest.TestCase):
    def setUp(self):
        links._pages.clear()

    def test_wechat_page_without_the_article_is_fetched_again(self):
        url = "https://mp.weixin.qq.com/s/retry1"
        pages = iter([(url, "text/html", "<html><title>请稍候</title><body>…</body></html>"), (url, "text/html", WX_PAGE)])
        with patch.object(web, "get_page", side_effect=lambda u, s: next(pages)), patch.object(links.time, "sleep"):
            res = links.fetch(url)
        self.assertNotIn("error", res)
        self.assertIn("霉苋菜梗", res["text"])

    def test_a_failed_read_is_not_cached(self):
        url = "https://mp.weixin.qq.com/s/retry2"
        bad = (url, "text/html", "<html><body>no article</body></html>")
        with patch.object(web, "get_page", return_value=bad), patch.object(links.time, "sleep"):
            self.assertIn("没有文章正文", links.fetch(url)["error"])
        with patch.object(web, "get_page", return_value=(url, "text/html", WX_PAGE)):
            self.assertIn("霉苋菜梗", links.fetch(url)["text"])  # read_link right after gets a fresh try

    def test_an_article_whose_page_fails_is_read_through_the_account(self):
        url, bad = "https://mp.weixin.qq.com/s/retry3", "<html><body>no article</body></html>"
        got = {"title": "腌菜", "source": "公众号：西湖医院", "date": "", "description": "", "text": "霉苋菜梗"}
        asked = []
        with patch.object(web, "get_page", side_effect=lambda u, s: (u, "text/html", bad)), patch.object(links.time, "sleep"):
            self.assertIn("没有文章正文", links.fetch(url, article=lambda: None)["error"])
            res = links.fetch(url, article=lambda: asked.append(1) or got)
            self.assertEqual((res["text"], res["url"], "error" in res), ("霉苋菜梗", url, False))
            self.assertEqual(links.fetch(url)["text"], "霉苋菜梗")  # kept for read_link, which has no message at hand
        with patch.object(web, "get_page", side_effect=RuntimeError("HTTP 500")):
            self.assertIn("error", links.fetch("https://example.com/a", article=lambda: asked.append(2) or got))
        with patch.object(web, "get_page", side_effect=lambda u, s: (u, "text/html", WX_PAGE)):
            links.fetch("https://mp.weixin.qq.com/s/fine", article=lambda: asked.append(3) or got)
        self.assertEqual(asked, [1])  # only for a 公众号 page, and only when it failed
        # a page with a description but no text: the article, else what there was
        bare = WX_PAGE.replace("<p>霉苋菜梗是杭州常见的腌制菜。</p><p>亚硝酸盐会让血红蛋白失去携氧能力。</p>", "")
        with patch.object(web, "get_page", side_effect=lambda u, s: (u, "text/html", bare)), \
             patch.object(web, "article_text", return_value=""):
            res = links.fetch("https://mp.weixin.qq.com/s/pics", article=lambda: None)
            self.assertIn("了解腌菜", res["description"])
            self.assertTrue(res["partial"])
            self.assertEqual(links.fetch("https://mp.weixin.qq.com/s/script", article=lambda: got)["text"], "霉苋菜梗")

    def test_find_urls(self):
        t = "看看这个https://mp.weixin.qq.com/s/abc_DEF-1，挺好的。还有 https://a.com/x?y=1&z=2."
        self.assertEqual(links.find_urls(t), ["https://mp.weixin.qq.com/s/abc_DEF-1", "https://a.com/x?y=1&z=2"])
        self.assertEqual(links.find_urls("没有链接"), [])

    def test_readable(self):
        self.assertTrue(net.readable("https://mp.weixin.qq.com/s/x"))
        self.assertFalse(net.readable("https://support.weixin.qq.com/update/"))
        self.assertFalse(net.readable("file:///etc/passwd"))

    def test_private_hosts_refused(self):
        for url in ("http://127.0.0.1:8765/agent", "http://localhost:8765/agent", "http://192.168.31.1/"):
            res = links.fetch(url)
            self.assertIn("PermissionError", res.get("error", ""), url)

    def test_redirect_to_private_refused(self):
        calls = []

        def stream(self, method, url, headers=None, data=None):
            calls.append(url)
            return StreamResponse(url=url, location="http://127.0.0.1:8765/agent" if url.startswith("https://pub") else "")

        with patch.object(net, "_public", side_effect=lambda h: h == "pub.example"), \
                patch("httpx.Client.stream", stream):
            res = links.fetch("https://pub.example/a")
        self.assertIn("127.0.0.1 is not a public address", res["error"])
        self.assertEqual(calls, ["https://pub.example/a"])

    def test_extract_wechat_article(self):
        res = links.extract("https://mp.weixin.qq.com/s/x", WX_PAGE)
        self.assertEqual(res["title"], "“汉菜姑”下肚，嘴唇紫了！")
        self.assertEqual(res["source"], "公众号：西湖医院 杭州市人民医院")
        self.assertEqual(res["date"], "2026-11-23 16:27")
        self.assertEqual(res["description"], "了解腌菜才能更放心吃腌菜。")
        self.assertIn("亚硝酸盐", res["text"])

    def test_wechat_verification_page(self):
        with self.assertRaises(RuntimeError):
            links.extract("https://mp.weixin.qq.com/s/x", "<html>环境异常 完成验证后即可继续访问</html>")

    def test_fetch_caches_and_clips(self):
        page = WX_PAGE.replace("霉苋菜梗是杭州常见的腌制菜。", "长" * 9000)
        with patch.object(web, "get_page", return_value=("https://mp.weixin.qq.com/s/x", "text/html", page)) as g:
            a = links.fetch("https://mp.weixin.qq.com/s/x", {"links": {"max_chars": 100}})
            b = links.fetch("https://mp.weixin.qq.com/s/x", {"links": {"max_chars": 100}})
        self.assertEqual(g.call_count, 1)
        self.assertEqual(len(a["text"]), 100)
        self.assertTrue(a["truncated"])
        self.assertEqual(a, b)

    def test_tool_only_opens_chat_urls(self):
        chat = ["https://mp.weixin.qq.com/s?__biz=MzA&mid=1&idx=1&sn=abc&chksm=99#rd"]
        spec, read = links.tool(chat)
        self.assertEqual(spec["name"], "read_link")
        with patch.object(links, "fetch", side_effect=lambda u, cfg=None, **kw: {"url": u, "text": "ok"}) as f:
            self.assertIn("error", read("https://evil.example/?q=secret"))
            f.assert_not_called()
            self.assertEqual(read(chat[0])["text"], "ok")
            read("https://mp.weixin.qq.com/s?__biz=MzA&mid=1&idx=1&sn=abc")  # the model dropped the tail
            self.assertEqual(f.call_args_list[-1].args[0], chat[0])
        self.assertEqual(links.tool([]), (None, None))
        self.assertEqual(links.tool(chat, {"links": {"enabled": False}}), (None, None))
        self.assertEqual(links.tool(["https://support.weixin.qq.com/update/"]), (None, None))

    def test_read_link_waits_less_than_a_platform_prefetch(self):
        """A slow 哔哩哔哩 prefetch may wait 6 × timeout_seconds; read_link (the reply is waiting) only
        timeout_seconds + 5, then fetches the page itself."""
        url = "https://www.bilibili.com/video/BV1WaitTest01"
        waits = []

        class SlowPrefetch:
            def wait(self, timeout=None):
                waits.append(timeout)
                return False

        _, read = links.tool([url])
        links._pages.inflight[url] = SlowPrefetch()
        try:
            with patch.object(links, "_platform_fetch",
                              return_value={"url": url, "title": "t", "source": "", "date": "",
                                            "description": "", "text": "字幕"}):
                self.assertEqual(read(url)["text"], "字幕")
        finally:
            links._pages.clear()
        self.assertEqual(waits, [20.0])
        self.assertEqual(links._wait_seconds(url, sites.settings({})), 95.0)  # a prefetch still waits long

    def test_understand_link_line(self):
        ev = {"type": "app", "app_type": 5, "title": "标题", "description": "摘要", "source_name": "某公众号",
              "url": "https://mp.weixin.qq.com/s/x"}
        text, _ = understand(ev, None)
        self.assertEqual(text, "[链接] 标题 — 摘要（某公众号） https://mp.weixin.qq.com/s/x")
        self.assertEqual(links.find_urls(text), ["https://mp.weixin.qq.com/s/x"])
        transfer = {"type": "app", "app_type": 2000, "title": "微信转账", "url": "https://support.weixin.qq.com/x"}
        self.assertTrue(understand(transfer, None)[0].startswith("[链接/文件]"))

    def test_describe_appends_summary_to_db(self):
        _, store = temp_store(self)
        line = "[链接] 标题 https://mp.weixin.qq.com/s/x"
        mid = store.add("c", "user", line, at=1.0)
        store.add_memory_raw(mid, "c", 1.0, "user", line)
        done = threading.Event()

        def on_summary(url, text):
            store.append_text(mid, f"\n简介：{text}")
            done.set()

        with patch.object(links, "fetch", return_value={"url": "u", "text": "正文"}) as f, \
                patch.object(links, "summarize", return_value="腌菜要腌满20天再吃。") as sm:
            links.describe(links.find_urls(line) + ["https://support.weixin.qq.com/x"], {}, {}, on_summary)
            self.assertTrue(done.wait(5))
        f.assert_called_once()  # the WeChat placeholder page is not read
        sm.assert_called_once()
        want = line + "\n简介：腌菜要腌满20天再吃。"
        self.assertEqual(store.history("c", 0)[0]["text"], want)
        raw = store.db.execute("select text from memory_raw_docs where msg_id = ?", (mid,)).fetchone()[0]
        self.assertEqual(raw, want)

    def test_summarize_skips_unreadable_pages(self):
        self.assertEqual(links.summarize({}, {"url": "u", "error": "x"}), "")
        self.assertEqual(links.summarize({}, {"url": "u", "text": "", "partial": "只有摘要"}), "")

    def test_js_disabled_noscript_page_is_not_summarized(self):
        html_noscript = (
            "<html><head><title>视频 - 微博</title></head><body>"
            "<noscript>当前浏览器不支持 JavaScript 脚本，无法正常使用星球视频。</noscript>"
            "<div id='app'></div></body></html>"
        )
        html_div = "<html><head><title>App</title></head><body><div>当前浏览器不支持 JavaScript 脚本，请启用 JavaScript。</div></body></html>"
        for i, page in enumerate((html_noscript, html_div)):
            u = f"https://example.com/spa/{i}"
            with patch.object(web, "get_page", return_value=(u, "text/html", page)):
                res = links.fetch(u)
            self.assertEqual(res["text"], "")
            self.assertIn("error", res)
            self.assertEqual(links.summarize({}, res), "")

    def test_cookie_scoping_outbound_and_set_cookie_across_redirect(self):
        seen_headers = []

        def fake_stream(client, method, url, headers=None, **kw):
            seen_headers.append((url, dict(headers or {})))
            if "bilibili.com" in url:
                return StreamResponse(
                    url=url, location="https://other.example/end",
                    set_cookies=["SESSDATA=s1; Path=/; HttpOnly", "bili_jct=j1; Path=/"],
                )
            return StreamResponse({"code": 0}, url=url, set_cookies=["evil=dropme; Path=/"])

        with patch.object(net, "_public", return_value=True), \
             patch("httpx.Client.stream", fake_stream):
            final, data, cookies = net.request_json_cookies(
                "https://passport.bilibili.com/step",
                cookie_header="SESSDATA=topsecret",
                cookie_hosts=("bilibili.com",),
            )
            plain_final, plain_data = net.request_json("https://passport.bilibili.com/step")
        self.assertEqual((final, data), ("https://other.example/end", {"code": 0}))
        self.assertEqual((plain_final, plain_data), ("https://other.example/end", {"code": 0}))
        self.assertEqual(cookies, ["SESSDATA=s1; Path=/; HttpOnly", "bili_jct=j1; Path=/"])
        # Outbound Cookie header is sent to cookie_hosts only and stripped on cross-domain redirect
        self.assertEqual(seen_headers[0][1].get("Cookie"), "SESSDATA=topsecret")
        self.assertNotIn("Cookie", seen_headers[1][1])

    def test_reader_dispatch_ua_wait_and_unknown_redirector(self):
        # net.url_in matches exact + subdomain hosts only, rejecting lookalikes and non-http schemes
        self.assertTrue(net.url_in("https://m.xiaohongshu.com/explore/abc", ("xiaohongshu.com",)))
        for bad in ("https://evilxiaohongshu.com/a", "https://example.com/?next=xiaohongshu.com", "file:///etc/passwd"):
            self.assertFalse(net.url_in(bad, ("xiaohongshu.com",)), bad)

        # Per-hop UA switches from reader table (iOS for xhs/t.cn, desktop for b23.tv, MicroMessenger for mp)
        seen_ua = []

        def fake_stream(client, method, url, headers=None, **kw):
            seen_ua.append((url, headers["User-Agent"]))
            loc = {"http://xhslink.com/a/1": "https://www.rednote.com/discovery/item/abc",
                   "https://b23.tv/abc": "https://www.bilibili.com/video/BV1x",
                   "http://t.cn/abc": "https://h5.video.weibo.com/show/1"}.get(url, "")
            return StreamResponse("<html>ok</html>", url=url, location=loc)

        with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", fake_stream):
            web.get_page("http://xhslink.com/a/1", sites.DEFAULTS)
            web.get_page("https://mp.weixin.qq.com/s/abc", sites.DEFAULTS)
            self.assertEqual(net.resolve_url("https://b23.tv/abc"), "https://www.bilibili.com/video/BV1x")
            self.assertEqual(net.resolve_url("http://t.cn/abc"), "https://h5.video.weibo.com/show/1")
        ua_by = dict(seen_ua)
        self.assertEqual((ua_by["http://xhslink.com/a/1"], ua_by["https://www.rednote.com/discovery/item/abc"]),
                         (net.UA_IOS, net.UA_IOS))
        self.assertEqual((ua_by["https://b23.tv/abc"], ua_by["https://www.bilibili.com/video/BV1x"]),
                         (net.UA_DESKTOP, net.UA_DESKTOP))
        self.assertEqual(ua_by["http://t.cn/abc"], net.UA_IOS)
        self.assertIn("MicroMessenger", ua_by["https://mp.weixin.qq.com/s/abc"])

        # _wait_seconds scales by reader `waits` (plain = t+5, single-page = t+5, multi-step = waits*t+5)
        s = sites.settings({})
        t = float(s["timeout_seconds"])
        self.assertEqual(links._wait_seconds("https://example.com/a", s), t + 5)
        self.assertEqual(links._wait_seconds("https://v.douyin.com/abc", s), 5 * t + 5)
        self.assertGreater(links._wait_seconds("https://www.zhihu.com/question/1", s), 5 * t)

        # Unknown shortener redirecting to a registered reader dispatches to that reader's fetch()
        final = "https://www.zhihu.com/question/19550225"
        got = {"url": final, "title": "q", "source": "知乎问题", "date": "", "description": "", "text": "答"}
        with patch.object(web, "get_page", return_value=(final, "text/html", "<html></html>")), \
             patch.object(zhihu, "fetch", return_value=got) as zf:
            res = links.fetch("https://short.example.com/x")
        self.assertEqual((zf.call_args.args[0], res["title"]), (final, "q"))

    def test_meta_attributes_in_either_order(self):
        html = (
            '<meta content="2026-11-30" name="publishdate">'
            '<meta data-name="publishdate" content="wrong">'
            '<meta property=og:site_name content=示例网>'
        )
        self.assertEqual(markup.meta(html, "publishdate"), "2026-11-30")
        self.assertEqual(markup.meta(html, "og:site_name"), "示例网")

    def test_extract_news_fixtures(self):
        cases = (
            ("news_huanqiu.html", "https://china.huanqiu.com/article/4UErr3i0V74",
             "习近平对法治宣传教育工作作出重要指示", "环球网", "",
             "习近平对法治宣传教育工作作出重要指示强调",
             ("4UErr3i0V74", "china.huanqiu.com", "/e3pmh1nnq", "<article>", "weishaopu@huanqiu.com")),
            ("news_qq.html", "https://view.inews.qq.com/a/20261122A07R6C00",
             "注意，血压130/80不是“正常”了！新版指南给出预警", "腾讯新闻", "2026-11-22",
             "我国高血压患者约2.45亿",
             ("听全文", "生成AI播客", "问AI", "免责声明")),
            ("news_cctv.html", "https://news.cctv.com/2026/12/01/ARTI5XPBTbuggPsblAS8wJlm261201.shtml",
             "我国已建成幸福河湖5522条", "", "2026-12-01",
             "央视网消息：国务院新闻办11月30日举行新闻发布会",
             ("新闻频道", "正在加载", "htmlVideoCode", "返回央视网首页", "扫一扫")),
            ("news_yicai.html", "https://www.yicai.com/news/103460806.html",
             "A股放量回升，科创50指数站上60日线，跨年行情可期", "", "2026-11-30",
             "11月30日A股延续了11月27日的反弹",
             ("- 微信", "- 微博", "第一财经广告合作", "一财最热")),
            ("news_10jqka.html", "https://news.10jqka.com.cn/20261123/c682124586.shtml",
             "英伟达董事会恢复黄仁勋总裁兼首席执行官职务", "同花顺财经", "2026-11-23",
             "英伟达（NVDA）官网公告称", ()),
            ("news_guancha.html", "https://m.guancha.cn/ZhengZhi/2026_12_01_910556.shtml",
             "美国想卡中国芯片，华尔街却看到了另一种结果-观察者网", "", "2026-12-01",
             "美国芯片限制适得其反？摩根大通预计中国AI芯片两年后可自供八成",
             ("Copyright", "C919距离用上国产发动机")),
        )
        for fname, url, title, source, date, head, forbidden in cases:
            with self.subTest(fixture=fname):
                page = open(os.path.join(FIXTURES, fname), encoding="utf-8").read()
                res = links.extract(url, page)
                self.assertEqual(res["title"], title)
                self.assertEqual(res["source"], source)
                self.assertEqual(res["date"], date)
                self.assertTrue(res["text"].startswith(head), res["text"][:120])
                for noise in forbidden:
                    self.assertNotIn(noise, res["text"])
        qq_text = links.extract("https://view.inews.qq.com/a/20261122A07R6C00",
                                open(os.path.join(FIXTURES, "news_qq.html"), encoding="utf-8").read())["text"]
        self.assertIn("《2026版全球高血压实践指南》", qq_text)
        self.assertIn("正常高值", qq_text)

    def test_cloudflare_challenge_is_said_plainly(self):
        def fake_stream(client, method, url, headers=None, **kw):
            r = StreamResponse("<html>Just a moment...</html>", url=url, status=403)
            if "cf" in url:
                r.headers["cf-mitigated"] = "challenge"
            return r

        with patch.object(net, "_public", return_value=True), patch("httpx.Client.stream", fake_stream):
            walled = links.fetch("https://cf.example.com/a")
            plain = links.fetch("https://other.example.com/a")
        self.assertEqual(walled["error"], "网站要先过人机验证（Cloudflare），机器打不开")
        self.assertEqual(plain["error"], "RuntimeError: HTTP 403")

    def test_host_rewrite(self):
        self.assertEqual(
            web._rewrite_url("https://m.10jqka.com.cn/20261123/c682124586.shtml?from=wx"),
            "https://news.10jqka.com.cn/20261123/c682124586.shtml?from=wx",
        )
        self.assertEqual(
            web._rewrite_url("https://www.guancha.cn/ZhengZhi/2026_12_01_910556.shtml"),
            "https://m.guancha.cn/ZhengZhi/2026_12_01_910556.shtml",
        )
        self.assertEqual(web._rewrite_url("https://m.10jqka.com.cn/"), "https://m.10jqka.com.cn/")
        self.assertEqual(web._rewrite_url("https://mp.weixin.qq.com/s/abc"), "https://mp.weixin.qq.com/s/abc")

        for share_url, want_url, fname, want_date in (
            ("https://m.10jqka.com.cn/20261123/c682124586.shtml",
             "https://news.10jqka.com.cn/20261123/c682124586.shtml", "news_10jqka.html", "2026-11-23"),
            ("https://www.guancha.cn/ZhengZhi/2026_12_01_910556.shtml",
             "https://m.guancha.cn/ZhengZhi/2026_12_01_910556.shtml", "news_guancha.html", "2026-12-01"),
        ):
            html = open(os.path.join(FIXTURES, fname), encoding="utf-8").read().encode("utf-8")
            seen = []
            with patch.object(net, "_request", side_effect=lambda u, **kw: (seen.append(u), (u, 200, "text/html", html, "utf-8"))[1]):
                res = links.fetch(share_url)
            self.assertEqual(seen, [want_url])
            self.assertEqual(res["date"], want_date)


if __name__ == "__main__":
    unittest.main()
