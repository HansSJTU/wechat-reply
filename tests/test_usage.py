"""Offline unit tests for model call & token usage tracking, feature/plugin attribution, and /agent 统计 API."""
import datetime
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fake_http import json_response, request
from helpers import MP4_BYTES, close_panel_store, run_ui_js, temp_store

import ai
from ai import usage
from panel import server as panel_server
from panel import usage_stats
from panel.api import shared
from wxbot.app import prompts
from wxbot.app.scheduler import ProactiveScheduler
from wxbot.core.config import chat_llm_cfg
from wxbot.core.store import Store
from wxbot.features import links
from wxbot.features import news as news_plugin
from wxbot.features import weather as weather_plugin
from wxbot.features.memory import MemoryManager
from wxbot.media import videos

TZ_SH = ZoneInfo("Asia/Shanghai")


class TestUsageExtraction(unittest.TestCase):
    def test_extract_openai_responses_and_decisions(self):
        self.assertEqual(
            usage.extract_usage({
                "usage": {
                    "input_tokens": 1200,
                    "input_tokens_details": {"cached_tokens": 400},
                    "output_tokens": 180,
                    "output_tokens_details": {"reasoning_tokens": 60},
                }
            }),
            {"input_tokens": 1200, "output_tokens": 180, "cached_tokens": 400, "reasoning_tokens": 60},
        )
        # Decisions API: input-only
        self.assertEqual(
            usage.extract_usage({
                "usage": {"input_tokens": 85, "output_tokens": 0, "total_tokens": 85}
            }),
            {"input_tokens": 85, "output_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0},
        )

    def test_extract_chat_completions_and_deepseek(self):
        self.assertEqual(
            usage.extract_usage({
                "usage": {
                    "prompt_tokens": 900,
                    "completion_tokens": 35,
                    "prompt_cache_hit_tokens": 700,
                }
            }),
            {"input_tokens": 900, "output_tokens": 35, "cached_tokens": 700, "reasoning_tokens": 0},
        )

    def test_post_odd_body_still_returns(self):
        # a 200 whose usage can't be read: the call goes on, recorded without tokens
        rows = []
        odd = json_response({"usageMetadata": {"candidatesTokenCount": None}})
        with usage.use_sink(rows.append), patch("httpx.post", return_value=odd):
            self.assertIs(usage.post("gemini", "generate_content", "g", "https://x"), odd)
        self.assertEqual([(r["ok"], r["input_tokens"], r["output_tokens"]) for r in rows], [(True, 0, 0)])

    def test_extract_gemini_metadata(self):
        # thoughtsTokenCount reported separately from candidatesTokenCount
        self.assertEqual(
            usage.extract_usage({
                "usageMetadata": {
                    "promptTokenCount": 500,
                    "candidatesTokenCount": 40,
                    "thoughtsTokenCount": 80,
                    "cachedContentTokenCount": 100,
                    "totalTokenCount": 620,
                }
            }),
            {"input_tokens": 500, "output_tokens": 120, "cached_tokens": 100, "reasoning_tokens": 80},
        )
        # Gemini Decisions API (0 output)
        self.assertEqual(
            usage.extract_usage({"usageMetadata": {"promptTokenCount": 310}}),
            {"input_tokens": 310, "output_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0},
        )


class TestCallSiteInstrumentation(unittest.TestCase):
    def setUp(self):
        self.tmp_dir, self.store = temp_store(self)

    def test_openai_reply_multi_round_and_error_recording(self):
        round1 = json_response({
            "output": [
                {"type": "web_search_call", "action": {"query": "weather"}},
                {"type": "function_call", "name": "echo", "call_id": "c1", "arguments": '{"x": 1}'},
            ],
            "usage": {"input_tokens": 500, "output_tokens": 40, "input_tokens_details": {"cached_tokens": 200}},
        })
        round2 = json_response({
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "晴天"}]}],
            "usage": {"input_tokens": 700, "output_tokens": 25, "output_tokens_details": {"reasoning_tokens": 10}},
        })
        cfg = {"models": {"reply": {"use": "openai/gpt-6.2-sol"}}, "system_prompt": "sys", "web_search": False}
        with usage.use_sink(self.store.record_usage), \
             patch("ai.keys.get", return_value="sk-test"), \
             patch("httpx.post", side_effect=[round1, round2]):
            with usage.scope(kind="builtin", feature="reply", action="direct", chat="wxid_u1"):
                ans = prompts.reply(cfg, [{"role": "user", "text": "hi"}],
                                    tools=[{"type": "function", "name": "echo"}],
                                    tool_handlers={"echo": lambda x: {"y": x + 1}})
        self.assertEqual(ans, "晴天")
        rows = self.store.list_usage()
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["input_tokens"] for r in rows], [500, 700])
        self.assertEqual([r["output_tokens"] for r in rows], [40, 25])
        self.assertEqual(rows[0]["cached_tokens"], 200)
        self.assertEqual(rows[1]["reasoning_tokens"], 10)
        self.assertTrue(all(r["kind"] == "builtin" and r["feature"] == "reply" and r["chat"] == "wxid_u1" for r in rows))

        # HTTP error records ok=False
        with usage.use_sink(self.store.record_usage), \
             patch("ai.keys.get", return_value="sk-test"), \
             patch("httpx.post", return_value=json_response({"error": "rate_limit"}, status=429)):
            with self.assertRaises(RuntimeError):
                with usage.scope(kind="builtin", feature="reply", action="direct", chat="wxid_u1"):
                    prompts.reply(cfg, [{"role": "user", "text": "hi"}])
        rows = self.store.list_usage()
        self.assertEqual(len(rows), 3)
        self.assertFalse(rows[-1]["ok"])
        self.assertEqual(rows[-1]["input_tokens"], 0)
        self.assertEqual(rows[-1]["error"], "HTTP 429: rate_limit")
        self.assertEqual(rows[0]["error"], "")

    def test_decisions_stt_and_ark_providers(self):
        # 1. OpenAI Decisions API (group_judge)
        dec_body = {
            "answers": [
                {"name": "to", "type": "choice", "choice": "group", "confidence": 0.9},
                {"name": "kind", "type": "choice", "choice": "chat", "confidence": 0.9},
                *[{"name": k, "type": "predicate", "probability": 0.1} for k in prompts.FACTS],
            ],
            "usage": {"input_tokens": 320, "output_tokens": 0},
        }
        # 2. Volcengine Ark Responses API (URL fail -> inline fallback)
        ark_fail = json_response({"error": "cannot fetch"}, status=400)
        ark_ok = json_response({
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "猫咪在窗台晒太阳"}]}],
            "usage": {"input_tokens": 4200, "output_tokens": 60},
        })
        # 3. OpenAI audio_transcriptions ([models.stt])
        oai_stt = json_response({"text": "你好", "usage": {"input_tokens": 220, "output_tokens": 12}})

        mp4 = os.path.join(self.tmp_dir, "clip.mp4")
        with open(mp4, "wb") as f:
            f.write(MP4_BYTES)

        with usage.use_sink(self.store.record_usage), patch("ai.keys.get", return_value="sk"):
            with patch("httpx.post", return_value=json_response(dec_body)):
                with usage.scope(kind="builtin", feature="group_judge", action="judge", chat="g1@chatroom"):
                    prompts.judge({"models": {"decide": {"use": "openai/gpt-6-luna"}}},
                                  {"judge_api": "decisions", "judge_prompt": "{names}", "names": ["助"]}, "t")

            with patch("httpx.post", side_effect=[ark_fail, ark_ok]):
                with usage.scope(kind="builtin", feature="video", action="channels", chat="g1@chatroom"):
                    txt = videos.summarize_video(mp4, "summarize", {"video": {"compress_above_mb": 0}, "models": {
                        "video": {"use": "ark/doubao-seed-2-1-lite-260915"}}},
                                                   duration=5, video_url="https://cdn.example/v.mp4")
                    self.assertIn("猫咪", txt)

            with usage.scope(kind="builtin", feature="stt", chat="g1@chatroom"):
                with patch("httpx.post", return_value=oai_stt):
                    ai.transcribe({"models": {"stt": {"use": "openai/gpt-transcribe"}}},
                                  "stt", b"RIFF" + b"\x00" * 40, "提示", ["zh"], action="transcribe")

        rows = self.store.list_usage()
        got = [(r["provider"], r["api"], r["model"], r["kind"], r["feature"], r["action"], r["chat"],
                r["input_tokens"], r["output_tokens"], r["ok"]) for r in rows]
        self.assertEqual(got, [
            ("openai", "decisions", "gpt-6-luna", "builtin", "group_judge", "judge", "g1@chatroom", 320, 0, True),
            ("ark", "responses", "doubao-seed-2-1-lite-260915", "builtin", "video", "channels", "g1@chatroom", 0, 0, False),
            ("ark", "responses", "doubao-seed-2-1-lite-260915", "builtin", "video", "channels", "g1@chatroom", 4200, 60, True),
            ("openai", "audio_transcriptions", "gpt-transcribe", "builtin", "stt", "transcribe", "g1@chatroom", 220, 12, True),
        ])

    def test_plugins_and_builtins_attribution(self):
        now = datetime.datetime(2026, 11, 27, 10, 0, tzinfo=TZ_SH).timestamp()
        chat = "g1@chatroom"
        cfg = {
            "llm": {"system_prompt": "sys"},
            "models": {"reply": {"use": "openai/gpt-6.2-sol"}, "decide": {"use": "openai/gpt-6-luna"}},
            "reply": {"stop_file": os.path.join(self.tmp_dir, "STOP")},
            "memory": {"extract_idle_seconds": 0, "extract_max_messages": 1},
            "proactive": {"timezone": "Asia/Shanghai", "quiet_hours": ["23:00", "06:00"], "min_gap_minutes": 0},
            "chat_profiles": {
                chat: {
                    "memory": True, "proactive": True, "timezone": "Asia/Shanghai",
                    "plugins": {"news": True, "weather": True, "market": True},
                }
            },
        }
        mem = MemoryManager(cfg, self.store)
        self.store.add_memory_raw(1, chat, now - 60, "user", "妈妈说周五复查")
        sched = ProactiveScheduler(cfg, self.store, mem, lambda c, t, **kw: "sent", is_chat_on=lambda c: True)

        extract_body = json_response({
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps({
                "episode": {"worth_saving": False, "title": "", "summary": "", "entities": []},
                "fact_ops": [], "implicit_reminders": [],
            })}]}],
            "usage": {"input_tokens": 900, "output_tokens": 45},
        })
        timing_body = json_response({
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps({
                "start_local": "2026-11-28 08:00", "notify_local": "2026-11-28 06:30", "reason": "明早发",
            })}]}],
            "usage": {"input_tokens": 600, "output_tokens": 50},
        })
        news_dec_body = json_response({
            "answers": [
                {"name": "major_breaking", "type": "predicate", "probability": 0.95},
                {"name": "not_duplicate", "type": "predicate", "probability": 0.95},
            ],
            "usage": {"input_tokens": 280, "output_tokens": 0},
        })
        draft_body = json_response({
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "重磅新闻速递"}]}],
            "usage": {"input_tokens": 450, "output_tokens": 35},
        })
        link_body = json_response({
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "文章主要讨论模型架构。"}]}],
            "usage": {"input_tokens": 1100, "output_tokens": 30},
        })

        with usage.use_sink(self.store.record_usage), patch("ai.keys.get", return_value="sk"):
            with patch("httpx.post", return_value=extract_body):
                mem.extract_chat(chat, now=now, force=True)
            with patch("httpx.post", return_value=timing_body):
                planner = weather_plugin.make_timing_planner(chat_llm_cfg(cfg, chat), TZ_SH, now, ("23:00", "06:00"))
                with usage.scope(kind="plugin", feature="weather"):
                    planner({"chat": chat, "kind": "temp_drop", "location": "杭州", "payload": {"date": "2026-11-28", "drop_min": 8, "drop_max": 6}})
            fake_news = [{"source_name": "财联社", "title": "重磅政策", "body": "内容", "url": "",
                          "published_at": now - 60, "top_tier": True, "hash": "h1", "origins": ["public"]}]
            with patch("wxbot.features.news.fetch_all_news", return_value=fake_news), \
                 patch("httpx.post", side_effect=[news_dec_body, draft_body]):
                with usage.scope(kind="plugin", feature="news"):  # as ProactiveScheduler runs plugin.check
                    evs = news_plugin.check_news(cfg, self.store, sched.profiles, lambda c: True, now=now)
                self.assertEqual(len(evs), 1)
                sched._process_watcher_event(evs[0], now)
            with patch("httpx.post", return_value=link_body):
                with usage.scope(feature="links"):  # as links.describe runs it
                    links.summarize(chat_llm_cfg(cfg, chat), {"title": "T", "text": "body text"}, cfg)

        rows = self.store.list_usage()
        tags = [(r["kind"], r["feature"], r["action"], r["model"], r["input_tokens"], r["output_tokens"]) for r in rows]
        self.assertEqual(tags, [
            ("builtin", "memory", "extract", "gpt-6.2-sol", 900, 45),
            ("plugin", "weather", "timing", "gpt-6.2-sol", 600, 50),
            ("plugin", "news", "judge", "gpt-6-luna", 280, 0),
            ("plugin", "news", "draft_event", "gpt-6.2-sol", 450, 35),
            ("builtin", "links", "article_summary", "gpt-6.2-sol", 1100, 30),
        ])

    def test_failed_call_keeps_its_error(self):
        """A failed call stores why, in one line: a connection error, a provider's error object, a 200 whose
        body is an error."""
        def call(**kw):
            with usage.use_sink(self.store.record_usage):
                try:
                    usage.post("openai", "responses", "gpt-6.2-sol", "https://x", **kw)
                except Exception:
                    pass
            return self.store.list_usage()[-1]

        import httpx
        r = call(send=lambda url, **kw: (_ for _ in ()).throw(
            httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known")))
        self.assertEqual((r["ok"], r["error"]),
                         (0, "ConnectError: [Errno 8] nodename nor servname provided, or not known"))
        r = call(send=lambda url, **kw: json_response({"error": {"code": "invalid_api_key", "message": "Bad\nkey"}}, 401))
        self.assertEqual(r["error"], "HTTP 401: invalid_api_key Bad key")
        r = call(send=lambda url, **kw: json_response({"choices": [{"finish_reason": "error",
                                                                    "error": {"message": "upstream died"}}]}))
        self.assertEqual(r["error"], "upstream died")
        r = call(send=lambda url, **kw: SimpleNamespace(status_code=502, json=lambda: 1 / 0, text="x" * 1000))
        self.assertEqual(r["error"], "HTTP 502: " + "x" * (usage.ERROR_MAX - 10))


class TestUsageAggregationAndAPI(unittest.TestCase):
    def setUp(self):
        self.tmp_dir, self.store = temp_store(self)
        self.addCleanup(close_panel_store)

        # Anchor "now" at 2026-11-27 15:30 Asia/Shanghai
        self.now = datetime.datetime(2026, 11, 27, 15, 30, tzinfo=TZ_SH).timestamp()
        ts = lambda d, h, m=0: datetime.datetime(2026, 11, d, h, m, tzinfo=TZ_SH).timestamp()
        sample = [
            # Day 25 (2 days ago)
            dict(at=ts(25, 9, 10), provider="openai", api="responses", model="gpt-6.2-sol",
                 kind="builtin", feature="reply", action="direct", chat="wxid_alice",
                 input_tokens=2000, output_tokens=200, cached_tokens=500, reasoning_tokens=80, latency_ms=1800, ok=True),
            dict(at=ts(25, 14, 0), provider="ark", api="responses", model="doubao-seed-2-1-lite-260915",
                 kind="builtin", feature="video", action="channels", chat="g1@chatroom",
                 input_tokens=8000, output_tokens=150, latency_ms=3200, ok=True),
            # Day 26 is intentionally empty (gap day)
            # Day 27 (today)
            dict(at=ts(27, 8, 5), provider="openai", api="decisions", model="gpt-6-luna",
                 kind="plugin", feature="news", action="judge", chat="g1@chatroom",
                 input_tokens=400, output_tokens=0, latency_ms=250, ok=True),
            dict(at=ts(27, 8, 6), provider="openai", api="decisions", model="gpt-6-luna",
                 kind="plugin", feature="news", action="judge", chat="g1@chatroom",
                 input_tokens=420, output_tokens=0, latency_ms=270, ok=True),
            dict(at=ts(27, 8, 10), provider="openai", api="responses", model="gpt-6.2-sol",
                 kind="plugin", feature="weather", action="draft_reminders", chat="g1@chatroom",
                 input_tokens=1200, output_tokens=110, latency_ms=1500, ok=True),
            dict(at=ts(27, 12, 30), provider="openai", api="audio_transcriptions", model="gpt-transcribe",
                 kind="builtin", feature="stt", action="transcribe", chat="g1@chatroom",
                 input_tokens=700, output_tokens=20, cached_tokens=400, latency_ms=900, ok=True),
            dict(at=ts(27, 14, 15), provider="openai", api="responses", model="gpt-6.2-sol",
                 kind="builtin", feature="emoji", action="sync_tag", chat="",
                 input_tokens=900, output_tokens=40, latency_ms=1200, ok=False),
        ]
        for ev in sample:
            self.store.record_usage({"cached_tokens": 0, "reasoning_tokens": 0, **ev})

    def test_daily_series_gap_fill_and_day_pinning(self):
        names = {"g1@chatroom": "幸福里1号", "wxid_alice": "Alice"}
        res = usage_stats.summarize(self.store, days=7, chat_names=names, now=self.now, tz=TZ_SH)
        self.assertEqual(res["range"]["granularity"], "day")
        self.assertEqual(len(res["daily"]), 7)
        self.assertEqual([d["key"] for d in res["daily"][-3:]], ["2026-11-25", "2026-11-26", "2026-11-27"])
        # Gap day 26 is zero-filled
        d26 = next(d for d in res["daily"] if d["key"] == "2026-11-26")
        self.assertEqual(d26["calls"], 0)
        self.assertEqual(d26["total_tokens"], 0)
        # Summary totals across all 7 events
        s = res["summary"]
        self.assertEqual(s["calls"], 7)
        self.assertEqual(s["errors"], 1)
        self.assertEqual(s["input_tokens"], 13620)
        self.assertEqual(s["output_tokens"], 520)
        self.assertEqual(s["total_tokens"], 14140)
        self.assertEqual(s["cached_tokens"], 900)
        self.assertEqual(s["reasoning_tokens"], 80)
        self.assertEqual(res["by_kind"]["plugin"]["calls"], 3)
        self.assertEqual(res["by_kind"]["builtin"]["calls"], 4)
        # Latency over the 7 timed calls (250 270 900 1200 1500 1800 3200 ms): nearest-rank P50 / P95
        self.assertEqual([s[k] for k in ("avg_latency_ms", "p50_latency_ms", "p95_latency_ms", "max_latency_ms")],
                         [1303, 1200, 3200, 3200])
        news = next(f for f in res["by_feature"] if f["key"] == "plugin:news")
        self.assertEqual((news["avg_latency_ms"], news["p95_latency_ms"]), (260, 270))
        self.assertEqual((d26["p95_latency_ms"], d26["timed_calls"], s["timed_calls"]), (0, 0, 7))

        # Pinning day=2026-11-25 narrows summary/breakdowns and chart (hourly) to day 25 while keeping 7-day daily table
        pinned = usage_stats.summarize(self.store, days=7, day="2026-11-25", chat_names=names, now=self.now, tz=TZ_SH)
        self.assertEqual(len(pinned["daily"]), 7)
        self.assertEqual(pinned["range"]["selected_day"], "2026-11-25")
        self.assertEqual(pinned["range"]["granularity"], "hour")
        self.assertEqual(len(pinned["hourly"]), 24)
        self.assertEqual((pinned["hourly"][9]["calls"], pinned["hourly"][14]["calls"]), (1, 1))
        self.assertEqual(pinned["summary"]["calls"], 2)
        self.assertEqual(pinned["summary"]["total_tokens"], 10350)
        self.assertEqual({m["model"] for m in pinned["by_model"]}, {"gpt-6.2-sol", "doubao-seed-2-1-lite-260915"})

    def test_today_hourly_and_facet_filters(self):
        names = {"g1@chatroom": "幸福里1号", "wxid_alice": "Alice"}
        today = usage_stats.summarize(self.store, days=1, chat_names=names, now=self.now, tz=TZ_SH)
        self.assertEqual((today["summary"]["calls"], today["summary"]["total_tokens"]), (5, 3790))
        self.assertEqual(today["range"]["granularity"], "hour")
        self.assertEqual(len(today["hourly"]), 24)
        self.assertEqual((today["hourly"][8]["calls"], today["hourly"][12]["calls"], today["hourly"][14]["calls"],
                          today["hourly"][14]["errors"]), (3, 1, 1, 1))

        # Filter plugins only
        plugs = usage_stats.summarize(self.store, days=7, kind="plugin", chat_names=names, now=self.now, tz=TZ_SH)
        self.assertEqual(plugs["summary"]["calls"], 3)
        self.assertEqual({f["key"] for f in plugs["by_feature"]}, {"plugin:news", "plugin:weather"})
        self.assertEqual({f["label"] for f in plugs["by_feature"]}, {"重大新闻", "和风天气"})

        # Filter specific feature using "plugin:news" syntax
        news_only = usage_stats.summarize(self.store, days=7, feature="plugin:news", chat_names=names, now=self.now, tz=TZ_SH)
        self.assertEqual((news_only["summary"]["calls"], news_only["summary"]["input_tokens"],
                          news_only["summary"]["output_tokens"]), (2, 820, 0))
        # Dropdown options still include all models/features seen in the range
        self.assertGreaterEqual(len(news_only["options"]["models"]), 4)

        # Filter global/background calls (chat == "")
        glob = usage_stats.summarize(self.store, days=7, chat="", chat_names=names, now=self.now, tz=TZ_SH)
        self.assertEqual((glob["summary"]["calls"], glob["by_chat"][0]["name"]), (1, "全局 / 后台任务"))

    def test_http_endpoint_usage(self):
        with patch.object(shared, "get_store", return_value=self.store), \
             patch.object(shared, "chat_name_map", return_value={"g1@chatroom": {"name": "幸福里1号"}}), \
             patch.object(shared, "load_config", return_value={"proactive": {"timezone": "Pacific/Kiritimati"}}), \
             patch("panel.usage_stats.time.time", return_value=self.now):
            code, raw, _ = request(panel_server.Handler, "GET", "/api/agent/usage?days=7&chat=__global__")
            code1, raw1, _ = request(panel_server.Handler, "GET", "/api/agent/usage?days=1")
        body = json.loads(raw)
        self.assertEqual((code, body["summary"]["calls"], body["by_feature"][0]["key"]), (200, 1, "builtin:emoji"))
        # Panel usage stats follow the host machine's local clock, never [proactive].timezone
        body1 = json.loads(raw1)
        host_today = datetime.datetime.fromtimestamp(self.now).date().isoformat()
        self.assertEqual((code1, body1["range"]["today"]), (200, host_today))
        self.assertNotEqual(body1["range"]["tz"], "Pacific/Kiritimati")

    def test_agent_ui_stats_renders_cleanly(self):
        names = {"g1@chatroom": "幸福里1号", "wxid_alice": "Alice"}
        empty_st = Store(os.path.join(self.tmp_dir, "empty.db"))
        self.addCleanup(empty_st.db.close)
        payloads = {
            "empty": usage_stats.summarize(empty_st, days=14, now=self.now, tz=TZ_SH),
            "d14": usage_stats.summarize(self.store, days=14, chat_names=names, now=self.now, tz=TZ_SH),
            "d1": usage_stats.summarize(self.store, days=1, chat_names=names, now=self.now, tz=TZ_SH),
            "pinned": usage_stats.summarize(self.store, days=14, day="2026-11-25", chat_names=names, now=self.now, tz=TZ_SH),
            "plugins": usage_stats.summarize(self.store, days=14, kind="plugin", chat_names=names, now=self.now, tz=TZ_SH),
        }
        preamble = """
const els = {
  "#body": { innerHTML: "", classList: { toggle() {} } },
  "#hdr": { innerHTML: "" },
  "#sysBar": { innerHTML: "" },
  "#chatList": { innerHTML: "" },
  "#statsChartTip": { innerHTML: "", style: {}, offsetWidth: 230, offsetHeight: 130 },
  "#statsChartWrap": { innerHTML: "", dataset: {}, clientWidth: 860, clientHeight: 240,
                       getBoundingClientRect: () => ({ left: 0, top: 0, width: 860, height: 240 }) },
};
global.document = { querySelector: s => els[s] || null, querySelectorAll: () => [], addEventListener() {} };
"""
        script = f"""
const payloads = {json.dumps(payloads, ensure_ascii=False)};
const checks = [
  ["empty", "tokens", "io", "daily"],
  ["d14", "tokens", "io", "daily"],
  ["d14", "tokens", "model", "chat"],
  ["d14", "tokens", "feature", "recent"],
  ["d14", "calls", "kind", "daily"],
  ["d1", "latency", "model", "recent", "latency"],
  ["pinned", "tokens", "model", "daily"],
  ["plugins", "tokens", "feature", "daily"],
  ["d14", "latency", "model", "chat", "latency"],
];
for (const [key, metric, stack, dtab, sort = "tokens"] of checks) {{
  Object.assign(state, {{ view: "system", sysTab: "stats" }});
  state.stats = payloads[key];
  state.statsQ.days = key === "d1" ? 1 : 14;
  state.statsQ.day = key === "pinned" ? "2026-11-25" : "";
  Object.assign(state.statsUI, {{ metric, stack, detailTab: dtab, sort }});
  renderSystemHeader();
  renderStatsView();
  must(els["#hdr"].innerHTML.includes("用量统计"), "no 用量统计 in header");
  const out = els["#body"].innerHTML;
  must(out.length >= 100 && !/\\bNaN\\b|undefined/.test(out), "bad render for " + [key, metric, stack, dtab].join("/"));
  if (key !== "empty") {{
    must(out.includes(payloads[key].range.tz), "chart subtitle missing tz for " + key);
    if (key === "pinned") {{
      must(out.includes("2026-11-25 分时用量") && out.includes("返回每日趋势"), "pinned day did not switch to hourly chart");
      must(_chart.isHour && _chart.rows.length === 24, "pinned day chart not 24 hourly buckets");
    }}
    const svg = els["#statsChartWrap"].innerHTML;
    must(svg.includes("<svg") && !/\\bNaN\\b|undefined/.test(svg), "bad SVG for " + key);
    for (const idx of [0, _chart.rows.findIndex(r => r.bucket.calls)]) {{
      showChartTip({{ clientX: 120, clientY: 100 }}, idx);
      const tipHtml = els["#statsChartTip"].innerHTML;
      must(tipHtml && !/\\bNaN\\b|undefined/.test(tipHtml), "bad tooltip for " + key);
      if (key === "pinned") must(tipHtml.includes("2026-11-25 "), "pinned tooltip used wrong date: " + tipHtml);
      if (metric === "latency" && _chart.rows[idx].bucket.calls)
        must(!tipHtml.includes("t-row") && tipHtml.includes("P50"), "latency tooltip bad for " + key);
    }}
    if (dtab === "chat")
      must(!/seg-lat/.test(out.split('class="tbl-scroll"')[1] || ""), "chat table drew latency bars for " + key);
  }}
}}
renderSidebar();
must(els["#sysBar"].innerHTML.includes("系统设定"), "bad sidebar pin");
api = async () => payloads.d14;
const eq = (a, b, what) => must(JSON.stringify(a) === JSON.stringify(b), what + ": " + JSON.stringify(a));
(async () => {{
  Object.assign(state.statsQ, {{ days: 14, day: "", kind: "", feature: "", model: "", chat: "" }});
  await setStatsQuery({{ feature: "plugin:news" }});
  eq([state.statsQ.kind, state.statsQ.feature], ["", "plugin:news"], "feature picked");
  await setStatsQuery({{ feature: "" }});
  eq(hasStatsFilter(), false, "feature cleared");
  await setStatsQuery({{ feature: "plugin:news" }});
  await setStatsQuery({{ kind: "plugin" }});
  eq(state.statsQ.feature, "plugin:news", "same kind keeps the feature");
  await setStatsQuery({{ kind: "builtin" }});
  eq(state.statsQ.feature, "", "other kind drops the feature");
}})().catch(e => {{ console.error(e.message); process.exit(1); }});
"""
        run_ui_js(self, script, preamble=preamble)


if __name__ == "__main__":
    unittest.main()
