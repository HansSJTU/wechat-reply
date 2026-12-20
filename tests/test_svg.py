"""SVG drawing reply tool (wxbot/media/svg.py, wxbot/features/svg.py, transport image sending, panel UI & chat view)."""
import json
import os
import shutil
import subprocess
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fake_transport import fake_transport
from helpers import isolate_keys, run_ui_js, temp_store

from panel import chat_view
from panel.api import config as config_api
from panel.api import shared
from wxbot.app.pipeline import Pipeline
from wxbot.app import prompts
from wxbot.core.paths import ROOT
from wxbot.features import links, svg
from wxbot.media import svg as svg_media
from wxbot.media.svg import PNG_MAGIC, SvgError
from wxbot.transport.agent_wechat import send as aw_send
from wxbot.transport.agent_wechat.client import Client
from wxbot.transport.agent_wechat.transport import AgentWeChat
from wxbot.transport.base import NotReady, Unsupported
from wxbot.transport.local.transport import LocalTransport

CHAT = "wxid_designer"
OTHER = "wxid_plain"
FRAME_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="720" height="425" viewBox="0 0 720 425">
  <rect width="720" height="425" fill="#faf8f3"/>
  <g font-family="sans-serif" fill="#25343c" text-anchor="middle">
    <text x="360" y="32" font-size="22">自行车车架 · 双横梁改装结构草图</text>
    <text x="205" y="70" font-size="16">侧面｜双横梁</text>
  </g>
  <path id="p1" d="M174 103 Q205 133 236 103 L286 122 L280 347 L130 347 Z" fill="#dbe4e8" stroke="#25343c"/>
  <use href="#p1" x="260"/>
</svg>"""


class TestSvgMedia(unittest.TestCase):
    def test_render_svg_2x_retina_and_title(self):
        r = svg_media.render_svg(FRAME_SVG)
        self.assertTrue(r.png.startswith(PNG_MAGIC))
        self.assertEqual((r.width, r.height), (1440, 850))
        self.assertEqual(r.title, "自行车车架 · 双横梁改装结构草图")
        r_custom = svg_media.render_svg(FRAME_SVG, title="自定义草图", scale=1.0)
        self.assertEqual((r_custom.width, r_custom.height, r_custom.title), (720, 425, "自定义草图"))

    def test_linux_font_probing_cache_fallback_and_render_kwargs(self):
        self.addCleanup(svg_media.reset_font_cache)
        valid_png = svg_media.render_svg(FRAME_SVG, scale=1.0).png

        # macOS keeps exact legacy defaults without invoking fc-match
        svg_media.reset_font_cache()
        with patch.object(svg_media.sys, "platform", "darwin"), \
             patch.object(svg_media.shutil, "which", side_effect=AssertionError("macOS must not probe fc-match")):
            self.assertEqual(svg_media._default_fonts(), ("PingFang SC", "Songti SC", "Menlo"))

        # Linux with fc-match returning preferred Noto / DejaVu families: probed once & cached
        svg_media.reset_font_cache()
        fc_calls = []

        def fake_fc(cmd, **kw):
            fc_calls.append(cmd)
            pattern = cmd[-1]
            mapping = {
                "Noto Sans CJK SC": "Noto Sans CJK SC\n",
                "Noto Serif CJK SC": "Noto Serif CJK SC\n",
                "DejaVu Sans Mono": "DejaVu Sans Mono\n",
            }
            return SimpleNamespace(returncode=0, stdout=mapping.get(pattern, "DejaVu Sans\n"))

        seen_render_kw = {}

        def fake_svg_to_bytes(**kw):
            seen_render_kw.update(kw)
            return valid_png

        with patch.object(svg_media.sys, "platform", "linux"), \
             patch.object(svg_media.shutil, "which", return_value="/usr/bin/fc-match"), \
             patch.object(svg_media.subprocess, "run", side_effect=fake_fc), \
             patch.object(svg_media.resvg_py, "svg_to_bytes", side_effect=fake_svg_to_bytes):
            fonts = svg_media._default_fonts()
            self.assertEqual(fonts, ("Noto Sans CJK SC", "Noto Serif CJK SC", "DejaVu Sans Mono"))
            self.assertEqual(len(fc_calls), 3)
            # Second call and render_svg hit cache without extra fc-match subprocesses
            rendered = svg_media.render_svg(FRAME_SVG, scale=1.0)
            self.assertEqual(len(fc_calls), 3)
            self.assertTrue(rendered.png.startswith(PNG_MAGIC))
            self.assertEqual(seen_render_kw["font_family"], "Noto Sans CJK SC")
            self.assertEqual(seen_render_kw["sans_serif_family"], "Noto Sans CJK SC")
            self.assertEqual(seen_render_kw["serif_family"], "Noto Serif CJK SC")
            self.assertEqual(seen_render_kw["monospace_family"], "DejaVu Sans Mono")

        # Linux candidate fallback order + generic lang=zh-cn fallback
        svg_media.reset_font_cache()

        def fake_fc_alt(cmd, **kw):
            pattern = cmd[-1]
            mapping = {
                "WenQuanYi Micro Hei": "WenQuanYi Micro Hei\n",
                "serif:lang=zh-cn": "AR PL UMing CN\n",
                "Liberation Mono": "Liberation Mono\n",
            }
            return SimpleNamespace(returncode=0, stdout=mapping.get(pattern, "DejaVu Sans\n"))

        with patch.object(svg_media.sys, "platform", "linux"), \
             patch.object(svg_media.shutil, "which", return_value="/usr/bin/fc-match"), \
             patch.object(svg_media.subprocess, "run", side_effect=fake_fc_alt):
            self.assertEqual(
                svg_media._default_fonts(),
                ("WenQuanYi Micro Hei", "AR PL UMing CN", "Liberation Mono"),
            )

        # Linux when fc-match is unavailable or times out -> clean Linux defaults
        svg_media.reset_font_cache()
        with patch.object(svg_media.sys, "platform", "linux"), \
             patch.object(svg_media.shutil, "which", return_value=None):
            self.assertEqual(svg_media._default_fonts(), ("Noto Sans CJK SC", "Noto Serif CJK SC", "DejaVu Sans Mono"))

        svg_media.reset_font_cache()
        with patch.object(svg_media.sys, "platform", "linux"), \
             patch.object(svg_media.shutil, "which", return_value="/usr/bin/fc-match"), \
             patch.object(svg_media.subprocess, "run", side_effect=subprocess.TimeoutExpired(["fc-match"], 2)):
            self.assertEqual(svg_media._default_fonts(), ("Noto Sans CJK SC", "Noto Serif CJK SC", "DejaVu Sans Mono"))

        # Linux under LANG=zh_CN.UTF-8: uses %{family}\n with LC_ALL=C.UTF-8 and matches any comma-separated family
        svg_media.reset_font_cache()
        zh_calls = []

        def fake_fc_zh(cmd, **kw):
            zh_calls.append((cmd, kw.get("env") or {}))
            pattern = cmd[-1]
            mapping = {
                "Noto Sans CJK SC": "思源黑体 CN,Noto Sans CJK SC\n",
                "serif:lang=zh-cn": "文鼎PL细上海宋Uni,AR PL UMing CN\n",
                "Liberation Mono": "Liberation Mono,Liberation Mono Regular\n",
            }
            return SimpleNamespace(returncode=0, stdout=mapping.get(pattern, "DejaVu Sans\n"))

        with patch.dict(os.environ, {"LANG": "zh_CN.UTF-8", "LC_ALL": "zh_CN.UTF-8"}), \
             patch.object(svg_media.sys, "platform", "linux"), \
             patch.object(svg_media.shutil, "which", return_value="/usr/bin/fc-match"), \
             patch.object(svg_media.subprocess, "run", side_effect=fake_fc_zh):
            self.assertEqual(
                svg_media._default_fonts(),
                ("Noto Sans CJK SC", "AR PL UMing CN", "Liberation Mono"),
            )
        self.assertTrue(zh_calls)
        for cmd, env in zh_calls:
            self.assertEqual(cmd[:3], ["/usr/bin/fc-match", "-f", "%{family}\n"])
            self.assertEqual(env.get("LC_ALL"), "C.UTF-8")

    def test_html_and_inline_svg_cjk_font_stacks(self):
        from wxbot.features.deep_analysis import report as da_report
        from wxbot.features.deep_analysis import report_css
        from wxbot.features.fortune import cards as fortune_cards

        self.assertIn('"Noto Serif CJK SC", "Noto Serif SC"', report_css.CSS)
        self.assertIn('"Hiragino Sans GB", "Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC"', report_css.CSS)
        self.assertIn("Noto Sans CJK SC", da_report._SVG_SANS)
        self.assertIn("Source Han Sans SC", da_report._SVG_SANS)
        chart_html = da_report.render_chart_block({
            "kind": "bar",
            "title": "示例",
            "labels": ["甲", "乙"],
            "series": [{"name": "值", "values": [10, 20]}],
        })
        self.assertIn(f'font-family="{da_report._SVG_SANS}"', chart_html)
        self.assertNotIn('font-family="PingFang SC,-apple-system,sans-serif"', chart_html)
        self.assertIn('"Noto Serif CJK SC"', fortune_cards._SERIF)
        self.assertIn('"Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC"', fortune_cards._SANS)

    def test_normalize_repairs_common_llm_quirks_and_clamps_size(self):
        # Mangled markdown xmlns, missing width/height (viewBox-only), bare '&' in text, max_side clamp
        quirky = (
            '<svg xmlns="[http://www.w3.org/2000/svg"](http://www.w3.org/2000/svg%22); viewBox="0 0 1000 500">'
            "<text x='20' y='40'>R&D 结构 &amp; 尺寸</text></svg>"
        )
        r = svg_media.render_svg(quirky, scale=3.0, max_side=1200)
        self.assertEqual((r.width, r.height), (1200, 600))
        self.assertEqual(r.title, "R&D 结构 & 尺寸")

        # Missing both viewBox and width/height falls back to 800x600
        bare = "<svg><circle cx='50' cy='50' r='40' fill='tomato'/></svg>"
        r2 = svg_media.render_svg(bare, scale=1.0)
        self.assertEqual((r2.width, r2.height), (800, 600))

    def test_rejects_unsafe_or_unsupported_svg(self):
        bad_cases = [
            "not an svg at all",
            '<!DOCTYPE svg [<!ENTITY xxe "boom">]><svg><text>&xxe;</text></svg>',
            "<svg><script>alert(1)</script></svg>",
            "<svg onload='alert(1)'><rect width='10' height='10'/></svg>",
            "<svg><foreignObject width='100' height='50'><div>HTML</div></foreignObject></svg>",
            "<svg><image href='file:///etc/passwd' width='10' height='10'/></svg>",
            "<svg><image href='https://example.com/a.png' width='10' height='10'/></svg>",
        ]
        for raw in bad_cases:
            with self.assertRaises(SvgError, msg=raw):
                svg_media.render_svg(raw)

    def test_extract_svgs_strips_fenced_bare_nested_and_truncated_blocks(self):
        nested = (
            "前缀说明\n\n```svg\n<svg viewBox='0 0 100 50'><svg x='10'><rect width='10' height='10'/></svg></svg>\n```\n\n"
            "中间过渡\n<svg width='60' height='60'><circle cx='30' cy='30' r='20'/></svg>\n\n结尾"
        )
        rem, blocks = svg_media.extract_svgs(nested)
        self.assertNotIn("<svg", rem.lower())
        self.assertNotIn("```", rem)
        self.assertEqual(rem, "前缀说明\n\n中间过渡\n\n结尾")
        self.assertEqual(len(blocks), 2)
        for b in blocks:
            self.assertTrue(svg_media.render_svg(b).png.startswith(PNG_MAGIC))

        # Truncated mid-SVG still never leaks raw <svg code into user text
        rem_trunc, _ = svg_media.extract_svgs("看这张草图：\n<svg width='100' height='100'><path d='M0 0")
        self.assertEqual(rem_trunc, "看这张草图：")
        self.assertNotIn("<svg", rem_trunc.lower())

    def test_links_find_urls_ignores_svg_xml_namespaces(self):
        msg = f'草图如下 {FRAME_SVG} 参考 https://example.com/spec'
        self.assertEqual(links.find_urls(msg), ["https://example.com/spec"])

    def test_prompts_finish_preserves_emoji_inside_svg_while_converting_prose(self):
        raw = "画好了🎉\n<svg xmlns='http://www.w3.org/2000/svg' width='80' height='40'><text x='10' y='25'>🎉</text></svg>"
        out = prompts.finish({"wechat_emoji": True}, raw)
        self.assertTrue(out.startswith("画好了[庆祝]"))
        self.assertIn(">🎉</text>", out)


    def test_text_that_only_mentions_svg_is_left_alone(self):
        for text in ("写个 <svg> 标签就能画圆，里面放 circle。\n第二点：记得写 viewBox。",
                     "用 <svg 开头的标签。\n第二点：很重要的内容",
                     '先写 `<svg viewBox="0 0 100 100">`，再往里加图形。\n第二点',
                     "例如 `<svg><circle r='5'/></svg>` 就是一个圆。\n第二点",
                     '<svg width="4" height="4"/>后面还有话'):
            self.assertEqual(svg_media.extract_svgs(text), (text, []), msg=text)
            self.assertEqual(svg.finish_reply(text, []), (text, []), msg=text)
        # ...and gets the usual cleanup, plugin or not
        self.assertEqual(prompts.finish({}, "用 <svg> 标签，**重点**😂"), "用 <svg> 标签，重点[破涕为笑]")
        # a mention in front of a real drawing
        rem, found = svg_media.extract_svgs(f"用 <svg> 标签画：\n{FRAME_SVG}\n就这样")
        self.assertEqual((rem, found), ("用 <svg> 标签画：\n\n就这样", [FRAME_SVG]))
        # a self-closing <svg/> inside a drawing
        inner = "<svg width='9' height='9'><svg/><rect width='9' height='9'/></svg>"
        self.assertEqual(svg_media.extract_svgs(inner + "\n后文"), ("后文", [inner]))

    def test_closing_fence_before_a_drawing_is_not_an_opening_one(self):
        code = "```python\nprint(1)\n```"
        rem, found = svg_media.extract_svgs(f"{code}\n{FRAME_SVG}\n后面的重要说明")
        self.assertEqual((rem, found), (f"{code}\n\n后面的重要说明", [FRAME_SVG]))
        rem, found = svg_media.extract_svgs(f"{code}\n\n```svg\n{FRAME_SVG}\n```\n后文")
        self.assertEqual((rem, found), (f"{code}\n\n后文", [FRAME_SVG]))

    def test_text_around_a_drawing_keeps_its_line_breaks(self):
        for drawing in (FRAME_SVG, f"```svg\n{FRAME_SVG}\n```"):
            raw = f"第一段说明。\n\n{drawing}\n\n第二段说明。"
            self.assertEqual(prompts.finish({}, raw), raw)
            text, images = svg.finish_reply(prompts.finish({}, raw), [])
            self.assertEqual((text, len(images)), ("第一段说明。\n\n第二段说明。", 1))

    def test_missing_side_follows_the_viewbox(self):
        for attrs, size in (('width="800"', (800, 450)), ('height="450"', (800, 450)),
                            ('width="100%" height="90"', (160, 90)), ("", (1600, 900))):
            r = svg_media.render_svg(f'<svg {attrs} viewBox="0 0 1600 900"><rect width="9" height="9"/></svg>', scale=1)
            self.assertEqual((r.width, r.height), size, msg=attrs)

    def test_a_drawing_without_shapes_is_refused(self):
        for raw in ("<svg></svg>", "<svg width='9' height='9'/>", "<svg><g><title>空</title></g></svg>"):
            with self.assertRaisesRegex(SvgError, "没有任何图形", msg=raw):
                svg_media.render_svg(raw)

    def test_only_echoes_of_sent_images_are_dropped(self):
        own = "[图片] 里那个人是老王\n我觉得挺像"
        self.assertEqual(svg.finish_reply(own, [])[0], own)
        history = [{"role": "assistant", "text": "[图片] 旧草图", "image_path": "/x.png"},
                   {"role": "user", "text": "[图片] 我拍的", "image_path": "/y.jpg"}]
        planned = [svg_media.render_svg(FRAME_SVG, title="新草图")]
        text, _ = svg.finish_reply("[图片] 旧草图\n[图片] 新草图\n[图片]\n[图片] 我拍的\n改好了", planned, history=history)
        self.assertEqual(text, "[图片] 我拍的\n改好了")

    def test_a_drawing_that_fails_is_not_silence(self):
        broken = "<svg width='9' height='9'><g></svg>"
        self.assertEqual(svg.finish_reply(broken, []), (svg.NOT_DRAWN, []))
        self.assertEqual(svg.finish_reply(svg.IMAGE_ONLY, []), (svg.NOT_DRAWN, []))
        self.assertEqual(svg.finish_reply(f"画好了。\n{broken}", []), (f"画好了。\n{svg.NOT_DRAWN}", []))
        # unprompted in a group: nobody is waiting for it
        self.assertEqual(svg.finish_reply(broken, [], unprompted=True), ("", []))

    def test_bot_images_do_not_use_up_the_users_photo_places(self):
        td, _ = temp_store(self)
        photo = os.path.join(td, "a.png")
        with open(photo, "wb") as f:
            f.write(svg_media.render_svg(FRAME_SVG).png)
        hist = [{"role": "user", "text": "[图片]", "image_path": photo}] + [
            {"role": "assistant", "text": f"[图片] 草图{i}", "image_path": photo} for i in range(3)]
        inp = prompts.build_input(hist, 3)
        self.assertEqual([p["type"] for p in inp[0]["content"]], ["input_text", "input_image"])
        self.assertEqual(sum(p["type"] == "input_image" for m in inp for p in m["content"]), 1)

    def test_reply_can_tell_declining_from_an_empty_answer(self):
        for raw, kw, want in (("[不回]", {}, ""), ("[不回]", {"silent": prompts.SILENT}, prompts.SILENT),
                              ("", {"silent": prompts.SILENT}, ""), ("好", {"silent": prompts.SILENT}, "好")):
            with patch("wxbot.app.prompts.ai.generate", return_value=SimpleNamespace(text=raw, items=[])):
                self.assertEqual(prompts.reply({"system_prompt": "s"}, [{"role": "user", "text": "hi"}], **kw), want)


class TestSvgPipeline(unittest.TestCase):
    def _make_pipeline(self, td, st, profiles, **tr_kw):
        cfg = {
            "reply": {"debounce_seconds": 0.03, "history_hours": 12, "max_age_seconds": 600,
                      "max_per_minute": 6, "stop_file": os.path.join(td, "STOP")},
            "group": {"auto": False},
            "summary": {"auto": False},
            "llm": {"system_prompt": "sys"},
            "stt": {"provider": "openai"},
            "svg": {"enabled": True, "max_per_turn": 2, "scale": 2, "max_side": 2400},
        }
        texts, imgs = [], []
        tr_args = dict(
            send_text=lambda to, text: (texts.append((to, text)) or {"client_msg_id": f"t{len(texts)}", "detail": "ok"}),
            send_image=lambda to, data, **kw: (
                imgs.append((to, data, kw)) or {"client_msg_id": f"i{len(imgs)}", "new_msg_id": len(imgs), "detail": "ok"}
            ),
        )
        tr_args.update(tr_kw)
        tr = fake_transport(**tr_args)
        return Pipeline(cfg, st, tr, profiles=profiles), texts, imgs

    def _ev(self, chat, text="画张双横梁结构图", lid=1):
        return {"chat": chat, "time": time.time(), "type": "text", "text": text, "local_id": lid,
                "is_group": False, "sender": chat, "sender_name": "甲", "reply": "always", "is_self": False}

    def test_tool_call_self_heals_bad_xml_and_strips_any_duplicate_svg_in_text(self):
        td, st = temp_store(self)
        pipe, texts, imgs = self._make_pipeline(td, st, {CHAT: {"plugins": {"svg": True}}, OTHER: {}})
        seen_tools = {}

        def fake_reply(lcfg, hist, **kw):
            chat_id = OTHER if any("普通会话" in h["text"] for h in hist) else CHAT
            seen_tools[chat_id] = [t["name"] for t in kw.get("tools") or ()]
            if chat_id == OTHER:
                return f"未开插件原样返回 {FRAME_SVG}"
            handler = kw["tool_handlers"]["send_svg"]
            # 1st attempt: invalid XML -> returns structured error instead of raising
            bad = handler(svg="<svg><g></svg>", title="坏图")
            self.assertFalse(bad["ok"])
            self.assertIn("语法错误", bad["error"])
            # 2nd attempt: valid SVG -> queued; model also accidentally pastes <svg> in text (must be stripped!)
            ok = handler(svg=FRAME_SVG, title="双横梁草图")
            self.assertTrue(ok["ok"])
            self.assertEqual((ok["width"], ok["height"]), (1440, 850))
            return f"橙色虚线是双横梁。\n\n```svg\n{FRAME_SVG}\n```"

        with patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply), \
             patch("wxbot.media.svg.DATA", td):
            pipe._ingest(CHAT, e1 := self._ev(CHAT, lid=1))
            pipe._respond(CHAT, [e1])
            pipe._ingest(OTHER, e2 := self._ev(OTHER, text="普通会话", lid=2))
            pipe._respond(OTHER, [e2])

        self.assertIn("send_svg", seen_tools[CHAT])
        self.assertNotIn("send_svg", seen_tools[OTHER])
        # Enabled chat: text has ZERO <svg> code, and 1 deduplicated PNG image was sent
        chat_texts = [t for c, t in texts if c == CHAT]
        self.assertEqual(chat_texts, ["橙色虚线是双横梁。"])
        self.assertEqual(len(imgs), 1)
        self.assertEqual(imgs[0][0], CHAT)
        self.assertTrue(imgs[0][1].startswith(PNG_MAGIC))
        # Paired text + image counts as 1 reply for rate limiting, and follow-up history exposes the saved SVG
        self.assertEqual(st.replies_since(CHAT, 0), 1)
        hist = st.history(CHAT, 0)
        img_rows = [h for h in hist if h["role"] == "assistant" and h.get("image_path")]
        self.assertEqual(len(img_rows), 1)
        self.assertEqual(img_rows[0]["text"], "[图片] 双横梁草图")
        self.assertIn("<svg", img_rows[0]["svg"])
        # Next turn gets recent SVG in background context for iterative edits
        _, _, _, ctx, _ = svg.build_tools(pipe.cfg, CHAT, resolved=pipe.profiles, history=hist)
        self.assertIn("双横梁草图", ctx)
        # Disabled chat: no image sent, text untouched
        other_texts = [t for c, t in texts if c == OTHER]
        self.assertEqual(len(other_texts), 1)
        self.assertIn("<svg", other_texts[0])

    def test_fallback_renders_raw_svg_in_output_and_supports_image_only(self):
        td, st = temp_store(self)
        pipe, texts, imgs = self._make_pipeline(td, st, {CHAT: {"plugins": {"svg": True}}})

        # Case 1: model forgot to call send_svg and dumped prose + raw <svg>
        with patch("wxbot.app.pipeline.prompts.reply",
                   return_value=f"双横梁从车头到座管。\n\n{FRAME_SVG}"), \
             patch("wxbot.media.svg.DATA", td):
            pipe._ingest(CHAT, e1 := self._ev(CHAT, lid=10))
            pipe._respond(CHAT, [e1])

        self.assertEqual(texts, [(CHAT, "双横梁从车头到座管。")])
        self.assertNotIn("<svg", texts[0][1].lower())
        self.assertEqual(len(imgs), 1)

        # Case 2: model outputs ONLY <svg>...</svg> (no accompanying prose) -> sends image only, no empty text
        texts.clear()
        imgs.clear()
        with patch("wxbot.app.pipeline.prompts.reply", return_value=FRAME_SVG), \
             patch("wxbot.media.svg.DATA", td):
            pipe._ingest(CHAT, e2 := self._ev(CHAT, lid=11))
            pipe._respond(CHAT, [e2])

        self.assertEqual(texts, [])
        self.assertEqual(len(imgs), 1)

    def test_not_ready_holds_and_flushes_image_only_reply(self):
        td, st = temp_store(self)
        ready = [False]
        sent_imgs = []

        def _send_img(to, data, **kw):
            if not ready[0]:
                raise NotReady("daemon reconnecting")
            sent_imgs.append((to, len(data)))
            return {"client_msg_id": "i1", "new_msg_id": "s1", "detail": "ok"}

        pipe, texts, _ = self._make_pipeline(td, st, {CHAT: {"plugins": {"svg": True}}}, send_image=_send_img)
        with patch("wxbot.app.pipeline.prompts.reply", return_value=FRAME_SVG), \
             patch("wxbot.app.delivery.notice"), \
             patch("wxbot.media.svg.DATA", td):
            pipe._ingest(CHAT, e1 := self._ev(CHAT, lid=20))
            pipe._respond(CHAT, [e1])
            self.assertEqual(sent_imgs, [])
            self.assertIn(CHAT, pipe.delivery.pending)
            ready[0] = True
            pipe.delivery.flush_pending()

        self.assertEqual(texts, [])
        self.assertEqual(len(sent_imgs), 1)

    def test_image_after_a_sent_text_is_held_until_ready(self):
        td, st = temp_store(self)
        down, sent = [True], []

        def _send_img(to, data, **kw):
            if down[0]:
                raise NotReady("daemon reconnecting")
            sent.append(to)
            return {"client_msg_id": f"i{len(sent)}", "new_msg_id": len(sent), "detail": "ok"}

        pipe, texts, _ = self._make_pipeline(td, st, {CHAT: {"plugins": {"svg": True}}}, send_image=_send_img)
        with patch("wxbot.app.pipeline.prompts.reply", return_value=f"画好了。\n\n{FRAME_SVG}"), \
             patch("wxbot.app.delivery.notice"), patch("wxbot.media.svg.DATA", td):
            pipe._ingest(CHAT, e1 := self._ev(CHAT, lid=30))
            pipe._respond(CHAT, [e1])
            self.assertEqual((texts, sent), ([(CHAT, "画好了。")], []))
            pipe.delivery.flush_pending()  # still down: held again
            self.assertIn(CHAT, pipe.delivery.pending)
            down[0] = False
            pipe.delivery.flush_pending()
        self.assertEqual((texts, sent, pipe.delivery.pending), ([(CHAT, "画好了。")], [CHAT], {}))
        self.assertEqual(st.replies_since(CHAT, 0), 1)  # one reply, though its image came later

    def test_image_still_goes_out_when_the_text_is_uncertain(self):
        td, st = temp_store(self)
        pipe, _, imgs = self._make_pipeline(
            td, st, {CHAT: {"plugins": {"svg": True}}},
            send_text=lambda to, text: {"client_msg_id": "t", "detail": "queued", "uncertain": True})
        with patch("wxbot.app.pipeline.prompts.reply", return_value=f"画好了。\n\n{FRAME_SVG}"), \
             patch("wxbot.media.svg.DATA", td):
            pipe._ingest(CHAT, e1 := self._ev(CHAT, lid=31))
            pipe._respond(CHAT, [e1])
        self.assertEqual(len(imgs), 1)

    def test_declining_cancels_the_drawing_but_an_empty_answer_does_not(self):
        for answer, want in ((prompts.SILENT, 0), ("", 1)):
            td, st = temp_store(self)
            pipe, texts, imgs = self._make_pipeline(td, st, {CHAT: {"plugins": {"svg": True}}})

            def fake_reply(lcfg, hist, **kw):
                self.assertTrue(kw["tool_handlers"]["send_svg"](svg=FRAME_SVG, title="草图")["ok"])
                self.assertEqual(kw["silent"], prompts.SILENT)
                return answer

            with patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply), patch("wxbot.media.svg.DATA", td):
                pipe._ingest(CHAT, e1 := self._ev(CHAT, lid=40))
                pipe._respond(CHAT, [e1])
            self.assertEqual((texts, len(imgs)), ([], want), msg=repr(answer))


class TestTransportImageSend(unittest.TestCase):
    def test_agent_wechat_send_image_and_echo_suppression(self):
        calls = []

        class FakeHttp:
            def post(self, url, **kw):
                calls.append(("POST", url, kw))
                if url.endswith("/uploads"):
                    return _resp(201, {"id": "src_img_1"})
                if url.endswith("/sends"):
                    return _resp(202, {"job": {"id": "job_img_1", "state": "queued"}})
                raise AssertionError(url)

            def get(self, url, **kw):
                calls.append(("GET", url, kw))
                if url.endswith("/jobs/job_img_1"):
                    return _resp(200, {"job": {
                        "id": "job_img_1", "state": "completed", "serverMessageId": "srv_img_1",
                        "result": {"serverAcceptance": "accepted", "serverMessageId": "srv_img_1", "messageId": "m_img_1"},
                    }})
                if url.endswith("/messages/m_img_late/media"):
                    return _resp(200, {"items": [{"id": "a1", "kind": "image", "jobId": "job_img_late"}]})
                raise AssertionError(url)

            def delete(self, url, **kw):
                calls.append(("DELETE", url, kw))
                return _resp(200, {"released": True})

        def _resp(code, body):
            class R:
                status_code = code
                text = json.dumps(body)
                def json(self):
                    return body
            return R()

        client = Client("http://127.0.0.1:6174", "tok", http=FakeHttp())
        res = aw_send.send_image(client, "acc1", CHAT, b"\x89PNG\r\n\x1a\nfake", mime="image/png", filename="a.png")
        self.assertEqual((res["client_msg_id"], res["new_msg_id"], res["uncertain"]), ("job_img_1", "srv_img_1", False))
        sends_post = next(kw for m, u, kw in calls if m == "POST" and u.endswith("/sends"))
        self.assertEqual(sends_post["json"],
                         {"kind": "image", "threadId": CHAT, "sourceId": "src_img_1", "imageQuality": "standard"})
        self.assertTrue(any(m == "DELETE" and u.endswith("/uploads/src_img_1") for m, u, _ in calls))

        # Verify AgentWeChat._is_echo matches outgoing type=3 (image) by ID and by MediaAsset.jobId
        aw = AgentWeChat.__new__(AgentWeChat)
        aw.client, aw.account = client, "acc1"
        aw._sent_lock = threading.Lock()
        done = threading.Event()
        done.set()
        aw._sent = [
            {"kind": "image", "chat": CHAT, "text": "", "at": time.time(),
             "ids": {"m_img_1", "srv_img_1"}, "job_id": "job_img_1", "done": done},
            {"kind": "image", "chat": CHAT, "text": "", "at": time.time(),
             "ids": set(), "job_id": "job_img_late", "done": done},
        ]
        self.assertFalse(aw._is_echo({"id": "m_other", "threadId": CHAT, "type": 3, "direction": "outgoing"}))
        self.assertTrue(aw._is_echo({"id": "m_img_1", "threadId": CHAT, "type": 3, "direction": "outgoing"}))
        self.assertTrue(aw._is_echo({"id": "m_img_late", "threadId": CHAT, "type": 3, "direction": "outgoing"},
                                    origin="local_send"))
        self.assertEqual(aw._sent, [])

        # LocalTransport sets can_send_images=False and raises Unsupported
        lt = LocalTransport.__new__(LocalTransport)
        self.assertFalse(lt.can_send_images)
        self.assertFalse(svg.enabled({}, CHAT, resolved={CHAT: {"plugins": {"svg": True}}}, can_send=lt.can_send_images))
        with self.assertRaises(Unsupported):
            lt.send_image(CHAT, b"png")


class TestSvgPanelAndChatView(unittest.TestCase):
    def test_panel_reply_tools_section_and_chat_viewer_image_bubble(self):
        root, _ = isolate_keys(self)
        td, st = temp_store(self)
        shutil.copy(os.path.join(ROOT, "config.toml"), root)

        with patch("panel.api.shared.chat_name_map", return_value={CHAT: {"name": "设计群", "is_group": True}}), \
             patch.object(shared, "get_store", return_value=st):
            added = config_api.mutate_chat_plugin({"action": "add", "chat": CHAT, "plugin": "svg"}, root=root)
            self.assertTrue(added["detail"]["plugins"]["svg"]["enabled"])
            self.assertFalse(added["detail"]["proactive_enabled"])
            cfg = config_api.config_view(root=root)

        run_ui_js(self, f"""
state.config = {json.dumps(cfg, ensure_ascii=False)};
state.chats = [{{ chat: "{CHAT}", name: "设计群", plugins: ["svg"], plugins_active: ["svg"] }}];
const pro = viewSystemProactive(state.config);
must(pro.includes("回复工具") && pro.includes("SVG 画图"), "SVG 画图 listed under 回复工具");
must(!pro.includes("国内用高德，国外用 Google。"), "old map-only hint removed from 回复工具 footer");
must(pro.includes("已开启 · 1 个会话"), "shows active chat count for SVG 画图");
const media = viewSystemMedia(state.config);
must(!media.includes("SVG 画图"), "SVG 画图 not listed under 媒体与内容");
const plug = id => ({{ ...state.config.available_plugins.find(p => p.id === id), raw_enabled: true, enabled: true,
                       params: {{}}, overrides: {{}} }});
const d = {{ chat: "{CHAT}", name: "设计群", is_group: true, proactive_enabled: false, profile: {{}},
            available_plugins: state.config.available_plugins, plugins: {{ svg: plug("svg"), amap: plug("amap") }} }};
const svgPage = viewPluginPage(d, "svg");
must(!svgPage.includes('data-path="places"'), "SVG 画图 page has no 常用地点 input");
must(!svgPage.includes("主动消息"), "SVG 画图 needs no 主动消息");
const amapPage = viewPluginPage(d, "amap");
must(!amapPage.includes("两个地图都加了"), "enabling SVG 画图 does not count as a second map");
""")

        # Verify panel/chat_view.py + chatlog.js render sent SVG images as image bubbles
        with patch("wxbot.media.svg.DATA", td), patch("panel.chat_view.DATA", td):
            os.makedirs(os.path.join(td, "media"), exist_ok=True)
            with open(os.path.join(td, "messages.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"chat": CHAT, "chat_name": "设计群", "is_group": True, "is_self": False,
                                    "time": 100.0, "type": "text", "text": "画张图", "sender": "u1",
                                    "sender_name": "甲", "local_id": 1, "reply": "mention"}) + "\n")
            rendered = svg_media.render_svg(FRAME_SVG)
            png_path = svg_media.save_svg_png(rendered.png)
            st.add(CHAT, "assistant", "[图片] 双横梁草图", png_path, at=102.0, type="image", client_msg_id="img1")
            with patch.object(chat_view, "load_config", lambda: {"reply": {}, "group": {}}):
                view = chat_view.chat(CHAT)

        bot_items = [i for i in view["items"] if i.get("bot")]
        self.assertEqual(len(bot_items), 1)
        self.assertEqual((bot_items[0]["type"], bot_items[0]["image"]), ("image", os.path.basename(png_path)))


if __name__ == "__main__":
    unittest.main()
