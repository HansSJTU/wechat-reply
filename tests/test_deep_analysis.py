"""Deep analysis reply tool, YouTube reader, adaptive long-audio STT, editorial report builder, and pipeline flow."""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import ai
from fake_transport import fake_transport
from helpers import isolate_keys, run_ui_js, temp_store

from panel import chat_view
from panel.api import config as config_api
from panel.api import shared
from panel.api import sources as sources_api
from wxbot.app import prompts
from wxbot.app.pipeline import Pipeline
from wxbot.core.config import load_config, validate_config
from wxbot.core.paths import ROOT
from wxbot.features import deep_analysis, links
from wxbot.features.deep_analysis import common, report, source, targets
from wxbot.features.deep_analysis import run as da_run
from wxbot.infra import runtime, webrender
from wxbot.media import long_audio, stt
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

    def test_subtitles_come_from_yt_dlp_when_the_watch_page_urls_answer_empty(self):
        def sub(lang, *, ext="json3", tlang=""):
            return [{"ext": "srv1", "url": f"https://yt/{lang}/srv1"},
                    {"ext": ext, "url": f"https://yt/{lang}?fmt={ext}" + (f"&tlang={tlang}" if tlang else "")}]

        auto = {"ja-orig": sub("ja"), "zh-Hans": sub("en", tlang="zh-Hans"), "en": sub("en", tlang="en"), "en-orig": sub("en")}
        info = {"title": "Test Talk", "channel": "Speaker", "duration": 600, "upload_date": "20261201", "language": "en-US",
                "description": "", "subtitles": {"live_chat": [{"ext": "json", "url": "https://yt/chat"}]},
                "automatic_captions": auto}
        body = json.dumps({"events": [{"tStartMs": 1000, "segs": [{"utf8": "welcome"}]}]})
        page = {"videoDetails": {"title": "Test Talk"}, "captions": {"playerCaptionsTracklistRenderer": {"captionTracks": [
            {"languageCode": "en", "kind": "asr", "baseUrl": "https://www.youtube.com/api/timedtext?v=x"}]}}}
        asked, cmds, down = [], [], set()

        def fake_req(url, **kw):
            asked.append(url)
            if "watch?v=" in url:
                return url, 200, "text/html", f"<script>var ytInitialPlayerResponse = {json.dumps(page)};</script>"
            if any(d in url for d in down):
                raise RuntimeError("HTTP 429")
            if url.endswith("fmt=vtt"):
                return url, 200, "text/vtt", "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n欢迎\n"
            return url, 200, "application/json", body if url.startswith("https://yt/") else ""

        def fake_run(cmd, **kw):
            cmds.append(cmd)
            return SimpleNamespace(stdout=json.dumps(info), returncode=0)

        with patch("wxbot.infra.net.request_text", side_effect=fake_req), \
             patch.object(youtube.shutil, "which", return_value="/fake/yt-dlp"), \
             patch.object(youtube.subprocess, "run", side_effect=fake_run):
            # the spoken language's own captions: no dub, and never a machine translation
            got = youtube.fetch("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
            self.assertEqual((got["text"], got["youtube"]["subtitle_lan"]), ("[00:01] welcome", "en (auto)"))
            self.assertEqual([u for u in asked if u.startswith("https://yt/")], ["https://yt/en?fmt=json3"])
            # --dump-single-json only simulates: subtitle files would never be written
            self.assertFalse([a for a in cmds[0] if a.startswith("--write")])

            # uploaded subtitles beat automatic ones, whatever format they come in
            info["subtitles"]["zh-CN"] = sub("zh", ext="vtt")
            got = youtube.fetch("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
            self.assertEqual((got["text"], got["youtube"]["subtitle_lan"]), ("[00:01] 欢迎", "zh-CN"))

            # a track that can't be read gives way to the next one; with none left the video's details still come
            down.add("yt/zh")
            got = youtube.fetch("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
            self.assertEqual(got["youtube"]["subtitle_lan"], "en (auto)")
            down.add("yt/")
            got = youtube.fetch("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
            self.assertEqual((got["title"], got["text"], got["youtube"]["has_subtitles"]), ("Test Talk", "", False))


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

            # the chunk's name is its key at an HTTP STT service, which may answer a known key with the clip it
            # keeps: another recording's chunks must never share it ("chunk_000.wav" once got a 视频号 an old talk)
            other = os.path.join(td, "other.wav")
            with wave.open(other, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"\x01\x00" * 16000 * 2)
            with patch("wxbot.media.long_audio.stt.transcribe", side_effect=fake_transcribe):
                long_audio.transcribe_audio_file(other, {"models": {"stt": {"use": "openai/gpt-transcribe"}}}, duration=2.0)
                long_audio.transcribe_audio_file(wav_path, {"models": {"stt": {"use": "openai/gpt-transcribe"}}}, duration=2.0)
            names = [c[0] for c in calls]
            self.assertNotEqual(names[0], names[1])  # different audio, different key
            self.assertEqual(names[0], names[2])  # the same audio and slice keeps its key
            self.assertRegex(names[0], r"^long_[0-9a-f]{12}_0-2000\.wav$")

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
        common._ACTIVE_CHATS.clear()

    def tearDown(self):
        common._ACTIVE_CHATS.clear()

    def test_config_validation_and_defaults(self):
        cfg = load_config()
        validate_config(cfg)
        s = common.settings(cfg)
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
        ex = targets._recent_excerpt(history)
        self.assertNotIn("【深度分析】", ex)
        self.assertNotIn("分析已经启动", ex)

        req_full = common.AnalysisRequest(
            chat=CHAT, url="https://example.com/a", focus="", context_excerpt=ex, settings={"web_search": True},
        )
        src_full = {"kind": "video", "title": "T", "meta": "标题：T", "body": "长文内容" * 700}
        prompt_full = da_run._build_user_prompt(src_full, req_full, None)
        self.assertNotIn("【相关聊天背景", prompt_full)
        self.assertFalse(da_run._should_use_web_search({"web_search": True}, src_full, req_full))

        req_verify = common.AnalysisRequest(
            chat=CHAT, url="https://example.com/a", focus="顺便联网核实最新数据", context_excerpt=ex, settings={"web_search": True},
        )
        self.assertTrue(da_run._should_use_web_search({"web_search": True}, src_full, req_verify))

        src_topic = {"kind": "topic", "title": "Topic", "meta": "调研主题：X", "body": ""}
        self.assertTrue(da_run._should_use_web_search({"web_search": True}, src_topic, req_full))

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
            patch.object(ai, "generate", side_effect=fake_ai_generate),
            patch("wxbot.features.deep_analysis.report.render_report", side_effect=fake_render),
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
        self.assertIs(write["instructions"], da_run.WRITER_SYSTEM_PROMPT)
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

        pipe.delivery.deliver_images(CHAT, [Page(i) for i in range(1, n_pages + 1)])
        for h in store.history(CHAT, 0):
            if h.get("image_path") and os.path.isfile(h["image_path"]):
                os.unlink(h["image_path"])
        return store, calls

    def _video_chat(self, *, floor_after_card=False):
        """A group where a 视频号 card came 20 h ago (downloaded and summarized), then someone quotes it now."""
        _, store = temp_store(self)
        now = time.time()
        card = store.add(GROUP, "user", "甲：[视频号（星河厨房，246秒）] 家常菜的三个小窍门", at=now - 20 * 3600,
                         type="app", server_id="9047", media={"kind": "finder", "message_id": "m-card",
                                                              "nickname": "星河厨房", "desc": "家常菜的三个小窍门",
                                                              "duration": 246, "media_type": 4})
        store.append_text(card, "\n简介：一是先焯水，二是后调味，三是火候要稳。", video_path="/nope/card.mp4")
        if floor_after_card:
            store.set_history_floor(GROUP, now - 10 * 3600)  # 关闭 then 开启 since the card
        store.add(GROUP, "user", "某人：今天下雨", at=now - 60, type="text", server_id="9100")
        store.add(GROUP, "user", "丙：@小助 深度分析一下\n（引用 甲：[视频号] 星河厨房：家常菜的三个小窍门）",
                  at=now, type="app", server_id="9101", quote_ref="9047")
        pipe = Pipeline(load_config(), store, fake_transport(can_send_images=True))
        since = now - 12 * 3600
        return pipe, store, pipe._with_quoted(GROUP, store.history(GROUP, since), since)

    def test_a_quoted_message_older_than_the_window_is_in_the_history(self):
        _, _, hist = self._video_chat()
        self.assertEqual(len(hist), 3)
        old = hist[0]
        self.assertTrue(old["quoted_old"])
        self.assertIn("简介：一是先焯水", old["text"])
        self.assertEqual(old["media"]["video_path"], "/nope/card.mp4")
        self.assertEqual(old["media"]["nickname"], "星河厨房")
        # the model reads it as an earlier message somebody quotes
        text = prompts.build_input(hist, 0)[0]["content"][0]["text"]
        self.assertIn("（较早的消息，下文有人引用它）", text)
        # said while 关闭 (before the history floor): stays out, quote or not
        _, _, hist2 = self._video_chat(floor_after_card=True)
        self.assertEqual(len(hist2), 2)
        self.assertFalse(any(h.get("quoted_old") for h in hist2))

    def test_deep_analysis_of_a_quoted_video(self):
        isolate_keys(self, "OPENAI_API_KEY", initial='openai_api_key = "sk-test-key"\n')
        _, _, hist = self._video_chat()
        cfg = load_config()
        cfg["chat_profiles"] = {GROUP: {"plugins": {"deep_analysis": True}}}
        asked = []
        dl = lambda handle, out, vcfg: {"path": out, "size": 1, "duration": 246}
        specs, handlers, guide, planned = deep_analysis.build_tools(
            cfg, GROUP, can_send=True, history=hist,
            media_downloader=lambda kind, handle: asked.append((kind, handle["message_id"])) or dl)
        self.assertIn("视频号", guide)
        self.assertIn("video", specs[0]["parameters"]["required"])
        res = handlers["deep_analyze"](url=None, file_name=None, video=None, topic=None, focus=None)
        self.assertTrue(res["ok"], res)
        self.assertIn("仔细读完", res["note"])
        req = planned[0]
        self.assertEqual((req.media["kind"], req.media["title"], req.url, req.topic), ("finder", "家常菜的三个小窍门", "", ""))
        self.assertIn("先焯水", req.media["summary"])
        self.assertEqual(asked, [("finder", "m-card")])
        self.assertIs(req.download, dl)

        # the MP4 is gone from disk: fetched again through the transport with a long-talk budget, then transcribed
        got = {}

        def fake_download(handle, out, vcfg):
            got["vcfg"] = vcfg["video"]
            with open(out, "wb") as f:
                f.write(b"mp4")
            return {"path": out, "size": 3_000_000, "duration": 246}

        req.download = fake_download
        long_audio._TRANSCRIPT_CACHE.clear()
        with patch.object(long_audio, "transcribe_media_file",
                          return_value={"transcript": "[00:00] 第一个是先焯水……", "duration": 246, "chunks": 2}) as tr, \
             patch.object(long_audio, "_read_disk_cache", return_value=None), \
             patch.object(long_audio, "_write_disk_cache"):
            src = source.load_source(req, cfg)
        tr.assert_called_once()
        self.assertGreaterEqual(got["vcfg"]["max_duration_seconds"], 90 * 60)
        self.assertGreater(got["vcfg"]["max_bytes"], 100_000_000)
        self.assertEqual((src["kind"], src["category"], src["title"]), ("video", "视频精读", "家常菜的三个小窍门"))
        self.assertIn("第一个是先焯水", src["body"])
        self.assertIn("视频模型看片所写", src["meta"])
        self.assertIn("视频号：星河厨房", src["byline"])

        # on disk already: no download
        with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
            req.media = {**req.media, "video_path": f.name}
            req.download = None
            long_audio._TRANSCRIPT_CACHE.clear()
            with patch.object(long_audio, "transcribe_media_file",
                              return_value={"transcript": "讲话", "duration": 246, "chunks": 1}) as tr, \
                 patch.object(long_audio, "_read_disk_cache", return_value=None), \
                 patch.object(long_audio, "_write_disk_cache"):
                source.load_source(req, cfg)
            self.assertEqual(tr.call_args.args[0], f.name)
        long_audio._TRANSCRIPT_CACHE.clear()

        # named by its title, or "最近"
        _, h2, _, planned2 = deep_analysis.build_tools(cfg, GROUP, can_send=True, history=hist)
        self.assertTrue(h2["deep_analyze"](url=None, file_name=None, video="小窍门", topic=None, focus=None)["ok"])
        self.assertEqual(planned2[0].media["title"], "家常菜的三个小窍门")
        self.assertIsNone(planned2[0].download)  # no transport downloader offered

    def test_video_target_edges(self):
        isolate_keys(self, "OPENAI_API_KEY", initial='openai_api_key = "sk-test-key"\n')
        cfg = load_config()
        cfg["chat_profiles"] = {GROUP: {"plugins": {"deep_analysis": True}}}
        now = time.time()

        def vrow(sid, title, who, summary="", path="", at=0.0):
            return {"id": int(sid), "time": now - at, "role": "user", "server_id": sid,
                    "text": f"甲：[视频号（{who}，60秒）] {title}" + (f"\n简介：{summary}" if summary else ""),
                    "media": {"kind": "finder", "message_id": f"m{sid}", "nickname": who, "desc": title,
                              "duration": 60, "media_type": 4, **({"video_path": path} if path else {})}}

        a = vrow("1", "家常菜的三个小窍门", "星河厨房", "先焯水、火候", at=600)
        b = vrow("2", "周末骑行路线", "单车日记", "沿河绿道", at=500)
        ask = {"id": 9, "time": now, "role": "user", "text": "甲：@小助 深度分析一下"}
        dl = lambda h, out, c: {"path": out}

        def tool(history, downloader=lambda k, h: dl, live_batch=None):
            _, h, _, planned = deep_analysis.build_tools(cfg, GROUP, can_send=True, history=history,
                                                         media_downloader=downloader, live_batch=live_batch)
            return h["deep_analyze"], planned

        # by author, by a word of its 简介; a name that matches nothing lists the videos instead of guessing
        for name, want in (("星河厨房", "家常菜的三个小窍门"), ("绿道", "周末骑行路线"),
                           ("星河厨房 家常菜的三个小窍门", "家常菜的三个小窍门"),  # author and title together
                           ("单车日记，骑行", "周末骑行路线")):
            run, planned = tool([a, b, ask])
            self.assertTrue(run(url=None, file_name=None, video=name, topic=None, focus=None)["ok"])
            self.assertEqual(planned[0].media["title"], want)
        # the model's own way of naming it: author｜title｜duration｜date sender (full-width bars, extra words)
        run, planned = tool([a, b, ask])
        self.assertTrue(run(url=None, file_name=None, video="星河厨房｜家常菜的三个小窍门，别错过｜60秒｜12月17日20:53甲",
                            topic=None, focus=None)["ok"])
        self.assertEqual(planned[0].media["title"], "家常菜的三个小窍门")

        # the requester quotes a video: a name that matches nothing still picks that video; when the model puts
        # follow-up verification or extended research into `topic`, keep the video AND preserve `topic` in `focus`
        qa = {**ask, "quote_ref": "1"}
        run, planned = tool([a, b, qa])
        self.assertTrue(run(url=None, file_name=None, video="完全对不上的名字", topic=None, focus=None)["ok"])
        self.assertEqual((planned[0].media["title"], planned[0].topic, planned[0].focus), ("家常菜的三个小窍门", "", ""))

        long_src = {"meta": "类型：视频号", "body": "这是一段超过两千字的完整转写正文。" * 200}
        for mixed_topic in ("按甲分享的视频逐条查证", "结合视频深入调研固态电池路线"):
            run, planned = tool([a, b, qa])
            self.assertTrue(run(url=None, file_name=None, video=None, topic=mixed_topic, focus=None)["ok"])
            req = planned[0]
            self.assertEqual((req.media["title"], req.topic, req.focus), ("家常菜的三个小窍门", "", mixed_topic))
            self.assertTrue(da_run._should_use_web_search({"web_search": True}, long_src, req))
            user_prompt = da_run._build_user_prompt(long_src, req, None)
            self.assertIn(mixed_topic, user_prompt)
            self.assertIn("在报告最后单列一节", user_prompt)

        run, planned = tool([a, b, ask])
        res = run(url=None, file_name=None, video="减肥食谱", topic=None, focus=None)
        self.assertFalse(res["ok"])
        self.assertEqual(res["available_videos"], ["家常菜的三个小窍门 · 星河厨房", "周末骑行路线 · 单车日记"])
        self.assertEqual(planned, [])

        # the quote sits on the first of two lines sent together by the same requester, and someone else chatted after
        q = {**ask, "id": 7, "time": now - 20, "text": "甲：这个视频", "quote_ref": "1"}
        chatter = {"id": 8, "time": now - 5, "role": "user", "text": "乙：哈哈"}

        def target(history, **kw):
            run, planned = tool(history, live_batch=kw.get("live_batch"))
            self.assertTrue(run(url=None, file_name=None, video=kw.get("video"), topic=kw.get("topic"), focus=None)["ok"])
            return planned[0]

        self.assertEqual(target([a, b, q, chatter, ask]).media["title"], "家常菜的三个小窍门")
        # someone else's recent quote (ambient): fills a bare "深度分析一下", but NEVER hijacks an explicit `topic`
        q_other = {"id": 7, "time": now - 120, "role": "user", "text": "乙：哈哈太逗了", "quote_ref": "1"}
        self.assertEqual(target([a, b, q_other, ask]).media["title"], "家常菜的三个小窍门")
        self.assertEqual(target([a, b, q_other, ask], video="最近").media["title"], "家常菜的三个小窍门")
        open_req = target([a, b, q_other, ask], topic="2026年新能源车企毛利率对比")
        self.assertIsNone(open_req.media)
        self.assertEqual(open_req.topic, "2026年新能源车企毛利率对比")
        # same person's older casual quote (> DIRECT_QUOTE_SECONDS) also doesn't hijack a new explicit `topic`
        q_old_self = {**q, "time": now - 120}
        open_req2 = target([a, b, q_old_self, ask], topic="2026年新能源车企毛利率对比")
        self.assertIsNone(open_req2.media)
        self.assertEqual(open_req2.topic, "2026年新能源车企毛利率对比")
        # live_batch: requester's own addressed quote survives another member's link arriving in the same debounce
        late_link = {"id": 10, "time": now + 1, "role": "user", "text": "乙：看这个 https://example.com/late"}
        batch = [{"_row_id": 9, "sender_name": "甲", "mentions_me": True}, {"_row_id": 10, "sender_name": "乙"}]
        self.assertEqual(target([a, b, qa, late_link], live_batch=batch).media["title"], "家常菜的三个小窍门")

        # newer content shared after the quote is what is meant: a new link, or a new video (also for "最近")
        link = {**chatter, "text": "乙：看这个 https://example.com/x"}
        self.assertEqual(target([a, b, q, link, ask]).url, "https://example.com/x")
        c = {**vrow("4", "刚发的讲座", "新频道", at=10), "id": 8}
        self.assertEqual(target([a, b, q, c, ask], video="最近").media["title"], "刚发的讲座")
        # a quote from an earlier turn the bot already answered names nothing now; two videos could be meant: ask
        bot = {"id": 8, "time": now - 10, "role": "assistant", "text": "嗯"}
        run, planned = tool([a, b, q, bot, ask])
        res = run(url=None, file_name=None, video=None, topic=None, focus=None)
        self.assertFalse(res["ok"])
        self.assertEqual(res["available"], ["家常菜的三个小窍门 · 星河厨房", "周末骑行路线 · 单车日记"])
        self.assertEqual(planned, [])

        # nothing on disk, no way to fetch it, no 简介: said before anything is promised
        bare = vrow("3", "看不到的视频", "某人", at=60)
        run, planned = tool([bare, ask], downloader=None)
        res = run(url=None, file_name=None, video="最近", topic=None, focus=None)
        self.assertFalse(res["ok"])
        self.assertIn("没法重新下载", res["error"])
        # 视频号 switched off in 系统设定
        cfg_off = {**cfg, "links": {**cfg["links"], "finder": {**cfg["links"]["finder"], "enabled": False}}}
        _, h, _, _ = deep_analysis.build_tools(cfg_off, GROUP, can_send=True, history=[a, ask],
                                               media_downloader=lambda k, h: dl)
        self.assertIn("关闭了「视频号」", h["deep_analyze"](url=None, file_name=None, video="最近", topic=None, focus=None)["error"])

        # a chat video that itself quotes something: its title is no line of the quote
        v = {"id": 5, "time": now, "role": "user", "text": "甲：[视频（30秒）]\n（引用 乙：[图片] 流程图）\n简介：跑步",
             "media": {"kind": "video", "message_id": "v5"}}
        self.assertEqual(targets._media_of(v)["title"], "聊天视频")
        self.assertEqual(targets._media_of(v)["summary"], "跑步")
        # two untitled chat videos are told apart by their 简介 when listed; the placeholder word "聊天视频" alone
        # must not match an unrelated query, while copying the listed label picks the right one
        v2 = {**v, "id": 6, "text": "甲：[视频（20秒）]\n简介：游泳池里蝶泳训练",
              "media": {"kind": "video", "message_id": "v6"}}
        _, h, _, p_v = deep_analysis.build_tools(cfg, GROUP, can_send=True, history=[v, v2, ask],
                                                 media_downloader=lambda k, h: dl)
        res = h["deep_analyze"](url=None, file_name=None, video="骑车", topic=None, focus=None)
        self.assertEqual(res["available_videos"], ["聊天视频 · 跑步", "聊天视频 · 游泳池里蝶泳训练"])
        res_ph = h["deep_analyze"](url=None, file_name=None, video="聊天视频 骑车", topic=None, focus=None)
        self.assertFalse(res_ph["ok"])
        self.assertEqual(res_ph["available_videos"], ["聊天视频 · 跑步", "聊天视频 · 游泳池里蝶泳训练"])
        self.assertTrue(h["deep_analyze"](url=None, file_name=None, video="聊天视频 · 跑步", topic=None, focus=None)["ok"])
        self.assertEqual(p_v[0].media["summary"], "跑步")

    def _pick(self, history, chat=GROUP, live_batch=None, **args):
        """(result, planned request or None) of one deep_analyze call."""
        cfg = load_config()
        cfg["chat_profiles"] = {chat: {"plugins": {"deep_analysis": True}}}
        _, h, _, planned = deep_analysis.build_tools(cfg, chat, can_send=True, history=history, live_batch=live_batch,
                                                     media_downloader=lambda k, hd: lambda *a: {})
        res = h["deep_analyze"](**{"url": None, "file_name": None, "video": None, "topic": None, "focus": None, **args})
        self.assertEqual(bool(res["ok"]), bool(planned), res)
        return res, (planned[0] if planned else None)

    @staticmethod
    def _row(i, ago, text, role="user", **kw):
        return {"id": i, "time": 1_000_000.0 - ago, "role": role, "text": text, "server_id": f"s{i}", **kw}

    def test_url_is_matched_by_what_names_the_page(self):
        yt = ["https://www.youtube.com/watch?v=AAAAAAAAAAa", "https://www.youtube.com/watch?v=AAAAAAAAAAb"]
        mp = ["https://mp.weixin.qq.com/s?__biz=X&mid=1&idx=1&sn=a&chksm=z", "https://mp.weixin.qq.com/s?__biz=Y&mid=2&idx=1&sn=b"]
        for raw, urls, want in (
            (yt[0], yt, yt[0]),
            ("https://www.youtube.com/watch?app=desktop&v=AAAAAAAAAAa", yt, yt[0]),
            ("https://youtu.be/AAAAAAAAAAa?t=30", yt, yt[0]),
            ("https://www.youtube.com/watch?v=AAAAAAAAAAc", yt, None),  # a video nobody shared: not the newest one
            ("https://www.youtube.com/watch", yt, None),
            ("https://mp.weixin.qq.com/s?mid=1&amp;__biz=X&amp;idx=1&amp;sn=a", mp, mp[0]),
            ("https://mp.weixin.qq.com/s", mp, None),
            ("https://mp.weixin.qq.com/s?__biz=X&mid=1", mp, mp[0]),
            ("https://example.com/abc", ["https://example.com/abcdef", "https://example.com/abcxyz"], None),
            ("https://example.com/abc", ["https://example.com/abcdef"], "https://example.com/abcdef"),  # cut short
            ("http://example.com/a/", ["https://www.example.com/a?from=timeline"], "https://www.example.com/a?from=timeline"),
            ("https://example.com/a/b", ["https://example.com/a"], None),
        ):
            self.assertEqual(targets._pick_url(raw, urls), want, raw)
        # the only link of its kind: an address that names no video or article still isn't it
        for raw, known in (("https://www.youtube.com/watch", yt[0]), ("https://m.youtube.com/watch?t=3", yt[0]),
                           ("https://mp.weixin.qq.com/s", mp[0]), ("https://mp.weixin.qq.com/s?__biz=X", mp[0])):
            self.assertIsNone(targets._pick_url(raw, [known]), raw)
        self.assertEqual(targets._pick_url("https://mp.weixin.qq.com/s/abc", ["https://mp.weixin.qq.com/s/abc?from=x"]),
                         "https://mp.weixin.qq.com/s/abc?from=x")

    def test_what_the_request_quotes_is_what_is_analysed(self):
        isolate_keys(self, "OPENAI_API_KEY", initial='openai_api_key = "sk-test-key"\n')
        row = self._row
        a, b = "https://example.com/a", "https://example.com/b"
        card_a = row(1, 900, f"乙：[链接] 潮汐发电入门 — 摘要（某刊） {a}")
        link_b = row(2, 30, f"丙：{b}")

        def ask(ref, note="", text="甲：@小助 深度分析一下"):
            return row(9, 0, f"{text}\n（引用 {note}）", **({"quote_ref": ref} if ref else {}))

        # the model names the newer link, a file or an unknown video: the quoted link stays the one
        for args in ({"url": b}, {"url": "https://nope.example/x"}, {"file_name": "x.pdf"}, {"video": "某视频"}, {}):
            res, req = self._pick([card_a, link_b, ask("s1")], **args)
            self.assertEqual(req.url, a, args)
        self.assertIn("《潮汐发电入门》", res["note"])  # the confirmation names it
        self.assertIn("《潮汐发电入门》", common.confirmation(req))
        # unless the request itself spells out the other one, or the requester sent another right after
        _, req = self._pick([card_a, link_b, ask("s1", text=f"甲：别看这个，分析 {b}")], url=b)
        self.assertEqual(req.url, b)
        batch = [{"_row_id": 9, "sender_name": "甲", "mentions_me": True}, {"_row_id": 10, "sender_name": "甲"}]
        _, req = self._pick([card_a, ask("s1"), row(10, -1, f"甲：{b}")], live_batch=batch)
        self.assertEqual(req.url, b)

        # a remark: researched as a topic, never the newest link; a link its speaker sent beside it may be meant
        remark = row(3, 400, "丁：潮汐电站三年内能回本吗")
        for args in ({}, {"url": b}):
            _, req = self._pick([card_a, remark, link_b, ask("s3")], **args)
            self.assertEqual((req.url, req.topic), ("", "潮汐电站三年内能回本吗"), args)
            self.assertIn("对方引用的消息：潮汐电站三年内能回本吗", req.context_excerpt)
        own = row(4, 420, f"丁：{a}")
        self.assertEqual(self._pick([own, remark, link_b, ask("s3")], url=a)[1].url, a)
        # something the bot said: whatever it was about may be named
        said = row(5, 60, "这篇讲得挺细", role="assistant")
        self.assertEqual(self._pick([card_a, said, ask("s5")], url=a)[1].url, a)
        self.assertFalse(self._pick([card_a, said, ask("s5")])[0]["ok"])

        # a picture, or a message that can't be found: ask, or research what the context makes plain
        photo = row(6, 50, "丙：[图片]", image_path="/nope.jpg")
        for req_row in (ask("s6"), ask("gone", "乙：[视频号] 某某"), ask("", "乙：[视频号] 某某")):
            for args in ({}, {"url": b}):
                res, _ = self._pick([card_a, link_b, photo, req_row], **args)
                self.assertFalse(res["ok"])
                self.assertIn("不要改成分析别的", res["error"])
            self.assertEqual(self._pick([card_a, link_b, photo, req_row], topic="图里的潮汐表")[1].topic, "图里的潮汐表")
        # ... but a quote whose own line still shows the link is enough
        self.assertEqual(self._pick([card_a, link_b, ask("", f"乙：{a}")])[1].url, a)

    def test_nothing_named_takes_only_what_is_plainly_meant(self):
        isolate_keys(self, "OPENAI_API_KEY", initial='openai_api_key = "sk-test-key"\n')
        row = self._row
        a, b = "https://example.com/a", "https://example.com/b"
        ask = row(9, 0, "甲：@小助 深度分析一下")
        batch = [{"_row_id": 9, "sender_name": "甲", "mentions_me": True}, {"_row_id": 10, "sender_name": "乙"}]
        self.assertEqual(self._pick([row(1, 900, f"乙：{a}"), row(2, 20, f"丙：{b}"), ask])[1].url, b)  # just shared
        self.assertEqual(self._pick([row(1, 300, f"乙：{a}"), row(3, 5, "丙：哈哈"), ask])[1].url, a)  # the only one
        # somebody else's link after the request is not what was asked about
        self.assertEqual(self._pick([row(1, 300, f"乙：{a}"), ask, row(10, -3, f"乙：{b}")], live_batch=batch)[1].url, a)
        # the same link twice is one; a link the bot cited is none
        self.assertEqual(self._pick([row(1, 300, f"乙：{a}"), row(2, 200, f"丙：{a}"),
                                     row(3, 10, f"可以看 {b}", role="assistant"), ask])[1].url, a)
        for hist, listed in (
            ([row(1, 300, f"乙：{a}"), row(2, 200, f"丙：{b}"), ask], [a, b]),       # two could be meant
            ([row(1, 30, f"乙：{a}"), row(2, 20, f"丙：{b}"), ask], [a, b]),
            ([row(1, 11 * 3600, f"乙：{a}"), row(3, 60, "丙：下雨了"), ask], [a]),   # hours ago
        ):
            res, _ = self._pick(hist)
            self.assertFalse(res["ok"])
            self.assertEqual(res["available"], listed)
        # the model read the conversation and names one, or a topic: taken
        self.assertEqual(self._pick([row(1, 11 * 3600, f"乙：{a}"), ask], url=a)[1].url, a)
        self.assertEqual(self._pick([row(1, 300, f"乙：{a}"), ask], topic="潮汐发电")[1].topic, "潮汐发电")

        # two videos of one author: the author's name alone does not choose; the same video shared twice does
        def video(i, ago, title):
            return row(i, ago, f"乙：[视频号（星河厨房，60秒）] {title}", media={
                "kind": "finder", "message_id": f"m{i}", "nickname": "星河厨房", "desc": title, "duration": 60})
        v1, v2 = video(1, 5000, "焯水的窍门 #做菜 #家常"), video(2, 4000, "磨刀的窍门")
        self.assertFalse(self._pick([v1, v2, ask], video="星河厨房")[0]["ok"])
        res, req = self._pick([v1, v2, ask], video="星河厨房 焯水")
        self.assertEqual(req.media["handle"]["message_id"], "m1")
        self.assertIn("《焯水的窍门》", res["note"])
        self.assertEqual(self._pick([v1, video(3, 100, "焯水的窍门 #做菜 #家常"), ask], video="焯水")[1]
                         .media["handle"]["message_id"], "m3")

    def test_things_listed_alike_are_told_apart(self):
        isolate_keys(self, "OPENAI_API_KEY", initial='openai_api_key = "sk-test-key"\n')
        row, ask = self._row, self._row(9, 0, "甲：@小助 深度分析一下")

        def clip(i, ago, who, kind="video", text="[视频（300秒）]", **h):
            return row(i, ago, f"{who}：{text}", media={"kind": kind, "duration": 300, **h})

        def pdf(i, ago, who, **f):
            return row(i, ago, f"{who}：[文件] 合同.pdf", file={"name": "合同.pdf", **f})

        card = "[视频号（星河厨房，60秒）]"
        same_author = [clip(1, 300, "乙", "finder", card, nickname="星河厨房", message_id="m1"),
                       clip(2, 200, "丙", "finder", card, nickname="星河厨房", message_id="m2")]
        for what, pair, arg, listed in (
            ("untitled videos", [clip(1, 300, "乙", message_id="m1"), clip(2, 200, "丙", message_id="m2")], "video", "available_videos"),
            ("older rows without a media id", [clip(1, 300, "乙"), clip(2, 200, "丙")], "video", "available_videos"),
            ("sent in the same minute", [clip(1, 201, "乙"), clip(2, 200, "乙")], "video", "available_videos"),
            ("untitled 视频号 of one author", same_author, "video", "available_videos"),
            ("two files of one name", [pdf(1, 300, "乙", md5="x"), pdf(2, 200, "丙", md5="y")], "file_name", "available_files"),
        ):
            with self.subTest(what):
                res, _ = self._pick([*pair, ask])  # two could be meant: ask
                self.assertFalse(res["ok"])
                names = res["available"]
                self.assertEqual(len(set(names)), 2, names)
                word = {"video": "星河厨房" if pair is same_author else "某段录像", "file_name": "合同.pdf"}[arg]
                res, _ = self._pick([*pair, ask], **{arg: word})
                self.assertEqual(res[listed], names)
                for label, want in zip(names, pair, strict=True):  # each can be named by its line
                    _, req = self._pick([*pair, ask], **{arg: label})
                    got = req.media["handle"] if arg == "video" else req.file_info
                    self.assertEqual(got, {k: v for k, v in want["media" if arg == "video" else "file"].items() if k != "kind"})
        # who and when, the time as the model reads it in the history
        tz = ZoneInfo("America/New_York")
        pair = [clip(1, 300, "乙"), clip(2, 200, "丙")]
        labels = targets._Shares(pair, True, tz)
        for r, who in zip(pair, "乙丙", strict=True):
            stamp = prompts._stamp(r["time"], tz).strip("[] ")
            self.assertEqual(labels.label(r), f"聊天视频（{who}，{stamp}，300秒）")
        # one and the same, sent twice, is no choice; a lone one keeps its plain name
        self.assertEqual(self._pick([pdf(1, 300, "乙", md5="x"), pdf(2, 200, "丙", md5="x"), ask])[1].file_info["name"], "合同.pdf")
        self.assertEqual(targets._Shares(pair[:1], True).label(pair[0]), "聊天视频")
        self.assertIsNotNone(self._pick([pair[0], ask], video="聊天视频")[1])

    def test_confirmation_promises_to_look_things_up_only_when_it_will(self):
        isolate_keys(self, "OPENAI_API_KEY", initial='openai_api_key = "sk-test-key"\n')
        row = self._row
        hist = [row(1, 300, "乙：[链接] 潮汐发电入门 — 摘要（某刊） https://example.com/a"), row(9, 0, "甲：深度分析", quote_ref="s1")]
        long_src = {"body": "字" * 3000}
        for args, look_up in (({}, False), ({"focus": "重点讲成本"}, False),
                              ({"focus": "结合原文延伸调研潮汐电站"}, True), ({"topic": "逐条查证"}, True)):
            res, req = self._pick(hist, **args)
            self.assertEqual(da_run._should_use_web_search(req.settings, long_src, req), look_up, args)
            self.assertEqual("再查查相关资料" in res["note"], look_up, args)
            self.assertEqual("不要说要查背景" in res["note"], not look_up, args)
            self.assertIn("仔细读完《潮汐发电入门》", res["note"])
            self.assertIn(common.confirmation(req), res["note"])
            req.settings = {**req.settings, "web_search": False}  # 联网 off: no such promise
            self.assertNotIn("查", common.confirmation(req))
        _, req = self._pick([row(9, 0, "甲：调研一下潮汐发电")], topic="潮汐发电")
        self.assertIn("查查《潮汐发电》的资料", common.confirmation(req))
        req.settings = {**req.settings, "web_search": False}
        self.assertNotIn("查", common.confirmation(req))
        # the standing instructions leave it to the note
        self.assertNotIn("分析链接或文件时别说", deep_analysis.TOOL_INSTRUCTIONS)

    def test_a_mismatched_transcript_of_a_link_is_made_anew(self):
        cfg = load_config()
        isolate_keys(self, "OPENAI_API_KEY", initial='openai_api_key = "sk-test-key"\n')
        url, short = "https://www.youtube.com/watch?v=AAAAAAAAAAa", "https://youtu.be/AAAAAAAAAAa"
        page = {"url": url, "title": "焯水的窍门", "text": "", "youtube": {"kind": "video", "duration": 60}}
        made, answers = [], ["【内容不符】正文是财经演讲", SAMPLE_MD, SAMPLE_MD]
        img = webrender.RenderedImage(png=SAMPLE_PNG, width=880, height=2000, title="t", sha256="x")

        def transcribe(path, c, **kw):
            made.append(1)
            return "[00:00] 讲话", 60.0, 1

        def run():
            long_audio._TRANSCRIPT_CACHE.clear()  # as after a restart: only the disk cache is left
            return da_run.run_analysis(common.AnalysisRequest(
                chat=CHAT, url=short, settings=common.settings(cfg)), cfg, cfg)

        with tempfile.TemporaryDirectory() as td, patch.object(long_audio, "CACHE_DIR", td), \
             patch.object(links, "fetch", return_value=page), patch.object(report, "render_report", return_value=[img]), \
             patch.object(long_audio, "download_audio", return_value=("/nope", 60.0)), \
             patch.object(long_audio, "transcribe_audio_file", side_effect=transcribe), \
             patch.object(ai, "generate",
                          side_effect=lambda *a, **k: ai.Result(text=answers.pop(0), items=[], model=ai.resolve(cfg, a[1]))):
            with self.assertRaisesRegex(common.AnalysisError, "对不上"):
                run()
            self.assertEqual(os.listdir(td), [])
            run()
            self.assertEqual(len(made), 2)  # the bad one was not reused
            run()
            self.assertEqual(len(made), 2)  # a good one is
        long_audio._TRANSCRIPT_CACHE.clear()

    def test_a_text_that_is_not_the_titles_is_not_reported_on(self):
        cfg = load_config()
        media = {"kind": "finder", "handle": {"message_id": "m1", "nickname": "星河厨房"}, "video_path": "/nope.mp4",
                 "title": "焯水的窍门", "summary": "讲三个焯水窍门。", "duration": 60}
        prompts_seen, answers = [], []

        def gen(lcfg, role, instructions, inp, **kw):
            prompts_seen.append(inp[0]["content"][0]["text"])
            return ai.Result(text=answers.pop(0), items=[], model=ai.resolve(cfg, role))

        img = webrender.RenderedImage(png=SAMPLE_PNG, width=880, height=2000, title="t", sha256="x")
        isolate_keys(self, "OPENAI_API_KEY", initial='openai_api_key = "sk-test-key"\n')
        tr = {"transcript": "[00:00] 今天谈汇率和出口", "duration": 60, "chunks": 1}

        def run(**kw):
            req = common.AnalysisRequest(chat=GROUP, settings=common.settings(cfg), **kw)
            return da_run.run_analysis(req, cfg, cfg)

        with patch.object(ai, "generate", side_effect=gen), \
             patch.object(report, "render_report", return_value=[img]), \
             patch.object(long_audio, "cached_transcript", return_value=tr), \
             patch.object(long_audio, "forget_transcript") as forget, \
             patch.object(links, "fetch", return_value={"url": "https://example.com/a", "title": "潮汐发电", "text": "请先登录"}):
            answers[:] = ["【内容不符】正文是一段宏观经济演讲", SAMPLE_MD]
            self.assertTrue(run(media=media).images)
            forget.assert_called_once_with("media:finder:m1")
            self.assertIn("今天谈汇率", prompts_seen[0])
            self.assertIn("动笔前先核对", prompts_seen[0])
            self.assertNotIn("今天谈汇率", prompts_seen[1])  # the second draft goes by the 简介 alone
            self.assertIn("讲三个焯水窍门", prompts_seen[1])
            self.assertNotIn("动笔前先核对", prompts_seen[1])
            # no 简介 to go by, or a web page: no report, and the chat hears why
            for kw in ({"media": {**media, "summary": ""}}, {"url": "https://example.com/a"}):
                answers[:] = ["【内容不符】正文是别的东西"]
                with self.assertRaisesRegex(common.AnalysisError, "对不上"):
                    run(**kw)
            # an ordinary draft is written once
            n = len(prompts_seen)
            answers[:] = [SAMPLE_MD]
            run(media=media)
            self.assertEqual(len(prompts_seen), n + 1)

        # forgetting a transcript drops both caches
        long_audio._TRANSCRIPT_CACHE.clear()
        with tempfile.TemporaryDirectory() as td, patch.object(long_audio, "CACHE_DIR", td):
            made = []
            for _ in range(2):
                long_audio.cached_transcript("media:x", lambda: made.append(1) or tr)
            long_audio.forget_transcript("media:x")
            self.assertEqual(os.listdir(td), [])
            long_audio.cached_transcript("media:x", lambda: made.append(1) or tr)
            self.assertEqual(len(made), 2)
        long_audio._TRANSCRIPT_CACHE.clear()

    def test_a_video_without_speech_is_summarised_from_its_brief(self):
        req = common.AnalysisRequest(chat=GROUP, settings=common.settings(load_config()), media={
            "kind": "finder", "handle": {"message_id": "m1", "biz_nickname": "某机构", "nickname": "小编"},
            "video_path": "/nope.mp4", "title": "风景", "summary": "一段海边延时摄影，没有人说话。", "duration": 60})
        req.download = lambda h, out, c: {"path": out, "duration": 60}
        long_audio._TRANSCRIPT_CACHE.clear()
        with patch.object(long_audio, "transcribe_media_file",
                          side_effect=long_audio.LongAudioError("音轨转写失败：未识别出语音内容")), \
             patch.object(long_audio, "_read_disk_cache", return_value=None):
            steps = runtime.Steps(lambda p: None)
            src = source.load_source(req, load_config(), steps=steps)
        long_audio._TRANSCRIPT_CACHE.clear()
        self.assertEqual(src["body"], "一段海边延时摄影，没有人说话。")
        self.assertIn("改用简介", steps.steps[-1].get("note", ""))  # the reason stays in the chat view
        self.assertIn("未识别出语音内容", src["meta"])
        self.assertIn("视频号：某机构", src["byline"])  # the account's name before the poster's

    def test_older_quoted_picture_keeps_a_place(self):
        from wxbot.features import svg as svg_feat
        hist = [{"role": "user", "text": "旧图", "image_path": "/old.jpg", "quoted_old": True, "time": 1}]
        hist += [{"role": "user", "text": f"新图{i}", "image_path": f"/n{i}.jpg", "time": 10 + i} for i in range(4)]
        seen = []
        with patch.object(prompts, "_image_part", side_effect=lambda p: seen.append(p) or None):
            prompts.build_input(hist, 3)
        self.assertEqual(seen, ["/old.jpg", "/n2.jpg", "/n3.jpg"])
        # a quoted SVG from before the window also keeps its markup ahead of newer drawings
        svg_hist = [
            {"role": "assistant", "text": "[图片] 旧图稿", "svg": "<svg id='old'/>", "quoted_old": True, "time": 1},
            {"role": "assistant", "text": "[图片] 新图1", "svg": "<svg id='n1'/>", "time": 10},
            {"role": "assistant", "text": "[图片] 新图2", "svg": "<svg id='n2'/>", "time": 20},
        ]
        ctx = svg_feat._recent_svg_context(svg_hist, limit=2)
        self.assertIn("<svg id='old'/>", ctx)
        self.assertIn("<svg id='n2'/>", ctx)
        self.assertNotIn("<svg id='n1'/>", ctx)
        self.assertLess(ctx.index("old"), ctx.index("n2"))

    def test_a_quoted_picture_is_named_from_the_history(self):
        """WeChat gives a quote of a picture as "[图片]" only: six days later, "redraw it" must not mean tonight's."""
        _, store = temp_store(self)
        store.add(GROUP, "assistant", "[图片] 自行车车架改装示意图", at=time.time() - 6 * 86400, type="image",
                  new_msg_id="500", svg="<svg/>")
        store.add(GROUP, "assistant", "[图片] 【深度分析】今晚的报告", at=time.time() - 600, type="image", new_msg_id="600")
        store.add(GROUP, "user", "甲：[文件] 计划书.pdf", at=time.time() - 500, type="app", server_id="601")
        store.add(GROUP, "user", "甲：[图片]", at=time.time() - 400, type="image", server_id="602")
        pipe = Pipeline(load_config(), store, fake_transport(can_send_images=True))
        ev = {"chat": GROUP, "local_id": 9, "type": "app", "text": "画得不好，重新画", "time": time.time(),
              "is_group": True, "sender": "u1", "sender_name": "甲", "reply": "mention", "server_id": "700",
              "quote": {"sender": "小助", "text": "[图片]", "ref": "500", "from_bot": True}}
        pipe._ingest(GROUP, ev)
        row = store.history(GROUP, 0)[-1]
        self.assertIn("（引用 小助：[图片] 自行车车架改装示意图）", row["text"])
        self.assertEqual(row["quote_ref"], "500")
        # "[链接/文件]" placeholder is named too
        ev_lf = {**ev, "local_id": 11, "server_id": "702", "quote": {"sender": "甲", "text": "[链接/文件]", "ref": "601"}}
        pipe._ingest(GROUP, ev_lf)
        self.assertIn("（引用 甲：[文件] 计划书.pdf）", store.history(GROUP, 0)[-1]["text"])
        # a bare user photo whose history text is still just "[图片]" adds no redundant `quoted` meta
        ev_same = {**ev, "local_id": 12, "server_id": "703", "quote": {"sender": "甲", "text": "[图片]", "ref": "602"}}
        self.assertEqual(pipe._name_bare_quote(GROUP, ev_same), {})
        # a quote that carries its own text is left as WeChat gave it
        ev2 = {**ev, "local_id": 10, "server_id": "701", "quote": {"sender": "乙", "text": "明天几点出发", "ref": "9"}}
        pipe._ingest(GROUP, ev2)
        self.assertIn("（引用 乙：明天几点出发）", store.history(GROUP, 0)[-1]["text"])

    def test_asked_to_think_this_reply_runs_at_higher_effort(self):
        from wxbot.app import pipeline as pl
        for text, want in (
            ("这张图不清楚，深度思考一下再改", True),
            ("仔细重画一张", True),
            ("认真重新画一张", True),
            ("认真想想再回答", True),
            ("认真地算一下税后到手多少", True),
            ("仔细的核对一下这几个数字", True),
            ("好好分析一下利弊", True),
            ("你仔细看看这张图哪里不对", True),
            ("不对，重新算一下", True),
            ("重新分析一下这个方案", True),
            ("重新梳理一下逻辑", True),
            ("重算一遍", True),
            ("动动脑子多想想", True),
            ("别敷衍，严谨一点回答", True),
            ("think harder", True),
            ("please think step by step", True),
            ("deep think about this", True),
            ("ultrathink", True),
            ("认真的吗", False),
            ("重新画", False),
            ("重画一张", False),
            ("重新发一下", False),
            ("重新查一下天气", False),
            ("今天天气", False),
            ("好好吃饭好好休息", False),
            ("认真看书", False),
            ("好好做饭", False),
            ("深度分析一下这篇文章", False),  # handled by deep_analyze's own model, not a slow ack turn
            ("先不买了，我再想想", False),
            ("详细说说", False),
        ):
            self.assertEqual(pl._asks_to_think([{"text": text}]), want, text)
        self.assertFalse(pl._asks_to_think([{"text": "深度思考", "is_self": True}]))  # the bot's own words
        # voice messages carry their transcript in _text (not text)
        self.assertTrue(pl._asks_to_think([{"type": "voice", "_text": "[语音] 小助帮我深度思考一下"}]))
        self.assertFalse(pl._asks_to_think([{"type": "voice", "_text": "[语音] 明天几点出发"}]))
        # app quote replies still only check their own words (text), not the quoted text in _text
        self.assertFalse(pl._asks_to_think([{"type": "app", "text": "同意", "_text": "同意\n（引用 甲：深度思考一下）"}]))

        # thinking=False on a provider with a thinking switch is turned back on so effort is not dropped;
        # an effort that is already higher (xhigh) is never lowered to high
        off_cfg = {"models": {"reply": {"use": "deepseek/deepseek-flash", "effort": "low", "thinking": False}}}
        raised = ai.resolve(pl._thinking_cfg(off_cfg, "high"), "reply")
        self.assertEqual((raised.params.get("effort"), raised.params.get("thinking")), ("high", True))
        self.assertFalse(ai.registry.effort_dropped(raised))
        xhigh_cfg = {"models": {"reply": {"use": "openai/gpt-6.2-sol", "effort": "xhigh"}}}
        self.assertEqual(ai.resolve(pl._thinking_cfg(xhigh_cfg, "high"), "reply").params.get("effort"), "xhigh")

        _, store = temp_store(self)
        cfg = load_config()
        seen = []

        def fake_reply(lcfg, history, **kw):
            m = ai.resolve(lcfg, "reply")
            seen.append((m.params.get("effort"), ai._timeout(lcfg, m, None)))
            return "好"

        tr = fake_transport(can_send_images=True)
        tr.mode = {CHAT: "always"}
        pipe = Pipeline(cfg, store, tr)
        base = ai.resolve(pl.chat_llm_cfg(cfg, CHAT), "reply").params.get("effort")
        for i, text in enumerate(("帮我深度思考一下这个方案", "今天吃什么")):
            ev = {"chat": CHAT, "local_id": 300 + i, "type": "text", "text": text, "time": time.time(),
                  "is_group": False, "reply": "always"}
            pipe._ingest(CHAT, ev)
            with patch("wxbot.app.prompts.reply", side_effect=fake_reply):
                pipe._respond(CHAT, [ev])
        self.assertEqual(seen[0][0], cfg["reply"]["think_effort"])
        self.assertGreaterEqual(seen[0][1], pl.THINK_TIMEOUT)
        self.assertEqual(seen[1][0], base)  # the next, ordinary message is back to the usual effort
        # switched off: never raised
        cfg["reply"]["think_effort"] = ""
        ev = {"chat": CHAT, "local_id": 310, "type": "text", "text": "深度思考一下", "time": time.time(),
              "is_group": False, "reply": "always"}
        pipe._ingest(CHAT, ev)
        with patch("wxbot.app.prompts.reply", side_effect=fake_reply):
            pipe._respond(CHAT, [ev])
        self.assertEqual(seen[-1][0], base)

    def test_ingest_keeps_quote_ref_and_video_handle(self):
        _, store = temp_store(self)
        pipe = Pipeline(load_config(), store, fake_transport(can_send_images=True))
        ev = {"chat": GROUP, "local_id": 7, "type": "app", "text": "[视频号] 讲座", "time": time.time(),
              "is_group": True, "sender": "u1", "sender_name": "甲", "reply": "mention", "server_id": "77",
              "finder": {"message_id": "m7", "nickname": "某频道", "desc": "讲座", "duration": 600, "media_type": 4},
              "quote": {"sender": "乙", "text": "上次那个", "ref": "70"}}
        with patch.object(pipe, "_describe_channel", return_value=None):
            pipe._ingest(GROUP, ev)
        row = store.history(GROUP, 0)[-1]
        self.assertEqual(row["quote_ref"], "70")
        # a 视频号 post of pictures has nothing to fetch: no handle
        ev2 = {**ev, "local_id": 8, "server_id": "78", "finder": {**ev["finder"], "message_id": "m8", "media_type": 2}}
        with patch.object(pipe, "_describe_channel", return_value=None):
            pipe._ingest(GROUP, ev2)
        self.assertNotIn("media", store.history(GROUP, 0)[-1])
        self.assertEqual(row["media"], {"kind": "finder", "message_id": "m7", "nickname": "某频道", "desc": "讲座",
                                        "duration": 600, "media_type": 4})

    def test_subtitleless_video_triggers_long_audio_fallback(self):
        cfg = load_config()
        s = common.settings(cfg)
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
        req = common.AnalysisRequest(chat=CHAT, url=bili_url, settings=s)
        with (
            patch("wxbot.features.links.fetch", return_value=no_sub_res),
            patch(
                "wxbot.media.long_audio.transcribe_video_url",
                return_value={"transcript": "[00:00] 音轨转写完整演讲正文。", "duration": 1800, "chunks": 4, "cached": False},
            ) as mock_stt,
        ):
            src = source.load_source(req, cfg)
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

        # Case 3: a 视频号 — quoted, just shared in the same batch, or shared right before — is no voice summary
        ev_finder_q = {**ev_link_q, "local_id": 3, "quote": {"text": "[视频号] 星河厨房：家常菜的三个小窍门"}}
        self.assertTrue(pipe._summary_targets_content(GROUP, [ev_finder_q], ev_finder_q))
        card = {"chat": GROUP, "local_id": 4, "type": "app", "time": now, "finder": {"message_id": "m4"}}
        ev_after = {**ev_voice, "local_id": 5}
        self.assertTrue(pipe._summary_targets_content(GROUP, [card, ev_after], ev_after))
        _, store2 = temp_store(self)
        pipe2 = Pipeline(cfg, store2, tr)
        store2.add(GROUP, "user", "李四：[视频（30秒）]", at=now - 30, type="video", media={"kind": "video", "message_id": "v"})
        self.assertTrue(pipe2._summary_targets_content(GROUP, [ev_after], ev_after))

    def test_panel_discovery_for_deep_analysis_and_youtube(self):
        srcs = sources_api.all_sources()
        self.assertIn("deep_analysis", srcs)
        self.assertIn("youtube", srcs)
        root, _ = isolate_keys(self)
        _, st = temp_store(self)
        shutil.copy(os.path.join(ROOT, "config.toml"), root)

        with patch("panel.api.shared.chat_name_map", return_value={CHAT: {"name": "研报助手", "is_group": False}}), \
             patch.object(shared, "get_store", return_value=st):
            added = config_api.mutate_chat_plugin({"action": "add", "chat": CHAT, "plugin": "deep_analysis"}, root=root)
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
        with patch.object(common, "LIVE_FILE", live_path), patch.object(chat_view, "DEEP_ANALYSIS_LIVE", live_path):
            common.set_live(CHAT, {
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
            common.set_live(CHAT, None)
            self.assertIsNone(chat_view.deep_analysis_pending(CHAT, "莫名其妙"))
