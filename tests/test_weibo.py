"""Unit tests for Weibo (微博) posts, longtext, reposts, articles, images, videos, and visitor cookies."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fake_transport import fake_transport
from helpers import JPEG_BYTES, MP4_BYTES, isolate_keys, temp_store
from test_weblogin import FakeLoginProc, wait_active_done

from ai import keys
from wxbot.features import links
from wxbot.infra import net, runtime, weblogin
from wxbot.media import videos
from wxbot.readers import weibo

GEN_VISITOR_BODY = (
    'window.visitor_gray_callback && visitor_gray_callback('
    '{"retcode":20000000,"msg":"succ","data":{"sub":"_2AkVisitorSub","subp":"0033VisitorSubp"}});'
)

LONG_POST_JSON = {
    "ok": 1,
    "idstr": "5369165672350942",
    "mblogid": "Rt1jx9RAq",
    "created_at": "Wed Nov 25 15:38:33 +0800 2026",
    "isLongText": True,
    "text_raw": "截断的前半段...",
    "user": {"idstr": "7904843441", "screen_name": "科技观察"},
    "retweeted_status": {
        "idstr": "5369100000000001",
        "mblogid": "Rt0ORIG01",
        "isLongText": False,
        "text_raw": "原博主发布的完整实验结果与数据。",
        "user": {"idstr": "10001", "screen_name": "实验室官方"},
    },
}

ARTICLE_DETAIL_JSON = {
    "code": "100000",
    "msg": "success",
    "data": {
        "title": "芯片供应链最新复盘",
        "userinfo": {"screen_name": "财经评论员"},
        "create_at_unix": 1795574692,
        "introduction": "深度分析本季度晶圆厂产能与价格走势。",
        "content": "<p>第一部分讨论先进制程良率提升。</p><p>第二部分分析库存拐点与明年预期。</p>",
        "is_pay": 0,
        "is_article_free": 1,
    },
}


class TestWeibo(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.clear_media()
        weibo._visitor_cache = (0.0, "")

    def test_url_parsing(self):
        self.assertEqual(weibo.parse_url("https://weibo.com/7904843441/Rt1jx9RAq"),
                         {"kind": "status", "id": "Rt1jx9RAq", "uid": "7904843441"})
        self.assertEqual(weibo.parse_url("https://share.api.weibo.cn/share/999,5369165672350942.html"),
                         {"kind": "status", "id": "5369165672350942"})
        self.assertEqual(weibo.parse_url("https://card.weibo.com/article/m/show/id/1022:2309405369239065460957"),
                         {"kind": "article", "oid": "2309405369239065460957"})
        self.assertEqual(weibo.parse_url("https://weibo.com/ttarticle/p/show?id=2309405369239065460957"),
                         {"kind": "article", "oid": "2309405369239065460957"})
        # Profile URL should not be misparsed as a post
        self.assertIsNone(weibo.parse_url("https://weibo.com/u/7904843441"))
        self.assertEqual(weibo.parse_url("https://weibo.com/3238729482/5368419571729010?wm=3333_2001"),
                         {"kind": "status", "id": "5368419571729010", "uid": "3238729482"})
        # profile tabs under /{uid}/ are pages of the user's, not posts
        for tab in ("follow", "fans", "profile", "following", "photos", "like", "fav", "12345"):
            self.assertIsNone(weibo.parse_url(f"https://weibo.com/7904843441/{tab}"), tab)

    def test_visitor_bootstrap_longtext_and_retweet(self):
        visitor_calls = []

        def fake_text(url, method="GET", **kw):
            if "passport.weibo.com/visitor/genvisitor2" in url:
                visitor_calls.append(1)
                return url, 200, "application/javascript", GEN_VISITOR_BODY
            if "ajax/statuses/show?id=Rt1jx9RAq" in url:
                self.assertIn("SUB=_2AkVisitorSub", kw.get("cookie_header", ""))
                self.assertEqual(kw.get("cookie_hosts"), weibo.WEIBO_COOKIE_HOSTS)
                return url, 200, "application/json", json.dumps(LONG_POST_JSON)
            if "ajax/statuses/longtext?id=Rt1jx9RAq" in url:
                return url, 200, "application/json", json.dumps({
                    "ok": 1, "data": {"longTextContent": "这是完整展开后的长微博正文，包含详细分析结论。"}
                })
            raise AssertionError(f"unexpected URL: {url}")

        url = "https://t.cn/A6testwb"
        with patch.object(net, "resolve_url", return_value="https://weibo.com/7904843441/Rt1jx9RAq"), \
             patch.object(net, "request_text", side_effect=fake_text), \
             patch.object(weibo.keys, "get", return_value=""):
            res = links.fetch(url)

        self.assertEqual(len(visitor_calls), 1)
        self.assertEqual(res["source"], "微博：科技观察")
        self.assertEqual(res["date"], "2026-11-25 15:38（北京时间）")
        self.assertIn("完整展开后的长微博正文", res["text"])
        self.assertIn("转发 @实验室官方：", res["text"])
        self.assertIn("原博主发布的完整实验结果", res["text"])

    def test_visitor_retry_on_sina_visitor_system_gate(self):
        attempts = {"show": 0, "gen": 0}
        weibo._visitor_cache = (time.time(), "SUB=stale_token")

        def fake_text(url, method="GET", **kw):
            if "genvisitor2" in url:
                attempts["gen"] += 1
                return url, 200, "text/plain", GEN_VISITOR_BODY
            if "ajax/statuses/show" in url:
                attempts["show"] += 1
                if attempts["show"] == 1:
                    return url, 200, "text/html", "<html><title>Sina Visitor System</title></html>"
                self.assertIn("_2AkVisitorSub", kw.get("cookie_header", ""))
                return url, 200, "application/json", json.dumps({
                    "ok": 1, "idstr": "123", "mblogid": "Abc123",
                    "text_raw": "重试后读到的正文内容。", "user": {"screen_name": "测试号"},
                })
            raise AssertionError(url)

        with patch.object(net, "request_text", side_effect=fake_text), \
             patch.object(weibo.keys, "get", return_value=""):
            res = links.fetch("https://m.weibo.cn/detail/123")
        self.assertEqual(attempts, {"show": 2, "gen": 1})
        self.assertIn("重试后读到的正文内容", res["text"])

    def test_weibo_article_card_detail(self):
        weibo._visitor_cache = (time.time(), "SUB=_2AkVisitorSub")

        def fake_text(url, **kw):
            if "card.weibo.com/article/m/aj/detail?id=2309405369239065460957" in url:
                return url, 200, "application/json", json.dumps(ARTICLE_DETAIL_JSON)
            raise AssertionError(url)

        with patch.object(net, "request_text", side_effect=fake_text), \
             patch.object(weibo.keys, "get", return_value=""):
            res = links.fetch("https://weibo.com/ttarticle/p/show?id=2309405369239065460957")

        self.assertEqual(res["title"], "芯片供应链最新复盘")
        self.assertEqual(res["source"], "微博文章：财经评论员")
        self.assertIn("先进制程良率提升", res["text"])
        self.assertIn("库存拐点", res["text"])

    def test_posts_with_images_are_read_whatever_their_length(self):
        res = {"weibo": {"image_urls": ["https://wx1.sinaimg.cn/large/a.jpg"]}, "text": "长" * 300}
        self.assertTrue(weibo.needs_image_summary(res, {}))
        self.assertFalse(weibo.needs_image_summary(res, {"links": {"weibo": {"image_text_threshold": 120}}}))
        self.assertTrue(weibo.needs_image_summary({**res, "text": "短"}, {"links": {"weibo": {"image_text_threshold": 120}}}))
        self.assertFalse(weibo.needs_image_summary({**res, "weibo": {"image_urls": [], "video_urls": ["v"]}}, {}))

    def test_weibo_image_heavy_and_short_video_describe_and_read_link(self):
        weibo._visitor_cache = (time.time(), "SUB=_2AkVisitorSub")
        img_post = {
            "ok": 1, "idstr": "9001", "mblogid": "ImgPost01",
            "text_raw": "#摄影# 分享图片",
            "user": {"idstr": "1", "screen_name": "摄影君"},
            "pic_ids": ["p1", "p2", "008CXUSRly1abc"],
            "pic_infos": {
                "p1": {"large": {"url": "http://wx1.sinaimg.cn/large/p1.jpg"}},
                "p2": {"large": {"url": "https://wx2.sinaimg.cn/large/p2.jpg"}},
            },
        }
        iurl = "https://weibo.com/1/ImgPost01"
        got_img = []
        with patch.object(net, "request_text", return_value=(iurl, 200, "application/json", json.dumps(img_post))), \
             patch.object(weibo.keys, "get", return_value=""), \
             patch.object(net, "get_bytes", return_value=(JPEG_BYTES, "image/jpeg")) as gb, \
             patch("wxbot.infra.llm.complete", return_value="两张西湖日落航拍图。"):
            done = links.describe([iurl], {}, {}, lambda u, text: got_img.append((u, text)))
            self.assertIsNotNone(done)
            self.assertTrue(done.wait(5))
        self.assertEqual(got_img, [(iurl, "两张西湖日落航拍图。")])
        self.assertEqual(gb.call_args.kwargs["headers"]["Referer"], "https://weibo.com/")
        _, read = links.tool([iurl], {})
        out = read(iurl)
        self.assertEqual(out["image_count"], 3)
        self.assertEqual(out["image_summary"], "两张西湖日落航拍图。")
        self.assertNotIn("weibo", out)

        # Short video post
        vid_post = {
            "ok": 1, "idstr": "9002", "mblogid": "VidPost02",
            "text_raw": "#航天# 分享视频",
            "user": {"idstr": "2", "screen_name": "航天号"},
            "page_info": {
                "object_type": "video",
                "media_info": {
                    "duration": 29,
                    "mp4_sd_url": "http://f.video.weibocdn.com/sd.mp4",
                    "mp4_720p_mp4": "https://f.video.weibocdn.com/hd.mp4",
                },
            },
        }
        vurl = "https://weibo.com/2/VidPost02"
        got_vid = []
        with tempfile.TemporaryDirectory() as d:
            mp4 = os.path.join(d, "wb_vid.mp4")
            with patch.object(net, "request_text", return_value=(vurl, 200, "application/json", json.dumps(vid_post))), \
                 patch.object(weibo.keys, "get", side_effect=lambda k: "video-key" if k in ("ark_api_key", "openrouter_api_key") else ""), \
                 patch.object(runtime, "media_path", return_value=mp4), \
                 patch.object(net, "get_bytes", return_value=(MP4_BYTES, "video/mp4")), \
                 patch.object(videos, "summarize_video", return_value="航天员在空间站展示太空小蛋糕。"):
                done = links.describe(
                    [vurl], {}, {},
                    lambda u, text, video_path=None: got_vid.append((u, text, video_path)),
                    chat="wxid_u", local_id=9,
                )
                self.assertTrue(done.wait(5))
            self.assertEqual(got_vid, [(vurl, "航天员在空间站展示太空小蛋糕。", mp4)])
            _, read = links.tool([vurl], {})
            out_v = read(vurl)
            self.assertEqual(out_v["video_duration"], 29)
            self.assertEqual(out_v["video_summary"], "航天员在空间站展示太空小蛋糕。")



class TestWeiboReviewFixes(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.clear_media()
        weibo._visitor_cache = (time.time(), "SUB=visitor")

    def test_video_page_urls(self):
        self.assertEqual(weibo.parse_url("https://weibo.com/tv/show/1034:5368991020154895?mid=5369110674541557"),
                         {"kind": "status", "id": "5369110674541557"})
        self.assertEqual(weibo.parse_url("https://weibo.com/tv/show/1034:5368991020154895"),
                         {"kind": "video", "oid": "1034:5368991020154895"})
        self.assertEqual(weibo.parse_url("https://video.weibo.com/show?fid=1034:5368991020154895"),
                         {"kind": "video", "oid": "1034:5368991020154895"})
        self.assertEqual(weibo.parse_url("https://h5.video.weibo.com/show/1034:5368418921283701"),
                         {"kind": "video", "oid": "1034:5368418921283701"})

    def test_video_page_without_mid_reads_the_post_behind_it(self):
        def fake_text(url, method="GET", **kw):
            if "tv/api/component" in url:
                self.assertEqual(method, "POST")
                self.assertIn("1034:5368991020154895", kw["data"]["data"])
                return url, 200, "application/json", json.dumps(
                    {"code": "100000", "data": {"Component_Play_Playinfo": {"mid": 5369110674541557}}})
            if "ajax/statuses/show?id=5369110674541557" in url:
                return url, 200, "application/json", json.dumps({
                    "ok": 1, "idstr": "5369110674541557", "mblogid": "RsZSPj3sV",
                    "text_raw": "视频页背后的那条微博正文。", "user": {"idstr": "66", "screen_name": "视频号主"}})
            raise AssertionError(url)

        with patch.object(net, "request_text", side_effect=fake_text), \
             patch.object(weibo.keys, "get", return_value=""):
            res = links.fetch("https://weibo.com/tv/show/1034:5368991020154895")
        self.assertNotIn("error", res)
        self.assertEqual(res["url"], "https://weibo.com/66/RsZSPj3sV")
        self.assertIn("视频页背后的那条微博正文", res["text"])

    def test_unknown_or_uncapped_duration_is_never_downloaded(self):
        res = {"url": "https://weibo.com/1/Abc", "text": "x",
               "weibo": {"kind": "status", "post_id": "1", "video_urls": ["https://f.video.weibocdn.com/a.mp4"],
                         "video_duration": 0}}
        with patch.object(weibo.keys, "get", return_value="ark-key"), \
             patch.object(videos.keys, "get", return_value="ark-key"), \
             patch.object(net, "get_bytes") as gb:
            self.assertEqual(weibo.summarize_video_post("c", 1, res, {}), ("", None))
            res["weibo"]["video_duration"] = 1800  # [video] max_duration_seconds = 0 still caps at 300 s
            saved = []
            with self.assertRaises(runtime.TooLong):  # a skipped 下载视频 step in the chat view
                weibo.summarize_video_post("c", 1, res, {"video": {"max_duration_seconds": 0}},
                                           steps=runtime.Steps(saved.append))
            self.assertEqual(saved[-1]["steps"][-1]["name"], "下载视频")
        gb.assert_not_called()

    def test_tcn_links_do_not_hold_the_reply(self):
        with patch.object(links, "fetch", return_value={"url": "u", "error": "x"}):
            self.assertIsNone(links.describe(["https://t.cn/A6abc"], {}, {}, lambda *a, **k: None))
            self.assertIsNotNone(links.describe(["https://m.weibo.cn/detail/1"], {}, {}, lambda *a, **k: None))

    def test_miniprogram_profile_card_is_not_a_post(self):
        from wxbot.transport.local.source import Source

        src = object.__new__(Source)

        def card(pagepath):
            return f"""<msg><appmsg><title>t</title><type>33</type>
                <url>https://mp.weixin.qq.com/mp/waerrpage?appid=wx9074de28009e1111</url>
                <sourcedisplayname>微博</sourcedisplayname>
                <weappinfo><appid>wx9074de28009e1111</appid><pagepath>{pagepath}</pagepath></weappinfo>
            </appmsg></msg>"""

        self.assertIn("waerrpage", src.appmsg(card("pages/profile/profile?id=1234567890"), 33)["url"])
        self.assertIn("waerrpage", src.appmsg(card("pages/index/index?id=1234567890"), 33)["url"])
        self.assertEqual(src.appmsg(card("pages/detail/detail?id=5369110674541557"), 33)["url"],
                         "https://m.weibo.cn/detail/5369110674541557")

    def test_weibo_card_with_inline_tcn_url_describes_only_card_url(self):
        from wxbot.app.pipeline import Pipeline
        from wxbot.app.understand import understand

        card_ev = {
            "type": "app",
            "app_type": 5,
            "local_id": 42,
            "time": time.time(),
            "title": "美国一女歌手在雨中演唱\n\n#热门吐槽# http://t.cn/AXTKKexQ",
            "description": "来自 吐槽盟主 的微博",
            "source_name": "微博",
            "url": "https://weibo.com/3238729482/5368419571729010?wm=3333_2001",
        }
        text, _ = understand(card_ev, None)
        self.assertNotIn("\n", text)
        _, store = temp_store(self)
        pipe = Pipeline({"chats": ["c"]}, store, fake_transport(), dry_run=True)
        with patch.object(links, "describe", return_value=None) as desc_mock:
            pipe._describe_links("c", 1, text, card_ev)
        desc_mock.assert_called_once()
        self.assertEqual(desc_mock.call_args.args[0], [card_ev["url"]])


class TestWeiboWindowLogin(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        weibo._visitor_cache = (0.0, "")
        weblogin.cancel_all()
        self.addCleanup(weblogin.cancel_all)
        isolate_keys(self, "WEIBO_COOKIE")

    def test_check_login_verifies_against_weibo_com_config(self):

        # Logged-in weibo.com home HTML carries window.$CONFIG with uid + user.screen_name
        keys.set_value("weibo_cookie", "SUB=_2A25_OK; SUBP=0033_OK; SSOLoginState=1796088340")
        home_ok = '<script>window.$CONFIG = {"uid": 7904843441, "user": {"idstr": "7904843441", "screen_name": "测试博友"}};</script>'
        seen = []

        def fake_text(url, **kw):
            seen.append((url, kw.get("cookie_header"), kw.get("cookie_hosts")))
            return url, 200, "text/html", home_ok

        with patch.object(net, "request_text", side_effect=fake_text):
            chk = weibo.check_login()
        self.assertEqual(chk, {"ok": True, "detail": "已登录：测试博友"})
        self.assertEqual(seen[0][0], "https://weibo.com/")
        self.assertEqual(seen[0][2], weibo.WEIBO_COOKIE_HOSTS)

        # Fallback to uid when screen_name is absent
        home_uid_only = '<script>window.$CONFIG = {"uid": "123456", "user": {}};</script>'
        with patch.object(net, "request_text", return_value=("https://weibo.com/", 200, "text/html", home_uid_only)):
            self.assertEqual(weibo.check_login(), {"ok": True, "detail": "已登录：uid 123456"})

        # Visitor cookie -> /newlogin without uid/user; expired cookie -> signin page without $CONFIG; 401 -> expired
        for resp in (
            ("https://weibo.com/newlogin", 200, "text/html", '<script>window.$CONFIG = {"serverTime": 1};</script>'),
            ("https://passport.weibo.com/sso/signin", 200, "text/html", "<html><title>登录 - 微博</title></html>"),
            ("https://weibo.com/", 401, "text/html", ""),
        ):
            with patch.object(net, "request_text", return_value=resp):
                chk = weibo.check_login()
                self.assertFalse(chk["ok"], resp[0])
                self.assertIn("登录已失效", chk["detail"], resp[0])

        # 403 is an anti-crawl block: not reported as an expired session
        with patch.object(net, "request_text", return_value=("https://weibo.com/", 403, "text/html", "")):
            chk = weibo.check_login()
        self.assertFalse(chk["ok"])
        self.assertIn("HTTP 403", chk["detail"])
        self.assertNotIn("登录已失效", chk["detail"])

    def test_window_login_saves_session_and_rejects_visitor_only_sub(self):
        weibo._visitor_cache = (time.time(), "SUB=old_visitor")
        ev = threading.Event()
        payload = json.dumps({
            "status": "ok",
            "cookies": {
                "SUB": "_2A25_COM_SUB", "SUBP": "0033_COM_SUBP",
                "ALF": "02_1798680340",
                "SSOLoginState": "drop_me", "XSRF-TOKEN": "drop_me",
            },
        })
        proc = FakeLoginProc(ev, output=payload + "\n", returncode=0)
        spawned = []

        def fake_popen(cmd, **kw):
            spawned.append(cmd)
            return proc

        with patch.object(sys, "platform", "darwin"), \
             patch.object(weblogin, "ensure_helper", return_value="/fake/web-login"), \
             patch.object(weblogin.subprocess, "Popen", side_effect=fake_popen):
            start_out = weibo.qr_start(timeout=180)
        tok = start_out["token"]
        self.assertEqual(start_out["mode"], "window")
        self.assertEqual(spawned[0], [
            "/fake/web-login",
            "--url", weibo._SIGNIN_URL,
            "--title", "微博扫码登录",
            "--domain", "weibo.com",
            "--cookies", "SUB,SUBP,ALF",
            "--require", "SUB,ALF",
            "--timeout", "180",
            "--watch-stdin",
        ])

        ev.set()
        wait_active_done(tok)
        res = weibo.qr_poll(tok)
        self.assertEqual(res, {"state": "ok", "detail": "登录成功"})
        self.assertNotIn("_2A25_COM_SUB", json.dumps(res))
        self.assertEqual(keys.get("weibo_cookie"),
                         "SUB=_2A25_COM_SUB; SUBP=0033_COM_SUBP; ALF=02_1798680340")
        self.assertEqual(weibo._visitor_cache, (0.0, ""))

        # Visitor-only SUB/SUBP (no ALF) is rejected and does not overwrite stored cookie
        ev_vis = threading.Event()
        ev_vis.set()
        vis_out = '{"status":"ok","cookies":{"SUB":"_2AkVisitor","SUBP":"0033Visitor"}}\n'
        with patch.object(sys, "platform", "darwin"), \
             patch.object(weblogin, "ensure_helper", return_value="/fake/web-login"), \
             patch.object(weblogin.subprocess, "Popen", return_value=FakeLoginProc(ev_vis, output=vis_out)):
            t_vis = weibo.qr_start()["token"]
        wait_active_done(t_vis)
        r_vis = weibo.qr_poll(t_vis)
        self.assertEqual(r_vis["state"], "error")
        self.assertIn("ALF", r_vis["detail"])
        self.assertIn("_2A25_COM_SUB", keys.get("weibo_cookie"))

    def test_anonymous_visitor_still_works_after_logout_and_closes_window(self):
        with self.assertRaises(ValueError):
            weibo.save_session("SUBP=only_subp")
        weibo.save_session("SUB=_2A25_LOGGED; SUBP=0033_LOGGED")
        self.assertEqual(weibo._user_cookie(), "SUB=_2A25_LOGGED; SUBP=0033_LOGGED")

        p_open = FakeLoginProc(threading.Event())
        with patch.object(sys, "platform", "darwin"), \
             patch.object(weblogin, "ensure_helper", return_value="/fake/web-login"), \
             patch.object(weblogin.subprocess, "Popen", return_value=p_open):
            weibo.qr_start()
        keys.set_values({"weibo_cookie": ""})
        weibo.on_logout()
        self.assertTrue(p_open.terminated)
        with patch.object(net, "request_text", return_value=("u", 200, "text/plain", GEN_VISITOR_BODY)):
            chk = weibo.check_login()
        self.assertTrue(chk["ok"])
        self.assertIn("游客", chk["detail"])


if __name__ == "__main__":
    unittest.main()
