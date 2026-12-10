"""A reply's tool calls (maps, skills, read_link / read_file, web search, and any tool added later) are a chain
of steps in the /agent chat view: live in REPLY_LIVE while the reply is written (a 正在回复 bubble), then on the
sent row's meta. Internal tools (memory, stickers) stay out of it."""
import json
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fake_http import json_response
from helpers import run_ui_js

import ai
from wxbot.core.store import Store
from wxbot.features import maps
from wxbot.infra import reply_steps


def live():
    try:
        with open(reply_steps.REPLY_LIVE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def chain(steps):
    return [(s["name"], s["state"]) for s in steps]


class TestReplySteps(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.steps = reply_steps.ReplySteps("c1", clock=lambda: self.now[0])
        self.addCleanup(self.steps.close)

    def test_rounds_tools_and_searches_make_the_chain(self):
        self.assertNotIn("c1", live())  # nothing live until the model starts
        self.steps.model_start()
        self.assertEqual(chain(live()["c1"]["steps"]), [("写回复", "run")])
        self.now[0] = 101.0
        self.steps.model_done([{"type": "web_search_call", "action": {"query": "灵隐 素斋"}},
                               {"type": "function_call", "name": "f"}], final=False)

        def lookup(query):
            self.now[0] = 102.5
            self.assertEqual(chain(live()["c1"]["steps"])[-1], ("找 " + query, "run"))  # shown while it runs
            return {"hits": 3}

        fn = reply_steps.label(lookup, lambda a: {"name": f"找 {a['query']}", "tag": "某服务", "kind": "x"},
                               lambda res: f"{res['hits']} 条")
        self.assertEqual(self.steps.wrap({"lookup": fn})["lookup"](query="素斋"), {"hits": 3})
        self.steps.model_start()
        self.now[0] = 105.0
        self.steps.model_done([], final=True)
        got = live()["c1"]
        self.assertEqual(chain(got["steps"]), [("搜索 灵隐 素斋", "ok"), ("找 素斋", "ok"), ("写回复", "ok")])
        self.assertEqual(got["steps"][1], {"name": "找 素斋", "tag": "某服务", "kind": "x", "start": 101.0,
                                           "end": 102.5, "state": "ok", "note": "3 条"})
        self.assertEqual((got["steps"][2]["start"], got["steps"][2]["end"]), (102.5, 105.0))  # the last round only
        self.assertEqual(got["steps"][0]["tag"], "联网")
        self.assertEqual(self.steps.progress()["steps"], got["steps"])
        self.steps.close()
        self.assertNotIn("c1", live())

    def test_a_tool_without_a_label_still_shows(self):
        wrapped = self.steps.wrap({"new_tool": lambda city, days=1: {"ok": True}})["new_tool"]
        wrapped("杭州", days=3)  # positional too
        s = self.steps.steps[0]
        self.assertEqual((s["name"], s["state"]), ("new_tool 杭州", "ok"))
        self.assertIn('"days": 3', s["note"])

    def test_errors_are_failed_steps(self):
        h = self.steps.wrap({"a": lambda: {"error": "INVALID_USER_KEY"}, "b": lambda: 1 / 0})
        h["a"]()
        with self.assertRaises(ZeroDivisionError):  # ai.generate turns it into the tool's answer
            h["b"]()
        self.assertEqual(chain(self.steps.steps), [("a", "bad"), ("b", "bad")])
        self.assertEqual(self.steps.steps[0]["note"], "INVALID_USER_KEY")
        self.assertIn("ZeroDivisionError", self.steps.steps[1]["note"])

    def test_a_broken_label_never_breaks_the_tool(self):
        fn = reply_steps.label(lambda: {"ok": 1}, lambda a: 1 / 0, lambda res: 1 / 0)
        self.assertEqual(self.steps.wrap({"t": fn})["t"](), {"ok": 1})
        self.assertEqual(chain(self.steps.steps), [("t", "ok")])

    def test_a_failed_search_is_red_and_the_reply_still_green(self):
        self.steps.model_start()
        self.steps.model_done([{"type": "web_search_call", "status": "failed", "action": {"query": "灵隐 素斋"}},
                               {"type": "message", "content": [{"type": "output_text", "text": "答"}]}], final=True)
        self.assertEqual(chain(self.steps.steps), [("搜索 灵隐 素斋", "bad"), ("写回复", "ok")])
        self.assertEqual(self.steps.steps[0]["note"], "搜索失败：灵隐 素斋")

    def test_a_tool_named_like_the_reply_step_is_kept(self):
        fn = reply_steps.label(lambda name: {"instructions": "…"}, lambda a: {"name": "写回复", "tag": "技能"})
        self.steps.wrap({"use_skill": fn})["use_skill"](name="reply-help")
        self.steps.model_start()
        self.steps.model_done([], final=True)
        self.assertEqual(chain(self.steps.progress()["steps"]), [("写回复", "ok"), ("写回复", "ok")])

    def test_hidden_tools_keep_the_reply_spinning(self):
        """A round that only called tools the chain doesn't show (memory, stickers) leaves 写回复 running: no empty
        chain while they run, and the next round carries on with it."""
        self.steps.model_start()
        self.steps.model_done([{"type": "function_call", "name": "search_memory"}], final=False)
        self.assertEqual(chain(live()["c1"]["steps"]), [("写回复", "run")])
        self.now[0] = 103.0
        self.steps.model_start()
        self.steps.model_done([], final=True)
        self.assertEqual(chain(self.steps.steps), [("写回复", "ok")])
        self.assertEqual(self.steps.steps[0]["start"], 103.0)  # the last round's time

    def test_two_chats_live_at_once(self):
        other = reply_steps.ReplySteps("c9", clock=lambda: 5.0)  # a test clock: `at` stays on the real one
        self.addCleanup(other.close)
        self.steps.model_start()
        other.model_start()
        self.assertEqual(set(live()), {"c1", "c9"})

    def test_a_long_note_is_cut(self):
        self.steps.wrap({"t": lambda url: {}})["t"](url="https://x.example/" + "a" * 5000)
        self.assertLessEqual(len(self.steps.steps[0]["note"]), 200)

    def test_a_plain_reply_has_no_chain(self):
        self.steps.model_start()
        self.steps.model_done([], final=True)
        self.assertIsNone(self.steps.progress())


class TestToolLabels(unittest.TestCase):
    def test_map_steps_name_the_provider_by_where_the_place_is(self):
        both = [maps.amap, maps.google]
        with patch.object(maps, "providers", return_value=both), patch.object(maps, "chat_places", return_value={}), \
             patch.object(maps.amap, "route", return_value={"distance_km": 18.4, "minutes": 35}), \
             patch.object(maps.google, "search", return_value={"places": [{"name": "Shake Shack"}]}):
            _, handlers, _ = maps.tools({}, "c1")
            steps = reply_steps.ReplySteps("c1")
            self.addCleanup(steps.close)
            h = steps.wrap(handlers)
            h["map_route"](origin="家", destination="灵隐寺", mode="driving", city="杭州", in_china=True)
            h["map_search"](query="burger", city="London", near=None, in_china=False)
        s = steps.steps
        self.assertEqual([(x["tag"], x["name"]) for x in s], [("高德", "驾车路线"), ("Google 地图", "搜地点 burger")])
        self.assertEqual(s[0]["note"], "家 → 灵隐寺 → 18.4 公里 · 约 35 分钟")
        self.assertEqual(s[1]["note"], "London burger → 1 个：Shake Shack")

    def test_a_route_without_one_says_why(self):
        with patch.object(maps, "providers", return_value=[maps.amap]), patch.object(maps, "chat_places", return_value={}), \
             patch.object(maps.amap, "route", return_value={"mode": "transit", "plans": [], "note": "高德没有给出公交方案"}), \
             patch.object(maps.amap, "search", return_value={"places": [{"name": ""}, {"name": "法云弄"}]}):
            _, handlers, _ = maps.tools({}, "c1")
            steps = reply_steps.ReplySteps("c1")
            self.addCleanup(steps.close)
            h = steps.wrap(handlers)
            h["map_route"](origin="家", destination="灵隐寺", mode="transit", city=None)
            h["map_search"](query="素斋", city=None, near="灵隐寺")
        self.assertEqual(steps.steps[0]["note"], "家 → 灵隐寺 → 高德没有给出公交方案")
        self.assertEqual(steps.steps[1]["note"], "素斋，灵隐寺 附近 → 1 个：法云弄")


class TestGenerateTrace(unittest.TestCase):
    def test_each_round_is_reported(self):
        seen = []
        trace = SimpleNamespace(model_start=lambda: seen.append("start"),
                                model_done=lambda items, final: seen.append(("done", final)))
        call = {"id": "t1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
        r1 = json_response({"choices": [{"message": {"content": None, "tool_calls": [call]}}]})
        r2 = json_response({"choices": [{"message": {"content": "答"}}]})
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", side_effect=[r1, r2]):
            ai.generate({}, "openrouter/google/gemini-x", "s", [{"role": "user", "content": "q"}],
                        tools=[{"type": "function", "name": "f"}], handlers={"f": lambda: {"ok": 1}}, trace=trace)
        self.assertEqual(seen, ["start", ("done", False), "start", ("done", True)])


class TestChatCompletionsCitations(unittest.TestCase):
    def test_cited_pages_reach_the_chain(self):
        """OpenRouter's web plugin says which pages it read only as citations on the answer: kept by the chat
        adapter (as Responses url_citation annotations) all the way to the sent row's chain."""
        cite = lambda url, title: {"type": "url_citation", "url_citation": {"url": url, "title": title}}
        r = json_response({"choices": [{"message": {"content": "灵隐寺附近有法云弄素斋", "annotations": [
            cite("https://a.example/1", "灵隐素斋推荐"), cite("https://b.example/2", ""),
            cite("https://a.example/1", "灵隐素斋推荐")]}}]})
        steps = reply_steps.ReplySteps("c2")
        self.addCleanup(steps.close)
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", return_value=r) as post:
            res = ai.generate({}, "openrouter/google/gemini-x", "s", [{"role": "user", "content": "素斋"}],
                              web_search={"type": "web_search"}, trace=steps)
        self.assertEqual(post.call_args.kwargs["json"]["plugins"], [{"id": "web"}])
        self.assertEqual(res.text, "灵隐寺附近有法云弄素斋")
        got = steps.progress()["steps"]
        self.assertEqual(chain(got), [("引用 2 个网页", "ok"), ("写回复", "ok")])
        self.assertEqual(got[0]["note"], "灵隐素斋推荐\nhttps://b.example/2")

    def test_deepseek_server_searches_reach_the_chain(self):
        """DeepSeek searches on its side and lists each round in message.server_tool_calls (a search with its
        queries, then the pages it opened): web_search_call items, so the chain shows them like OpenAI's; the
        next round's messages leave them out but keep the reasoning and the tool call."""
        def server(*calls):
            return [{"index": 0, "reasoning_content": "要搜一下", "calls": [
                {"id": f"srv{i}", "type": "deepseek_web_search", "kind": "deep_search", "status": st, "action": a,
                 "sources": []} for i, (a, st) in enumerate(calls)]}]
        search = {"type": "search", "queries": ["灵隐 素斋", "Lingyin vegetarian"]}
        call = {"id": "t1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
        r1 = json_response({"choices": [{"message": {"content": None, "reasoning_content": "想", "tool_calls": [call],
                                                     "server_tool_calls": server((search, "completed"))}}]})
        r2 = json_response({"choices": [{"message": {
            "content": "法云弄素斋", "annotations": [
                {"type": "url_citation", "url_citation": {"url": "https://a.example/1", "title": "灵隐素斋"}}],
            "server_tool_calls": server(({"type": "open_page", "url": "https://a.example/1"}, "completed"),
                                        ({"type": "open_page", "url": "https://b.example/2"}, "error"))}}]})
        steps = reply_steps.ReplySteps("c3")
        self.addCleanup(steps.close)
        with patch("ai.keys.get", return_value="k"), patch("httpx.post", side_effect=[r1, r2]) as post:
            ai.generate({}, "deepseek/deepseek-flash", "s", [{"role": "user", "content": "素斋"}],
                        web_search={"type": "web_search"}, tools=[{"type": "function", "name": "f"}],
                        handlers=steps.wrap({"f": lambda: {"ok": 1}}), trace=steps)
        first, second = (c.kwargs["json"] for c in post.call_args_list)
        self.assertIn({"type": "deepseek_web_search", "name": "deepseek_web_search"}, first["tools"])
        self.assertEqual([m["role"] for m in second["messages"]], ["system", "user", "assistant", "tool"])
        self.assertEqual(second["messages"][2]["reasoning_content"], "想")
        self.assertEqual(second["messages"][2]["tool_calls"][0]["id"], "t1")
        got = steps.progress()["steps"]
        self.assertEqual(chain(got), [("搜索 灵隐 素斋 / Lingyin vegetar…", "ok"), ("f", "ok"), ("打开 2 个网页", "ok"),
                                      ("引用 1 个网页", "ok"), ("写回复", "ok")])
        self.assertEqual(got[0]["note"], "灵隐 素斋 / Lingyin vegetarian")
        self.assertEqual(got[2]["note"], "1 个没打开\na.example\nb.example")

    def test_pages_opened_or_searched_in_are_not_searches(self):
        """The Responses API's own open_page / find_in_page calls are not blank 搜索 steps."""
        steps = reply_steps.ReplySteps("c4")
        self.addCleanup(steps.close)
        steps.model_done([{"type": "web_search_call", "status": "completed",
                           "action": {"type": "search", "query": "素斋"}},
                          {"type": "web_search_call", "status": "failed",
                           "action": {"type": "open_page", "url": "https://a.example/1"}},
                          {"type": "web_search_call", "status": "completed",
                           "action": {"type": "find_in_page", "url": "https://a.example/1", "pattern": "素"}}], True)
        self.assertEqual(chain(steps.steps), [("搜索 素斋", "ok"), ("打开 1 个网页", "bad"), ("写回复", "ok")])


class TestChatView(unittest.TestCase):
    def test_pending_reply_then_the_sent_rows_chain(self):
        from panel import chat_view
        steps = [{"name": "驾车路线", "tag": "高德", "kind": "map", "start": 1000.0, "state": "run"}]
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                st.add("c1", "assistant", "开车 35 分钟", at=900,
                       progress={"state": "done", "at": 905, "steps": [dict(steps[0], state="ok", end=1001.0)]})
            finally:
                st.db.close()
            live_path = os.path.join(d, "reply_live.json")
            with open(os.path.join(d, "messages.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"chat": "c1", "chat_name": "妈", "type": "text", "sender": "c1", "time": 990,
                                    "local_id": 1, "reply": "always", "text": "那附近有什么素斋"}, ensure_ascii=False) + "\n")
            with patch.object(chat_view, "DATA", d), patch.object(chat_view, "REPLY_LIVE", live_path), \
                 patch.object(chat_view, "VOICE_STT", os.path.join(d, "voice_stt.jsonl")), \
                 patch.object(chat_view, "VOICE_LIVE", os.path.join(d, "voice_stt_live.json")), \
                 patch.object(chat_view, "load_config", return_value={}), \
                 patch.object(chat_view, "_db", side_effect=lambda: sqlite3.connect(os.path.join(d, "bot.db"))), \
                 patch.object(chat_view.time, "time", return_value=1002.0):
                before = chat_view.stamp()
                with open(live_path, "w", encoding="utf-8") as f:
                    json.dump({"c1": {"since": 995.0, "at": 1000.0, "steps": steps}}, f)
                self.assertNotEqual(chat_view.stamp(), before)  # the panel reloads when a step moves
                items = chat_view.chat("c1")["items"]
                self.assertEqual(chain(items[0]["progress"]["steps"]), [("驾车路线", "ok")])
                self.assertEqual([i.get("pending", False) for i in items], [False, False, True])
                self.assertEqual(items[2]["progress"], {"state": "running", "at": 1000.0, "steps": steps})
                with patch.object(chat_view.time, "time", return_value=1000.0 + reply_steps.LIVE_KEEP + 1):
                    self.assertFalse(any(i.get("pending") for i in chat_view.chat("c1")["items"]))  # left behind

    def test_chain_draws_tags(self):
        out = run_ui_js(self, """
            const html = chainHtml({state: "done", at: 9, steps: [
              {name: "搜地点 灵隐寺", tag: "高德", kind: "map", start: 1, end: 1.6, state: "ok", note: "3 个"},
              {name: "公交路线", tag: "高德", kind: "map", start: 2, end: 2.4, state: "bad", note: "INVALID_USER_KEY"},
              {name: "写回复", start: 3, end: 7.2, state: "ok"}]});
            must(html.includes('<span class="tg map">高德</span>搜地点 灵隐寺'), html);
            must(html.includes('title="INVALID_USER_KEY"'), html);
            const pend = msgHtml({kind: "msg", time: 1, bot: true, pending: true, text: "",
              progress: {state: "running", at: Date.now() / 1000, steps: [{name: "写回复", start: Date.now() / 1000, state: "run"}]}},
              {bot_name: "小助手", periods: []});
            must(pend.includes("正在回复") && pend.includes("spin"), pend);
            console.log("ok");
        """)
        self.assertEqual(out.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
