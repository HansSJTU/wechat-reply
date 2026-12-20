"""Unit tests for Zhihu (知乎) answers, columns, questions, pins, WAF handling, and cookie scoping."""
import json
import sys
import threading
import unittest
from unittest.mock import patch

from helpers import JPEG_BYTES, isolate_keys
from test_weblogin import FakeLoginProc, wait_active_done

from ai import keys
from wxbot.app.understand import understand
from wxbot.features import links
from wxbot.infra import net, runtime, weblogin
from wxbot.readers import web, zhihu
from wxbot.transport.local.source import Source


def _zhihu_html(entities: dict, title: str = "示例 - 知乎") -> str:
    payload = json.dumps({"initialState": {"entities": entities}}, ensure_ascii=False)
    return (
        f'<html><head><title>{title}</title></head>'
        f'<body><script id="js-initialData" type="text/json">{payload}</script></body></html>'
    )


ARTICLE_HTML = _zhihu_html({
    "articles": {
        "2106401057098166827": {
            "id": 2106401057098166827,
            "title": "大模型推理优化实践总结",
            "author": {"name": "算法工程师"},
            "created": 1795574692,
            "excerpt": "总结 KV Cache 量化与投机采样的实测收益。",
            "content": "<p>先看 KV Cache 压缩。</p><ul><li>FP8 量化显存减半</li><li>延迟下降 35%</li></ul>",
        }
    }
})

ANSWER_HTML = _zhihu_html({
    "questions": {"19550225": {"id": 19550225, "title": "如何评价这次架构升级？"}},
    "answers": {
        "12224365": {
            "id": 12224365,
            "question": {"id": 19550225, "title": "如何评价这次架构升级？"},
            "author": {"name": "系统架构师"},
            "createdTime": 1795574692,
            "voteupCount": 1820,
            "excerpt": "整体吞吐翻倍，但运维复杂度上升。",
            "content": "<p>从生产压测数据看，吞吐量翻了一倍。</p><figure><figcaption>压测曲线图</figcaption></figure>",
        }
    },
})

QUESTION_HTML = _zhihu_html({
    "questions": {"9988": {"id": 9988, "title": "家用咖啡机怎么选？", "detail": "<p>预算 3000 元以内。</p>"}},
    "answers": {
        "1": {"id": 1, "question": {"id": 9988}, "author": {"name": "甲"}, "voteupCount": 500, "content": "<p>推荐半自动配独立磨豆机。</p>"},
        "2": {"id": 2, "question": {"id": 9988}, "author": {"name": "乙"}, "voteupCount": 1200, "content": "<p>新手直接买全自动更省心。</p>"},
    },
})

PIN_HTML = _zhihu_html({
    "pins": {
        "777": {
            "id": "777",
            "author": {"name": "想法作者"},
            "created": 1795574692,
            "content": [{"type": "text", "content": "今天测试了新版本，速度确实快了不少。"}],
        }
    }
})


class TestZhihu(unittest.TestCase):
    def setUp(self):
        links._pages.clear()

    def test_url_parsing_and_mobile_canonicalization(self):
        self.assertTrue(zhihu.is_zhihu_host("zhuanlan.zhihu.com"))
        self.assertTrue(zhihu.is_zhihu_host("www.zhihu.com"))
        self.assertFalse(zhihu.is_zhihu_host("evilzhihu.com"))

        a = zhihu.parse_url("https://m.zhihu.com/p/2106401057098166827")
        self.assertEqual(a["kind"], "article")
        self.assertEqual(a["fetch_url"], "https://zhuanlan.zhihu.com/p/2106401057098166827")

        ans = zhihu.parse_url("https://m.zhihu.com/question/19550225/answer/12224365")
        self.assertEqual(ans["kind"], "answer")
        self.assertEqual(ans["fetch_url"], "https://www.zhihu.com/question/19550225/answer/12224365")

        # Preserves share_code on zhuanlan.zhihu.com
        z = zhihu.parse_url("https://zhuanlan.zhihu.com/p/2106401057098166827?share_code=oWacN")
        self.assertIn("share_code=oWacN", z["fetch_url"])

    def test_extract_article_answer_question_and_pin(self):
        art = links.extract("https://zhuanlan.zhihu.com/p/2106401057098166827", ARTICLE_HTML)
        self.assertEqual(art["title"], "大模型推理优化实践总结")
        self.assertEqual(art["source"], "知乎专栏：算法工程师")
        self.assertIn("FP8 量化显存减半", art["text"])

        ans = zhihu.extract("https://www.zhihu.com/question/19550225/answer/12224365", ANSWER_HTML)
        self.assertEqual(ans["title"], "如何评价这次架构升级？")
        self.assertEqual(ans["source"], "知乎回答：系统架构师")
        self.assertEqual(ans["zhihu"]["votes"], 1820)
        self.assertIn("吞吐量翻了一倍", ans["text"])
        self.assertIn("图注：压测曲线图", ans["text"])

        q = zhihu.extract("https://www.zhihu.com/question/9988", QUESTION_HTML)
        self.assertEqual(q["title"], "家用咖啡机怎么选？")
        self.assertIn("预算 3000 元以内", q["text"])
        # Highest-voted answer comes first
        self.assertLess(q["text"].index("【乙的回答】"), q["text"].index("【甲的回答】"))

        pin = zhihu.extract("https://www.zhihu.com/pin/777", PIN_HTML)
        self.assertEqual(pin["source"], "知乎想法：想法作者")
        self.assertIn("速度确实快了不少", pin["text"])

    def test_waf_403_and_homepage_redirect_reported_honestly(self):
        zse_html = '<!DOCTYPE html><html><head><meta id="zh-zse-ck" content="abc"></head></html>'
        url = "https://zhuanlan.zhihu.com/p/2106401057098166827"

        # Without cookie -> reports restriction honestly and tells reply model to search by title
        with patch.object(zhihu.keys, "get", return_value=""), \
             patch.object(net, "request_text", return_value=(url, 403, "text/html", zse_html)):
            res = links.fetch(url)
        self.assertIn("未登录", res["error"])
        self.assertIn("按标题上网搜索", res["error"])

        # With expired cookie -> tries API fallback, then reports cookie expired
        links._pages.clear()
        calls = []

        def fake_text(u, **kw):
            calls.append((u, kw.get("cookie_header"), kw.get("cookie_hosts")))
            return u, 403, "text/html", zse_html

        with patch.object(zhihu.keys, "get", return_value="z_c0=old; d_c0=d"), \
             patch.object(net, "request_text", side_effect=fake_text):
            res2 = links.fetch(url)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], "z_c0=old; d_c0=d")
        self.assertEqual(calls[0][2], zhihu.ZHIHU_COOKIE_HOSTS)
        self.assertIn("已失效", res2["error"])

        # Silent redirect to homepage must NOT summarize random feed answers
        links._pages.clear()
        home_html = _zhihu_html({"answers": {"999999": {"id": 999999, "content": "<p>首页随机回答</p>"}}})
        with patch.object(zhihu.keys, "get", return_value=""), \
             patch.object(net, "request_text", return_value=("https://www.zhihu.com/", 200, "text/html", home_html)):
            res3 = links.fetch("https://www.zhihu.com/question/19550225/answer/12224365")
        self.assertIn("error", res3)

    def test_fetch_with_cookie_and_read_link_tool(self):
        url = "https://www.zhihu.com/question/19550225/answer/12224365"
        ans_json = json.dumps({
            "id": 12224365,
            "question": {"id": 19550225, "title": "如何评价这次架构升级？"},
            "author": {"name": "系统架构师"},
            "created_time": 1795574692,
            "voteup_count": 1820,
            "content": "<p>从生产压测数据看，吞吐量翻了一倍。</p>",
        })
        with patch.object(zhihu.keys, "get", return_value="z_c0=valid"), \
             patch.object(net, "request_text", return_value=(url, 200, "application/json", ans_json)):
            _, read = links.tool([url], {})
            out = read(url)
        self.assertEqual(out["title"], "如何评价这次架构升级？")
        self.assertEqual(out["votes"], 1820)
        self.assertIn("吞吐量翻了一倍", out["text"])
        self.assertNotIn("zhihu", out)

    def test_api_json_for_article_and_question_answers(self):
        url = "https://zhuanlan.zhihu.com/p/2106401057098166827"
        api_json = json.dumps({
            "id": "2106401057098166827",
            "title": "API 返回的专栏文章",
            "author": {"name": "作者甲"},
            "created": 1795574692,
            "content": "<p>通过接口直接读到的全文。</p>",
        })

        def fake_text(u, **kw):
            if "zhuanlan.zhihu.com/api/articles/2106401057098166827" in u:
                return u, 200, "application/json", api_json
            raise AssertionError(f"unexpected URL: {u}")

        with patch.object(zhihu.keys, "get", return_value="z_c0=valid"), \
             patch.object(net, "request_text", side_effect=fake_text):
            res = links.fetch(url)
        self.assertEqual(res["title"], "API 返回的专栏文章")
        self.assertIn("通过接口直接读到的全文", res["text"])

        # Question -> /api/v4/questions/{qid}/answers
        qurl = "https://www.zhihu.com/question/9988"
        q_json = json.dumps({
            "data": [
                {"id": 1, "question": {"id": 9988, "title": "咖啡机怎么选？"}, "author": {"name": "甲"}, "content": "<p>半自动更香。</p>"},
                {"id": 2, "question": {"id": 9988, "title": "咖啡机怎么选？"}, "author": {"name": "乙"}, "content": "<p>全自动省心。</p>"},
            ]
        })
        with patch.object(zhihu.keys, "get", return_value="z_c0=valid"), \
             patch.object(net, "request_text", return_value=(qurl, 200, "application/json", q_json)):
            qres = links.fetch(qurl)
        self.assertEqual(qres["title"], "咖啡机怎么选？")
        self.assertIn("【甲的回答】", qres["text"])
        self.assertIn("全自动省心", qres["text"])

    def test_wechat_zhihu_miniprogram_card(self):
        src = object.__new__(Source)
        xml = """<msg><appmsg>
            <title>如何评价这次架构升级？</title>
            <des>系统架构师的回答</des>
            <type>33</type>
            <url>https://mp.weixin.qq.com/mp/waerrpage?appid=wxeb39b10e39bf6b54</url>
            <sourcedisplayname>知乎</sourcedisplayname>
            <weappinfo>
                <appid>wxeb39b10e39bf6b54</appid>
                <pagepath>zhihu/answer?questionId=19550225&amp;answerId=12224365</pagepath>
            </weappinfo>
        </appmsg></msg>"""
        ev = src.appmsg(xml, 33)
        self.assertEqual(ev["url"], "https://www.zhihu.com/question/19550225/answer/12224365")
        line, _ = understand({**ev, "type": "app"}, None)
        self.assertIn("https://www.zhihu.com/question/19550225/answer/12224365", line)
        self.assertTrue(line.startswith("[链接] "))

    def test_unrecognized_zhihu_pages_use_generic_meta(self):
        page = ('<html><head><meta property="og:title" content="机器学习专栏">'
                '<meta property="og:description" content="一个关于机器学习的知乎专栏。"></head><body></body></html>')
        url = "https://www.zhihu.com/column/c_123"
        with patch.object(web, "get_page", return_value=(url, "text/html", page)):
            res = links.fetch(url)
        self.assertEqual(res["title"], "机器学习专栏")
        self.assertNotIn("error", res)


class TestZhihuImagesAndAnswers(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.clear_media()

    def test_login_check_on_a_firewall_page(self):
        with patch.object(zhihu.keys, "get", return_value="z_c0=x"), \
             patch.object(net, "request_text", return_value=("u", 200, "text/html", "<html>安全验证</html>")):
            self.assertEqual(zhihu.check_login()["ok"], False)
            self.assertIn("登录已失效", zhihu.check_login()["detail"])

    def test_images_full_size_once_each_no_formulas(self):
        html = ('<figure><noscript><img src="https://pic1.zhimg.com/v2-aaaa1111_b.jpg"/></noscript>'
                '<img src="data:image/svg+xml;utf8,&lt;svg&gt;" data-original="https://pic1.zhimg.com/v2-aaaa1111_r.jpg?source=1"'
                ' data-actualsrc="https://pic1.zhimg.com/v2-aaaa1111_720w.jpg"/></figure>'
                '<img src="//pic2.zhimg.com/80/v2-bbbb2222_720w.webp"/>'
                '<img src="https://www.zhihu.com/equation?tex=x%5E2" alt="x^2"/>'
                '<img src="https://evil.example.com/v2-cccc3333.jpg"/>')
        self.assertEqual(zhihu._images(html), ["https://pic1.zhimg.com/v2-aaaa1111_r.jpg?source=1",
                                                "https://pic2.zhimg.com/80/v2-bbbb2222_720w.webp"])
        pin = {"content": [{"type": "text", "content": "看图"},
                           {"type": "image", "url": "https://pic3.zhimg.com/v2-dddd4444_r.jpg",
                            "original_url": "https://pic3.zhimg.com/v2-dddd4444.jpg"},
                           {"type": "image", "url": "https://pic3.zhimg.com/v2-dddd4444_720w.jpg"}]}
        self.assertEqual(zhihu._pin_images(pin), ["https://pic3.zhimg.com/v2-dddd4444.jpg"])

    def test_question_reads_the_configured_number_of_answers(self):
        qurl = "https://www.zhihu.com/question/9988"
        data = {"data": [{"id": i, "question": {"id": 9988, "title": "咖啡机怎么选？"}, "author": {"name": f"答主{i}"},
                          "content": f"<p>第{i}个回答。</p>"} for i in range(1, 6)]}
        seen = []

        def fake_text(u, **kw):
            seen.append(u)
            return u, 200, "application/json", json.dumps(data)

        cfg = {"links": {"zhihu": {"question_answers": 5}}}
        with patch.object(zhihu.keys, "get", return_value="z_c0=valid"), \
             patch.object(net, "request_text", side_effect=fake_text):
            res = links.fetch(qurl, cfg)
        self.assertIn("limit=5&", seen[0])
        self.assertIn("【答主5的回答】", res["text"])
        # the SSR page path honours it too
        html = _zhihu_html({"questions": {"9988": {"id": 9988, "title": "咖啡机怎么选？"}},
                            "answers": {str(i): {"id": i, "question": {"id": 9988}, "author": {"name": f"答主{i}"},
                                                 "voteupCount": 10 - i, "content": f"<p>第{i}个回答。</p>"}
                                        for i in range(1, 6)}})
        text = zhihu.extract(qurl, html, n_answers=2)["text"]
        self.assertIn("答主2", text)
        self.assertNotIn("答主3", text)
        self.assertEqual(zhihu.answer_count({"links": {"zhihu": {"question_answers": 99}}}), 20)

    def test_question_answers_share_max_chars_and_get_an_answerer_summary(self):
        qurl = "https://www.zhihu.com/question/9988"
        data = {"data": [{"id": i, "question": {"id": 9988, "title": "咖啡机怎么选？"}, "author": {"name": f"答主{i}"},
                          "content": f"<p>{'长' * 5000 if i == 1 else f'第{i}个回答。'}</p>"} for i in range(1, 4)],
                "paging": {"totals": 42}}
        cfg = {"links": {"zhihu": {"question_answers": 3}, "max_chars": 3000}}
        with patch.object(zhihu.keys, "get", return_value="z_c0=valid"), \
             patch.object(net, "request_text", return_value=(qurl, 200, "application/json", json.dumps(data))):
            res = links.fetch(qurl, cfg)
        # the long first answer is cut so the other two still fit
        self.assertIn("……（后略）", res["text"])
        self.assertIn("【答主3的回答】", res["text"])
        self.assertNotIn("truncated", res)
        self.assertEqual((res["zhihu"]["answers"], res["zhihu"]["total_answers"]), (3, 42))
        self.assertEqual(zhihu.read_label(res), "读取链接 · 3/42 个回答")
        self.assertEqual(zhihu.read_label({"zhihu": {"kind": "answer"}}), "")

        with patch("wxbot.infra.llm.complete", return_value="问咖啡机怎么选。答主1：半自动更香；答主2：全自动省心。") as post:
            out = links.summarize({}, res, cfg)
        self.assertIn("答主1：半自动更香", out)
        self.assertIn("逐个列回答者", json.dumps(post.call_args.args[2:], ensure_ascii=False))
        with patch("wxbot.infra.llm.complete", return_value="文章简介") as post:
            links.summarize({}, {"url": "u", "text": "正文"}, cfg)
        self.assertNotIn("逐个列回答者", json.dumps(post.call_args.args[2:], ensure_ascii=False))

        # the read step's chip says how many answers it read
        saved = []
        st = runtime.Steps(saved.append, clock=lambda: 1.0)
        with patch.object(links, "fetch", return_value=res), patch.object(links, "summarize", return_value="简介"):
            done = links.describe([qurl], {}, cfg, lambda u, t: None, steps=st)
            self.assertTrue(done.wait(5))
        self.assertEqual([x["name"] for x in saved[-1]["steps"]], ["读取链接 · 3/42 个回答", "写简介"])

    def test_answer_budget_is_never_exceeded(self):
        def ans(name, n):
            return {"author": {"name": name}, "content": "字" * n}

        def total(parts):
            return len("\n\n".join(parts))

        # 20 long answers fit 6000 chars at ~290 each; in 3000 the lowest-ranked are dropped, never overflowed
        parts = zhihu._answer_parts([ans(f"答主{i}", 2000) for i in range(20)], 20, 6000)
        self.assertEqual(len(parts), 20)
        self.assertLessEqual(total(parts), 6000)
        parts = zhihu._answer_parts([ans(f"答主{i}", 2000) for i in range(20)], 20, 3000)
        self.assertLessEqual(total(parts), 3000)
        self.assertLess(len(parts), 20)
        self.assertTrue(parts[0].startswith("【答主0的回答】"))
        # a cut answer never ends up longer than the original (2-5 chars over its share)
        parts = zhihu._answer_parts([ans("甲", 1000), ans("乙", 1003)], 2, 1000 + 1000 + 2 * (len("【甲的回答】\n") + 2))
        self.assertEqual(len(parts[1]), len("【乙的回答】\n") + 1000)
        self.assertTrue(parts[1].endswith("……（后略）"))
        self.assertLessEqual(len(parts[1]), len("【乙的回答】\n") + 1003)
        # a zero or negative budget is not "no limit"; None is
        self.assertLessEqual(total(zhihu._answer_parts([ans("甲", 500)], 3, -50)), len("【甲的回答】\n"))
        self.assertEqual(total(zhihu._answer_parts([ans("甲", 9000)], 3, None)), len("【甲的回答】\n") + 9000)

    def test_ssr_question_detail_counts_against_the_budget(self):
        qurl = "https://www.zhihu.com/question/9988"
        html = _zhihu_html({"questions": {"9988": {"id": 9988, "title": "咖啡机怎么选？", "detail": "<p>" + "问" * 1500 + "</p>"}},
                            "answers": {str(i): {"id": i, "question": {"id": 9988}, "author": {"name": f"答主{i}"},
                                                 "voteupCount": 10 - i, "content": "<p>" + "答" * 2000 + "</p>"}
                                        for i in range(1, 4)}})
        res = zhihu.extract(qurl, html, n_answers=3, answer_budget=3000)
        self.assertLessEqual(len(res["text"]), 3000)
        self.assertIn("【答主1的回答】", res["text"])
        self.assertEqual(res["zhihu"]["answers"], res["text"].count("的回答】"))

    def test_questions_and_zvideos_never_go_to_the_image_summary(self):
        imgs = ["https://pic1.zhimg.com/v2-1.jpg"]
        for kind in ("question", "zvideo"):
            self.assertFalse(zhihu.needs_image_summary({"zhihu": {"kind": kind, "image_urls": imgs}, "text": "短"}, {}))
        self.assertTrue(zhihu.needs_image_summary({"zhihu": {"kind": "answer", "image_urls": imgs}, "text": "短"}, {}))

    def test_image_heavy_answer_gets_an_image_summary(self):
        # Empty-text image-only answer: neither treated as an empty page nor skipped for vision summary
        url = "https://www.zhihu.com/question/1/answer/77"
        ans = json.dumps({"id": 77, "question": {"id": 1, "title": "这几张图说明了什么？"}, "author": {"name": "图党"},
                          "content": '<img data-original="https://pic1.zhimg.com/v2-eeee5555_r.jpg"/>'
                                     '<img data-original="https://pic2.zhimg.com/v2-ffff6666_r.jpg"/>'})
        got = []
        with patch.object(zhihu.keys, "get", return_value="z_c0=valid"), \
             patch.object(net, "request_text", return_value=(url, 200, "application/json", ans)), \
             patch.object(net, "get_bytes", return_value=(JPEG_BYTES, "image/jpeg")) as gb, \
             patch("wxbot.infra.llm.complete", return_value="两张截图对比了新旧版本的跑分。"):
            done = links.describe([url], {}, {}, lambda u, text: got.append((u, text)))
            self.assertTrue(done.wait(5))
            _, read = links.tool([url], {})
            out = read(url)
        self.assertNotIn("error", out)
        self.assertEqual(got, [(url, "两张截图对比了新旧版本的跑分。")])
        self.assertEqual(gb.call_count, 2)
        self.assertEqual(gb.call_args.kwargs["headers"]["Referer"], "https://www.zhihu.com/")
        self.assertEqual((out["image_count"], out["image_summary"]), (2, "两张截图对比了新旧版本的跑分。"))
        self.assertNotIn("zhihu", out)

        # switched off: no image call; plenty of text: images still read, unless a text threshold is set
        res = {"zhihu": {"image_urls": ["https://pic1.zhimg.com/v2-1.jpg"]}, "text": "如图。"}
        self.assertFalse(zhihu.needs_image_summary(res, {"links": {"zhihu": {"images": False}}}))
        self.assertTrue(zhihu.needs_image_summary({**res, "text": "长" * 200}, {}))
        self.assertFalse(zhihu.needs_image_summary({**res, "text": "长" * 200}, {"links": {"zhihu": {"image_text_threshold": 150}}}))
        self.assertTrue(zhihu.needs_image_summary(res, {}))

    def test_bare_zc0_cookie_normalization_and_check_login(self):
        bare = "2|1:0|10:1700000000|4:z_c0|92:Mi4xQUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=|abcdef0123"
        self.assertEqual(zhihu.with_cookie_name(""), "")
        self.assertEqual(zhihu.with_cookie_name(bare), f"z_c0={bare}")
        self.assertEqual(zhihu.with_cookie_name(f'"{bare}"'), f'z_c0="{bare}"')
        self.assertEqual(zhihu.with_cookie_name("abcDEF123=="), "z_c0=abcDEF123==")
        self.assertEqual(zhihu.with_cookie_name(f"z_c0={bare}"), f"z_c0={bare}")
        self.assertEqual(zhihu.with_cookie_name("d_c0=d; z_c0=v"), "d_c0=d; z_c0=v")

        self.assertEqual(zhihu.clean_pasted_cookie(f"  Cookie: z_c0={bare}\n"), f"z_c0={bare}")
        self.assertEqual(zhihu.clean_pasted_cookie(f'"z_c0={bare}"'), f"z_c0={bare}")
        self.assertEqual(zhihu.clean_pasted_cookie(f'"{bare}"'), f'"{bare}"')  # value quotes preserved
        self.assertEqual(zhihu.clean_pasted_cookie("Cookie:   "), "")

        seen = []

        def fake_text(u, **kw):
            seen.append((u, kw.get("cookie_header"), kw.get("cookie_hosts")))
            return u, 200, "application/json", json.dumps({"id": "u1", "name": "知乎答主"})

        with patch.object(zhihu.keys, "get", return_value=bare), \
             patch.object(net, "request_text", side_effect=fake_text):
            chk = zhihu.check_login()
        self.assertEqual(chk, {"ok": True, "detail": "已登录：知乎答主"})
        self.assertEqual(seen, [("https://www.zhihu.com/api/v4/me", f"z_c0={bare}", zhihu.ZHIHU_COOKIE_HOSTS)])


class TestZhihuWindowLoginWiring(unittest.TestCase):
    ZC0 = '"2|1:0|10:1796083465|4:z_c0|92:Mi4xQUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=|abcdef0123"'

    def setUp(self):
        links._pages.clear()
        weblogin.cancel_all()
        self.addCleanup(weblogin.cancel_all)
        isolate_keys(self, "ZHIHU_COOKIE")

    def test_window_login_persists_canonical_cookies_and_honors_fallback_hint(self):
        ev = threading.Event()
        payload = json.dumps({
            "status": "ok",
            "cookies": {
                "z_c0": self.ZC0, "d_c0": '"anon_dc0_1|1796083465"',
                "_xsrf": "xsrf_1", "_zap": "zap_1", "q_c1": "qc1_1", "KLBRSID": "drop_me",
            },
        })
        proc = FakeLoginProc(ev, output=payload + "\n", returncode=0)
        with patch.object(sys, "platform", "darwin"), \
             patch.object(weblogin, "ensure_helper", return_value="/fake/web-login"), \
             patch.object(weblogin.subprocess, "Popen", return_value=proc):
            start_out = zhihu.qr_start(timeout=120)
        tok = start_out["token"]
        self.assertEqual(start_out["mode"], "window")
        ev.set()
        wait_active_done(tok)
        res = zhihu.qr_poll(tok)
        self.assertEqual(res, {"state": "ok", "detail": "登录成功"})
        self.assertNotIn("Mi4x", json.dumps(res))

        saved = keys.get("zhihu_cookie")
        self.assertEqual(saved, f'z_c0={self.ZC0}; d_c0="anon_dc0_1|1796083465"; q_c1=qc1_1; _xsrf=xsrf_1; _zap=zap_1')
        self.assertEqual(zhihu._user_cookie(), saved)

        # Missing z_c0 error keeps the manual z_c0 fallback hint; on_logout closes active window
        ev_no = threading.Event()
        ev_no.set()
        with patch.object(sys, "platform", "darwin"), \
             patch.object(weblogin, "ensure_helper", return_value="/fake/web-login"), \
             patch.object(weblogin.subprocess, "Popen",
                          return_value=FakeLoginProc(ev_no, output='{"status":"ok","cookies":{"d_c0":"only"}}\n')):
            t_no = zhihu.qr_start()["token"]
        wait_active_done(t_no)
        r_no = zhihu.qr_poll(t_no)
        self.assertEqual(r_no["state"], "error")
        self.assertIn("z_c0", r_no["detail"])
        self.assertIn("手动粘贴", r_no["detail"])

        p_open = FakeLoginProc(threading.Event())
        with patch.object(sys, "platform", "darwin"), \
             patch.object(weblogin, "ensure_helper", return_value="/fake/web-login"), \
             patch.object(weblogin.subprocess, "Popen", return_value=p_open):
            zhihu.qr_start()
        zhihu.on_logout()
        self.assertTrue(p_open.terminated)

        with self.assertRaises(ValueError):
            zhihu.save_session("d_c0=only_device")
        with self.assertRaises(ValueError):
            zhihu.save_session('z_c0=""')


if __name__ == "__main__":
    unittest.main()
