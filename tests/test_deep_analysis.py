"""Deep analysis reply tool, YouTube reader, adaptive long-audio STT, editorial report builder, and pipeline flow."""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import wave
from unittest.mock import patch

import ai
from fake_transport import fake_transport
from helpers import isolate_keys, run_ui_js, temp_store

from panel import chat_view
from panel.api import config as config_api
from panel.api import plugins as plugins_api
from panel.api import shared
from panel.api import sources as sources_api
from wxbot.app.pipeline import Pipeline
from wxbot.core.config import load_config, validate_config
from wxbot.core.paths import ROOT
from wxbot.features import deep_analysis, links
from wxbot.infra import runtime, webrender
from wxbot.media import long_audio, report, stt
from wxbot.readers import youtube
from wxbot.transport import Unsupported

CHAT = "wxid_analyst"
GROUP = "999888777@chatroom"
SAMPLE_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x03p\x00\x00\x07\xd0"
    b"\x08\x06\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00IEND\xaeB`\x82"
)

SAMPLE_MD = """# AI 基础设施周期：从算力竞赛走向推理经济学

> 拆解全球云厂资本开支转向与单位推理成本下降的底层逻辑 ([stats.gov.cn](https://stats.gov.cn/a?utm_source=openai))

演讲者认为，2026 年是 AI 投资从预训练转向推理效率的分水岭，**单位推理成本下降 86%**。

1. **推理占比反超**：新增算力中用于在线推理的预算首次超过预训练。
2. **商业闭环跑通**：高频 Agent 工作流毛利由负转正。
   - 缩进的子项

## 一、资本开支：预算流向推理集群

增量资本开支中超过半数流向定制 ASIC 与推理集群。 ([sec.gov](https://sec.gov/x?utm_source=openai))

预训练扩张 → 推理成本拐点 → Agent 规模化

**典型工作流单次经济学对比**
| 场景 | 耗时 | 推理成本 |
|---|---|---|
| 客服闭环 | 8秒 | $0.012 |
| 研报生成 | 95秒 | $0.340 |

```chart
{"kind": "bar", "title": "训练与推理 CapEx 结构", "subtitle": "单位：亿美元", "labels": ["2024", "2025", "2026E"],
 "series": [{"name": "训练", "values": [1080, 1320, 1410]}, {"name": "推理", "values": [560, 940, 1710]}],
 "unit": "亿", "footnote": "公开指引汇总"}
```

### 软件栈提效

> “推理才是真正的收入。”

- FP4 量化与投机解码带来 4.2x 吞吐提升。

## 二、风险传导

他设想的风险传导路径是：股价下跌 → 担保比例下降 → 强制平仓 → 进一步下跌

1. 先看担保比例
2. 再看汇金动向

## 最值得带走的地方

它把 AI 基础设施投资从“算力规模叙事”拉回到了“单位推理回报率”本身。
"""


class TestYouTubeReader(unittest.TestCase):
    def test_parse_url_variants(self):
        cases = [
            ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s", "dQw4w9WgXcQ"),
            ("https://youtu.be/dQw4w9WgXcQ?si=abc", "dQw4w9WgXcQ"),
            ("https://m.youtube.com/shorts/AbCdEf12345", "AbCdEf12345"),
            ("https://www.youtube.com/live/ZyXwVu98765", "ZyXwVu98765"),
            ("https://www.youtube.com/embed/1234567890a", "1234567890a"),
        ]
        for url, expected in cases:
            parsed = youtube.parse_url(url)
            self.assertIsNotNone(parsed, url)
            self.assertEqual(parsed["video_id"], expected)
        self.assertIsNone(youtube.parse_url("https://www.youtube.com/@channel"))
        self.assertIsNone(youtube.parse_url("https://example.com/watch?v=dQw4w9WgXcQ"))

    def test_subtitle_parsers_and_track_priority(self):
        j3 = json.dumps({
            "events": [
                {"tStartMs": 1000, "segs": [{"utf8": "Hello world"}]},
                {"tStartMs": 2000, "segs": [{"utf8": "Hello world"}]},  # exact duplicate
                {"tStartMs": 3000, "segs": [{"utf8": "Hello world again"}]},  # rolling prefix
            ]
        })
        self.assertEqual(youtube.parse_json3_subtitles(j3), "[00:01] Hello world\n[00:03] again")

        vtt = (
            "WEBVTT\nKind: captions\n\n"
            "00:00:05.000 --> 00:00:08.000\n<c>First line</c>\n\n"
            "00:01:02.500 --> 00:01:05.000\nSecond line\n"
        )
        self.assertEqual(youtube.parse_vtt_subtitles(vtt), "[00:05] First line\n[01:02] Second line")

        xml_raw = '<transcript><text start="12.4">Key &amp; insight</text></transcript>'
        self.assertEqual(youtube.parse_xml_subtitles(xml_raw), "[00:12] Key & insight")

        tracks = [
            {"languageCode": "en", "kind": "asr", "baseUrl": "https://yt/en-asr"},
            {"languageCode": "en", "baseUrl": "https://yt/en"},
            {"languageCode": "zh-Hans", "kind": "asr", "baseUrl": "https://yt/zh-asr"},
            {"languageCode": "zh-CN", "baseUrl": "https://yt/zh"},
        ]
        self.assertEqual(youtube._pick_caption_track(tracks)["baseUrl"], "https://yt/zh")
        self.assertEqual(youtube._pick_caption_track(tracks[:3])["baseUrl"], "https://yt/en")

    def test_extract_chapters_and_unclipped_links_fetch(self):
        desc = "Intro note\n00:00 Opening\n05:20 CapEx Shift\n1:02:10 Q&A\n"
        chs = youtube.extract_chapters(desc)
        self.assertEqual(len(chs), 3)
        self.assertEqual(chs[2]["time"], "1:02:10")

        long_body = "人工智能基础设施研究。" * 1000  # 11,000 chars > default 6,000 max_chars
        fake_page = {
            "url": "https://example.com/long-article",
            "title": "长文",
            "source": "Example",
            "date": "2026-12-01",
            "description": "",
            "text": long_body,
        }
        links._pages.clear()
        with patch("wxbot.features.links._platform_fetch", return_value=fake_page):
            clipped = links.fetch("https://example.com/long-article", {"links": {"max_chars": 6000}}, clip=True)
            full = links.fetch("https://example.com/long-article", {"links": {"max_chars": 6000}}, clip=False)
        self.assertTrue(clipped.get("truncated"))
        self.assertEqual(len(clipped["text"]), 6000)
        self.assertFalse(full.get("truncated"))
        self.assertEqual(len(full["text"]), len(long_body))

    def test_watch_page_uses_net_request_text(self):
        pr = {
            "videoDetails": {"title": "Test Talk", "author": "Speaker", "lengthSeconds": "600", "shortDescription": "00:00 Intro\n05:00 Main"},
            "microformat": {"playerMicroformatRenderer": {"publishDate": "2026-12-01"}},
            "captions": {"playerCaptionsTracklistRenderer": {"captionTracks": [
                {"languageCode": "zh-CN", "baseUrl": "https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ"}
            ]}},
        }
        fake_html = f"<script>var ytInitialPlayerResponse = {json.dumps(pr)};</script>"
        fake_sub = json.dumps({"events": [{"tStartMs": 1000, "segs": [{"utf8": "欢迎收听"}]}]})

        def fake_req(url, **kw):
            if "timedtext" in url:
                return url, 200, "application/json", fake_sub
            return url, 200, "text/html", fake_html

        with patch("wxbot.infra.net.request_text", side_effect=fake_req):
            got = youtube._fetch_via_watch_page("dQw4w9WgXcQ", 10.0)
        self.assertIsNotNone(got)
        self.assertEqual(got["title"], "Test Talk")
        self.assertEqual(got["transcript"], "[00:01] 欢迎收听")


class TestLongAudioAdaptiveSTT(unittest.TestCase):
    def test_chunk_seconds_adapts_to_configured_stt_provider(self):
        self.assertEqual(long_audio.chunk_seconds_for({"models": {"stt": {"use": "deepseek/asr"}}}), (105.0, "deepseek"))
        self.assertEqual(long_audio.chunk_seconds_for({"models": {"stt": {"use": "gemini/gemini-3.5-transcribe"}}}), (330.0, "gemini"))
        self.assertEqual(long_audio.chunk_seconds_for({"models": {"stt": {"use": "openai/gpt-transcribe"}}}), (540.0, "openai"))
        self.assertEqual(long_audio.chunk_seconds_for({"models": {"stt": {"use": "volcspeech/bigmodel"}}}), (600.0, "volc"))
        self.assertEqual(
            long_audio.chunk_seconds_for({"stt": {"provider": "http", "url": "http://127.0.0.1:8767/transcribe"}}),
            (480.0, "http"),
        )

    def test_plan_splits_respects_cap_and_silence_boundaries(self):
        # Fits under ceiling -> single uncut chunk
        self.assertEqual(long_audio.plan_splits(400.0, 540.0), [(0.0, 400.0)])

        # Long speech with silence midpoints -> cuts on natural pauses inside [0.65*cap, cap]
        silences = [(40.0, 0.8), (94.2, 1.1), (186.5, 0.9), (260.0, 0.5)]
        segs = long_audio.plan_splits(270.0, 105.0, silences)
        self.assertEqual(len(segs), 3)
        self.assertAlmostEqual(segs[0][1], 94.2, places=1)
        self.assertAlmostEqual(segs[1][1], 186.5, places=1)
        self.assertAlmostEqual(segs[2][1], 270.0, places=1)
        for s0, s1 in segs:
            self.assertLessEqual(s1 - s0, 105.0 + 1e-6)

        # No silences -> falls back to hard cap cleanly
        segs_hard = long_audio.plan_splits(250.0, 105.0, [])
        self.assertEqual(segs_hard, [(0.0, 105.0), (105.0, 210.0), (210.0, 250.0)])

    def test_transcribe_audio_file_single_and_chunked(self):
        with tempfile.TemporaryDirectory() as td:
            wav_path = os.path.join(td, "speech.wav")
            with wave.open(wav_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"\x00\x00" * 16000 * 2)  # 2 seconds of silence

            calls = []

            def fake_transcribe(path, cfg, **kw):
                calls.append((os.path.basename(path), cfg["stt"]["timeout_seconds"]))
                return stt.Result("openai", text="测试演讲内容。")

            with patch("wxbot.media.long_audio.stt.transcribe", side_effect=fake_transcribe):
                text, dur, chunks = long_audio.transcribe_audio_file(
                    wav_path, {"models": {"stt": {"use": "openai/gpt-transcribe"}}}, duration=2.0,
                )
            self.assertEqual(chunks, 1)
            self.assertAlmostEqual(dur, 2.0, places=1)
            self.assertEqual(text, "[00:00] 测试演讲内容。")
            self.assertGreaterEqual(calls[0][1], 90.0)

    def test_long_audio_disk_cache_persists_across_memory_clear(self):
        url = "https://www.youtube.com/watch?v=cacheTest123"
        with tempfile.TemporaryDirectory() as td:
            cache_dir = os.path.join(td, "transcripts")
            dl_calls = 0
            stt_calls = 0

            def fake_dl(u, out_dir, **kw):
                nonlocal dl_calls
                dl_calls += 1
                p = os.path.join(out_dir, "audio.m4a")
                with open(p, "wb") as f:
                    f.write(b"fake")
                return p, 3600.0

            def fake_stt(path, cfg, **kw):
                nonlocal stt_calls
                stt_calls += 1
                return "[00:00] 持久化缓存测试文稿。", 3600.0, 9

            long_audio._TRANSCRIPT_CACHE.clear()
            with patch.object(long_audio, "CACHE_DIR", cache_dir), \
                 patch.object(long_audio, "download_audio", side_effect=fake_dl), \
                 patch.object(long_audio, "transcribe_audio_file", side_effect=fake_stt):
                first = long_audio.transcribe_video_url(url, {})
                self.assertFalse(first["cached"])
                self.assertEqual((dl_calls, stt_calls), (1, 1))

                # Simulate bot restart by wiping in-memory cache
                long_audio._TRANSCRIPT_CACHE.clear()
                prog = {}
                steps = runtime.Steps(prog.update)
                second = long_audio.transcribe_video_url(url, {}, steps=steps)
                steps.finish()
                self.assertTrue(second["cached"])
                self.assertEqual(second["transcript"], "[00:00] 持久化缓存测试文稿。")
                self.assertEqual((dl_calls, stt_calls), (1, 1))
                self.assertTrue(any(s["name"] == "复用转写缓存" for s in prog["steps"]))
            long_audio._TRANSCRIPT_CACHE.clear()


class TestEditorialReportBuilder(unittest.TestCase):
    def test_parse_draft_conventions(self):
        doc = report.parse_draft(SAMPLE_MD)
        self.assertEqual(doc["title"], "AI 基础设施周期：从算力竞赛走向推理经济学")
        self.assertTrue(doc["subtitle"].startswith("拆解全球云厂"))
        self.assertNotIn("stats.gov.cn", doc["subtitle"])
        self.assertEqual([b[0] for b in doc["intro"]], ["p", "list"])
        self.assertEqual(doc["intro"][1][2][2], (1, "缩进的子项"))
        # "一、" is dropped (the section number shows instead); the closing section is pulled out
        self.assertEqual([x["heading"] for x in doc["sections"]], ["资本开支：预算流向推理集群", "风险传导"])
        self.assertEqual(doc["closing"]["heading"], "最值得带走的地方")
        kinds = [b[0] for b in doc["sections"][0]["blocks"]]
        self.assertEqual(kinds, ["p", "flow", "table", "chart", "h3", "quote", "list"])
        blocks = doc["sections"][0]["blocks"]
        table = blocks[2][1]
        self.assertEqual(table["title"], "典型工作流单次经济学对比")
        self.assertEqual(table["alignments"], ["left", "right", "right"])
        self.assertEqual([st["title"] for st in blocks[1][1]["steps"]], ["预训练扩张", "推理成本拐点", "Agent 规模化"])
        flow = doc["sections"][1]["blocks"][0]
        self.assertEqual(flow[0], "flow")
        self.assertEqual(flow[1]["title"], "他设想的风险传导路径是")
        self.assertEqual(len(flow[1]["steps"]), 4)

    def test_parse_draft_fallbacks(self):
        # A long sentence with one arrow stays a paragraph; lone ↓ lines make a vertical flow; a bad chart is dropped
        md = (
            "## 小节\n\n过去依靠卖地 → 再投资，这句话很长并且是一个完整的句子。\n\n"
            "旧模式\n↓\n结构转型\n↓\n新模式\n\n```chart\n{not json}\n```\n\n"
            "| a | b | c | d | e |\n|---|---|---|---|---|\n| 1 | 2 | 3 | 4 | 5 |\n"
        )
        doc = report.parse_draft(md)
        self.assertEqual(doc["title"], "")
        kinds = [b[0] for b in doc["sections"][0]["blocks"]]
        self.assertEqual(kinds, ["p", "flow", "table"])
        self.assertEqual([st["title"] for st in doc["sections"][0]["blocks"][1][1]["steps"]], ["旧模式", "结构转型", "新模式"])
        html_doc = report.build_html(md, fallback_title="视频原标题")
        self.assertIn("视频原标题", html_doc)
        self.assertIn('class="ed-table wide lead-nowrap"', html_doc)  # 5 columns; short row labels stay on one line
        self.assertNotIn('<section class="summary-box">', html_doc)

    def test_review_fixes_links_titles_flows_fences_references(self):
        # a citation or image that opens a line keeps that line apart from the heading above
        md = "### 小标题\n([来源](https://x.com/a)) 正文\n![示意图](https://x.com/i.png)\n图后"
        self.assertEqual(report.strip_links_md(md), "### 小标题\n 正文\n\n图后")
        self.assertNotIn("!", report.strip_citations("见![图](https://x.com/i.png)此"))
        doc = report.parse_draft(
            "## 一、节\n\n```\n# 注释\n```\n\n**中美路线对比**：\n| a | b | c |\n|---|---|---|\n| 1 | 2 | 3 |\n\n"
            "**短期**走弱，但长期看**科技**\n| a | b |\n|---|---|\n| x | y |\n\n"
            "09:30 跳水 → 10:00 反弹 → 收盘翻红\n\n## 最值得带走的地方\n\n收尾。\n\n## 参考来源\n\n- 某网页\n"
        )
        self.assertEqual([x["heading"] for x in doc["sections"]], ["节"])  # "# 注释" in code is no section
        self.assertEqual(doc["closing"]["heading"], "最值得带走的地方")  # the trailing reference list is dropped
        blocks = doc["sections"][0]["blocks"]
        self.assertEqual([b[0] for b in blocks], ["p", "table", "p", "table", "flow"])
        self.assertEqual(blocks[1][1]["title"], "中美路线对比")
        self.assertEqual(blocks[3][1]["title"], "")  # a sentence with bold words stays a sentence
        self.assertEqual(blocks[4][1]["title"], "")  # "09:30" is part of a step, not a flow title
        self.assertEqual(blocks[4][1]["steps"][0]["title"], "09:30 跳水")

    def test_panel_report_title(self):
        self.assertEqual(chat_view.report_title("[图片] 【深度分析】长报告（第 2/4 张）"), "长报告（第 2/4 张）")
        self.assertEqual(chat_view.report_title("[图片] 【深度分析】长报告\n来源：YouTube"), "长报告")

    def test_paginate_breaks_between_blocks_and_keeps_headers_with_their_body(self):
        # units: 0 summary, 1 head, 2 block, 3 block, 4 head, 5 block, 6 footer
        heights = [300, 80, 900, 700, 80, 1200, 200]
        heads = {1, 4}
        pages = report.paginate(heights, heads, first_budget=1900, budget=2000)
        self.assertEqual(pages, [[0, 1, 2], [3, 4, 5], [6]])
        # a header that would end a page moves on with its first block
        self.assertEqual(report.paginate([500, 80, 900], {1}, first_budget=600, budget=2000), [[0], [1, 2]])
        # a unit taller than a page gets one of its own
        self.assertEqual(report.paginate([100, 5000, 100], set(), first_budget=1000, budget=1000), [[0], [1], [2]])

    def test_long_report_renders_as_pages(self):
        md = SAMPLE_MD
        calls = []

        def fake_measure(html_doc, **kw):
            calls.append("measure")
            n = html_doc.count(" data-u")
            return 30000, [i * (30000 / n) for i in range(n)]

        def fake_render(html_doc, **kw):
            calls.append(html_doc)
            return webrender.RenderedImage(png=SAMPLE_PNG, width=880, height=2000, title="t", sha256="x")

        with patch.object(webrender, "measure_html", side_effect=fake_measure), \
             patch.object(webrender, "render_html", side_effect=fake_render):
            pages = report.render_report(md, scale=2)
        self.assertGreater(len(pages), 1)
        htmls = calls[1:]
        self.assertEqual(len(htmls), len(pages))
        n = len(pages)
        self.assertIn('class="masthead"', htmls[0])
        self.assertIn(f"1 / {n}", htmls[0])
        self.assertIn("下一张继续", htmls[0])
        self.assertNotIn('class="masthead"', htmls[-1])
        self.assertIn(f'<span class="run-page">{n} / {n}</span>', htmls[-1])
        self.assertNotIn("下一张继续", htmls[-1])
        self.assertIn("doc-footer", htmls[-1])
        self.assertNotIn(" data-u", "".join(htmls))
        # a report that would split in two goes out as three shorter pages (WeChat merges three or more)
        calls.clear()
        # 4500 logical px: two pages at 2625 per page (5250 px at 2×)
        two = lambda html_doc, **kw: (calls.append("m") or (4500, [i * 4500 / html_doc.count(" data-u")
                                                                   for i in range(html_doc.count(" data-u"))]))
        with patch.object(webrender, "measure_html", side_effect=two), \
             patch.object(webrender, "render_html", side_effect=fake_render):
            self.assertEqual(len(report.render_report(md, scale=2)), 3)
        units, _ = report._doc_parts(md, category="", source_meta="", sources=(), fallback_title="", generated_at="")
        self.assertIn("h3", [u.get("block") for u in units])  # ### subheadings move on with their block
        # a short report is one image from the same measured document
        calls.clear()
        with patch.object(webrender, "measure_html", return_value=(3000, [0.0] * 99)), \
             patch.object(webrender, "render_html", side_effect=fake_render):
            self.assertEqual(len(report.render_report(md, scale=2)), 1)

        # Long Chinese labels on a vertical bar chart auto-switch to hbar to prevent X-axis collisions
        long_bar = {
            "kind": "bar",
            "title": "阻碍因素",
            "labels": ["内部数据孤岛与权限碎片化问题", "企业审计合规与安全边界约束"],
            "series": [{"name": "占比", "values": [68, 57]}],
            "unit": "%",
        }
        cleaned = report._clean_chart(long_bar)
        self.assertIsNotNone(cleaned)
        self.assertEqual(cleaned[0], "hbar")

        # Multi-series line chart renders cleanly
        line_html = report.render_chart_block({
            "kind": "line",
            "title": "成本趋势",
            "labels": ["Q1", "Q2", "Q3", "Q4"],
            "series": [
                {"name": "A", "values": [10.0, 7.5, 4.0, 2.1]},
                {"name": "B", "values": [3.0, 2.0, 1.1, 0.4]},
            ],
            "unit": "$",
        })
        self.assertIn("<polyline", line_html)
        self.assertIn("chart-legend", line_html)

        # Full HTML contains offline CSP, escapes raw script injection, strips OpenAI citations, renders every block
        injected = SAMPLE_MD.replace("## 二、风险传导", "## 二、风险传导\n\n<script>alert(1)</script> **安全校验**")
        html_doc = report.build_html(
            injected, category="演讲精读", source_meta="YouTube · 2026-12-04 · 1:02:29",
            sources=[{"label": "原视频", "detail": "YouTube"}], generated_at="2026-12-17",
        )
        self.assertIn("default-src 'none'", html_doc)
        self.assertNotIn("<script>alert(1)</script>", html_doc)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_doc)
        self.assertNotIn("utm_source=openai", html_doc)
        self.assertNotIn("https://sec.gov", html_doc)
        self.assertIn("<strong>单位推理成本下降 86%</strong>", html_doc)
        for cls in ('class="ed-table lead-nowrap"', 'class="flow-stack"', 'class="viz-body"', 'class="ed-quote"', 'class="ed-h3"',
                    'class="takeaway-list"', 'class="closing-box"', 'class="li-num"', "summary-lead"):
            self.assertIn(cls, html_doc)
        self.assertIn('<span class="sec-num">02</span>', html_doc)
        self.assertNotIn('<span class="sec-num">03</span>', html_doc)
        self.assertIn("演讲精读", html_doc)
        self.assertIn("1:02:29", html_doc)
        self.assertIn("原视频", html_doc)
        self.assertIn("DEEP BRIEF", html_doc)

        digest = report.report_to_history_text(SAMPLE_MD, source_meta="YouTube · 2026-12-04")
        self.assertIn("[图片] 【深度分析】AI 基础设施周期", digest)
        self.assertIn("来源：YouTube · 2026-12-04", digest)
        self.assertIn("推理占比反超", digest)
        self.assertIn("典型工作流单次经济学对比", digest)
        self.assertIn("股价下跌 → 担保比例下降", digest)
        self.assertIn("最值得带走的地方", digest)
        self.assertNotIn("utm_source=openai", digest)


class TestDeepAnalysisToolAndPipeline(unittest.TestCase):
    def setUp(self):
        deep_analysis._ACTIVE_CHATS.clear()

    def tearDown(self):
        deep_analysis._ACTIVE_CHATS.clear()

    def test_config_validation_and_defaults(self):
        cfg = load_config()
        validate_config(cfg)
        s = deep_analysis.settings(cfg)
        self.assertEqual(s["model"], "openai/gpt-6.2-sol")
        self.assertEqual(s["effort"], "high")
        self.assertTrue(s["web_search"])
        self.assertTrue(s["audio_fallback"])
        self.assertIn("youtube", cfg["links"])

        for bad in ({"effort": "turbo"}, {"model": "/x"}):
            bad_cfg = {**cfg, "deep_analysis": {**cfg["deep_analysis"], **bad}}
            with self.assertRaises(ValueError, msg=bad):
                validate_config(bad_cfg)

    def test_context_isolation_and_web_search_gating(self):
        history = [
            {"role": "user", "text": "今天天气怎么样"},
            {"role": "assistant", "text": "第二轮分析已经启动了。这次重点拆解某个窄问题。"},
            {"role": "assistant", "text": "[图片] 【深度分析】旧报告标题\n总览：旧报告摘要"},
            {"role": "user", "text": "帮我看看这篇"},
        ]
        ex = deep_analysis._recent_excerpt(history)
        self.assertNotIn("【深度分析】", ex)
        self.assertNotIn("分析已经启动", ex)

        req_full = deep_analysis.AnalysisRequest(
            chat=CHAT, url="https://example.com/a", focus="", context_excerpt=ex, settings={"web_search": True},
        )
        src_full = {"kind": "video", "title": "T", "meta": "标题：T", "body": "长文内容" * 700}
        prompt_full = deep_analysis._build_user_prompt(src_full, req_full, None)
        self.assertNotIn("【相关聊天背景", prompt_full)
        self.assertFalse(deep_analysis._should_use_web_search({"web_search": True}, src_full, req_full))

        req_verify = deep_analysis.AnalysisRequest(
            chat=CHAT, url="https://example.com/a", focus="顺便联网核实最新数据", context_excerpt=ex, settings={"web_search": True},
        )
        self.assertTrue(deep_analysis._should_use_web_search({"web_search": True}, src_full, req_verify))

        src_topic = {"kind": "topic", "title": "Topic", "meta": "调研主题：X", "body": ""}
        self.assertTrue(deep_analysis._should_use_web_search({"web_search": True}, src_topic, req_full))

    def test_tool_guards_and_end_to_end_background_image_only_delivery(self):
        _, store = temp_store(self)
        isolate_keys(self, "OPENAI_API_KEY", initial='openai_api_key = "sk-test-key"\n')
        cfg = load_config()
        cfg["chat_profiles"] = {
            CHAT: {"plugins": {"deep_analysis": True}},
        }
        sent_texts = []
        sent_images = []
        img_sent = threading.Event()

        def _send_text(chat, text, **kw):
            sent_texts.append({"chat": chat, "text": text})
            return {"client_msg_id": f"t{len(sent_texts)}", "task_id": 1, "detail": "ok"}

        def _send_image(chat, data, **kw):
            sent_images.append({"chat": chat, "data": data, **kw})
            img_sent.set()
            return {"client_msg_id": f"i{len(sent_images)}", "new_msg_id": 1, "detail": "ok"}

        tr = fake_transport(can_send_images=True, send_text=_send_text, send_image=_send_image)
        tr.mode = {CHAT: "always"}
        pipe = Pipeline(cfg, store, tr)

        # Seed chat history with a shared YouTube speech link
        yt_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        store.add(CHAT, "user", f"[链接] Keynote Speech\n{yt_url}", at=time.time() - 5)

        # Verify guard rejects unknown URLs and unprompted turns hide the tool
        self.assertEqual(deep_analysis.build_tools(cfg, CHAT, can_send=True, unprompted=True)[0], [])
        specs, handlers, _, planned = deep_analysis.build_tools(
            cfg, CHAT, can_send=True, history=store.history(CHAT, 0),
        )
        self.assertEqual(len(specs), 1)
        bad = handlers["deep_analyze"](url="https://evil.example/a", file_name=None, topic=None, focus=None)
        self.assertFalse(bad["ok"])
        self.assertEqual(planned, [])

        # End-to-end pipeline turn: user asks to summarize -> fast model calls deep_analyze ->
        # immediate ack text sent -> background worker runs gpt-6.2-sol high + web_search + strict schema ->
        # sends ONLY the long image (no extra text after ack!)
        ai_calls = []
        render_calls = []

        def fake_reply(lcfg, history, **kw):
            res = kw["tool_handlers"]["deep_analyze"](url=yt_url, file_name=None, topic=None, focus="重点拆解成本")
            assert res["ok"] and res["queued"]
            # analysing a link: the confirmation promises a careful read, not background research
            assert "仔细读完" in res["note"] and "不要说要查背景" in res["note"], res["note"]
            return "收到，我仔细读完顺便查点背景资料，整理成研报长图发给你，稍等一两分钟。"

        def fake_links_fetch(url, c, **kw):
            assert kw.get("clip") is False
            return {
                "url": yt_url,
                "title": "AI Infrastructure 2026 Keynote",
                "source": "YouTube：Sequoia",
                "date": "2026-11-15",
                "description": "Keynote talk",
                "text": "[00:00] Full speech transcript about inference economics...",
                "youtube": {
                    "kind": "video",
                    "video_id": "dQw4w9WgXcQ",
                    "author": "Sequoia",
                    "duration": 3200,
                    "has_subtitles": True,
                    "subtitle_lan": "en",
                    "video_desc": "Keynote talk",
                    "chapters": [],
                    "full_transcript": "[00:00] Full speech transcript about inference economics...",
                },
            }

        def fake_ai_generate(lcfg, role, instructions, inp, **kw):
            ai_calls.append({
                "role": role, "instructions": instructions, "text": inp[0]["content"][0]["text"],
                "params": kw.get("params"), "web_search": kw.get("web_search"), "schema": kw.get("schema"),
            })
            m = ai.resolve(lcfg, role)
            return ai.Result(text=SAMPLE_MD, items=[], model=m)

        def fake_render(md, **kw):
            render_calls.append({"md": md, **kw})
            return [fake_rendered]

        fake_rendered = webrender.RenderedImage(
            png=SAMPLE_PNG, width=880, height=2000, title="AI 基础设施周期", sha256="abc123",
        )

        ev = {
            "chat": CHAT, "local_id": 101, "type": "text", "text": "帮我深度总结一下这个演讲",
            "time": time.time(), "is_group": False, "reply": "always",
        }
        pipe._ingest(CHAT, ev)
        with (
            patch("wxbot.app.prompts.reply", side_effect=fake_reply),
            patch("wxbot.features.links.fetch", side_effect=fake_links_fetch),
            patch("wxbot.features.deep_analysis.ai.generate", side_effect=fake_ai_generate),
            patch("wxbot.media.report.render_report", side_effect=fake_render),
        ):
            pipe._respond(CHAT, [ev])
            self.assertTrue(img_sent.wait(5.0), "background deep analysis image was not sent")

        # ONE high-thinking free-form Markdown write-up (no schema) over the full source, rendered as-is
        self.assertEqual(len(ai_calls), 1)
        write = ai_calls[0]
        self.assertEqual(write["role"], "openai/gpt-6.2-sol")
        self.assertEqual(write["params"], {"effort": "high"})
        self.assertEqual(write["web_search"]["type"], "web_search")
        self.assertIsNone(write["schema"])
        self.assertIs(write["instructions"], deep_analysis.WRITER_SYSTEM_PROMPT)
        self.assertIn("Full speech transcript", write["text"])
        self.assertEqual(len(render_calls), 1)
        rc = render_calls[0]
        self.assertIn("## 一、资本开支", rc["md"])
        self.assertIn("\n   - 缩进的子项", rc["md"])
        self.assertNotIn("sec.gov", rc["md"])
        self.assertEqual(rc["category"], "演讲精读")
        self.assertIn("YouTube：Sequoia", rc["source_meta"])
        self.assertIn("53:20", rc["source_meta"])
        self.assertEqual(rc["sources"][0]["label"], "AI Infrastructure 2026 Keynote")

        # Verify delivery: 1 immediate ack text + 1 long image ONLY (zero post-completion text!)
        self.assertEqual(len(sent_texts), 1)
        self.assertIn("稍等", sent_texts[0]["text"])
        self.assertEqual(len(sent_images), 1)
        self.assertEqual(sent_images[0]["data"], SAMPLE_PNG)

        # Verify full report digest is stored in bot.db for follow-up Q&A
        hist = store.history(CHAT, 0)
        img_rows = [h for h in hist if h.get("role") == "assistant" and h.get("image_path")]
        self.assertEqual(len(img_rows), 1)
        self.assertIn("AI 基础设施周期", img_rows[0]["text"])
        self.assertIn("最值得带走的地方", img_rows[0]["text"])
        if os.path.isfile(img_rows[0]["image_path"]):
            os.unlink(img_rows[0]["image_path"])

    def test_report_pages_go_out_as_one_set(self):
        store, calls = self._deliver_pages(3)
        self.assertEqual(calls["set"], [{"n": 3, "mime": "image/png", "as_set": True}])
        self.assertEqual(calls["single"], [])
        rows = [h for h in store.history(CHAT, 0) if h.get("image_path")]
        self.assertEqual(len(rows), 3)
        self.assertIn("总览", rows[0]["text"])
        self.assertEqual(rows[1]["text"], "[图片] 【深度分析】长报告（第 2/3 张）")
        # two pages are a batch too, just not merged (a set needs three)
        _, calls2 = self._deliver_pages(2)
        self.assertEqual(calls2["set"], [{"n": 2, "mime": "image/png", "as_set": False}])
        # WeChat takes at most nine at a time: ten pages go out as two even sets
        store10, calls10 = self._deliver_pages(10)
        self.assertEqual([c["n"] for c in calls10["set"]], [5, 5])
        self.assertTrue(all(c["as_set"] for c in calls10["set"]))
        self.assertEqual(len([h for h in store10.history(CHAT, 0) if h.get("image_path")]), 10)

    def test_report_pages_fall_back_to_one_by_one(self):
        def unsupported(chat, images, **kw):
            raise Unsupported("no batch")
        store, calls = self._deliver_pages(3, send_images=unsupported)
        self.assertEqual(len(calls["single"]), 3)
        self.assertEqual(len([h for h in store.history(CHAT, 0) if h.get("image_path")]), 3)

    def _deliver_pages(self, n_pages, **transport_kw):
        _, store = temp_store(self)
        calls = {"set": [], "single": []}

        def _send_images(chat, images, **kw):
            calls["set"].append({"n": len(images), **kw})
            return [{"client_msg_id": f"p{i}", "new_msg_id": i, "detail": "ok"} for i in range(1, len(images) + 1)]

        def _send_image(chat, data, **kw):
            calls["single"].append(data)
            return {"client_msg_id": f"s{len(calls['single'])}", "new_msg_id": 1, "detail": "ok"}

        kw = {"send_images": _send_images, "send_image": _send_image, **transport_kw}
        if "send_images" in transport_kw:
            orig = transport_kw["send_images"]

            def _wrapped(chat, images, **k):
                calls["set"].append({"n": len(images), **k})
                return orig(chat, images, **k)
            kw["send_images"] = _wrapped
        tr = fake_transport(can_send_images=True, **kw)
        pipe = Pipeline(load_config(), store, tr)

        class Page:
            def __init__(self, i):
                self.png, self.width, self.height, self.title, self.svg = SAMPLE_PNG + bytes([i]), 880, 13000, "长报告", ""
                self.history_text = ("[图片] 【深度分析】长报告\n总览：……" if i == 1
                                     else f"[图片] 【深度分析】长报告（第 {i}/{n_pages} 张）")
                self.deep_analysis, self.in_set = True, True

        pipe._deliver_images(CHAT, [Page(i) for i in range(1, n_pages + 1)])
        for h in store.history(CHAT, 0):
            if h.get("image_path") and os.path.isfile(h["image_path"]):
                os.unlink(h["image_path"])
        return store, calls

    def test_subtitleless_video_triggers_long_audio_fallback(self):
        cfg = load_config()
        s = deep_analysis.settings(cfg)
        bili_url = "https://www.bilibili.com/video/BV1xx411c7mD"
        no_sub_res = {
            "url": bili_url,
            "title": "深度技术演讲",
            "source": "哔哩哔哩：某主讲人",
            "date": "2026-11-01",
            "description": "无字幕演讲",
            "text": "",
            "bili": {
                "kind": "video",
                "bvid": "BV1xx411c7mD",
                "duration": 1800,
                "has_subtitles": False,
                "subtitle_lan": "",
                "video_desc": "无字幕演讲",
                "full_transcript": "",
            },
        }
        req = deep_analysis.AnalysisRequest(chat=CHAT, url=bili_url, settings=s)
        with (
            patch("wxbot.features.links.fetch", return_value=no_sub_res),
            patch(
                "wxbot.media.long_audio.transcribe_video_url",
                return_value={"transcript": "[00:00] 音轨转写完整演讲正文。", "duration": 1800, "chunks": 4, "cached": False},
            ) as mock_stt,
        ):
            src = deep_analysis.load_source(req, cfg)
        mock_stt.assert_called_once()
        self.assertEqual(src["kind"], "video")
        self.assertIn("音轨转写完整演讲正文", src["body"])
        self.assertIn("音轨自适应语音转写", src["meta"])

    def test_group_summary_command_disambiguation(self):
        _, store = temp_store(self)
        cfg = load_config()
        cfg["chat_profiles"] = {GROUP: {"plugins": {"deep_analysis": True}}}
        tr = fake_transport(can_send_images=True)
        tr.mode = {GROUP: "mention"}
        pipe = Pipeline(cfg, store, tr)

        now = time.time()
        # Case 1: quoting a link with "@bot 总结一下" -> NOT hijacked by voice summary command
        ev_link_q = {
            "chat": GROUP, "local_id": 1, "type": "text", "text": "@小助手 总结一下",
            "mentions_me": True, "is_group": True, "time": now, "reply": "mention",
            "quote": {"text": "[链接] 深度演讲 https://youtu.be/dQw4w9WgXcQ"},
        }
        self.assertFalse(pipe._command(GROUP, [ev_link_q], fresh=True))

        # Case 2: normal voice messages in group with "@bot 总结" -> STILL handled by voice summary
        store.add(GROUP, "user", "张三：[语音] 明天上午十点开会", at=now - 20, type="voice")
        ev_voice = {
            "chat": GROUP, "local_id": 2, "type": "text", "text": "@小助手 总结",
            "mentions_me": True, "is_group": True, "time": now, "reply": "mention",
        }
        with patch.object(pipe, "_summarize") as mock_sum:
            self.assertTrue(pipe._command(GROUP, [ev_voice], fresh=True))
            mock_sum.assert_called_once()

    def test_panel_discovery_for_deep_analysis_and_youtube(self):
        srcs = sources_api.all_sources()
        self.assertIn("deep_analysis", srcs)
        self.assertIn("youtube", srcs)
        root, _ = isolate_keys(self)
        _, st = temp_store(self)
        shutil.copy(os.path.join(ROOT, "config.toml"), root)

        with patch("panel.api.shared.chat_name_map", return_value={CHAT: {"name": "研报助手", "is_group": False}}), \
             patch.object(shared, "get_store", return_value=st):
            added = plugins_api.mutate_chat_plugin({"action": "add", "chat": CHAT, "plugin": "deep_analysis"}, root=root)
            self.assertTrue(added["detail"]["plugins"]["deep_analysis"]["enabled"])
            self.assertFalse(added["detail"]["proactive_enabled"])
            cfg_view = config_api.config_view(root=root)

        da = next((p for p in cfg_view["available_plugins"] if p["id"] == "deep_analysis"), None)
        self.assertIsNotNone(da)
        self.assertEqual(da["category"], "回复工具")
        self.assertTrue(da["reply_tool"])

        run_ui_js(self, f"""
state.config = {json.dumps(cfg_view, ensure_ascii=False)};
state.chats = [{{ chat: "{CHAT}", name: "研报助手", plugins: ["deep_analysis"], plugins_active: ["deep_analysis"] }}];
const pro = viewSystemProactive(state.config);
must(pro.includes("回复工具") && pro.includes("深度分析"), "深度分析 listed under 回复工具");
must(pro.includes("已开启 · 1 个会话"), "shows active chat count for 深度分析");
const media = viewSystemMedia(state.config);
must(media.includes("YouTube"), "YouTube listed under 媒体与内容");
must(!media.includes("source:deep_analysis"), "deep_analysis not listed as a media source");
must(Boolean(BRAND.youtube), "YouTube brand icon exists");
must(Boolean(PLUGIN_STYLE.deep_analysis && SOURCE_STYLE.deep_analysis), "deep_analysis icons exist");
""")

    def test_live_deep_analysis_bubble_in_chat_view(self):
        td, _ = temp_store(self)
        live_path = os.path.join(td, "deep_analysis_live.json")
        now = round(time.time(), 1)
        with patch.object(deep_analysis, "LIVE_FILE", live_path), patch.object(chat_view, "DEEP_ANALYSIS_LIVE", live_path):
            deep_analysis.set_live(CHAT, {
                "since": now - 12,
                "at": now,
                "label": "正在深度分析…",
                "steps": [
                    {"name": "下载音轨", "start": now - 12, "end": now - 4, "state": "ok"},
                    {"name": "高思考深度调研与撰写", "start": now - 4, "state": "run"},
                ],
            })
            pend = chat_view.deep_analysis_pending(CHAT, "莫名其妙")
            self.assertIsNotNone(pend)
            self.assertEqual(pend["pending_kind"], "deep_analysis")
            self.assertEqual(pend["text"], "正在深度分析…")
            self.assertEqual(pend["progress"]["state"], "running")
            self.assertEqual(len(pend["progress"]["steps"]), 2)
            self.assertEqual(pend["progress"]["steps"][0]["tag"], "深度分析")

            done_item = {
                "kind": "msg",
                "time": now,
                "type": "image",
                "sender": "莫名其妙",
                "bot": True,
                "image": "report_demo.png",
                "deep_analysis": True,
                "report_title": "AI 算力周期拆解",
                "text": "[深度分析长图] AI 算力周期拆解",
                "progress": {"state": "done", "steps": [{"name": "读取完整内容", "state": "ok", "tag": "深度分析", "kind": "skill"}]},
            }
            run_ui_js(self, f"""
const item = {json.dumps(pend, ensure_ascii=False)};
const html = msgHtml(item, {{ name: "Hans", is_group: false, bot_name: "莫名其妙", periods: [] }}, null);
must(html.includes("bub pend da") && html.includes("da-tag") && html.includes("深度分析"), "renders deep analysis pending callout");
must(html.includes("正在深度分析…"), "renders custom pending label");
must(html.includes("高思考深度调研与撰写"), "renders running deep analysis step");
const doneHtml = msgHtml({json.dumps(done_item, ensure_ascii=False)}, {{ name: "Hans", is_group: false, bot_name: "莫名其妙", periods: [] }}, null);
must(doneHtml.includes("bub da-img") && doneHtml.includes("AI 算力周期拆解"), "renders completed deep analysis image callout");
""")
            deep_analysis.set_live(CHAT, None)
            self.assertIsNone(chat_view.deep_analysis_pending(CHAT, "莫名其妙"))
