"""Unit tests for Xiaohongshu (小红书 / RedNote) parsing, vision/video summarization, and pipeline wiring."""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fake_http import StreamResponse
from fake_transport import fake_transport
from helpers import JPEG_BYTES, MP4_BYTES, temp_store

from wxbot.app.pipeline import Pipeline
from wxbot.app.understand import understand
from wxbot.features import links
from wxbot.infra import net, runtime
from wxbot.media import videos
from wxbot.readers import sites, web, xhs


def _xhs_html(state_obj, og_title="示例标题 - rednote", og_desc="", og_video="", og_type="article"):
    raw = json.dumps(state_obj, ensure_ascii=False).replace('"__UNDEF__"', "undefined")
    metas = [
        f'<meta property="og:title" content="{og_title}">',
        f'<meta property="og:type" content="{og_type}">',
    ]
    if og_desc:
        metas.append(f'<meta property="og:description" content="{og_desc}">')
    if og_video:
        metas.append(f'<meta property="og:video" content="{og_video}">')
    return f"<html><head>{''.join(metas)}</head><body><script>window.__INITIAL_STATE__={raw}</script></body></html>"


TEXT_RICH_HTML = _xhs_html({
    "noteData": {
        "hasError": False,
        "data": {
            "noteData": {
                "noteId": "6b064ba3000000002b036c4e",
                "type": "normal",
                "title": "10篇值得读的论文",
                "desc": "这篇整理了十篇核心研究，涵盖推理、记忆与评测。\n\t\n"
                        + "这里故意写一句包含 :undefined 字面量的说明，不能被破坏。\n"
                        + "第一篇讲系统架构，第二篇讲工具演化，第三篇讲长期记忆，第四篇讲基准防污染，第五篇讲真实部署效果。" * 6
                        + "\n#AI论文[话题]# #科研笔记[话题]#",
                "time": 1795574692000,
                "user": {"nickName": "测试作者"},
                "imageList": [
                    {"url": "http://sns-web-i10.rednotecdn.com/a/1.jpg"},
                    {"urlDefault": "//sns-web-i10.rednotecdn.com/a/2.jpg"},
                    {"infoList": [{"imageScene": "WB_PRV", "url": "http://cdn.example/prv.jpg"},
                                  {"imageScene": "WB_DFT", "url": "http://cdn.example/dft.jpg"}]},
                ],
                "extra": "__UNDEF__",
            }
        },
    }
})

IMAGE_HEAVY_HTML = _xhs_html({
    "noteData": {
        "hasError": False,
        "data": {
            "noteData": {
                "noteId": "6b0999990000000011112222",
                "type": "normal",
                "title": "周末徒步装备清单",
                "desc": "码住备用！#徒步[话题]# #装备清单[话题]#",
                "time": 1795574000000,
                "user": {"nickName": "山野行者"},
                "imageList": [
                    {"url": f"https://sns-web-i10.rednotecdn.com/slide/{i}.jpg"} for i in range(8)
                ],
            }
        },
    }
})

VIDEO_NOTE_HTML = _xhs_html({
    "noteData": {
        "hasError": False,
        "data": {
            "noteData": {
                "noteId": "6b053ede000000002501e480",
                "type": "video",
                "title": "赚钱有多难",
                "desc": "#职场[话题]# #日常记录[话题]#",
                "time": 1795505886000,
                "user": {"nickName": "小陈同学"},
                "imageList": [{"url": "http://sns-web-i10.rednotecdn.com/cover.jpg"}],
                "video": {
                    "media": {
                        "stream": {
                            "h264": [
                                {"width": 1080, "height": 1920, "duration": 18391, "size": 12000000,
                                 "masterUrl": "http://sns-v11.rednotecdn.com/hd.mp4", "backupUrls": []},
                                {"width": 720, "height": 960, "duration": 18391, "size": 5297114,
                                 "masterUrl": "http://sns-v11.rednotecdn.com/sd.mp4",
                                 "backupUrls": ["http://sns-v27.rednotecdn.com/sd_bak.mp4"]},
                            ],
                        }
                    }
                },
            }
        },
    }
}, og_video="https://sns-v11.rednotecdn.com/og.mp4", og_type="video")


class TestXhsParsing(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.clear_media()

    def test_extract_text_rich_note_preserves_quoted_undefined(self):
        res = links.extract("https://www.rednote.com/discovery/item/6b064ba3000000002b036c4e", TEXT_RICH_HTML)
        self.assertEqual(res["title"], "10篇值得读的论文")
        self.assertEqual(res["source"], "小红书：测试作者")
        self.assertRegex(res["date"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}（北京时间）$")
        self.assertIn(":undefined 字面量", res["text"])
        self.assertIn("#AI论文 #科研笔记", res["text"])
        self.assertNotIn("[话题]#", res["text"])
        xi = res["xhs"]
        self.assertEqual(xi["note_type"], "normal")
        self.assertEqual(xi["note_id"], "6b064ba3000000002b036c4e")
        self.assertEqual(xi["image_urls"], [
            "https://sns-web-i10.rednotecdn.com/a/1.jpg",
            "https://sns-web-i10.rednotecdn.com/a/2.jpg",
            "https://cdn.example/dft.jpg",
        ])
        # images are read along with long captions too, unless a caption threshold is set
        self.assertTrue(xhs.needs_image_summary(res))
        self.assertFalse(xhs.needs_image_summary(res, {"links": {"xhs": {"image_text_threshold": 250}}}))

    def test_extract_video_note_picks_compact_h264_and_ms_duration(self):
        res = links.extract("https://www.rednote.com/discovery/item/6b053ede000000002501e480", VIDEO_NOTE_HTML)
        xi = res["xhs"]
        self.assertEqual(xi["note_type"], "video")
        self.assertEqual(xi["video_duration"], 18)
        self.assertEqual(xi["video_urls"][:3], [
            "https://sns-v11.rednotecdn.com/sd.mp4",
            "https://sns-v27.rednotecdn.com/sd_bak.mp4",
            "https://sns-v11.rednotecdn.com/hd.mp4",
        ])
        self.assertIn("https://sns-v11.rednotecdn.com/og.mp4", xi["video_urls"])
        self.assertFalse(xhs.needs_image_summary(res))

    def test_extract_desktop_ssr_fallback(self):
        html = _xhs_html({
            "note": {
                "noteDetailMap": {
                    "nid1": {
                        "note": {
                            "noteId": "nid1",
                            "type": "normal",
                            "title": "桌面态笔记",
                            "desc": "内容在这里",
                            "user": {"nickname": "桌面作者"},
                            "imageList": [{"urlDefault": "http://cdn.example/d.jpg"}],
                        }
                    }
                }
            }
        })
        res = xhs.extract("https://www.xiaohongshu.com/explore/nid1", html)
        self.assertEqual(res["title"], "桌面态笔记")
        self.assertEqual(res["source"], "小红书：桌面作者")
        self.assertEqual(res["text"], "内容在这里")
        self.assertEqual(res["xhs"]["image_urls"], ["https://cdn.example/d.jpg"])

    def test_login_wall_raises(self):
        for url in (
            "https://www.rednote.com/login?redirectPath=x",
            "https://www.xiaohongshu.com/website-login/captcha?redirectPath=x",
        ):
            with self.assertRaisesRegex(RuntimeError, "登录"):
                xhs.extract(url, "<html></html>")
        login_html = _xhs_html({"login": {}}, og_title="登录 - rednote", og_desc="来小红书，和全世界最有趣的人做朋友")
        with self.assertRaisesRegex(RuntimeError, "登录"):
            xhs.extract("https://www.rednote.com/discovery/item/abc", login_html)

    def test_empty_caption_photo_note_is_not_fetch_error(self):
        html = _xhs_html({
            "noteData": {
                "data": {
                    "noteData": {
                        "noteId": "n_empty",
                        "type": "normal",
                        "title": "纯图分享",
                        "desc": "",
                        "user": {"nickName": "画手"},
                        "imageList": [{"url": "https://cdn.example/1.jpg"}],
                    }
                }
            }
        })
        with patch.object(web, "get_page", return_value=("https://www.rednote.com/discovery/item/n_empty", "text/html", html)):
            res = links.fetch("https://www.xiaohongshu.com/discovery/item/n_empty?xsec_token=1")
        self.assertNotIn("error", res)
        self.assertTrue(xhs.needs_image_summary(res))

    def test_get_bytes_refuses_private_address_and_enforces_limit(self):
        with self.assertRaises(PermissionError):
            net.get_bytes("http://127.0.0.1:8765/secret", max_bytes=1024, timeout=5)

        big = StreamResponse(chunks=[b"x" * 600, b"y" * 600], ctype="image/jpeg")
        with patch.object(net, "_public", return_value=True), \
             patch("httpx.Client.stream", return_value=big):
            with self.assertRaisesRegex(runtime.TooBig, "超过下载上限 1 KB"):
                net.get_bytes("https://cdn.example/big.jpg", max_bytes=1000, timeout=5)


class TestXhsSummariesAndDescribe(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.clear_media()

    def test_summarize_images_downloads_caps_and_dedups_by_note_id(self):
        res = links.extract("https://www.rednote.com/discovery/item/6b0999990000000011112222", IMAGE_HEAVY_HTML)
        self.assertTrue(xhs.needs_image_summary(res))
        self.assertEqual(xhs.body_length(res["text"]), len("码住备用！"))

        dl_calls = []

        def fake_get_bytes(url, max_bytes, timeout, ua=None, headers=None):
            dl_calls.append(url)
            if url.endswith("/1.jpg"):
                return b"not-an-image", "text/plain"  # invalid magic bytes skipped
            return JPEG_BYTES, "image/jpeg"

        posted = []

        def fake_post(lcfg, role, instructions, inp, timeout=None):
            posted.append({"role": role, "instructions": instructions, "input": inp})
            return "**清单**：冲锋衣、登山杖、头灯与2升水。"

        cfg = {"links": {"xhs": {"max_images": 4, "max_summary_chars": 300}}}
        with patch.object(net, "get_bytes", side_effect=fake_get_bytes), \
             patch("wxbot.infra.llm.complete", side_effect=fake_post):
            s1 = xhs.summarize_images({}, res, cfg)
            # Same note_id under a different share URL reuses cache
            res2 = {**res, "url": "https://www.rednote.com/discovery/item/6b0999990000000011112222?share_id=other"}
            s2 = xhs.summarize_images({}, res2, cfg)

        self.assertEqual(s1, "清单：冲锋衣、登山杖、头灯与2升水。")
        self.assertEqual(s2, s1)
        self.assertEqual(len(dl_calls), 4)
        self.assertEqual(len(posted), 1)
        content = posted[0]["input"][0]["content"]
        # 1 text part + 3 valid JPEGs (index 1 was skipped)
        self.assertEqual(content[0]["type"], "input_text")
        self.assertIn("共 8 张", content[0]["text"])
        imgs = [p for p in content if p["type"] == "input_image"]
        self.assertEqual(len(imgs), 3)
        self.assertTrue(all(p["image_url"].startswith("data:image/jpeg;base64,") for p in imgs))
        # the asked length follows the cap (70% of 300) and the images seen; no slot is left unfilled
        self.assertIn("用 120-210 个汉字", posted[0]["instructions"])
        self.assertNotIn("{length}", posted[0]["instructions"])

    def test_question_looks_at_the_kept_images_again(self):
        """read_link's question: the note's images (downloaded once for the 简介, then kept) go to the vision
        model again with the question, each labelled with its place in the note; the answer is not cached."""
        res = links.extract("https://www.rednote.com/discovery/item/6b0999990000000011112222", IMAGE_HEAVY_HTML)
        dl_calls, posted = [], []

        def fake_get_bytes(url, max_bytes, timeout, ua=None, headers=None):
            dl_calls.append(url)
            return (b"not-an-image", "text/plain") if url.endswith("/2.jpg") else (JPEG_BYTES, "image/jpeg")

        def fake_post(lcfg, role, instructions, inp, timeout=None):
            posted.append({"instructions": instructions, "input": inp})
            return "简介" if len(posted) == 1 else "第 4 张：头灯减 $5。"

        cfg = {"links": {"xhs": {"max_images": 4}}}
        with patch.object(net, "get_bytes", side_effect=fake_get_bytes), \
             patch("wxbot.infra.llm.complete", side_effect=fake_post):
            self.assertEqual(xhs.summarize_images({}, res, cfg), "简介")
            a1 = xhs.summarize_images({}, res, cfg, question="哪些打折")
            a2 = xhs.summarize_images({}, res, cfg, question="哪些打折")
        self.assertEqual(len(dl_calls), 4)  # downloaded once, for the 简介
        # 8 images, max_images 4 and the 3rd no image: the answer says which it did not see
        self.assertEqual((a1, a2), ("第 4 张：头灯减 $5。\n（原笔记共 8 张图，第 3、5-8 张没看到，那些图里可能还有）",) * 2)
        self.assertEqual(len(posted), 3)  # each question is asked anew
        ask = posted[1]
        self.assertIn("注明在第几张图", ask["instructions"])
        content = ask["input"][0]["content"]
        self.assertIn("问题：哪些打折", content[0]["text"])
        labels = [p["text"] for p in content[1:] if p["type"] == "input_text"]
        self.assertEqual(labels, ["第 1 张", "第 2 张", "第 4 张"])  # the 3rd, 2.jpg, was no image
        self.assertEqual(sum(p["type"] == "input_image" for p in content), 3)
        self.assertEqual(runtime.MEDIA.get(f"xhs_img:{xhs._ident(res)}", 3600)["summary"], "简介")

    def test_read_link_question_answers_from_the_images(self):
        iurl = "https://www.xiaohongshu.com/discovery/item/6b0999990000000011112222?xsec_token=i1"
        spec, read = links.tool([iurl], {}, {})
        self.assertEqual(spec["parameters"]["required"], ["url", "question"])  # strict: nullable, not optional
        self.assertEqual(spec["parameters"]["properties"]["question"]["type"], ["string", "null"])
        page = (iurl.replace("xiaohongshu", "rednote"), "text/html", IMAGE_HEAVY_HTML)
        cfg8 = {"links": {"xhs": {"max_images": 8}}}
        _, read = links.tool([iurl], cfg8, {})
        with patch.object(web, "get_page", return_value=page), \
             patch.object(net, "get_bytes", return_value=(JPEG_BYTES, "image/jpeg")), \
             patch("wxbot.infra.llm.complete", return_value="第 8 张：登山杖减 $6。") as llm_call:
            plain = read(iurl, None)
            self.assertEqual(llm_call.call_count, 0)  # no question: no vision call
            self.assertNotIn("image_answer", plain)
            self.assertIn("partial", plain)  # short caption, no 简介 yet: "not seen", as before
            out = read(iurl, "哪些打折")
        self.assertEqual(out["image_answer"], "第 8 张：登山杖减 $6。")  # all 8 seen: no note
        self.assertEqual(out["image_count"], 8)
        self.assertNotIn("partial", out)  # it has looked: no "内容在图片里，暂时没看到" beside the answer
        self.assertNotIn("xhs", out)

        def ask(question, cfg=cfg8, **patches):
            _, rd = links.tool([iurl], cfg, {})
            runtime.IMAGES.clear()
            with patch.object(web, "get_page", return_value=page), \
                 patch.object(net, "get_bytes", **(patches.get("dl") or {"return_value": (JPEG_BYTES, "image/jpeg")})), \
                 patch("wxbot.infra.llm.complete", **(patches.get("llm") or {"return_value": "答"})):
                return rd(iurl, question)

        failed = ask("哪些打折", dl={"side_effect": OSError("cdn 403")})
        self.assertNotIn("image_answer", failed)
        self.assertIn("没能下载", failed["image_error"])
        self.assertNotIn("partial", failed)
        empty = ask("哪些打折", llm={"return_value": ""})  # the model said nothing: not a download failure
        self.assertIn("没能重新看图", empty["image_error"])
        off = ask("哪些打折", {"links": {"xhs": {"images": False}}},
                  llm={"side_effect": AssertionError("images are off")})
        self.assertIn("设置里关着", off["image_error"])
        # the caption threshold spares the automatic 简介 only: an explicit question still looks
        long_caption = ask("哪些打折", {"links": {"xhs": {"image_text_threshold": 1, "max_images": 8}}})
        self.assertEqual(long_caption["image_answer"], "答")
        # without the chat's llm config (no caller passes one) a question changes nothing
        _, read_no_llm = links.tool([iurl], {})
        with patch.object(web, "get_page", return_value=page), \
             patch("wxbot.infra.llm.complete", side_effect=AssertionError("no vision call")):
            self.assertFalse({"image_answer", "image_error"} & read_no_llm(iurl, "哪些打折").keys())

    def test_read_link_question_without_images_says_so(self):
        """A question about a link with nothing to look at is not silently dropped."""
        vurl = "https://www.xiaohongshu.com/discovery/item/6b053ede000000002501e480"
        _, read = links.tool([vurl], {}, {})
        with patch.object(web, "get_page", return_value=(vurl.replace("xiaohongshu", "rednote"), "text/html", VIDEO_NOTE_HTML)), \
             patch("wxbot.infra.llm.complete", side_effect=AssertionError("no vision call")):
            self.assertIn("没有可看的图片", read(vurl, "视频里说了什么")["image_error"])
        murl = "https://mp.weixin.qq.com/s?__biz=MzA&mid=1&idx=1&sn=abc"
        _, read = links.tool([murl], {}, {})
        with patch.object(links, "fetch", side_effect=lambda *a, **kw: {"url": murl, "text": "正文"}):
            self.assertIn("没有能重新看的图片", read(murl, "图里有什么")["image_error"])
            self.assertNotIn("image_error", read(murl, None))
            self.assertNotIn("image_error", read(murl, "   "))  # blank: no question

    def test_read_link_step_label(self):
        iurl = "https://www.xiaohongshu.com/discovery/item/6b0999990000000011112222"
        _, read = links.tool([iurl], {}, {})
        self.assertEqual(read.step_label({"url": iurl, "question": "哪些打折"})["name"], "看图找 哪些打折 xiaohongshu.com")
        self.assertEqual(read.step_label({"url": iurl, "question": "  "})["name"], "读取链接 xiaohongshu.com")
        self.assertEqual(read.step_label({"url": iurl, "question": None})["name"], "读取链接 xiaohongshu.com")
        self.assertEqual(read.step_result({"title": "标题", "image_error": "没能重新看图"}), "没能重新看图")

    def test_summary_length_grows_with_images_up_to_the_cap(self):
        from wxbot.media.images import summary_length
        self.assertEqual(summary_length(400, 1), "120-280")    # the defaults: unchanged
        self.assertEqual(summary_length(400, 18), "120-280")   # a 400 cut keeps it at 280
        self.assertEqual(summary_length(1000, 6), "120-280")   # a short post stays short
        self.assertEqual(summary_length(1000, 7), "120-560")
        self.assertEqual(summary_length(1000, 18), "120-700")  # 70% of the cut
        self.assertEqual(summary_length(0, 18), "120-840")     # no cut
        self.assertEqual(summary_length(100, 3), "70-70")      # a cut below 120

    def test_download_and_summarize_video_note_with_fallback_and_cache(self):
        res = links.extract("https://www.rednote.com/discovery/item/6b053ede000000002501e480", VIDEO_NOTE_HTML)
        tried = []

        def fake_get_bytes(url, max_bytes, timeout, ua=None, headers=None):
            tried.append(url)
            if len(tried) == 1:
                raise RuntimeError("HTTP 502")
            return MP4_BYTES, "video/mp4"

        with tempfile.TemporaryDirectory() as d:
            out_mp4 = os.path.join(d, "1_xhs.mp4")
            with patch.object(runtime, "media_path", return_value=out_mp4), \
                 patch.object(net, "get_bytes", side_effect=fake_get_bytes), \
                 patch.object(videos.keys, "get", return_value="ark-key"), \
                 patch.object(videos, "summarize_video", return_value="主持人搞笑展示今年攒钱不易。") as sv:
                s1, p1 = xhs.summarize_video_note("wxid_u", 1, res, {})
                res2 = {**res, "url": res["url"] + "?share_id=2"}
                s2, p2 = xhs.summarize_video_note("wxid_u", 2, res2, {})

            self.assertEqual(s1, "主持人搞笑展示今年攒钱不易。")
            self.assertEqual((s2, p2), (s1, out_mp4))
            self.assertEqual(p1, out_mp4)
            self.assertEqual(len(tried), 2)
            sv.assert_called_once()
            self.assertIn("小红书作者：小陈同学", sv.call_args.args[1])
            self.assertIn("标题：赚钱有多难", sv.call_args.args[1])
            self.assertEqual(sv.call_args.kwargs["duration"], 18)
            with open(out_mp4, "rb") as f:
                self.assertEqual(f.read(), MP4_BYTES)

            # Duration cap enforced before downloading
            too_long = {**res["xhs"], "video_duration": 999}
            with self.assertRaises(runtime.TooLong):
                xhs.download_video(too_long, out_mp4, {"video": {"max_duration_seconds": 300}})

    def test_describe_and_read_link_for_all_three_xhs_modes(self):
        # 1. Video note -> Doubao summary + video_path + read_link exposes video_summary & strips CDN arrays
        vurl = "https://www.xiaohongshu.com/discovery/item/6b053ede000000002501e480?xsec_token=v1"
        got = []
        with tempfile.TemporaryDirectory() as d:
            mp4 = os.path.join(d, "v.mp4")
            with patch.object(web, "get_page", return_value=(vurl.replace("xiaohongshu", "rednote"), "text/html", VIDEO_NOTE_HTML)), \
                 patch.object(runtime, "media_path", return_value=mp4), \
                 patch.object(net, "get_bytes", return_value=(MP4_BYTES, "video/mp4")), \
                 patch.object(videos.keys, "get", return_value="ark-key"), \
                 patch.object(videos, "summarize_video", return_value="短视频调侃打工赚钱难。"):
                done = links.describe(
                    [vurl], {}, {},
                    lambda u, text, video_path=None: got.append((u, text, video_path)),
                    chat="wxid_u", local_id=5,
                )
                self.assertIsNotNone(done)
                self.assertTrue(done.wait(5))
            self.assertEqual(got, [(vurl, "短视频调侃打工赚钱难。", mp4)])
            _, read = links.tool([vurl], {})
            out = read(vurl)
            self.assertEqual(out["note_type"], "video")
            self.assertEqual(out["video_duration"], 18)
            self.assertEqual(out["video_summary"], "短视频调侃打工赚钱难。")
            self.assertNotIn("xhs", out)
            self.assertNotIn("video_urls", out)

        # 2. Image-heavy note -> multi-image vision summary + read_link exposes image_summary
        iurl = "https://www.xiaohongshu.com/discovery/item/6b0999990000000011112222?xsec_token=i1"
        got_img = []
        with patch.object(web, "get_page", return_value=(iurl.replace("xiaohongshu", "rednote"), "text/html", IMAGE_HEAVY_HTML)), \
             patch.object(net, "get_bytes", return_value=(JPEG_BYTES, "image/jpeg")), \
             patch("wxbot.infra.llm.complete", return_value="图里列了冲锋衣、登山杖和2L水袋。"):
            done = links.describe([iurl], {}, {}, lambda u, text: got_img.append((u, text)))
            self.assertIsNotNone(done)
            self.assertTrue(done.wait(5))
        self.assertEqual(got_img, [(iurl, "图里列了冲锋衣、登山杖和2L水袋。")])
        _, read = links.tool([iurl], {})
        out_img = read(iurl)
        self.assertEqual(out_img["note_type"], "normal")
        self.assertEqual(out_img["image_count"], 8)
        self.assertEqual(out_img["image_summary"], "图里列了冲锋衣、登山杖和2L水袋。")

        # 3. Text-rich note -> caption + images go to the vision LLM by default
        turl = "https://www.xiaohongshu.com/discovery/item/6b064ba3000000002b036c4e?xsec_token=t1"
        got_txt = []
        with patch.object(web, "get_page", return_value=(turl.replace("xiaohongshu", "rednote"), "text/html", TEXT_RICH_HTML)), \
             patch.object(xhs, "summarize_images", return_value="十篇论文清单，图里是每篇的一句话结论。") as si, \
             patch.object(links, "summarize", return_value="整理了十篇递归自我改进核心论文。") as sm:
            done = links.describe([turl], {}, {}, lambda u, text: got_txt.append((u, text)))
            self.assertIsNotNone(done)
            self.assertTrue(done.wait(5))
        si.assert_called_once()
        sm.assert_not_called()
        self.assertEqual(got_txt, [(turl, "十篇论文清单，图里是每篇的一句话结论。")])

        # 3b. ...the images fail -> the long caption still gets a text 简介
        links._pages.clear()
        runtime.clear_media()
        got_txt = []
        with patch.object(web, "get_page", return_value=(turl.replace("xiaohongshu", "rednote"), "text/html", TEXT_RICH_HTML)), \
             patch.object(xhs, "summarize_images", side_effect=RuntimeError("cdn 403")), \
             patch.object(links, "summarize", return_value="整理了十篇递归自我改进核心论文。"):
            done = links.describe([turl], {}, {}, lambda u, text: got_txt.append((u, text)))
            self.assertTrue(done.wait(5))
        self.assertEqual(got_txt, [(turl, "整理了十篇递归自我改进核心论文。")])

        # 3c. ...or a caption threshold is set -> text summarize only (no summarize_images)
        links._pages.clear()
        got_txt = []
        with patch.object(web, "get_page", return_value=(turl.replace("xiaohongshu", "rednote"), "text/html", TEXT_RICH_HTML)), \
             patch.object(xhs, "summarize_images") as si, \
             patch.object(links, "summarize", return_value="整理了十篇递归自我改进核心论文。"):
            done = links.describe([turl], {}, {"links": {"xhs": {"image_text_threshold": 250}}},
                                  lambda u, text: got_txt.append((u, text)))
            self.assertTrue(done.wait(5))
        si.assert_not_called()
        self.assertEqual(got_txt, [(turl, "整理了十篇递归自我改进核心论文。")])

        # 4. Non-XHS URL still returns None from describe()
        with patch.object(links, "fetch", return_value={"url": "https://a.example", "text": "正文"}), \
             patch.object(links, "summarize", return_value="摘要"):
            self.assertIsNone(links.describe(["https://a.example"], {}, {}, lambda *a: None))


class TestXhsPipelineAndChatView(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.clear_media()

    def test_understand_formats_app_type_4_xhs_video_card(self):
        ev = {
            "type": "app",
            "app_type": 4,
            "title": "赚钱有多难",
            "description": "分享量：452\n@小陈同学的笔记",
            "url": "https://www.xiaohongshu.com/discovery/item/6b053ede000000002501e480?xsec_token=abc",
        }
        text, img = understand(ev, None)
        self.assertIsNone(img)
        self.assertEqual(
            text,
            "[链接] 赚钱有多难 — 分享量：452 @小陈同学的笔记 https://www.xiaohongshu.com/discovery/item/6b053ede000000002501e480?xsec_token=abc",
        )
        self.assertEqual(links.find_urls(text), [ev["url"]])

    def test_pipeline_waits_for_xhs_and_video_and_isolates_off_chats(self):
        d, st = temp_store(self)
        cfg = {
            "reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600,
                      "max_per_minute": 6, "stop_file": os.path.join(d, "STOP")},
            "group": {"auto": False, "names": ["小助"]},
            "summary": {"auto": False},
            "llm": {"system_prompt": "sys"},
            "video": {"enabled": True, "wait_seconds": 5},
            "links": {"enabled": True, "summary": True},
        }
        sent = []
        tr = fake_transport(send_text=lambda to, text: (
            sent.append((to, text)) or {"client_msg_id": len(sent), "task_id": len(sent), "detail": "ok"}
        ))
        pipe = Pipeline(cfg, st, tr, dry_run=False)
        now = int(time.time())
        vurl = "https://www.xiaohongshu.com/discovery/item/6b053ede000000002501e480?xsec_token=1"

        # 关闭 chat: never triggers links.describe
        ev_off = {
            "chat": "wxid_off", "local_id": 1, "time": now, "type": "app", "app_type": 4,
            "title": "赚钱有多难", "description": "@小陈", "url": vurl,
            "is_group": False, "sender": "wxid_off", "sender_name": "关", "reply": "never", "is_self": False,
        }
        with patch("wxbot.app.pipeline.links.describe") as ld:
            pipe._ingest("wxid_off", ev_off)
            ld.assert_not_called()

        # 开启 1:1 chat: waits for both XHS describe and slower channel summary; bot.db keeps video_path
        def later(delay, fn):
            ev = threading.Event()
            def work():
                time.sleep(delay)
                fn()
                ev.set()
            threading.Thread(target=work, daemon=True).start()
            return ev

        def fake_desc(urls, lcfg, cfg, on_summary, **kw):
            return later(0.05, lambda: on_summary(urls[0], "视频里小陈吐槽今年攒钱难。", video_path="/tmp/xhs_vid.mp4"))

        def fake_channel(self_, chat, row_id, ev):  # finishes after the link
            return later(0.2, lambda: st.append_text(row_id, "\n简介：视频简介"))

        seen_hist = []
        ev_on = {
            "chat": "wxid_u", "local_id": 2, "time": now, "type": "app", "app_type": 4,
            "title": "赚钱有多难", "description": "@小陈", "url": vurl,
            "is_group": False, "sender": "wxid_u", "sender_name": "友", "reply": "always", "is_self": False,
        }
        with patch("wxbot.app.pipeline.links.describe", side_effect=fake_desc), \
             patch.object(Pipeline, "_describe_channel", fake_channel), \
             patch("wxbot.app.pipeline.prompts.reply", side_effect=lambda c, h, **kw: (seen_hist.append(h) or "太真实了")):
            pipe.on_message(ev_on)
            end = time.time() + 3.0
            while not sent and time.time() < end:
                time.sleep(0.03)
        self.assertEqual(sent, [("wxid_u", "太真实了")])
        last = seen_hist[0][-1]["text"]
        self.assertIn("简介：视频里小陈吐槽今年攒钱难。", last)
        self.assertIn("简介：视频简介", last)
        meta = json.loads(st.db.execute("select meta from messages where chat = 'wxid_u' and role = 'user'").fetchone()[0])
        self.assertEqual(meta["video_path"], "/tmp/xhs_vid.mp4")

    def test_chat_view_renders_xhs_app_type_4_link_and_video(self):
        from panel import chat_view

        cid = "wxid_demo"
        d, st = temp_store(self)
        mdir = os.path.join(d, "media")
        os.makedirs(mdir)
        vfile = os.path.join(mdir, "42_abcd1234_xhs_6b053ede.mp4")
        with open(vfile, "wb") as f:
            f.write(MP4_BYTES)

        mid = st.add(cid, "user", "[链接] 赚钱有多难 https://www.xiaohongshu.com/discovery/item/6b053ede",
                     at=100, local_id=42, type="app")
        st.append_text(mid, "\n简介：吐槽今年攒钱难。", video_path=vfile)

        with open(os.path.join(d, "messages.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "chat": cid, "chat_name": "朋友甲", "is_group": False, "sender": cid, "sender_name": "朋友甲",
                "is_self": False, "time": 100, "type": "app", "app_type": 4, "local_id": 42, "reply": "always",
                "title": "赚钱有多难", "description": "@小陈",
                "url": "https://www.xiaohongshu.com/discovery/item/6b053ede",
            }, ensure_ascii=False) + "\n")

        with patch.object(chat_view, "DATA", d), \
             patch.object(chat_view, "VOICE_STT", os.path.join(d, "voice_stt.jsonl")), \
             patch.object(chat_view, "load_config", lambda: {"reply": {}, "group": {}}):
            res = chat_view.chat(cid)

        msgs = [i for i in res["items"] if i["kind"] == "msg"]
        self.assertEqual(msgs[0]["link"]["title"], "赚钱有多难")
        self.assertEqual(msgs[0]["video"], os.path.basename(vfile))
        self.assertEqual(msgs[0]["briefs"], ["吐槽今年攒钱难。"])
        self.assertEqual(chat_view._preview({"type": "app", "app_type": 4, "title": "赚钱有多难"}), "[链接] 赚钱有多难")


MEDIA_ONLY_HTML = _xhs_html({
    "noteData": {"hasError": False, "data": {"noteData": {
        "noteId": "6c0000000000000000aaaa01", "type": "normal", "title": "", "desc": "",
        "user": {"nickName": "图片作者"},
        "imageList": [{"urlDefault": "https://sns-web-i10.rednotecdn.com/m/1.jpg"}],
    }}},
})


class TestXhsReviewFixes(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.clear_media()

    def test_meta_fallback_never_uses_og_image(self):
        page = ('<meta property="og:title" content="小红书 - 你的生活兴趣社区">'
                '<meta property="og:description" content="3 亿人的生活经验，都在小红书">'
                '<meta property="og:image" content="https://fe-static.xhscdn.com/logo.png">')
        url = "https://www.xiaohongshu.com/explore/6c0000000000000000aaaa02"
        res = xhs.extract(url, page)
        self.assertEqual(res["xhs"]["image_urls"], [])
        self.assertFalse(xhs.needs_image_summary(res, {}))
        with patch.object(web, "get_page", return_value=(url, "text/html", page)):
            fetched = links.fetch(url, {})
        self.assertIn("partial", fetched)  # no note data: flagged, not passed off as a readable note

    def test_capa_duration_is_seconds(self):
        nd = {"video": {"capa": {"duration": 1200},
                        "media": {"stream": {"h264": [{"masterUrl": "https://v.xhscdn.com/a.mp4", "size": 1}]}}}}
        self.assertEqual(xhs._extract_video(nd)[1], 1200)

    def test_read_link_partial_and_inflight_notes(self):
        # 1. Media-only image note without summary
        u_img = "https://www.xiaohongshu.com/discovery/item/6c0000000000000000aaaa01?xsec_token=m"
        with patch.object(web, "get_page", return_value=(u_img, "text/html", MEDIA_ONLY_HTML)):
            out = links.tool([u_img], {})[1](u_img)
        self.assertEqual(out["text"], "")
        self.assertIn("图片", out["partial"])
        self.assertNotIn("image_summary", out)

        # 2. Hashtag-only video caption
        u_vid = "https://www.xiaohongshu.com/discovery/item/6c0000000000000000aaaa03?xsec_token=h"
        vpage = _xhs_html({"noteData": {"hasError": False, "data": {"noteData": {
            "noteId": "6c0000000000000000aaaa03", "type": "video", "title": "看球",
            "desc": "#球星[话题]# #世界杯迷惑行为[话题]# #不说了挣钱去了[话题]#",
            "video": {"media": {"stream": {"h264": [
                {"masterUrl": "https://sns-v11.rednotecdn.com/h.mp4", "size": 1, "duration": 9000}]}}},
        }}}})
        with patch.object(web, "get_page", return_value=(u_vid, "text/html", vpage)):
            out = links.tool([u_vid], {})[1](u_vid)
        self.assertTrue(out["text"].strip())
        self.assertIn("视频", out["partial"])

        # 3. Meta-only page preserves fetch partial
        u_meta = "https://www.xiaohongshu.com/explore/6c0000000000000000aaaa04"
        mpage = '<meta property="og:title" content="标题"><meta property="og:description" content="一段摘要">'
        with patch.object(web, "get_page", return_value=(u_meta, "text/html", mpage)):
            out = links.tool([u_meta], {})[1](u_meta)
        self.assertIn("只读到了摘要", out["partial"])

        # 4. In-flight image summary keeps long caption usable
        u_txt = "https://www.xiaohongshu.com/discovery/item/6b064ba3000000002b036c4e?xsec_token=t"
        res = links.extract(u_txt, TEXT_RICH_HTML)
        key = next(iter(xhs.media_keys({**res, "url": u_txt})))
        mine, _ = runtime.MEDIA.claim(key, 3600, 0)
        try:
            with patch.object(web, "get_page", return_value=(u_txt, "text/html", TEXT_RICH_HTML)):
                out = links.tool([u_txt], {})[1](u_txt)
        finally:
            runtime.MEDIA.finish(key, mine)
        self.assertIn("正文已经在这里", out["partial"])
        self.assertIn("第一篇讲系统架构", out["text"])

        # 5. In-flight video summary reports background progress
        u_busy = "https://www.xiaohongshu.com/discovery/item/6b053ede000000002501e480?xsec_token=busy"
        runtime.MEDIA.inflight["xhs_vid:6b053ede000000002501e480"] = threading.Event()
        with patch.object(web, "get_page", return_value=(u_busy.replace("xiaohongshu", "rednote"), "text/html", VIDEO_NOTE_HTML)):
            out = links.tool([u_busy], {})[1](u_busy)
        self.assertIn("还在后台解析中", out["partial"])
        self.assertIn("视频", out["partial"])

    def test_describe_skips_text_summary_for_hashtag_only_image_note(self):
        url = "https://www.xiaohongshu.com/discovery/item/6c0000000000000000aaaa05?xsec_token=p"
        page = _xhs_html({"noteData": {"hasError": False, "data": {"noteData": {
            "noteId": "6c0000000000000000aaaa05", "type": "normal", "title": "今日穿搭", "desc": "#穿搭 #OOTD",
            "imageList": [{"urlDefault": "https://sns-web-i10.rednotecdn.com/m/5.jpg"}],
        }}}})
        got = []
        with patch.object(web, "get_page", return_value=(url, "text/html", page)), \
             patch.object(xhs, "summarize_images", side_effect=RuntimeError("vision down")), \
             patch.object(links, "summarize", return_value="编出来的简介") as sm:
            self.assertTrue(links.describe([url], {}, {}, lambda *a, **k: got.append(a)).wait(5))
        sm.assert_not_called()
        self.assertEqual(got, [])

    def test_no_viewable_image_skips_the_step_instead_of_ticking_it(self):
        url = "https://www.xiaohongshu.com/discovery/item/6b064ba3000000002b036c4e?xsec_token=t"
        saved, got = [], []
        st = runtime.Steps(saved.append, clock=lambda: 1.0)
        with patch.object(web, "get_page", return_value=(url, "text/html", TEXT_RICH_HTML)), \
             patch.object(xhs, "summarize_images", return_value=""), \
             patch.object(links, "summarize", return_value="整理了十篇论文。"):
            self.assertTrue(links.describe([url], {}, {}, lambda u, t: got.append(t), steps=st).wait(5))
        self.assertEqual(got, ["整理了十篇论文。"])
        chain = [(s["name"], s["state"]) for s in saved[-1]["steps"]]
        self.assertEqual(chain, [("读取链接", "ok"), ("看图总结", "skip"), ("写简介", "ok")])
        self.assertIn("图片没能看到", saved[-1]["steps"][1]["note"])

    def test_cached_media_uses_each_kind_own_ttl(self):
        two_h_ago = time.time() - 7200
        runtime.MEDIA.data["xhs_vid:v1"] = (two_h_ago, {"kind": "video", "summary": "视频", "path": None})
        runtime.MEDIA.data["xhs_img:i1"] = (two_h_ago, {"kind": "image", "summary": "图片", "path": None})
        cfg = {"video": {"cache_minutes": 180}, "links": {"cache_minutes": 60}}
        self.assertEqual(sites.media_state({"xhs_vid:v1": "video"}, cfg)[0]["summary"], "视频")
        self.assertEqual(sites.media_state({"xhs_img:i1": "image"}, cfg), (None, None))

    def test_cached_video_gets_a_file_per_chat(self):
        res = links.extract("https://www.rednote.com/discovery/item/6b053ede000000002501e480", VIDEO_NOTE_HTML)
        with tempfile.TemporaryDirectory() as d, \
             patch.object(runtime, "DATA", d), \
             patch.object(net, "get_bytes", return_value=(MP4_BYTES, "video/mp4")) as gb, \
             patch.object(videos.keys, "get", return_value="ark-key"), \
             patch.object(videos, "summarize_video", return_value="视频简介") as sv:
            s1, p1 = xhs.summarize_video_note("wxid_a", 1, res, {})
            s2, p2 = xhs.summarize_video_note("wxid_b", 7, res, {})
            self.assertEqual((s1, s2), ("视频简介", "视频简介"))
            self.assertNotEqual(p1, p2)
            self.assertEqual(p2, runtime.media_path("wxid_b", 7, "xhs", "6b053ede000000002501e480"))
            with open(p2, "rb") as f:
                self.assertEqual(f.read(), MP4_BYTES)
            self.assertEqual(gb.call_count, 1)
            sv.assert_called_once()


class TestOversizedVideo(unittest.TestCase):
    def setUp(self):
        links._pages.clear()
        runtime.clear_media()

    def test_oversized_video_is_skipped_unseen_and_marked(self):
        res = links.extract("https://www.rednote.com/discovery/item/6b053ede000000002501e480", VIDEO_NOTE_HTML)
        res["xhs"]["video_size"] = 54_000_000
        res["text"] = "自由潜赛事解说：最丝滑的女子无蹼世界纪录，带你看世界第一选手的划手、蹬腿和出水节奏。" * 2
        url = res["url"]
        cfg = {"video": {"max_bytes": 50_000_000}}
        got, saved = [], []
        with patch.object(links, "fetch", return_value=res), \
             patch.object(videos.keys, "get", return_value="ark-key"), \
             patch.object(net, "get_bytes", side_effect=AssertionError("downloaded")), \
             patch.object(links, "summarize", return_value="主持人吐槽今年攒钱难。"):
            done = links.describe([url], {}, cfg,
                                  lambda u, text, video_path=None: got.append(text),
                                  chat="wxid_u", local_id=1, steps=runtime.Steps(saved.append))
            self.assertTrue(done.wait(5))
        last = saved[-1]
        self.assertEqual([(st["name"], st["state"]) for st in last["steps"]],
                         [("读取链接", "ok"), ("下载视频", "skip"), ("写简介", "ok")])
        self.assertEqual(last["steps"][1]["note"], "视频没有处理：54 MB，超过下载上限 50 MB")
        self.assertEqual((last["state"], last["note"]), ("done", "视频没有处理：54 MB，超过下载上限 50 MB"))
        self.assertEqual(got, ["主持人吐槽今年攒钱难。"])  # the text still gets its 简介

    def test_download_over_the_cap_stops_at_the_first_url(self):
        tried = []

        def big(url, **kw):
            tried.append(url)
            raise runtime.TooBig(0, kw["max_bytes"])

        with patch.object(net, "get_bytes", side_effect=big), self.assertRaises(runtime.TooBig):
            net.download_mp4(["https://a/1.mp4", "https://b/1.mp4"], 50_000_000, 5, "ua")
        self.assertEqual(tried, ["https://a/1.mp4"])


if __name__ == "__main__":
    unittest.main()
