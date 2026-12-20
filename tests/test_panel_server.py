"""The local panel server, panel/server.py (port 8766): /agent (the bot's panel)."""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from fake_http import request
from helpers import close_panel_store, isolate_keys, run_ui_js, temp_store

from panel import server
from panel.api import chats as chats_api
from panel.api import credentials, shared
from panel.api import memory as memory_api
from wxbot.core.paths import ROOT
from wxbot.core.store import Store
from wxbot.infra import runtime


class PanelPageTest(unittest.TestCase):
    def test_scripts_come_from_index_html(self):
        with open(os.path.join(server.UI, "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertEqual(len(server.SCRIPTS), html.count("<script"))  # each tag matched the pattern
        self.assertEqual(server.SCRIPTS[-1], "main.js")  # ui_js() leaves out the last one, the start-up code
        self.assertIn('<link rel="stylesheet" href="/static/style.css">', html)
        self.assertIn('href="/static/favicon.svg"', html)
        self.assertIn('rel="apple-touch-icon" href="/static/wechat-reply.png"', html)
        self.assertIn('<div id="imgViewer" class="iv-root" hidden></div>', html)
        self.assertIn('<div id="uiDialog" class="dlg-dim" hidden></div>', html)
        self.assertNotIn("<script>", html)  # no inline code left behind
        for name in server.STATIC:
            self.assertTrue(os.path.isfile(os.path.join(server.UI, name)), name)
        for name in server.SCRIPTS:  # every confirm / prompt is the glass uiConfirm / uiPrompt, never the browser's
            with open(os.path.join(server.UI, name), encoding="utf-8") as f:
                self.assertIsNone(re.search(r"\b(?:alert|confirm|prompt)\s*\(", f.read()), f"native dialog in {name}")

    def test_bubble_links_have_readable_contrast_in_light_and_dark_mode(self):
        with open(os.path.join(server.UI, "style.css"), encoding="utf-8") as f:
            css = f.read()
        light_block = re.search(r":root\s*\{([^}]*)\}", css).group(1)
        dark_block = re.search(r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{([^}]*)\}", css).group(1)
        def tokens(blk):
            return dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})\b", blk))

        light, dark = tokens(light_block), tokens(dark_block)

        def lum(hex_c):
            ch = [int(hex_c[i:i + 2], 16) / 255.0 for i in (1, 3, 5)]
            lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in ch]
            return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

        def contrast(a, b):
            la, lb = sorted((lum(a), lum(b)))
            return (lb + 0.05) / (la + 0.05)

        self.assertRegex(css, r"\.m\.right\s+\.bub\s+a\s*\{[^}]*color:\s*var\(--mine-link\)")
        for mode, t in (("light", light), ("dark", dark)):
            self.assertGreaterEqual(contrast(t["--bubble"], t["--chip-ink"]), 4.5, f"{mode} left bubble link")
            self.assertGreaterEqual(contrast(t["--mine"], t["--mine-link"]), 4.5, f"{mode} right bubble link")

    def test_debug_info_panels_have_type_colored_left_bars_and_red_failures(self):
        with open(os.path.join(server.UI, "style.css"), encoding="utf-8") as f:
            css = f.read()
        light_block = re.search(r":root\s*\{([^}]*)\}", css).group(1)
        dark_block = re.search(r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{([^}]*)\}", css).group(1)
        tokens = lambda blk: dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})\b", blk))

        def lum(hex_c):
            ch = [int(hex_c[i:i + 2], 16) / 255.0 for i in (1, 3, 5)]
            lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in ch]
            return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

        def contrast(a, b):
            la, lb = sorted((lum(a), lum(b)))
            return (lb + 0.05) / (la + 0.05)

        self.assertRegex(css, r":is\(\.brief,\s*\.stt,\s*\.dec\)\s*\{[^}]*border-left:\s*3px\s+solid\s+var\(--bar-color,\s*var\(--accent\)\)")
        self.assertRegex(css, r"\.stt\s*\{[^}]*--bar-color:\s*var\(--bar-stt\)")
        self.assertRegex(css, r"\.dec\s*\{[^}]*--bar-color:\s*var\(--bar-dec\)")
        self.assertRegex(css, r":is\(\.brief,\s*\.stt,\s*\.dec\)\.bad\s*\{[^}]*--bar-color:\s*var\(--warn\)")
        self.assertRegex(css, r"\.brief\.why\s*\{[^}]*--bar-color:\s*var\(--muted\)")
        for mode, t in (("light", tokens(light_block)), ("dark", tokens(dark_block))):
            bars = [t["--accent"], t["--bar-stt"], t["--bar-dec"], t["--warn"]]
            self.assertEqual(len(set(bars)), 4, f"{mode} bar tokens must be distinct")
            for tok in ("--accent", "--bar-stt", "--bar-dec", "--warn"):
                self.assertGreaterEqual(contrast(t["--panel"], t[tok]), 3.0, f"{mode} {tok} vs --panel")

        run_ui_js(self, """
const c = { is_group: true, bot_name: "小助", on: true, periods: [], threshold: 0.75, voice_threshold: 0.94, fact_thresholds: {} };
const v = x => msgHtml({ kind: "msg", sender: "甲", time: 100, type: "voice", key: "1.wav", seconds: 3, ...x }, c);
must(v({ mandarin: "你好" }).includes('<div class="stt">'), "transcribed voice uses default stt bar");
must(v({ mandarin: "你好", stt_meta: { error: "未能判断语言，按方言转写" } }).includes('<div class="stt">'), "fallback transcript is not marked bad");
must(v({}).includes('<div class="stt">'), "untranscribed voice uses default stt bar");
must(v({ stt_error: "timeout" }).includes('<div class="stt bad">'), "stt_error turns stt bar red");
must(v({ stt_chain: { state: "failed", steps: [] } }).includes('<div class="stt bad">'), "failed stt_chain turns stt bar red");
must(v({ stt_meta: { error: "503" } }).includes('<div class="stt bad">'), "meta error without transcript turns stt bar red");
must(v({ mandarin: "你好", stt_error: "language unsure" }).includes('<div class="stt">'), "transcript with a service warning is not marked bad");
must(v({ stt_chain: { state: "running", at: 1, steps: [] } }).includes('<div class="stt bad">'), "chain the bot left behind turns stt bar red");
must(v({ stt_chain: { state: "running", at: Date.now() / 1000, steps: [] } }).includes('<div class="stt">'), "chain still running uses default stt bar");
must(v({ mandarin: "小助你好", named: true }).includes('<div class="dec">'), "named voice reply uses dec bar");

const dc = { to: "none", kind: "chat", conf: { to: 0.61, kind: 0.99 }, facts: { hot_topic: 0, opening: 0 },
  need: ["hot_topic", "opening"], rule: "topic", p: 0, th: 0.8, reply: false, reason: "no" };
must(msgHtml({ kind: "msg", sender: "甲", time: 100, type: "text", text: "哈", decision: dc }, c).includes('<div class="dec" '), "decision card uses dec bar");
const failed = msgHtml({ kind: "msg", sender: "甲", time: 100, type: "text", text: "哈", decision: { error: "TimeoutError: slow", n: 2, at: "x" } }, c);
must(failed.includes('<div class="dec bad" ') && failed.includes("判断失败") && failed.includes("TimeoutError: slow") && failed.includes("合判 2 条"), "failed judge shows a red card with its error");
""")

    def test_chat_view_keeps_a_failed_judge_as_an_error_decision(self):
        from panel import chat_view
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "group_decisions.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"at": "2026-12-13 10:00:00", "chat": "g@chatroom", "ids": [1, 2], "new": ["a", "b"],
                                    "verdict": None, "skipped": None, "error": "TimeoutError: slow"}) + "\n")
            with patch.object(chat_view, "DATA", d):
                got = chat_view._decisions("g@chatroom", [])
        self.assertEqual(got, {2: {"error": "TimeoutError: slow", "n": 2, "at": "2026-12-13 10:00:00"}})

    def test_chat_view_caches_jsonl_files_and_invalidates_on_update(self):
        from panel import chat_view
        with tempfile.TemporaryDirectory() as d:
            msgs_p = os.path.join(d, "messages.jsonl")
            stt_p = os.path.join(d, "voice_stt.jsonl")
            dec_p = os.path.join(d, "group_decisions.jsonl")
            with open(msgs_p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"chat": "g@chatroom", "chat_name": "测试群", "is_group": True, "type": "voice",
                                    "sender": "u1", "sender_name": "张三", "time": 1000, "local_id": 1,
                                    "reply": "mention", "voice_path": "/tmp/v1.wav", "voice_ms": 2000},
                                   ensure_ascii=False) + "\n")
                f.write(json.dumps({"chat": "g@chatroom", "chat_name": "测试群", "is_group": True, "type": "text",
                                    "sender": "u1", "sender_name": "张三", "time": 1005, "local_id": 2,
                                    "reply": "mention", "text": "大家好"}, ensure_ascii=False) + "\n")
            with open(stt_p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"chat": "g@chatroom", "key": "v1.wav", "text": "第一版转写"},
                                   ensure_ascii=False) + "\n")
            with open(dec_p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"at": "2026-12-13 10:00:00", "chat": "g@chatroom", "ids": [2],
                                    "verdict": {"to": "none", "kind": "chat", "reply": False, "reason": "v1"}},
                                   ensure_ascii=False) + "\n")

            with patch.object(chat_view, "DATA", d), \
                 patch.object(chat_view, "VOICE_STT", stt_p), \
                 patch.object(chat_view, "VOICE_LIVE", os.path.join(d, "voice_stt_live.json")), \
                 patch.object(chat_view, "REPLY_LIVE", os.path.join(d, "reply_live.json")), \
                 patch.object(chat_view, "DEEP_ANALYSIS_LIVE", os.path.join(d, "deep_analysis_live.json")), \
                 patch.object(chat_view, "load_config", return_value={"group": {"names": ["小助"]}}), \
                 patch.object(chat_view, "_jsonl", wraps=chat_view._jsonl) as spy:
                first = chat_view.chat("g@chatroom")
                self.assertEqual([c.args[0] for c in spy.call_args_list], [msgs_p, stt_p, dec_p])
                self.assertEqual(first["items"][0]["mandarin"], "第一版转写")
                self.assertEqual(first["items"][1]["decision"]["reason"], "v1")

                # Shallow copy: mutating caller's list does not corrupt the cache
                copied = chat_view._cached_jsonl(stt_p)
                copied.clear()
                self.assertEqual(len(chat_view._cached_jsonl(stt_p)), 1)

                # Second read hits cache for all three JSONL files
                spy.reset_mock()
                second = chat_view.chat("g@chatroom")
                self.assertEqual(spy.call_count, 0)
                self.assertEqual(second["items"][0]["mandarin"], "第一版转写")

                # Appending to voice_stt.jsonl invalidates only voice_stt.jsonl
                with open(stt_p, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"chat": "g@chatroom", "key": "v1.wav", "text": "第二版转写更新"},
                                       ensure_ascii=False) + "\n")
                spy.reset_mock()
                third = chat_view.chat("g@chatroom")
                self.assertEqual([c.args[0] for c in spy.call_args_list], [stt_p])
                self.assertEqual(third["items"][0]["mandarin"], "第二版转写更新")

                # Appending to group_decisions.jsonl invalidates only group_decisions.jsonl
                with open(dec_p, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"at": "2026-12-13 10:01:00", "chat": "g@chatroom", "ids": [2],
                                        "verdict": {"to": "bot", "kind": "question", "reply": True, "reason": "v2"}},
                                       ensure_ascii=False) + "\n")
                spy.reset_mock()
                fourth = chat_view.chat("g@chatroom")
                self.assertEqual([c.args[0] for c in spy.call_args_list], [dec_p])
                self.assertEqual(fourth["items"][1]["decision"]["reason"], "v2")

                # Atomic replacement with identical size and mtime_ns still invalidates via inode
                st_before = os.stat(dec_p)
                tmp_p = dec_p + ".tmp"
                with open(dec_p, encoding="utf-8") as f:
                    content = f.read().replace('"v2"', '"v3"')
                with open(tmp_p, "w", encoding="utf-8") as f:
                    f.write(content)
                os.utime(tmp_p, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
                os.replace(tmp_p, dec_p)
                spy.reset_mock()
                fifth = chat_view.chat("g@chatroom")
                self.assertEqual([c.args[0] for c in spy.call_args_list], [dec_p])
                self.assertEqual(fifth["items"][1]["decision"]["reason"], "v3")

                # Removing a file returns [] and evicts its cache entry
                os.unlink(stt_p)
                self.assertEqual(chat_view._cached_jsonl(stt_p), [])
                self.assertNotIn(stt_p, chat_view._JSONL_CACHE)

    def test_chat_view_stamp_tracks_db_writes_replaces_and_config_mtime(self):
        from panel import chat_view
        self.addCleanup(chat_view.close_stamp_db)
        chat_view.close_stamp_db()
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as cfg_dir:
            db_path = os.path.join(d, "bot.db")
            base_cfg = os.path.join(cfg_dir, "config.toml")
            local_cfg = os.path.join(cfg_dir, "config.local.toml")
            with patch.object(chat_view, "DATA", d), \
                 patch.object(chat_view, "ROOT", cfg_dir), \
                 patch.object(chat_view, "VOICE_STT", os.path.join(d, "voice_stt.jsonl")), \
                 patch.object(chat_view, "VOICE_LIVE", os.path.join(d, "voice_stt_live.json")), \
                 patch.object(chat_view, "REPLY_LIVE", os.path.join(d, "reply_live.json")), \
                 patch.object(chat_view, "DEEP_ANALYSIS_LIVE", os.path.join(d, "deep_analysis_live.json")), \
                 patch.object(chat_view, "RED_PACKET_LIVE", os.path.join(d, "red_packet_live")):
                # 1) Missing bot.db yields "-" and stays stable across calls
                s_missing = chat_view.stamp()
                self.assertTrue(s_missing.endswith("|-"), s_missing)
                self.assertIsNone(chat_view._STAMP_DB)
                self.assertEqual(chat_view.stamp(), s_missing)

                # 2) Creating bot.db connects read-only and moves stamp; repeated calls without writes stay stable
                st = Store(db_path)
                try:
                    s0 = chat_view.stamp()
                    self.assertNotEqual(s0, s_missing)
                    self.assertFalse(s0.endswith("|-"), s0)
                    con1 = chat_view._STAMP_DB
                    self.assertIsNotNone(con1)
                    self.assertFalse(con1.in_transaction)
                    self.assertEqual(chat_view.stamp(), s0)
                    self.assertIs(chat_view._STAMP_DB, con1)

                    # 3) Commits from another connection (add, append_text, replace_text, switches) immediately move stamp
                    mid = st.add("g@chatroom", "user", "hello", at=1000, local_id=1)
                    s1 = chat_view.stamp()
                    self.assertNotEqual(s1, s0)
                    self.assertIs(chat_view._STAMP_DB, con1)
                    self.assertEqual(chat_view.stamp(), s1)

                    st.append_text(mid, "\n简介：测试链接")
                    s2 = chat_view.stamp()
                    self.assertNotEqual(s2, s1)
                    self.assertIs(chat_view._STAMP_DB, con1)
                    self.assertEqual(chat_view.stamp(), s2)

                    st.replace_text(mid, "[表情包] 开心")
                    s3 = chat_view.stamp()
                    self.assertNotEqual(s3, s2)
                    self.assertIs(chat_view._STAMP_DB, con1)
                    self.assertEqual(chat_view.stamp(), s3)

                    st.set_enabled("g@chatroom", True, at=1010)
                    s4 = chat_view.stamp()
                    self.assertNotEqual(s4, s3)
                    self.assertIs(chat_view._STAMP_DB, con1)
                    self.assertEqual(chat_view.stamp(), s4)

                    # Read-only connection holds no open transaction and never blocks WAL checkpoint
                    self.assertFalse(con1.in_transaction)
                    ckpt = st.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    self.assertEqual(ckpt[0], 0, f"WAL checkpoint blocked: {ckpt}")
                    s_after_ckpt = chat_view.stamp()

                    # Concurrent polls across threads (ThreadingHTTPServer) share the locked connection safely
                    results, errs = [], []

                    def poll_worker():
                        try:
                            for _ in range(5):
                                results.append(chat_view.stamp())
                        except BaseException as e:
                            errs.append(e)

                    threads = [threading.Thread(target=poll_worker) for _ in range(6)]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=5.0)
                    self.assertEqual(errs, [])
                    self.assertEqual(set(results), {s_after_ckpt})
                    self.assertIs(chat_view._STAMP_DB, con1)
                finally:
                    st.db.close()

                # 4) Deleting bot.db closes the old handle and returns "-"; recreating reconnects and tracks writes
                for suf in ("", "-wal", "-shm"):
                    if os.path.exists(db_path + suf):
                        os.unlink(db_path + suf)
                s_gone = chat_view.stamp()
                self.assertTrue(s_gone.endswith("|-"), s_gone)
                self.assertIsNone(chat_view._STAMP_DB)
                self.assertNotEqual(s_gone, s4)

                st2 = Store(db_path)
                try:
                    s_reborn = chat_view.stamp()
                    self.assertNotEqual(s_reborn, s_gone)
                    con2 = chat_view._STAMP_DB
                    self.assertIsNotNone(con2)
                    self.assertIsNot(con2, con1)

                    st2.add("g@chatroom", "assistant", "reconnected", at=1020)
                    s_reborn_write = chat_view.stamp()
                    self.assertNotEqual(s_reborn_write, s_reborn)
                finally:
                    st2.db.close()

                # 5) Atomic replacement with a new inode reconnects and moves stamp even when data_version resets
                tmp_db = os.path.join(d, "replacement.db")
                st_tmp = Store(tmp_db)
                try:
                    st_tmp.add("g@chatroom", "user", "fresh db", at=1030)
                finally:
                    st_tmp.db.close()
                for suf in ("-wal", "-shm"):
                    if os.path.exists(db_path + suf):
                        os.unlink(db_path + suf)
                os.replace(tmp_db, db_path)

                s_replaced = chat_view.stamp()
                self.assertNotEqual(s_replaced, s_reborn_write)
                con3 = chat_view._STAMP_DB
                self.assertIsNotNone(con3)
                self.assertIsNot(con3, con2)

                st3 = Store(db_path)
                try:
                    st3.set_enabled("g@chatroom", False, at=1040)
                    s_after_replace_write = chat_view.stamp()
                    self.assertNotEqual(s_after_replace_write, s_replaced)
                    self.assertIs(chat_view._STAMP_DB, con3)
                finally:
                    st3.db.close()

                # 6) Config file creation & mtime changes (in isolated temp dir) move stamp
                with open(base_cfg, "w", encoding="utf-8") as f:
                    f.write("[reply]\ntyping = true\n")
                s_cfg1 = chat_view.stamp()
                self.assertNotEqual(s_cfg1, s_after_replace_write)

                st_base = os.stat(base_cfg)
                os.utime(base_cfg, ns=(st_base.st_atime_ns, st_base.st_mtime_ns + 1_000_000))
                s_cfg2 = chat_view.stamp()
                self.assertNotEqual(s_cfg2, s_cfg1)

                with open(local_cfg, "w", encoding="utf-8") as f:
                    f.write("[group]\nnames = [\"小助\"]\n")
                s_cfg3 = chat_view.stamp()
                self.assertNotEqual(s_cfg3, s_cfg2)

                st_loc = os.stat(local_cfg)
                os.utime(local_cfg, ns=(st_loc.st_atime_ns, st_loc.st_mtime_ns + 1_000_000))
                s_cfg4 = chat_view.stamp()
                self.assertNotEqual(s_cfg4, s_cfg3)
                self.assertEqual(chat_view.stamp(), s_cfg4)

                # 6b) Late-downloaded files in data/media/ move stamp so videos show within 1s
                media_dir = os.path.join(d, "media")
                os.makedirs(media_dir, exist_ok=True)
                s_media0 = chat_view.stamp()
                self.assertNotEqual(s_media0, s_cfg4)
                with open(os.path.join(media_dir, "late.mp4"), "wb") as f:
                    f.write(b"mp4")
                st_m = os.stat(media_dir)
                os.utime(media_dir, ns=(st_m.st_atime_ns, st_m.st_mtime_ns + 1_000_000))
                s_media1 = chat_view.stamp()
                self.assertNotEqual(s_media1, s_media0)

                # 7) Corrupt DB degrades to "-" cleanly without leaking a connection
                for suf in ("", "-wal", "-shm"):
                    if os.path.exists(db_path + suf):
                        os.unlink(db_path + suf)
                with open(db_path, "wb") as f:
                    f.write(b"not a valid sqlite database")
                s_corrupt = chat_view.stamp()
                self.assertTrue(s_corrupt.endswith("|-"), s_corrupt)
                self.assertIsNone(chat_view._STAMP_DB)

                # 8) close_stamp_db() is idempotent
                chat_view.close_stamp_db()
                self.assertIsNone(chat_view._STAMP_DB)

    def test_main_js_timers_drop_10s_chat_poll_and_add_60s_fallback(self):
        with open(os.path.join(server.UI, "main.js"), encoding="utf-8") as f:
            main_js = f.read()
        script = f"""
const intervals = [];
const stubBody = {{ addEventListener() {{}} }};
const summaryEl = {{ textContent: "old" }};
let pticks = [];
document.body = {{ classList: {{ toggle() {{}} }} }};
document.hidden = false;
document.querySelector = sel => sel === "#body" ? stubBody : sel === "#overviewSummary" ? summaryEl : null;
document.querySelectorAll = sel => sel === ".ptick" ? pticks : [];
global.CSS = {{ supports: () => false }};
global.MutationObserver = class {{ observe() {{}} }};
window.addEventListener = () => {{}};
global.setInterval = (fn, ms) => {{ intervals.push({{ fn, ms }}); return intervals.length; }};
loadChats = () => {{}};

{main_js}

(async () => {{
  must(intervals.map(t => t.ms).join(",") === "10000,60000,1000,1000",
    "expected 10s, 60s, 1s, 1s timers, got: " + intervals.map(t => t.ms).join(","));
  const [t10, t60, tStamp, tPtick] = intervals;

  // 1) 10s timer refreshes sidebar, login, and overview summary without calling pollChatLog()
  const calls = [];
  loadRecent = async () => {{ calls.push("loadRecent"); }};
  refreshWxLogin = () => {{ calls.push("refreshWxLogin"); }};
  renderSidebar = () => {{ calls.push("renderSidebar"); }};
  mergedChats = () => [];
  overviewChatSummary = () => "new";
  renderOverview = () => {{ calls.push("renderOverview"); }};
  pollChatLog = () => {{ calls.push("pollChatLog"); }};

  await t10.fn();
  must(calls.join(",") === "loadRecent,refreshWxLogin,renderSidebar,renderOverview",
    "10s timer must keep sidebar/login/overview and exclude pollChatLog, got: " + calls.join(","));

  // 2) 60s fallback timer calls only pollChatLog() when visible, skips when hidden
  calls.length = 0;
  t60.fn();
  must(calls.join(",") === "pollChatLog", "60s fallback timer must only call pollChatLog, got: " + calls.join(","));
  calls.length = 0;
  document.hidden = true;
  t60.fn();
  must(calls.length === 0, "60s fallback timer must skip hidden tabs, got: " + calls.join(","));
  document.hidden = false;

  // 3) 1s stampPoll polls /api/chat/stamp and triggers pollChatLog() only when the stamp moves
  calls.length = 0;
  state.view = "chat";
  state.tab = "chat";
  state.sel = "g@chatroom";
  document.hidden = false;
  const stamps = ["s1", "s1", "s2"];
  const apiUrls = [];
  api = async url => {{ apiUrls.push(url); return {{ stamp: stamps.shift() }}; }};

  await tStamp.fn();  // baseline stamp recorded, no poll yet
  must(apiUrls.length === 1 && apiUrls[0] === "/api/chat/stamp" && calls.length === 0, "initial stamp poll");
  await tStamp.fn();  // unchanged stamp, no poll
  must(apiUrls.length === 2 && calls.length === 0, "unchanged stamp skips pollChatLog");
  await tStamp.fn();  // stamp moved -> triggers pollChatLog
  must(apiUrls.length === 3 && calls.join(",") === "pollChatLog", "changed stamp triggers pollChatLog");

  // an update the log missed is asked for again with the stamp unchanged
  calls.length = 0;
  stamps.push("s2", "s2");
  let due = true;
  chatLogDue = () => due;
  await tStamp.fn();
  must(calls.join(",") === "pollChatLog", "a missed update is polled again");
  due = false;
  await tStamp.fn();
  must(calls.length === 1, "and no more once it is drawn");

  // hidden document skips stamp poll
  document.hidden = true;
  await tStamp.fn();
  must(apiUrls.length === 5, "hidden document skips stamp poll");

  // 4) 1s .ptick timer updates running step durations
  pticks = [{{ dataset: {{ t0: String(Date.now() / 1000 - 5) }}, textContent: "" }}];
  tPtick.fn();
  must(pticks[0].textContent.length > 0 && /\\d/.test(pticks[0].textContent), "ptick updated: " + pticks[0].textContent);
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
        run_ui_js(self, script)

    def test_update_missed_by_a_playing_video_or_a_failed_load_is_drawn_later(self):
        run_ui_js(self, r"""
(async () => {
  let now = 1000, fail = false, drawn = 0;
  Object.defineProperty(globalThis, "performance", { value: { now: () => now }, configurable: true });
  const video = { paused: true, ended: false };
  const log = { scrollTop: 0, scrollHeight: 0, clientHeight: 0, querySelectorAll: s => s === "video" ? [video] : [] };
  document.querySelector = s => s === "#log" ? log : null;
  toast = () => {};
  updateChatRows = () => { drawn++; return false; };
  syncChatStatus = renderChatStatusInfo = markChatSeen = syncChatJumpBtn = () => {};
  api = async () => { if (fail) throw new Error("down"); return { chat: "c", items: [], periods: [] }; };
  Object.assign(state, { view: "chat", tab: "chat", sel: "c" });

  await loadChatLog(false);
  must(drawn === 1 && !chatLogDue(), "an ordinary load leaves nothing due");

  // a background refresh never redraws under a playing video, and is due as soon as it stops
  video.paused = false;
  await loadChatLog(false);
  must(drawn === 1 && !chatLogDue(), "not redrawn, and not due, while the video plays");
  video.paused = true;
  must(chatLogDue(), "due once paused");
  video.paused = false; video.ended = true;
  must(chatLogDue(), "due once ended");
  await loadChatLog(false);
  must(drawn === 2 && !chatLogDue(), "drawn, nothing due");

  // a failed load is tried again, but not at once (each failure shows a toast)
  fail = true;
  await loadChatLog(false);
  must(!chatLogDue(), "not retried at once");
  now += CHAT_RETRY_MS;
  must(chatLogDue(), "retried later");
  fail = false;
  await loadChatLog(false);
  must(drawn === 3 && !chatLogDue(), "drawn after the retry");

  // an older load failing after a newer one landed has missed nothing
  let reject;
  api = () => new Promise((_, no) => { reject = no; });
  const older = loadChatLog(false);
  api = async () => ({ chat: "c", items: [], periods: [] });
  await loadChatLog(false);
  reject(new Error("late"));
  await older;
  now += CHAT_RETRY_MS;
  must(!chatLogDue(), "a newer load already landed");
})().catch(e => { console.error(e); process.exit(1); });
""")

    def test_chat_view_and_ui_render_quoted_messages(self):
        from panel import chat_view
        with tempfile.TemporaryDirectory() as d:
            rows = [
                {"chat": "g@chatroom", "chat_name": "家庭群", "is_group": True, "type": "text",
                 "sender": "wxid_u1", "sender_name": "张三", "time": 1000, "local_id": 1,
                 "reply": "mention", "text": "周末弹琴又画画"},
                {"chat": "g@chatroom", "chat_name": "家庭群", "is_group": True, "type": "app", "app_type": 57,
                 "sender": "wxid_u2", "sender_name": "李四", "time": 1005, "local_id": 2, "reply": "mention",
                 "text": "可以说是个多才多艺", "quotes_me": False,
                 "quote": {"sender": "王芳（小姨）", "text": "周末弹琴又画画", "sender_id": "wxid_aunt"}},
                {"chat": "g@chatroom", "chat_name": "家庭群", "is_group": True, "type": "app", "app_type": 57,
                 "sender": "wxid_u2", "sender_name": "李四", "time": 1010, "local_id": 3, "reply": "mention",
                 "text": "赞同", "quotes_me": False,
                 "quote": {"sender": "wxid_u1", "text": "周末弹琴又画画", "sender_id": "wxid_u1"}},
                {"chat": "g@chatroom", "chat_name": "家庭群", "is_group": True, "type": "app", "app_type": 57,
                 "sender": "wxid_u2", "sender_name": "李四", "time": 1015, "local_id": 4, "reply": "mention",
                 "text": "", "quotes_me": True,
                 "quote": {"sender": "", "text": "", "sender_id": "wxid_bot"}},
                # the bot's WeChat nickname from the transport: still labelled with the bot's name
                {"chat": "g@chatroom", "chat_name": "家庭群", "is_group": True, "type": "app", "app_type": 57,
                 "sender": "wxid_u2", "sender_name": "李四", "time": 1020, "local_id": 5, "reply": "mention",
                 "text": "收到", "quotes_me": True,
                 "quote": {"sender": "小助手的微信昵称", "text": "明天见", "sender_id": "wxid_bot"}},
                # the local transport's bare displayname: the member's sender name from the log wins
                {"chat": "g@chatroom", "chat_name": "家庭群", "is_group": True, "type": "app", "app_type": 57,
                 "sender": "wxid_u2", "sender_name": "李四", "time": 1025, "local_id": 6, "reply": "mention",
                 "text": "对", "quotes_me": False,
                 "quote": {"sender": "三三", "text": "周末弹琴又画画", "sender_id": "wxid_u1"}},
                # an unknown member named only by id: no bare wxid shown
                {"chat": "g@chatroom", "chat_name": "家庭群", "is_group": True, "type": "app", "app_type": 57,
                 "sender": "wxid_u2", "sender_name": "李四", "time": 1030, "local_id": 7, "reply": "mention",
                 "text": "嗯", "quotes_me": False,
                 "quote": {"sender": "wxid_gone", "text": "旧消息", "sender_id": "wxid_gone"}},
                # a photo that answers the bot: no call for it, but it is still the bot that is quoted
                {"chat": "g@chatroom", "chat_name": "家庭群", "is_group": True, "type": "image",
                 "sender": "wxid_u2", "sender_name": "李四", "time": 1035, "local_id": 8, "reply": "mention",
                 "quote": {"sender": "小助手的微信昵称", "text": "明天见", "sender_id": "wxid_bot", "from_bot": True}},
                # what it answers was still in the chat's queue when the log was written: the bot's row has it
                {"chat": "g@chatroom", "chat_name": "家庭群", "is_group": True, "type": "image",
                 "sender": "wxid_u2", "sender_name": "李四", "time": 1040, "local_id": 9, "reply": "mention",
                 "quote": {"sender": "张三", "text": "[消息]", "sender_id": "wxid_u1", "server_id": "77"}},
            ]
            st = Store(os.path.join(d, "bot.db"))
            st.add("g@chatroom", "user", "李四：[图片]", at=1040, local_id=9, type="image", quoted="晚上吃啥")
            st.db.close()
            with open(os.path.join(d, "messages.jsonl"), "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            with open(os.path.join(d, "group_decisions.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "at": "2026-12-13 18:25:00", "chat": "g@chatroom", "ids": [0, 1, 2], "new": ["a", "b", "c"],
                    "verdict": {"to": "member", "kind": "chat", "conf": {"to": 0.49, "kind": 0.92},
                                "facts": {"can_comment": 0.74, "life_chat": 0.98}, "need": [], "rule": None,
                                "reply": False, "reason": "在跟某个群成员说话"},
                    "skipped": "judge: no",
                }, ensure_ascii=False) + "\n")
            with patch.object(chat_view, "DATA", d), \
                 patch.object(chat_view, "VOICE_STT", os.path.join(d, "voice_stt.jsonl")), \
                 patch.object(chat_view, "VOICE_LIVE", os.path.join(d, "voice_stt_live.json")), \
                 patch.object(chat_view, "REPLY_LIVE", os.path.join(d, "reply_live.json")), \
                 patch.object(chat_view, "load_config", return_value={"group": {"names": ["小助"]}}):
                got = chat_view.chat("g@chatroom")
        msgs = [i for i in got["items"] if i["kind"] == "msg"]
        self.assertEqual(msgs[1]["text"], "可以说是个多才多艺")
        self.assertEqual(msgs[1]["quote"], {"sender": "王芳（小姨）", "text": "周末弹琴又画画"})
        self.assertEqual(msgs[1]["decision"]["n"], 3)
        self.assertEqual(msgs[2]["quote"], {"sender": "张三", "text": "周末弹琴又画画"})
        self.assertEqual(msgs[3]["text"], "[引用]")
        self.assertEqual(msgs[3]["quote"], {"sender": "小助", "text": "[消息]"})
        self.assertEqual(msgs[4]["quote"], {"sender": "小助", "text": "明天见"})
        self.assertEqual(msgs[5]["quote"], {"sender": "张三", "text": "周末弹琴又画画"})
        self.assertEqual(msgs[6]["quote"], {"sender": "", "text": "旧消息"})
        self.assertEqual(msgs[7]["quote"], {"sender": "小助", "text": "明天见"})
        self.assertEqual(msgs[8]["quote"], {"sender": "张三", "text": "晚上吃啥"})
        self.assertFalse(any("quotes_me" in i for i in msgs))

        run_ui_js(self, r"""
const chat = {
  chat: "g@chatroom", name: "家庭群", is_group: true, bot_name: "小助", on: true, periods: [],
  threshold: 0.75, voice_threshold: 0.94, fact_thresholds: {},
  items: [
    { kind: "msg", type: "text", time: 100, sender: "张三", text: "前一条" },
    { kind: "msg", type: "app", time: 105, sender: "李四", text: "可以说是个多才多艺",
      quote: { sender: "王芳（小姨）", text: "弹琴 <script> & https://example.com/a" },
      decision: { to: "member", kind: "chat", conf: { to: 0.49, kind: 0.92 },
                  facts: { can_comment: 0.74 }, need: [], reply: false, reason: "闲聊", n: 3 } },
  ],
};
const html = msgHtml(chat.items[1], chat, chat.items[0], { itemIdx: 1 });
const bubAt = html.indexOf('<div class="bub">可以说是个多才多艺</div>');
const quoteAt = html.indexOf('<div class="quote"');
const decAt = html.indexOf('<div class="dec"');
must(bubAt >= 0 && quoteAt > bubAt && decAt > quoteAt, "quote sits between bubble and decision card");
must(html.includes('<span class="q-who">王芳（小姨）：</span>'), "quoted sender rendered");
must(html.includes("&lt;script&gt;") && html.includes('href="https://example.com/a"'), "escaped HTML and clickable link in quote");

state.view = "chat"; state.tab = "chat"; state.sel = chat.chat; cv.data = chat;
setChatSearch("小姨 example");
must(cv.search.hits.length === 1 && cv.search.hits[0].itemIdx === 1, "search matches quoted sender and quoted text");
must(msgTypeTag(chat.items[1]) === "引用", "quote type tag in search popover");
const pic = { kind: "msg", type: "image", image: "a.png", time: 106, sender: "李四", quote: { sender: "张三", text: "前一条" } };
must(msgHtml(pic, chat).includes('<div class="quote" title="张三：前一条">') && msgTypeTag(pic) === "图片", "a photo sent as a reply");
const stk = msgHtml({ kind: "msg", type: "emoji", emoji_img: "e.gif", emoji_desc: "摸摸头", time: 106, sender: "李四",
                      quote: { sender: "张三", text: "加班" } }, chat);
must(stk.indexOf('class="quote"') > 0 && stk.indexOf('class="quote"') < stk.indexOf("<b>表情</b>"), "a sticker's quote sits above its description");
const own = { kind: "msg", type: "text", bot: true, time: 107, text: "七点", quote: { sender: "张三", text: "几点" } };
must(msgHtml(own, chat).includes('<div class="quote" title="张三：几点">'), "the bot's quote reply");
const hi = msgHtml(chat.items[1], chat, chat.items[0], { terms: cv.search.terms, itemIdx: 1 });
must(hi.includes('王芳（<mark class="cv-hl">小姨</mark>）') && hi.includes('href="https://example.com/a"'),
  "highlights inside quote without breaking href");
""")

    def test_overview_uses_same_chat_switches_as_sidebar(self):
        run_ui_js(self, """
state.config = { bot_running: true, bot_synced: true, sender: { status: "ready" } };
const emptyTodo = () => setupTodo().some(t => t.title.includes("还没有开启任何会话"));
must(!emptyTodo() && !overviewHtml().includes("一切就绪"), "loading is neither empty nor ready");
state.chatsLoaded = true;
must(emptyTodo(), "missing empty state");
state.chats = [{chat: "a", on: false}, {chat: "b", on: true}, {chat: "c", on: true}];
state.recent = [{chat: "a", on: true, is_group: true}, {chat: "b", on: false}];
must(overviewHtml().includes("已开启 2 个会话 · 1 个群聊 · 1 个单聊"), "recent switches and saved chats");
state.recent = state.chats.map(c => ({chat: c.chat, on: false}));
must(emptyTodo() && !overviewHtml().includes("一切就绪"), "disabled chats shown as ready");
""")

    def test_overview_mascot_only_plays_on_request(self):
        run_ui_js(self, """
const html = mascotHtml();
must(html.includes("wechat-robot.webp") && !html.includes("wechat-jump.webp"), "initially a still");
let downloads = 0, urls = 0;
const revoked = [];
global.fetch = async url => { downloads++; must(url === "/static/wechat-jump.webp", url); return {ok: true, blob: async () => "webp"}; };
URL.createObjectURL = () => `blob:jump-${++urls}`;
URL.revokeObjectURL = url => revoked.push(url);
const settle = () => new Promise(r => setTimeout(r));
const image = {dataset: {pose: "idle"}, parentElement: {setAttribute() {}}};
const menu = {querySelector: () => ({})};
const control = {closest: () => ({querySelector: s => s === "img" ? image : menu})};
(async () => {
  showMascot(control);
  await settle();
  must(image.src === "blob:jump-1" && downloads === 1, "play the downloaded animation");
  showMascot(control);
  await settle();
  must(image.src === "blob:jump-2" && downloads === 1, "replay restarts without downloading again");
  must(revoked.join() === "blob:jump-1", "release the replaced URL");
  showMascot(control, "still");
  await settle();
  must(image.src === "/static/wechat-robot.webp" && revoked.join() === "blob:jump-1,blob:jump-2", "restore illustration");
  showMascot(control);
  showMascot(control, "still");
  await settle();
  must(image.src === "/static/wechat-robot.webp" && revoked.includes("blob:jump-3"), "a late download loses to a later click");
  jumpFile = null;
  global.fetch = async () => ({ok: false, status: 404});
  showMascot(control);
  await settle();
  must(image.src === "/static/wechat-robot.webp" && image.dataset.pose === "idle", "a failed download stays still");
  window.matchMedia = () => ({matches: true});
  showMascot(control);
  await settle();
  must(image.src === "/static/wechat-reply.png", "reduced motion shows the logo");
  jumpFile = null;
  global.fetch = async () => ({ok: true, blob: async () => "webp"});
  showMascot(control, "jump");
  await settle();
  must(image.src.startsWith("blob:"), "explicit playback from the menu");
})().catch(e => { console.error(e); process.exit(1); });
""")

    def test_chat_contact_avatars(self):
        run_ui_js(self, """
must(chatInitials("何知远") === "何", "Chinese name");
must(chatInitials("  chris Wong（同事）") === "CW", "first and last initials");
must(chatInitials("xiangs") === "X", "one name");
must(chatInitials("🌸 𠮷田") === "𠮷", "full Unicode character");
must(!chatInitials("🌸") && !chatInitials("wxid_abc123"), "unknown name or raw ID");
const item = {sender:"wxid_abc123"};
must(chatAvatar(item, {is_group:true, name:"读书会"}).includes("<svg"), "group member silhouette");
must(chatAvatar(item, {is_group:false, name:"Jalin Ho"}).includes(">JH<"), "direct chat name");
must(chatAvatar({bot:true}, {}).includes("chat-avatar bot"), "bot icon");
must(chatAvatar({self:true}, {}).includes(">我<"), "manual sender");
""")

    def test_chat_groups_names_and_avatars(self):
        run_ui_js(self, """
const group = {is_group:true, on:true, periods:[]};
const first = {kind:"msg", type:"text", time:100, text:"hello", sender:"<Chris>"};
const next = {...first, time:120, text:"again"};
const html = msgHtml(first, group);
must(html.includes("&lt;Chris&gt;") && html.includes(">C</span>"), "escaped name and uppercase initial");
const second = msgHtml(next, group, first);
must(!second.includes('class="who"') && !second.includes('chat-avatar'), "one name and avatar per run");
for (const prev of [{...first, sender:"Anna"}, {...first, kind:"switch"}, {...first, bot:true}]) {
  const row = msgHtml(next, group, prev);
  must(row.includes('class="who"') && row.includes('chat-avatar'), "distinct sender or switch");
}
must(msgHtml({...next, time:401}, group, first).includes('chat-avatar'), "avatar after a timestamp");
must(msgHtml({...next, self:true}, group, first).includes("本账号（手动）"), "manual message");
""")

    def test_chat_poll_keeps_unchanged_rows_mounted(self):
        run_ui_js(self, """
const changes = [];
const node = label => ({
  remove() { changes.push("remove " + label); },
  insertAdjacentHTML(where, html) { changes.push([label, where, html]); },
});
const log = {children: [], insertAdjacentHTML(where, html) { changes.push(["end", where, html]); }};
const first = {kind:"msg", type:"text", sender:"A", time:100, text:"one"};
const chat = {is_group:true, periods:[], on:true, items:[first, {...first, time:101, text:"two"}]};
updateChatRows(log, chat);
log.children = ["time", "one", "two"].map(node);
must(!updateChatRows(log, chat) && !changes.length, "identical poll leaves the log alone");
chat.items.push({...first, sender:"B", time:102, text:"three"});
updateChatRows(log, chat);
must(changes.length === 1 && changes[0][1] === "beforeend" && changes[0][2].includes("three")
     && !changes[0][2].includes("two"), "append just the new row");
log.children.push(node("three"));
changes.length = 0;
chat.items[1].text = "edited";
updateChatRows(log, chat);
must(changes.length === 2 && changes[0] === "remove two" && changes[1][0] === "three"
     && changes[1][1] === "beforebegin" && changes[1][2].includes("edited"), "edit keeps both neighbours");
changes.length = 0;
chat.items.pop();
updateChatRows(log, chat);
must(changes.length === 1 && changes[0] === "remove three", "delete only the pending row");
""")

    def test_background_polls_coalesce_while_scrolling(self):
        run_ui_js(self, """
let now = 10, requests = 0;
const timers = new Map();
global.performance = { now: () => now };
global.setTimeout = (fn, delay) => { const id = {}; timers.set(id, {fn, delay}); return id; };
global.clearTimeout = id => timers.delete(id);
loadChatLog = scroll => { must(!scroll, "background refresh"); requests++; };
cv.scrollingUntil = 130;
pollChatLog();
pollChatLog();
must(!requests && timers.size === 1, "only one poll scheduled");
now = 130;
cv.scrollingUntil = 200;
timers.get(cv.deferred).fn();
must(!requests && timers.get(cv.deferred).delay === 70, "keep waiting during the next gesture");
now = 200;
timers.get(cv.deferred).fn();
must(requests === 1 && !timers.size, "load once when scrolling settles");
""")

    def test_chat_header_status_tracks_only_the_selected_chat(self):
        run_ui_js(self, """
const label = {};
const btn = {hidden:true, querySelector: () => label, classList: {toggle(key,on){ btn[key] = on; }}};
document.querySelector = selector => selector === "#cvStatus" ? btn : null;
state.sel = "b";
cv.status = {chat:"a", on:true};
syncChatStatus();
must(btn.hidden, "never show the previous chat's status");
cv.status = {chat:"b", on:false};
syncChatStatus();
must(!btn.hidden && !btn.enabled && label.textContent === "机器人已关闭", "disabled");
cv.status.on = true;
syncChatStatus();
must(btn.enabled && label.textContent === "机器人已开启", "enabled");
""")

    def test_chat_status_popover_has_the_rule_history_and_commands(self):
        run_ui_js(self, """
const chat = { is_group: true, bot_name: "小<溪>", on: true, group_auto: true,
  items: [{kind: "switch", on: false, time: 120, by: "旧"},
          {kind: "switch", on: true, time: 180, by: "A&B"}],
  periods: [{from: 120, to: 180, on: false}, {from: 180, to: null, on: true}] };
const history = chatStatusHtml(chat);
must(history.includes("@小&lt;溪&gt; 必回"), "group auto rule");
must(history.includes('id="cvBotSwitch"') && history.includes('onchange="toggleChatSwitch(this)"')
     && history.includes("checked"), "checked quick switch");
must(history.includes("A&amp;B 开启了机器人") && !history.includes("旧 关闭了机器人"), "latest switch");
must(history.includes("旧 关闭 ·"), "previous switch remains on the timeline");
const panel = chatStatusHtml({...chat, items: [{kind: "switch", on: true, time: 180, by: ""}]});
must(panel.includes("在面板中开启了机器人") && panel.includes("在面板中开启 ·"), "a switch from the panel");
must(history.includes("@小&lt;溪&gt; 关闭") && history.includes('class="tick"'), "command and timeline");
must(chatStatusHtml({...chat, group_auto:false}).includes("仅在 @小&lt;溪&gt; 时回复"), "mention only");
const direct = chatStatusHtml({...chat, on:false, is_group:false, items:[], periods:[]});
must(direct.includes("仅记录消息") && direct.includes("私聊指令") && !direct.includes("@"), "private off");
must(!direct.includes("checked"), "unchecked quick switch when off");
must(!direct.includes("发言判断") && !direct.includes("切换时间"), "no group or switch legend");
""")

    def test_chat_status_popover_quick_switch_toggles_and_stays_mounted(self):
        run_ui_js(self, """
(async () => {
  let infoReplaced = 0;
  const rule = { innerHTML: "" };
  const details = { innerHTML: "" };
  const info = {
    dataset: { chat: "g1@chatroom" },
    set innerHTML(v) { infoReplaced++; this._html = v; },
    get innerHTML() { return this._html; },
    querySelector: sel => sel === "#cvBotSwitch" ? sw : sel === ".cv-rule" ? rule : sel === ".cv-info" ? details : null,
  };
  const sw = { checked: true, disabled: false, closest: sel => sel === "#cvInfo" ? info : null };
  const label = { textContent: "机器人已开启" };
  const statusBtn = { hidden: false, enabled: true, querySelector: () => label,
    classList: { toggle(k, on) { statusBtn[k] = on; } } };
  const toastEl = { style: {}, classList: { remove() {}, add() {} } };
  document.querySelector = sel => sel === "#cvInfo" ? info : sel === "#cvInfo .cv-rule" ? rule
    : sel === "#cvStatus" ? statusBtn : sel === "#toast" ? toastEl : null;

  const baseChat = { chat: "g1@chatroom", is_group: true, bot_name: "莫名其妙", on: true, group_auto: true,
    items: [{ kind: "switch", on: true, time: 180, by: "" }], periods: [{ from: 180, to: null, on: true }] };
  renderChatStatusInfo({ ...baseChat, on: false });
  must(infoReplaced === 0 && sw.checked === false && rule.innerHTML.includes("仅记录消息"), "updates in place without unmounting switch");

  // While a toggle request is in flight (disabled), background polls do not clobber sw.checked
  sw.disabled = true;
  sw.checked = true;
  renderChatStatusInfo({ ...baseChat, on: false });
  must(sw.checked === true, "disabled switch keeps in-flight state");
  sw.disabled = false;

  // Switching to a different chat replaces #cvInfo completely and updates dataset.chat
  renderChatStatusInfo({ ...baseChat, chat: "g2@chatroom" });
  must(infoReplaced === 1 && info.dataset.chat === "g2@chatroom", "different chat re-renders full #cvInfo");
  info.dataset.chat = "g1@chatroom";

  // Toggling from the 聊天 tab works even before state.detail loads, updates header + rule, and reloads log + sidebar
  const calls = [];
  state.view = "chat";
  state.tab = "chat";
  state.sel = "g1@chatroom";
  state.detail = null;
  cv.data = baseChat;
  cv.status = { chat: "g1@chatroom", on: true };
  api = async (url, body) => { calls.push(["api", url, body]); return { ok: true }; };
  loadChatLog = async scroll => { calls.push(["log", scroll]); };
  loadChats = async keep => { calls.push(["chats", keep]); };

  sw.checked = false;
  await toggleChatSwitch(sw);
  must(!sw.disabled && sw.checked === false, "switch enabled after save");
  must(!statusBtn.enabled && label.textContent === "机器人已关闭", "header status pill updated");
  must(rule.innerHTML.includes("仅记录消息"), "popover rule updated immediately");
  must(calls.length === 3 && calls[0][1] === "/api/agent/chat_switch"
       && calls[0][2].chat === "g1@chatroom" && calls[0][2].on === false
       && calls[1][0] === "log" && calls[1][1] === false
       && calls[2][0] === "chats" && calls[2][1] === true, "saved switch and refreshed chat log + sidebar");

  // Failure flips the switch back cleanly
  api = async () => { throw new Error("boom"); };
  sw.checked = true;
  await toggleChatSwitch(sw);
  must(!sw.disabled && sw.checked === false, "reverts switch on error");
})().catch(e => { console.error(e); process.exit(1); });
""")

    def test_chat_search_highlighting_is_html_and_url_safe(self):
        run_ui_js(self, r"""
const terms = chatSearchTerms("  C++   <Script>  example  ");
must(terms[0] === "<script>" && terms.includes("c++"), "normalized terms longest first");
must(hlEsc("A & B <tp>", ["amp", "lt"]) === "A &amp; B &lt;tp&gt;", "never matches escaped entity text");
must(hlEsc("用 C++ 写 <script>alert(1)</script>", terms)
  === '用 <mark class="cv-hl">C++</mark> 写 <mark class="cv-hl">&lt;script&gt;</mark>alert(1)&lt;/script&gt;',
  "escapes raw HTML inside and outside <mark>");
const linked = hlLinkify("看 https://example.com/a?x=1&y=2, 好用", ["example", "好用"]);
must(linked.includes('href="https://example.com/a?x=1&amp;y=2"'), "href has no <mark> tags");
must(linked.includes('https://<mark class="cv-hl">example</mark>.com/a?x=1&amp;y=2</a>, <mark class="cv-hl">好用</mark>'),
  "visible URL text and prose are highlighted");
""")

    def test_chat_search_matches_all_types_steps_and_preserves_header_input(self):
        run_ui_js(self, r"""
const chat = {
  chat: "g1@chatroom", name: "家庭群", is_group: true, bot_name: "小助", on: true, periods: [],
  items: [
    {kind: "msg", type: "text", time: 100, sender: "张三", text: "早安"},
    {kind: "msg", type: "text", time: 200, sender: "张三", text: "今晚去吃火锅吗"},
    {kind: "msg", type: "voice", time: 300, sender: "妈妈", key: "v1.wav", seconds: 4, mandarin: "周五上午去医院复查"},
    {kind: "msg", type: "app", time: 400, sender: "爸爸", link: {url: "https://mp.weixin.qq.com/s/1", title: "杭州秋季旅游指南", description: "西湖攻略", source: "文旅"}},
    {kind: "msg", type: "app", time: 500, sender: "李四", text: "[文件] 年度合同.pdf（12 页，340 KB）", briefs: ["交付截止日为 12 月 31 日"]},
    {kind: "msg", type: "emoji", time: 600, sender: "张三", emoji_img: "e1.gif", emoji_desc: "开心吃火锅"},
    {kind: "switch", time: 650, on: true, by: "张三"},
    {kind: "msg", type: "text", time: 700, sender: "小助（机器人）", bot: true, pending: true, text: "火锅"},
    {kind: "msg", type: "text", time: 800, sender: "小助（机器人）", bot: true, text: "医院复查记得带医保卡"},
  ],
};
state.view = "chat";
state.tab = "chat";
state.sel = chat.chat;
cv.data = chat;

// Starts collapsed as a magnifying-glass circle, expands on click, and collapses when empty
resetChatSearch(chat.chat);
const collapsedHtml = chatSearchHtml();
must(!collapsedHtml.includes('cv-search open') && collapsedHtml.includes('aria-expanded="false"')
  && collapsedHtml.includes('tabindex="-1"'), "collapsed magnifying glass circle by default");
openChatSearch();
must(cv.search.open && chatSearchHtml().includes('cv-search open'), "expands on click");
closeChatSearch();
must(!cv.search.open && !chatSearchHtml().includes('cv-search open'), "collapses back to circle when empty");

// Pinyin still being composed is not searched; the committed character is, as soon as composition ends
onChatSearchInput({ type: "input", isComposing: true, target: { value: "guo" } });
must(cv.search.raw === "guo" && !cv.search.terms.length && !cv.search.listOpen, "composing pinyin is not a query");
onChatSearchCompositionEnd({ target: { id: "cvSearchIn", value: "锅" } });
must(cv.search.open && cv.search.listOpen && cv.search.hits.length === 2, "committed character matches and shows list");
must(!chatSearchHtml().includes("oncompositionend="), "no invalid inline oncompositionend attribute");

// Multi-term sender + content match, skipping non-matching messages by same sender, switches, and pending replies
setChatSearch("张三 火锅");
must(cv.search.hits.length === 2 && cv.search.hits[0].itemIdx === 1 && cv.search.hits[1].itemIdx === 5, "sender + keyword hits");
must(cv.search.idx === 1 && activeChatHitItemIdx() === 5, "starts at newest match");

// Stepping wraps cleanly and background polls keep the selected match when new messages arrive
stepChatSearch(-1);
must(cv.search.idx === 0 && activeChatHitItemIdx() === 1, "step up to older match");
chat.items.push({kind: "msg", type: "text", time: 900, sender: "张三", text: "海底捞火锅订好了"});
recomputeChatSearch(chat, "poll");
must(cv.search.hits.length === 3 && cv.search.idx === 0 && activeChatHitItemIdx() === 1, "poll preserves active match");
stepChatSearch(-1);
must(cv.search.idx === 2 && activeChatHitItemIdx() === 9, "wraps around to newest match");

// Voice STT, link cards, document briefs, and bot replies all match
setChatSearch("医院");
must(cv.search.hits.map(h => h.itemIdx).join() === "2,8", "voice transcript and bot reply");
setChatSearch("西湖");
must(cv.search.hits.map(h => h.itemIdx).join() === "3", "link description");
setChatSearch("合同 交付");
must(cv.search.hits.map(h => h.itemIdx).join() === "4", "file title + brief");

// Only matched rows get <mark>, and stepping updates .search-cur without re-rendering rows
setChatSearch("医院");
const rowsByIdx = new Map();
const log = {
  children: [],
  set innerHTML(html) { this.html = html; },
  insertAdjacentHTML(where, html) { this.html = (this.html || "") + html; },
  querySelectorAll(sel) { return sel === ".m.search-cur" ? [...rowsByIdx.values()].filter(r => r.cur) : []; },
  querySelector(sel) { const m = sel.match(/data-item="(\d+)"/); return m ? rowsByIdx.get(+m[1]) : null; },
};
for (const idx of [2, 8]) rowsByIdx.set(idx, { cur: false, classList: { add() { this.o.cur = true; }, remove() { this.o.cur = false; } } });
rowsByIdx.forEach(v => v.classList.o = v);
document.querySelector = sel => sel === "#log" ? log : null;
updateChatRows(log, chat);
must((log.html.match(/<mark class="cv-hl">/g) || []).length === 2, "only matched messages have <mark>");
must(!rowsByIdx.get(2).cur && rowsByIdx.get(8).cur, "newest match marked .search-cur");
stepChatSearch(-1);
must(rowsByIdx.get(2).cur && !rowsByIdx.get(8).cur, "O(1) .search-cur move");

// Header redraw for the same chat redraws around the mounted #cvSearch without moving it (moving would blur it)
const swapped = [];
const part = name => ({ name, replaceWith(el) { swapped.push([name, el]); } });
const hrow = part("hrow"), tabsEl = part("tabs");
const row = { dataset: { tab: "facts" }, classList: { contains: c => c === "tabs-row" }, querySelector: sel => sel === ".tabs" ? tabsEl : null };
const liveSearch = { dataset: { chat: chat.chat }, parentElement: row, classList: { toggle() {} }, querySelector: () => null };
let hdrHtml = null;
const hdr = { set innerHTML(h) { hdrHtml = h; }, contains: el => el === row, querySelector: sel => sel === ".hrow" ? hrow : null };
global.document.createElement = tag => {
  must(tag === "template", tag);
  const t = { content: { querySelector: sel => ({ fresh: sel }) } };
  Object.defineProperty(t, "innerHTML", { set(h) { t.html = h; } });
  return t;
};
document.querySelector = sel => sel === "#hdr" ? hdr : sel === "#log" ? log : sel === "#cvSearch" ? liveSearch : null;
renderHeader();
must(hdrHtml === null, "header is not rewritten wholesale while the search box is mounted");
must(swapped.map(([n, el]) => n + ":" + el.fresh).join() === "hrow:.hrow,tabs:.tabs" && row.dataset.tab === "chat",
  "title row and tabs are swapped around the live search box");
liveSearch.dataset.chat = "other";
renderHeader();
must(hdrHtml && hdrHtml.includes('class="tabs-row"'), "another chat's box is redrawn with the header");
""")

    def test_chat_search_review_fixes(self):
        run_ui_js(self, r"""
const group = {
  chat: "g2@chatroom", name: "同事群", is_group: true, bot_name: "小助", on: true, periods: [],
  items: [
    {kind: "msg", type: "text", time: 100, sender: "王五", text: "明天开会"},
    {kind: "msg", type: "text", time: 200, sender: "王五", text: "收到"},
    {kind: "msg", type: "text", time: 300, self: true, sender: "me", text: "好的"},
    {kind: "msg", type: "text", time: 400, bot: true, text: "已记下"},
    {kind: "msg", type: "app", time: 500, sender: "赵六", link: {url: "https://mp.weixin.qq.com/s/9", title: "季度报告"}},
    {kind: "msg", type: "image", time: 600, sender: "赵六", image: "p.jpg", text: "隐藏的替代文字"},
  ],
};
state.view = "chat"; state.tab = "chat"; state.sel = group.chat; cv.data = group;
const hits = q => { setChatSearch(q); return cv.search.hits.map(h => h.itemIdx).join(); };

// A name alone lists nothing; a name narrows a term found in the message
must(hits("王五") === "", "sender name alone is not a match");
must(hits("王五 开会") === "0", "name + content term still matches");
must(hits("我") === "" && hits("机器人") === "" && hits("小助") === "", "self / bot labels alone are not matches");
must(hits("weixin") === "" && hits("替代文字") === "", "hidden URL and image alt text are not searched");
must(hits("报告") === "4", "visible link title still matches");
const direct = { chat: "u9", name: "妈妈", is_group: false, on: true, periods: [],
  items: [{kind: "msg", type: "text", time: 1, sender: "wxid_m", text: "吃饭了吗"}] };
state.sel = direct.chat; cv.data = direct;
must(hits("妈") === "" && hits("妈 吃饭") === "", "a private chat's contact name is never matched");
must(hits("吃饭") === "0", "private chat content matches");

// The row key carries its item index, so a shifted row is redrawn with the right data-item
state.sel = group.chat; cv.data = group;
setChatSearch("");
const log = { children: [], set innerHTML(h) { this.html = h; }, insertAdjacentHTML(w, h) { this.html += h; },
  querySelectorAll: () => [], querySelector: () => null };
updateChatRows(log, group);
must(log.html.includes('data-item="5"'), "rows carry their item index");
log.html = "";
updateChatRows(log, { ...group, items: group.items.slice(1) });  // the oldest message left the window
must(log.html.includes('data-item="4"') && log.html.includes("隐藏的替代文字") && !log.html.includes('data-item="5"'),
  "shifted rows are redrawn with their new indices");

// An active search with no matches leaves the log following the newest message
setChatSearch("不存在的词");
must(!cvOnMatch() && cv.search.terms.length, "no-hit search is active but not on a match");
setChatSearch("开会");
must(cvOnMatch(), "a search with a match holds the log");

// A poll that changes nothing leaves the open list (and the reader's place in it) alone
const list = { scrollTop: 0, clientHeight: 100, offsetTop: 0 };
let writes = 0;
const pop = { hidden: true, set innerHTML(h) { writes++; list.scrollTop = 0; }, querySelector: sel => sel === ".cv-sp-list" ? list : null };
const box = { classList: { toggle() {} }, querySelector: () => null };
document.querySelector = sel => ({ "#cvSearch": box, "#cvSearchPop": pop })[sel] || null;
cv.search.listOpen = true;
syncChatSearchUI();
must(writes === 1 && !pop.hidden, "list drawn once");
list.scrollTop = 40;
recomputeChatSearch(group, "poll");
syncChatSearchUI();
must(writes === 1 && list.scrollTop === 40, "unchanged poll keeps the list and its scroll");
group.items.push({kind: "msg", type: "text", time: 700, sender: "赵六", text: "开会改到下午"});
recomputeChatSearch(group, "poll");
syncChatSearchUI();
must(writes === 2 && list.scrollTop === 40, "a new match redraws the list but keeps the reader's place");

// ↑ / ↓ follow what the reader sees: the open list is newest first, the log oldest first
const key = k => onChatSearchKey({ key: k, preventDefault() {}, stopPropagation() {} });
cv.search.idx = 0; cv.search.listOpen = true;
key("ArrowUp");
must(cv.search.idx === 1, "↑ in the open list goes to the newer match above");
key("ArrowDown");
must(cv.search.idx === 0, "↓ in the open list goes to the older match below");
cv.search.listOpen = false;
key("ArrowDown");
must(cv.search.idx === 1, "↓ in the log goes to the newer match below");
key("ArrowUp");
must(cv.search.idx === 0, "↑ in the log goes to the older match above");
must(chatSearchPopHtml(cv.search).includes('onclick="stepChatSearch(1)" title="上一条'), "the list's ∧ button goes up the list");

// On another tab, a copy older than CHAT_SEARCH_STALE_MS is refetched once and re-searched
let fetches = 0;
const fresh = { ...group, items: [...group.items, {kind: "msg", type: "text", time: 800, sender: "王五", text: "开会地点在三楼"}] };
global.fetch = async () => { fetches++; return { ok: true, json: async () => fresh }; };
state.tab = "facts";
cv.dataAt = performance.now();
refreshStaleChatSearchData(group.chat);
must(fetches === 0, "a fresh copy is not refetched");
cv.dataAt = performance.now() - CHAT_SEARCH_STALE_MS - 1;
refreshStaleChatSearchData(group.chat);
refreshStaleChatSearchData(group.chat);
(async () => {
  await new Promise(r => setTimeout(r, 0));
  await new Promise(r => setTimeout(r, 0));
  must(fetches === 1 && cv.data === fresh && cv.search.hits.length === 3, "stale copy refetched once and searched again");
})().catch(e => { console.error(e); process.exit(1); });
""")

    def test_chat_search_from_other_tab_opens_popover_and_jumps_to_chat(self):
        run_ui_js(self, r"""
const longText = "🌸".repeat(40) + "关键结论：周六下午三点开会" + "🌸".repeat(40);
const chat = {
  chat: "u1", name: "Jalin", is_group: false, on: true, periods: [],
  items: [
    {kind: "msg", type: "text", time: 100, sender: "wxid_u1", text: longText},
    {kind: "msg", type: "voice", time: 200, sender: "wxid_u1", key: "a.wav", mandarin: "周六记得带电脑"},
  ],
};
let fetches = 0;
global.fetch = async url => {
  fetches++;
  must(url === "/api/chat?c=u1", url);
  return { ok: true, json: async () => chat };
};
state.view = "chat";
state.tab = "facts";
state.sel = "u1";
cv.data = null;
(async () => {
  await setChatSearch("周六");
  must(fetches === 1 && cv.search.listOpen && cv.search.hits.length === 2, "loads chat history once and opens popover");
  const pop = chatSearchPopHtml(cv.search);
  must(pop.includes("匹配记录 · 共 2 条") && pop.includes("语音"), "popover lists count and voice badge");
  must(pop.indexOf("带电脑") < pop.indexOf("下午三点"), "newest match listed first in popover");
  must(!/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(pop), "no split surrogate pairs in snippet");
  setTab = async t => { state.tab = t; };
  await jumpToChatMatch(0);
  must(state.tab === "chat" && !cv.search.listOpen && cv.search.idx === 0, "switches to 聊天 tab and selects clicked match");
})().catch(e => { console.error(e); process.exit(1); });
""")

    def test_chat_jump_to_bottom_pill_and_unread_count(self):
        with open(os.path.join(server.UI, "style.css"), encoding="utf-8") as f:
            css = f.read()
        self.assertRegex(css, r"\.cv-jump\s*\{[^}]*right:\s*0;[^}]*border-radius:\s*99px\s+0\s+0\s+99px")
        self.assertRegex(css, r"\.cv-jump\.show\s*\{[^}]*opacity:\s*1")

        run_ui_js(self, r"""
(async () => {
  const listeners = {};
  const body = { innerHTML: "", classList: { toggle() {} } };
  const head = { hidePopover() {}, matches: () => false };
  const info = { dataset: {}, innerHTML: "", querySelector: () => null };
  const scrollCalls = [];
  const countTop = html => (html.match(/<div class="(?:tsep|sw|m)\b/g) || []).length;
  const makeChild = () => ({
    remove() { const idx = log.children.indexOf(this); if (idx >= 0) log.children.splice(idx, 1); },
    insertAdjacentHTML(where, html) {
      const idx = log.children.indexOf(this);
      const add = Array.from({ length: countTop(html) }, makeChild);
      log.children.splice(where === "beforebegin" ? idx : idx + 1, 0, ...add);
    },
  });
  const log = {
    isConnected: true,
    scrollHeight: 2000,
    clientHeight: 500,
    scrollTop: 0,
    children: [],
    set innerHTML(h) { this.html = h; this.children = Array.from({ length: countTop(h) }, makeChild); },
    insertAdjacentHTML(w, h) {
      this.html = (this.html || "") + h;
      this.children.push(...Array.from({ length: countTop(h) }, makeChild));
    },
    querySelectorAll: () => [],
    querySelector: () => null,
    addEventListener(ev, fn) { listeners[ev] = fn; },
    scrollTo(opts) { scrollCalls.push({ ...opts, from: this.scrollTop }); this.scrollTop = opts.top; },
  };
  const attrs = {};
  const jumpBtn = {
    innerHTML: "",
    tabIndex: -1,
    title: "",
    show: false,
    hasNew: false,
    blurred: 0,
    blur() { this.blurred++; },
    setAttribute(k, v) { attrs[k] = v; },
    classList: {
      toggle(k, on) {
        if (k === "show") jumpBtn.show = Boolean(on);
        if (k === "has-new") jumpBtn.hasNew = Boolean(on);
      },
    },
  };

  let chatPayload = {
    chat: "g_jump@chatroom", name: "测试群", is_group: true, bot_name: "小助", on: true, periods: [],
    items: [
      { kind: "msg", type: "text", time: 100, sender: "张三", text: "第一条" },
      { kind: "msg", type: "voice", time: 200, sender: "李四", key: "v1.wav", seconds: 3 },
      { kind: "msg", type: "text", time: 250, sender: "小助（机器人）", bot: true, text: "早" },
      { kind: "msg", type: "emoji", time: 300, sender: "王五", text: "[表情]" },
    ],
  };
  api = async url => {
    must(url.startsWith("/api/chat?c="), url);
    return JSON.parse(JSON.stringify(chatPayload));
  };
  document.querySelector = sel => ({
    "#body": body, "#cvHead": head, "#cvInfo": info, "#log": log, "#cvJump": jumpBtn,
  })[sel] || null;

  state.view = "chat";
  state.tab = "chat";
  state.sel = chatPayload.chat;
  resetChatSearch(chatPayload.chat);

  renderChatTab();
  must(body.innerHTML.includes('id="cvJump"') && body.innerHTML.includes('onclick="jumpChatBottom()"'),
    "mounts right-edge jump button in chat tab");
  await new Promise(r => setTimeout(r, 0));
  // Initial load sticks to bottom (scrollTop = 2000; clamp to 1500 as browsers do)
  log.scrollTop = 1500;
  listeners.scroll();
  must(!jumpBtn.show && jumpBtn.tabIndex === -1 && attrs["aria-hidden"] === "true" && cv.unread === 0,
    "hidden while at bottom");

  // Slight upward scroll (dist = 150 <= CHAT_JUMP_PX): unsticks, but no button yet when unread == 0
  log.scrollTop = 1350;
  listeners.scroll();
  must(!cv.stick && !jumpBtn.show, "small scroll up does not show button without new messages");

  // Far upward scroll (dist = 600 > CHAT_JUMP_PX): shows single-arrow 回到底部 pill
  log.scrollTop = 900;
  listeners.scroll();
  must(jumpBtn.show && !jumpBtn.hasNew && jumpBtn.tabIndex === 0 && attrs["aria-hidden"] === "false",
    "shows button when far from bottom");
  must(jumpBtn.innerHTML.includes("回到底部") && jumpBtn.innerHTML.includes("cv-j-ic") && !jumpBtn.innerHTML.includes("cv-j-dot"),
    "default state shows single arrow + 回到底部");

  // Late STT transcript, emoji summary, pending reply, and switch marker must NOT count as unread new messages
  chatPayload.items[1].mandarin = "补齐的语音转写";
  chatPayload.items[2].text = "[表情包] 开心";
  chatPayload.items[2].emoji_desc = "开心";
  chatPayload.items.push({ kind: "switch", time: 350, on: true, by: "张三" });
  chatPayload.items.push({ kind: "msg", type: "text", time: 360, sender: "小助（机器人）", bot: true, pending: true, text: "" });
  await loadChatLog(false);
  must(cv.unread === 0 && !jumpBtn.hasNew && jumpBtn.innerHTML.includes("回到底部"),
    "in-place enrichments, switches, and pending replies do not trigger unread count");

  // Real user message + finished bot reply arrive while scrolled up -> 2 条新消息
  chatPayload.items = chatPayload.items.filter(i => !i.pending);
  chatPayload.items.push(
    { kind: "msg", type: "text", time: 400, sender: "张三", text: "新消息一" },
    { kind: "msg", type: "text", time: 410, sender: "小助（机器人）", bot: true, text: "新回复二" },
  );
  log.scrollHeight = 2200;
  await loadChatLog(false);
  must(cv.unread === 2 && jumpBtn.show && jumpBtn.hasNew, "counts 2 newly committed messages");
  must(jumpBtn.innerHTML.includes("2 条新消息") && jumpBtn.innerHTML.includes("cv-j-dot") && attrs["aria-label"] === "2 条新消息，回到底部",
    "renders green dot + unread count + arrow");

  // Renaming the bot rewrites the sender of every reply it sent (chat_view.py bot_sender): the read ones stay read
  for (const i of chatPayload.items) if (i.bot) i.sender = "小帮（机器人）";
  chatPayload.bot_name = "小帮";
  await loadChatLog(false);
  must(cv.unread === 2, `renaming the bot does not turn its old replies into new messages, got ${cv.unread}`);

  // Clicking jumpChatBottom from a huge distance pre-skips intermediate rows, smooth-scrolls to bottom, clears unread, and hides immediately
  log.scrollHeight = 5000;
  log.scrollTop = 200;
  document.activeElement = jumpBtn;
  cv.search.listOpen = true;
  jumpChatBottom();
  must(!jumpBtn.show && jumpBtn.blurred === 1 && cv.unread === 0 && cv.stick && !cv.search.listOpen,
    "hides and blurs immediately, clears unread, restores stick, and closes search list");
  must(scrollCalls.length === 1 && scrollCalls[0].behavior === "smooth" && scrollCalls[0].top === 5000,
    "smoothly glides the final segment to bottom");
  must(scrollCalls[0].from === 4200 && cv.jumping, "skips to one glide (300px) above the bottom before gliding");
  // Rows grew under the glide: its scrollend glides on to the new bottom instead of snapping there
  log.scrollTop = 4500;  // where the glide stopped (the old bottom, clamped as browsers do)
  log.scrollHeight = 5100;
  listeners.scrollend();
  must(cv.jumping && scrollCalls.length === 2 && scrollCalls[1].top === 5100 && scrollCalls[1].behavior === "smooth",
    "a glide that ends short of a grown bottom glides on");
  log.scrollTop = 4600;
  listeners.scrollend();
  must(!cv.jumping && !jumpBtn.show, "the glide reaching the bottom ends the jump");
  log.scrollHeight = 5000;
  log.scrollTop = 4500;
  listeners.scroll();

  // Even when scrolled up only 140px (between 80 and 220), a new off-screen message surfaces the pill immediately
  log.scrollTop = 4360;
  listeners.scroll();
  must(!cv.stick && !jumpBtn.show, "hidden at 140px without unread");
  chatPayload.items.push({ kind: "msg", type: "text", time: 500, sender: "李四", text: "刚来的消息" });
  log.scrollHeight = 5080;
  await loadChatLog(false);
  must(cv.unread === 1 && jumpBtn.show && jumpBtn.innerHTML.includes("1 条新消息"),
    "new off-screen message at 220px/140px surfaces 1 条新消息 immediately");

  // Manual scroll back to bottom (< 80px) clears unread and hides pill
  log.scrollTop = 4540;
  listeners.scroll();
  must(cv.unread === 0 && !jumpBtn.show && cv.stick, "manual scroll to bottom clears unread and hides button");

  // Scrolled up, a batch of media loads re-reads the distance for the button once, not once per load
  log.scrollTop = 4000;
  listeners.scroll();
  must(!cv.stick && jumpBtn.show, "scrolled up 580px shows the button");
  const realSync = syncChatJumpBtn;
  let syncs = 0;
  syncChatJumpBtn = (...a) => { syncs++; return realSync(...a); };
  listeners.load(); listeners.load(); listeners.loadedmetadata();
  await new Promise(r => setTimeout(r, 5));
  syncChatJumpBtn = realSync;
  must(syncs === 1 && log.scrollTop === 4000, `one sync per batch of loads, no pin while scrolled up, got ${syncs}`);

  // Reduced motion: straight to the bottom, no glide
  window.matchMedia = () => ({ matches: true, addEventListener() {} });
  jumpChatBottom();
  window.matchMedia = () => ({ matches: false, addEventListener() {} });
  must(scrollCalls.length === 2 && log.scrollTop === log.scrollHeight && !cv.jumping && !jumpBtn.show,
    "reduced motion jumps at once without a smooth scroll");

  // A glide that never arrives (no scrollend) is snapped to the bottom by the fallback timer
  log.scrollTop = 4000;
  listeners.scroll();
  log.scrollTo = () => {};
  jumpChatBottom();
  must(cv.jumping && log.scrollTop === 4000, "jumping while the glide is under way");
  await new Promise(r => setTimeout(r, 950));
  must(!cv.jumping && log.scrollTop === log.scrollHeight && cv.stick && !jumpBtn.show,
    "fallback timer ends a stalled jump at the bottom");
})().catch(e => { console.error(e); process.exit(1); });
""")

    def test_chat_image_viewer_enlarge_and_prev_next_navigation(self):
        with open(os.path.join(server.UI, "style.css"), encoding="utf-8") as f:
            css = f.read()
        self.assertRegex(css, r"\.bub\s+img\.cv-img\s*\{[^}]*cursor:\s*zoom-in")
        self.assertRegex(css, r"\.iv-root\s*\{[^}]*position:\s*fixed;[^}]*inset:\s*0")
        self.assertRegex(css, r"\.iv-img\.quarter\s*\{[^}]*max-width:\s*var\(--iv-max-h\)")
        self.assertRegex(css, r"\.iv-thumbs\s*\{[^}]*position:\s*relative;[^}]*overflow-x:\s*auto")
        self.assertRegex(css, r"\.iv-th\.on\s*\{[^}]*opacity:\s*1")

        run_ui_js(self, r"""
const chat = {
  chat: "g_img@chatroom", name: "摄影群", is_group: true, bot_name: "小助", on: true, periods: [],
  items: [
    { kind: "msg", type: "text", time: 100, sender: "张三", text: "看我拍的照" },
    { kind: "msg", type: "image", time: 120, sender: "张三", image: "pic 1.jpg", text: "[图片]" },
    { kind: "msg", type: "emoji", time: 150, sender: "李四", emoji_img: "emo.gif", emoji_desc: "点赞" },
    { kind: "msg", type: "image", time: 180, sender: "王五", text: "[图片]" },  // expired: no file
    { kind: "switch", time: 200, on: true, by: "张三" },
    { kind: "msg", type: "image", time: 240, self: true, sender: "me", image: "dup.png", text: "[图片]" },
    { kind: "msg", type: "image", time: 300, bot: true, sender: "小助（机器人）", image: "sketch.png", text: "[图片] 草图说明" },
    { kind: "msg", type: "image", time: 360, sender: "张三", image: "dup.png", text: "[图片]" },
    { kind: "msg", type: "image", time: 400, bot: true, pending: true, image: "pend.png", text: "" },
  ],
};

// msgHtml marks chat photos as zoomable controls, while stickers stay plain <img>
const imgBubble = msgHtml(chat.items[1], chat, null, { itemIdx: 1 });
must(imgBubble.includes('class="cv-img"') && imgBubble.includes('data-image="pic 1.jpg"')
  && imgBubble.includes('src="/media/pic%201.jpg"') && imgBubble.includes('role="button"')
  && imgBubble.includes('tabindex="0"'), "photo bubble renders zoomable img.cv-img");
const emojiBubble = msgHtml(chat.items[2], chat, null, { itemIdx: 2 });
must(!emojiBubble.includes("cv-img"), "stickers are not photo-gallery images");

// chatImagesOf collects only real viewable photos in chronological order
const list = chatImagesOf(chat);
must(list.map(x => `${x.itemIdx}:${x.image}`).join(",") === "1:pic 1.jpg,5:dup.png,6:sketch.png,7:dup.png",
  `unexpected gallery items: ${JSON.stringify(list)}`);
must(list[1].who === "本账号（手动）" && list[2].who === "小助" && list[2].alt === "[图片] 草图说明",
  "sender labels and bot image descriptions are preserved");
must(list[1].key !== list[3].key, "distinct messages sharing a filename get distinct keys");

// Minimal DOM harness for #imgViewer and #log
const makeClassList = obj => ({
  _s: new Set(),
  toggle(k, on) { const v = on === undefined ? !this._s.has(k) : Boolean(on); v ? this._s.add(k) : this._s.delete(k); obj[k] = v; },
  add(...ks) { ks.forEach(k => { this._s.add(k); obj[k] = true; }); },
  remove(...ks) { ks.forEach(k => { this._s.delete(k); obj[k] = false; }); },
  contains(k) { return this._s.has(k); },
});
const makeEl = id => {
  const el = {
    id, hidden: false, disabled: false, textContent: "", href: "", alt: "", src: "",
    dataset: {}, style: {}, attrs: {}, focused: 0, isConnected: true,
    focus() { el.focused++; document.activeElement = el; },
    setAttribute(k, v) { el.attrs[k] = v; },
    closest(sel) { return sel.includes("button") && el.isBtn ? el : null; },
  };
  el.classList = makeClassList(el);
  return el;
};

const els = {};
for (const id of ["ivCount", "ivMeta", "ivClose", "ivStage", "ivCanvas", "ivImg", "ivErr",
                  "ivPrev", "ivNext", "ivZoomOut", "ivZoomReset", "ivZoomIn", "ivRotate", "ivLocate", "ivDownload"]) {
  els[id] = makeEl(id);
}
els.ivCanvas.getBoundingClientRect = () => ({ left: 100, top: 50, width: 800, height: 600 });
els.ivCanvas.animate = (kf) => { els.ivCanvas.lastAnim = kf; };
els.ivStage.clientWidth = 1000;
els.ivStage.clientHeight = 700;

let thumbFullWrites = 0, thumbAppends = 0;
const thumbScrollCalls = [];
const parseThumbNodes = html => {
  const out = [];
  const re = /<button\b([^>]*)>([\s\S]*?)<\/button>/g;
  let m;
  while ((m = re.exec(html)) !== null) {
    const attrs = m[1], body = m[2];
    const idx = Number((attrs.match(/data-idx="(\d+)"/) || [])[1]);
    const on = /\biv-th\s+on\b/.test(attrs);
    const src = (body.match(/src="([^"]+)"/) || [])[1] || "";
    const node = makeEl(`th-${idx}`);
    node.dataset = { idx: String(idx) };
    node.src = src;
    node.offsetWidth = 44;
    node.offsetLeft = idx * 50;
    node.offsetParent = ivThumbs;
    node.attrs = {
      tabindex: (attrs.match(/tabindex="([^"]+)"/) || [])[1] || "0",
      "aria-current": (attrs.match(/aria-current="([^"]+)"/) || [])[1] || "false",
    };
    node.classList.add("iv-th");
    if (on) node.classList.add("on");
    node.closest = sel => sel === "#ivThumbs" ? ivThumbs : sel.includes(".iv-thumbs") || sel.includes("button") ? node : null;
    node.remove = () => { const i = ivThumbs.children.indexOf(node); if (i >= 0) ivThumbs.children.splice(i, 1); };
    node.insertAdjacentHTML = (where, h) => {
      const i = ivThumbs.children.indexOf(node);
      ivThumbs.children.splice(where === "beforebegin" ? i : i + 1, 0, ...parseThumbNodes(h));
    };
    out.push(node);
  }
  return out;
};
const ivThumbs = {
  id: "ivThumbs", children: [], scrollLeft: 0, offsetLeft: 580, clientWidth: 120,
  get scrollWidth() { return Math.max(120, this.children.length * 50); },
  set innerHTML(h) { thumbFullWrites++; this._html = h; this.children = parseThumbNodes(h); },
  get innerHTML() { return this._html || ""; },
  insertAdjacentHTML(where, h) {
    thumbAppends++;
    const nodes = parseThumbNodes(h);
    if (where === "beforeend") this.children.push(...nodes);
  },
  querySelectorAll(sel) {
    return sel === ".iv-th.on" ? this.children.filter(c => c.classList.contains("on")) : [];
  },
  querySelector(sel) {
    const m = sel.match(/data-idx="(\d+)"/);
    return m ? this.children.find(c => c.dataset.idx === m[1]) || null : null;
  },
  scrollTo(opts) { thumbScrollCalls.push(opts); this.scrollLeft = opts.left; },
  closest(sel) { return sel === "#ivThumbs" || sel.includes(".iv-thumbs") ? ivThumbs : null; },
};
els.ivThumbs = ivThumbs;

const rootListeners = {};
const docKeyListeners = [];
const root = {
  id: "imgViewer", hidden: true, _html: "",
  classList: makeClassList({}),
  set innerHTML(h) { this._html = h; },
  get innerHTML() { return this._html; },
  addEventListener(ev, fn) { rootListeners[ev] = fn; },
  querySelector(sel) {
    if (!this._html) return null;
    if (sel === "#ivImg") return els.ivImg;
    return null;
  },
  querySelectorAll() {
    const activeThumbs = ivThumbs.children.filter(c => c.attrs.tabindex !== "-1");
    return [els.ivClose, els.ivPrev, els.ivNext, ...activeThumbs, els.ivZoomOut, els.ivZoomReset, els.ivZoomIn, els.ivRotate, els.ivLocate, els.ivDownload]
      .filter(x => !x.disabled && !x.hidden);
  },
};

let headHidden = 0;
const cvHead = { matches: () => true, hidePopover() { headHidden++; } };
const thumb7 = makeEl("thumb7");
thumb7.dataset = { image: "dup.png" };
const row7 = {
  dataset: { item: "7" },
  classList: makeClassList({}),
  getBoundingClientRect: () => ({ top: 900, height: 140 }),
  querySelector: sel => sel === "img.cv-img" ? thumb7 : null,
};
thumb7.closest = sel => sel === ".m" ? row7 : sel === "img.cv-img" ? thumb7 : null;

const row1Thumb = makeEl("thumb1");
const row1 = {
  dataset: { item: "1" },
  classList: makeClassList({}),
  getBoundingClientRect: () => ({ top: 120, height: 160 }),
  querySelector: sel => sel === "img.cv-img" ? row1Thumb : null,
};

const logListeners = {};
const bodyElStub = { innerHTML: "", classList: makeClassList({}) };
const log = {
  isConnected: true, scrollTop: 600, scrollHeight: 2000, clientHeight: 500, children: [],
  addEventListener(ev, fn) { logListeners[ev] = fn; },
  getBoundingClientRect: () => ({ top: 0, height: 500 }),
  querySelector: sel => sel === '.m[data-item="1"]' ? row1 : sel === '.m[data-item="7"]' ? row7 : null,
  querySelectorAll: () => [],
};

document.addEventListener = (ev, fn) => { if (ev === "keydown") docKeyListeners.push(fn); };
document.removeEventListener = (ev, fn) => {
  if (ev === "keydown") { const i = docKeyListeners.indexOf(fn); if (i >= 0) docKeyListeners.splice(i, 1); }
};
document.querySelector = sel => {
  if (sel === "#imgViewer") return root;
  if (sel === "#cvHead") return cvHead;
  if (sel === "#log") return log;
  if (sel === "#body") return bodyElStub;
  if (sel.startsWith("#iv")) return els[sel.slice(1)] || null;
  return null;
};

state.view = "chat";
state.tab = "chat";
state.sel = chat.chat;
cv.data = chat;
cv.search = { chat: chat.chat, open: true, raw: "照", terms: ["照"], hits: [{ itemIdx: 0, key: "k0" }], idx: 0, curKey: "k0", listOpen: true, loading: false };

// Wire renderChatTab click delegation and simulate clicking the second "dup.png" (itemIdx 7, gallery index 3 of 4)
const origLoad = loadChatLog;
loadChatLog = async () => {};
renderChatTab();
loadChatLog = origLoad;
cv.search.listOpen = true;
document.activeElement = thumb7;
logListeners.click({ target: thumb7 });

must(iv.open && !root.hidden && iv.idx === 3 && iv.items.length === 4, "opens on exact clicked duplicate image (4/4)");
must(els.ivCount.textContent === "4 / 4" && els.ivMeta.textContent.startsWith("张三 · "), "renders counter and sender/time");
must(els.ivImg.src === "/media/dup.png" && els.ivDownload.href === "/media/dup.png" && els.ivDownload.attrs.download === "dup.png",
  "binds image src and download link");
must(!els.ivPrev.hidden && !els.ivPrev.disabled && !els.ivNext.hidden && els.ivNext.disabled,
  "at newest image: left arrow enabled, right arrow disabled");
must(headHidden === 1 && !cv.search.listOpen && document.activeElement === els.ivClose,
  "hides open popover and search dropdown, moves focus into viewer");
must(!stepChatImage(1) && iv.idx === 3, "does not wrap past newest image");
must(ivThumbs.children.length === 4 && thumbFullWrites === 1 && thumbScrollCalls.length === 0 && ivThumbs.scrollLeft === 80,
  "mounts 4 thumbnails once and centers the active newest thumbnail immediately without smooth scroll");
must(ivThumbs.children[3].classList.contains("on") && ivThumbs.children[3].attrs["aria-current"] === "true"
  && ivThumbs.children[3].attrs.tabindex === "0" && ivThumbs.children[0].attrs.tabindex === "-1",
  "active thumbnail carries .on, aria-current, and roving tabindex=0");

// Navigate left through earlier images ("之前的图"), checking slide direction and boundary focus handoff
const fireKey = (key, extra = {}) => {
  let stopped = false, prevented = false;
  const ev = { key, preventDefault() { prevented = true; }, stopPropagation() { stopped = true; }, ...extra };
  for (const fn of [...docKeyListeners]) fn(ev);
  return { prevented, stopped };
};

fireKey("ArrowLeft");
must(iv.idx === 2 && els.ivCount.textContent === "3 / 4" && els.ivImg.src === "/media/sketch.png",
  "ArrowLeft moves to previous bot image (3/4)");
must(!els.ivPrev.disabled && !els.ivNext.disabled && els.ivCanvas.lastAnim[0].transform === "translateX(-20px)",
  "both arrows enabled in middle and slide animates from left");
must(thumbFullWrites === 1 && thumbAppends === 0 && !ivThumbs.children[3].classList.contains("on")
  && ivThumbs.children[2].classList.contains("on") && ivThumbs.children[2].attrs.tabindex === "0"
  && thumbScrollCalls.length === 1 && thumbScrollCalls[0].behavior === "smooth",
  "stepping updates active thumbnail in place and smoothly centers it without remounting strip");

// Zoom & rotate on 3/4, then verify live background poll preserves current image + zoom/rotation while adding a 5th image
zoomChatImage(1);
rotateChatImage();
must(iv.scale > 1.3 && iv.rot === 90 && els.ivImg.quarter && els.ivImg.zoomed && els.ivZoomReset.textContent === "135%",
  "zoom and 90-degree rotation update transform state and swap aspect class");
rotateChatImage();
must(iv.rot === 180 && !els.ivImg.quarter, "180-degree rotation restores landscape aspect class");

const updatedChat = {
  ...chat,
  items: [...chat.items, { kind: "msg", type: "image", time: 450, sender: "李四", image: "new.jpg", text: "[图片]" }],
};
cv.data = updatedChat;
syncChatImageViewer(updatedChat);
must(iv.idx === 2 && iv.items.length === 5 && els.ivCount.textContent === "3 / 5" && iv.rot === 180 && iv.scale > 1.3,
  "background poll keeps current photo, zoom, and rotation while extending total count");
must(thumbFullWrites === 1 && thumbAppends === 1 && ivThumbs.children.length === 5
  && ivThumbs.children[4].src === "/media/new.jpg" && ivThumbs.children[2].classList.contains("on"),
  "background poll appends only the new thumbnail without remounting existing thumbnails");

// Vertical mouse wheel over #ivThumbs scrolls the filmstrip horizontally instead of zooming the main photo
const scaleBeforeStripWheel = iv.scale, stripLeftBefore = ivThumbs.scrollLeft;
rootListeners.wheel({ target: ivThumbs.children[2], deltaX: 0, deltaY: 36, preventDefault() {} });
must(iv.scale === scaleBeforeStripWheel && ivThumbs.scrollLeft === stripLeftBefore + 36,
  "mouse wheel over thumbnail strip scrolls strip horizontally without changing photo zoom");

// Switching to another photo resets zoom and rotation back to 100% / 0deg
document.activeElement = els.ivPrev;
goChatImage(0);
must(iv.idx === 0 && els.ivCount.textContent === "1 / 5" && els.ivImg.src === "/media/pic%201.jpg", "jumped to oldest photo");
must(iv.scale === 1 && iv.rot === 0 && els.ivZoomOut.disabled && els.ivZoomReset.textContent === "100%",
  "switching photo resets zoom and rotation");
must(els.ivPrev.disabled && document.activeElement === els.ivNext,
  "disabling focused prev button hands focus to next button");
must(!stepChatImage(-1) && iv.idx === 0, "does not wrap past oldest image");

// Touch horizontal swipe switches next (left swipe) and previous (right swipe) at 1x scale
rootListeners.touchstart({ target: els.ivImg, touches: [{ clientX: 300, clientY: 200 }] });
rootListeners.touchmove({ target: els.ivImg, touches: [{ clientX: 210, clientY: 205 }], preventDefault() {} });
rootListeners.touchend({ target: els.ivImg, touches: [], changedTouches: [{ clientX: 210, clientY: 205 }] });
must(iv.idx === 1 && els.ivImg.src === "/media/dup.png", "left touch swipe advances to next photo (2/5)");

rootListeners.touchstart({ target: els.ivStage, touches: [{ clientX: 180, clientY: 200 }] });
rootListeners.touchmove({ target: els.ivStage, touches: [{ clientX: 260, clientY: 204 }], preventDefault() {} });
rootListeners.touchend({ target: els.ivStage, touches: [], changedTouches: [{ clientX: 260, clientY: 204 }] });
must(iv.idx === 0 && els.ivImg.src === "/media/pic%201.jpg", "right touch swipe returns to earlier photo (1/5)");

// A touch double-tap zooms once: the dblclick the browser sends after it must not zoom straight back out
const tap = () => {
  rootListeners.touchstart({ target: els.ivImg, touches: [{ clientX: 500, clientY: 350 }] });
  rootListeners.touchend({ type: "touchend", target: els.ivImg, touches: [], changedTouches: [{ clientX: 500, clientY: 350 }] });
};
tap(); tap();
must(iv.scale === 2, "touch double-tap zooms to 200%");
rootListeners.dblclick({ target: els.ivImg, clientX: 500, clientY: 350, preventDefault() {} });
must(iv.scale === 2, "dblclick that follows a touch double-tap is ignored");
resetChatImageTransform();
iv.lastTouchEnd = 0;  // the mouse double-clicks below come long after the last touch

// Double-click zooms 1x -> 2x centered around cursor, pointer drag pans, and double-click resets to 1x
rootListeners.dblclick({ target: els.ivImg, clientX: 600, clientY: 350, preventDefault() {} });
must(iv.scale === 2 && iv.tx < 0 && !els.ivZoomOut.disabled, "double-click zooms to 200% toward cursor");
const txBeforeDrag = iv.tx;
rootListeners.pointerdown({ target: els.ivImg, pointerType: "mouse", button: 0, pointerId: 1, clientX: 400, clientY: 300, preventDefault() {} });
rootListeners.pointermove({ pointerId: 1, clientX: 450, clientY: 320 });
rootListeners.pointerup({ pointerId: 1 });
must(iv.tx > txBeforeDrag, "pointer drag pans zoomed photo");

// Dragging from the photo onto the backdrop must NOT close the viewer
rootListeners.mousedown({ button: 0, target: els.ivImg, clientX: 400, clientY: 300 });
rootListeners.click({ target: els.ivStage, clientX: 120, clientY: 120 });
must(iv.open, "drag released on backdrop does not close viewer");

rootListeners.dblclick({ target: els.ivImg, clientX: 500, clientY: 350, preventDefault() {} });
must(iv.scale === 1 && iv.tx === 0 && iv.ty === 0, "second double-click resets scale and pan to 100%");

// Broken image file shows fallback message without breaking prev/next navigation
els.ivImg.onerror();
must(iv.failed && els.ivImg.hidden && !els.ivErr.hidden, "onerror shows missing-file fallback");
fireKey("ArrowRight");
must(iv.idx === 1 && !iv.failed && !els.ivImg.hidden && els.ivErr.hidden, "stepping to next photo clears error state");

// Escape closes viewer, stops propagation (keeping chat search intact), and restores prior focus
window.matchMedia = () => ({ matches: true, addEventListener() {} });
const escRes = fireKey("Escape");
must(escRes.prevented && escRes.stopped && !iv.open && root.hidden, "Escape closes viewer cleanly");
must(cv.search.raw === "照" && document.activeElement === thumb7, "search query untouched and focus restored to thumbnail");

// The photo is a role="button": Enter and Space open it from the keyboard; other keys and other targets don't
const logKey = (key, target, extra = {}) => {
  let prevented = false;
  logListeners.keydown({ key, target, preventDefault() { prevented = true; }, ...extra });
  return prevented;
};
must(!logKey("a", thumb7) && !iv.open, "other keys on a photo do nothing");
must(!logKey("Enter", { closest: () => null }) && !iv.open, "Enter elsewhere in the log does nothing");
must(!logKey("Enter", thumb7, { isComposing: true }) && !iv.open, "Enter that ends an IME composition does nothing");
must(logKey("Enter", thumb7) && iv.open && iv.idx === 3, "Enter on a focused photo opens it");
fireKey("Escape");
must(logKey(" ", thumb7) && iv.open && iv.idx === 3, "Space on a focused photo opens it without scrolling the log");
fireKey("Escape");
must(!iv.open, "closed again");

// Single-image chat hides prev/next buttons; locateChatImage scrolls #log to the photo's row
const oneImgChat = { ...chat, items: [chat.items[0], chat.items[1]] };
cv.data = oneImgChat;
openChatImage(1);
must(iv.open && els.ivCount.textContent === "1 / 1" && els.ivPrev.hidden && els.ivNext.hidden,
  "single-photo chat hides left/right nav buttons");
must(locateChatImage() && !iv.open && log.scrollTop < 600 && row1.classList.contains("iv-flash") && document.activeElement === row1Thumb,
  "locateChatImage closes viewer, scrolls log to message row, highlights bubble, and focuses thumbnail");
window.matchMedia = () => ({ matches: false, addEventListener() {} });
""")


    def test_phone_back_moves_one_level_at_a_time(self):
        run_ui_js(self, """
const app = {dataset: {layer: "page"}}, menu = {scrollTop: 83};
document.querySelector = sel => ({".app": app, "#body .sys-nav": menu, "aside": {}, "main": {}}[sel] || null);
phoneMode.matches = true;
state.view = "system";
phoneBack();
must(app.dataset.layer === "menu", "settings detail returns to categories");
menu.scrollTop = 83;
showPhoneLayer("page", true);
menu.scrollTop = 0;
phoneBack();
must(menu.scrollTop === 83, "restore category list position");
phoneBack();
must(app.dataset.layer === "inbox", "categories return to conversations");
state.view = "chat";
state.tab = "plugins";
app.dataset.layer = "page";
for (const next of ["plugins", "menu", "inbox"]) {
  phoneBack();
  must(app.dataset.layer === next, "plugin back to " + next);
}
phoneMode.matches = false;
showPhoneLayer("page");
must(app.dataset.layer === "inbox", "desktop navigation leaves the phone layer alone");
""")

    def test_scripts_load_one_by_one_in_page_order(self):
        """Each <script> runs on its own, as in the browser: a top-level line that uses a function from a later file
        throws there, though ui_js() (one text, where function declarations hoist) hides it from the other tests."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        runner = r"""
const vm = require("vm"), fs = require("fs");
const el = () => ({ innerHTML: "", classList: { toggle() {}, add() {}, remove() {} }, addEventListener() {}, style: {}, dataset: {} });
const ctx = { console, setTimeout, clearTimeout, setInterval() {}, localStorage: { getItem: () => null, setItem() {} },
  document: { querySelector: () => el(), querySelectorAll: () => [], addEventListener() {}, body: el() },
  window: { matchMedia: () => ({ matches: false, addEventListener() {} }) } };
vm.createContext(ctx);
for (const f of process.argv.slice(1)) vm.runInContext(fs.readFileSync(f, "utf8"), ctx, { filename: f });
"""
        files = [os.path.join(server.UI, n) for n in server.SCRIPTS[:-1]]  # main.js starts the page: not needed here
        r = subprocess.run([node, "-e", runner, *files], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_imports_without_the_bots_sender(self):
        """The panel never loads the local transport's sender (frida): not through anything it imports, nor through
        the modules bootstrap.load_all() registers when it serves."""
        code = ("import sys; sys.modules['frida'] = None; import panel.server, panel.api; "
                "from wxbot.app import bootstrap; bootstrap.load_all()")
        r = subprocess.run([sys.executable, "-c", code], cwd=os.path.dirname(os.path.dirname(server.UI)),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])

    def test_routes_and_media(self):
        for path in ("/", "/agent/", "/label", "/label/", "/chats", "/index.html", "/audio/1_voice.wav"):
            self.assertEqual(request(server.Handler, "GET", path)[0], 404, path)
        self.assertEqual(request(server.Handler, "POST", "/api/label/save", body=b"{}")[0], 404)
        code, body, hdr = request(server.Handler, "GET", "/agent")
        self.assertEqual(code, 200)
        self.assertTrue(hdr["Content-Type"].startswith("text/html"))
        self.assertIn(b"/static/core.js", body)
        for name in ("core.js", "main.js", "style.css", "favicon.svg", "wechat-reply.png",
                     "wechat-robot.webp", "wechat-jump.webp?play=1"):
            code, body, hdr = request(server.Handler, "GET", f"/static/{name}")
            self.assertEqual(code, 200, name)
            self.assertEqual(hdr["Content-Type"], server.STATIC[name.split("?")[0]])
            self.assertTrue(body)
        for path in ("/static/index.html", "/static/../server.py", "/static/%2e%2e/server.py", "/static/",
                     "/static/nope.js", "/media/../bot.db", "/media/x.txt"):
            self.assertEqual(request(server.Handler, "GET", path)[0], 404, path)
        self.assertEqual(request(server.Handler, "GET", "/agent", host="evil.example:8766")[0], 403)

        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "media"))
            with open(os.path.join(d, "media", "1_voice.wav"), "wb") as f:
                f.write(b"RIFFWAVE")
            with patch.object(server, "DATA", d):
                code, data, hdr = request(server.Handler, "GET", "/media/1_voice.wav?t=1")
                self.assertEqual((code, data), (200, b"RIFFWAVE"))
                self.assertEqual(hdr["Content-Type"], "audio/wav")

    def test_agent_api_routes_and_csrf_guard(self):
        chat = "g1@chatroom"
        cfg = {"chat_profiles": {chat: {"memory": True, "proactive": True, "timezone": "Asia/Shanghai"}},
               "proactive": {"timezone": "Asia/Shanghai"}}
        self.addCleanup(close_panel_store)
        with tempfile.TemporaryDirectory() as d, \
             patch.object(shared, "load_config", return_value=cfg), \
             patch.object(chats_api, "load_config", return_value=cfg), \
             patch.object(shared, "DATA", d), \
             patch.object(shared, "chat_name_map",
                          return_value={chat: {"chat": chat, "name": "测试群", "on": True}}):
            close_panel_store()
            code, raw, _ = request(server.Handler, "GET", "/api/agent/chats")
            self.assertEqual((code, json.loads(raw)["chats"][0]["name"]), (200, "测试群"))

            payload = json.dumps({"action": "add", "chat": chat, "category": "fact",
                                  "subject": "全群", "content": "周末爬山"}).encode()
            code, raw, _ = request(server.Handler, "POST", "/api/agent/fact", body=payload)
            self.assertEqual((code, json.loads(raw)["ok"]), (200, True))

            self.assertEqual(request(server.Handler, "POST", "/api/agent/fact", body=payload, ctype="text/plain")[0], 403)
            self.assertEqual(request(server.Handler, "GET", "/api/agent/chats", host="evil.example:8766")[0], 403)

            code, raw, _ = request(server.Handler, "GET", f"/api/agent/search?c={chat}&q=%E5%8C%BB%E9%99%A2")
            self.assertEqual(code, 200)
            self.assertIn("episodes", json.loads(raw))

    def test_panel_timezones_follow_host_for_audit_and_chat_for_schedules(self):
        """Panel audit timestamps (updated_local, last_fired_local, proactive_log, search messages) use the
        host clock, while chat-scoped schedules and expiry dates (trigger_local, valid_until_local) stay in
        the chat's timezone."""
        chat = "g_tz@chatroom"
        chat_tz_name = "Pacific/Kiritimati"  # UTC+14: distinct from typical host zones
        chat_tz = ZoneInfo(chat_tz_name)
        cfg = {"chat_profiles": {chat: {"memory": True, "proactive": True, "timezone": chat_tz_name}},
               "proactive": {"timezone": chat_tz_name}}
        ts = 1796399040.0  # fixed instant
        host_fmt = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        chat_fmt = datetime.datetime.fromtimestamp(ts, chat_tz).strftime("%Y-%m-%d %H:%M")
        self.assertNotEqual(host_fmt, chat_fmt)
        self.addCleanup(close_panel_store)
        with tempfile.TemporaryDirectory() as d, \
             patch.object(shared, "load_config", return_value=cfg), \
             patch.object(chats_api, "load_config", return_value=cfg), \
             patch.object(shared, "DATA", d), \
             patch.object(shared, "chat_name_map",
                          return_value={chat: {"chat": chat, "name": "时区群", "on": True}}):
            close_panel_store()
            st = shared.get_store()
            mid = st.add(chat, "user", "甲：去医院复查", at=ts, local_id=1, type="text")
            st.add_memory_raw(mid, chat, ts, "user", "甲：去医院复查")
            st.add_fact(chat, "ongoing", "周五去医院复查", subject="妈妈", valid_until=ts, at=ts)
            rid = st.add_reminder(chat, "explicit", "带身份证", trigger_at=ts, at=ts)
            st.update_reminder(rid, last_fired_at=ts, at=ts)
            st.log_proactive(chat, "reminder", "k1", "sent", "已提醒", at=ts)

            detail = chats_api.get_chat_detail(chat, cfg=cfg)
            self.assertEqual(detail["facts"][0]["updated_local"], host_fmt)
            self.assertEqual(detail["facts"][0]["valid_until_local"], chat_fmt)
            self.assertEqual(detail["reminders"][0]["trigger_local"], chat_fmt)
            self.assertEqual(detail["reminders"][0]["last_fired_local"], host_fmt)
            self.assertEqual(detail["proactive_log"][0]["time_local"], host_fmt)

            found = memory_api.search_chat_memory(chat, query="医院", cfg=cfg)
            self.assertEqual(found["messages"][0]["time_local"], host_fmt)

    def test_chat_cards_escape_untrusted_html_and_block_javascript_urls(self):
        script = r"""
const P = '<img src=x onerror=alert(1)><script>bad()</script>" onload="alert(1)" \'&';
const now = 1766000000;
const c = {
  chat: "g1@chatroom",
  name: P,
  bot_name: P,
  is_group: true,
  on: true,
  group_auto: true,
  threshold: 0.75,
  voice_threshold: 0.94,
  fact_thresholds: {},
  periods: [{ from: now - 3600, to: null, on: true }],
  items: [
    {
      kind: "switch", time: now - 100, on: true, by: P,
    },
    {
      kind: "msg", time: now - 90, type: "text", sender: P, text: P + " https://example.com/?a=1",
      quote: { sender: P, text: P },
      briefs: [P],
      progress: {
        state: "failed", note: P,
        steps: [{ name: P, tag: P, kind: P, note: P, state: "bad", start: 0, end: 1.2 }],
      },
      decision: {
        reply: true, to: P, kind: P, rule: P, reason: P, skipped: P,
        facts: {}, conf: {}, need: [], n: 2,
      },
    },
    {
      kind: "msg", time: now - 85, type: "text", sender: P, text: "scored decision",
      decision: {
        reply: true, to: P, kind: P, rule: P, reason: P, skipped: "",
        facts: { needs_response: 0.9 }, conf: { to: 0.9, kind: 0.9 },
        need: ["needs_response"], p: 0.9, th: 0.75, n: 1,
      },
    },
    {
      kind: "msg", time: now - 82, type: "text", sender: P, text: "failed judge",
      decision: { error: P, n: 2 },
    },
    {
      kind: "msg", time: now - 80, type: "app", sender: P,
      link: { url: "https://example.com/p?x=1", title: P, description: P, source: P },
    },
    {
      kind: "msg", time: now - 75, type: "app", sender: P,
      link: { url: "javascript:alert(1)", title: "点我 " + P, description: P, source: P },
    },
    {
      kind: "msg", time: now - 74, type: "app", sender: P, video: "v.mp4",
      link: { url: "JaVaScRiPt:alert(2)", title: "视频链接 " + P, description: P, source: P },
    },
    {
      kind: "msg", time: now - 73, type: "app", sender: P,
      link: { url: "data:text/html,<script>alert(3)</script>", title: "数据链接 " + P, source: P },
    },
    {
      kind: "msg", time: now - 70, type: "app", sender: P,
      red_packet: { wishing: P, state: "failed", why: P },
    },
    {
      kind: "msg", time: now - 60, type: "voice", sender: P, key: "v.wav", seconds: P,
      mandarin: P, stt_error: P,
      candidates: { [P]: P },
      stt_meta: { summary: P, title: P, scores: [{ label: P, value: 0.8 }] },
    },
    {
      kind: "msg", time: now - 50, type: "app", sender: P,
      finder: { author: P, desc: P, duration: 15 },
    },
    {
      kind: "msg", time: now - 40, type: "image", bot: true, image: "r.png",
      deep_analysis: true, report_title: P, text: P,
    },
    {
      kind: "msg", time: now - 30, type: "emoji", sender: P, emoji_img: "e.gif", emoji_desc: P,
    },
    {
      kind: "msg", time: now - 20, type: "text", bot: true, pending: true, pending_kind: "deep_analysis", text: P,
    },
  ],
};

state.sel = c.chat;
cv.data = c;
cv.search = { chat: c.chat, open: true, raw: "alert", terms: ["alert"], hits: [], idx: -1, curKey: "", listOpen: true, loading: false };
recomputeChatSearch(c, "input");

const chunks = [
  chatStatusHtml(c),
  chatSearchHtml(),
  chatSearchPopHtml(cv.search),
  ...c.items.map((it, idx) => it.kind === "switch"
    ? `<div class="sw">${esc(switchText(it))}</div>`
    : msgHtml(it, c, idx > 0 ? c.items[idx - 1] : null, { terms: ["alert"], itemIdx: idx })),
  ivThumbHtml({ who: P, time: now, src: '/media/r.png" onload="alert(1)' }, 0, true, 0),
];
const html = chunks.join("\n");

must(html.includes("&lt;img src=x onerror="), "payload should be present in escaped form");
must(html.includes("&quot; onload=&quot;"), "attribute quotes should be entity-escaped");
must(html.includes('href="https://example.com/p?x=1"'), "valid https linkCard should stay clickable");
must(!html.includes("<img src=x"), "raw injected <img> tag leaked into HTML");
must(!html.includes("<script>"), "raw injected <script> tag leaked into HTML");

const tagRe = /<([a-zA-Z][a-zA-Z0-9-]*)(\s[^>]*)?\/?>/g;
const attrRe = /\s*([a-zA-Z_:][a-zA-Z0-9_.:-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/gy;
let tm, tagCount = 0;
while ((tm = tagRe.exec(html)) !== null) {
  tagCount++;
  const tagName = tm[1].toLowerCase();
  const rawAttrs = (tm[2] || "").replace(/\/\s*$/, "").trim();
  must(!["script", "iframe", "object", "embed"].includes(tagName), "forbidden tag injected: <" + tagName + ">");
  attrRe.lastIndex = 0;
  while (attrRe.lastIndex < rawAttrs.length) {
    const start = attrRe.lastIndex;
    const am = attrRe.exec(rawAttrs);
    must(am && attrRe.lastIndex > start, "malformed attribute syntax in <" + tagName + ">: " + rawAttrs.slice(start));
    const name = am[1].toLowerCase();
    const val = am[2] ?? am[3] ?? am[4] ?? "";
    must(name !== "onload", "injected onload attribute on <" + tagName + ">: " + tm[0]);
    if (name === "onerror") {
      must(val === "this.classList.add('broken')", "unexpected onerror handler on <" + tagName + ">: " + val);
    }
    if (name === "href") {
      must(!/^\s*(?:javascript|data|vbscript):/i.test(val), "unsafe href scheme on <" + tagName + ">: " + val);
    }
    if (tagName === "img" && name === "src") {
      must(val !== "x", "injected <img src=x> tag leaked");
    }
  }
}
must(tagCount > 50, "expected rendered HTML tags to be inspected, saw " + tagCount);
"""
        run_ui_js(self, script)


class SettingsWhenTest(unittest.TestCase):
    def test_rows_show_only_in_the_modes_that_use_them(self):
        """schema `when`: a row is drawn hidden unless the saved settings use it, a global default also shows when one
        chat's own settings use it, and a control on the page shows or hides its rows before its save is back."""
        with open(os.path.join(ROOT, "config.toml"), "rb") as f:
            defaults = tomllib.load(f)
        preamble = r"""
const fake = {};  // data-path -> a control on the page
const box = { style: {}, querySelector: sel => fake[/data-path="([^"]+)"/.exec(sel)?.[1]] || null,
              querySelectorAll: () => Object.values(fake).filter(f => f.dataset.when) };
global.document = { querySelector: s => s === "#sysScroll" ? box : null, querySelectorAll: () => [], addEventListener() {} };
global.CSS = { escape: s => s };
"""
        script = r"""
const DEFAULTS = __DEFAULTS__;
const merge = (a, b) => { const o = structuredClone(a); for (const [k, v] of Object.entries(b))
  o[k] = isTable(v) && isTable(o[k]) ? merge(o[k], v) : v; return o; };
const use = (local, profiles = {}) => {
  state.config = { shared: merge(DEFAULTS, local), shared_local: local, shared_defaults: DEFAULTS,
                   local: { ...local, chat_profiles: profiles } };
  _folds.clear();
  const page = viewSysPage("group");
  return page + [..._folds.values()].map(f => f.body).join("");
};
// a setting row, or a long prompt's disclosure row (its editor is a page of its own)
const row = (html, path) => new RegExp(`<div class="set-row [^"]*(cfg-field|nav-row)[^>]*data-path="${path.replace(".", "\\.")}"[^>]*>`).exec(html)?.[0];
const hidden = (html, path) => { const r = row(html, path); must(r, path + " not drawn"); return / hidden>$/.test(r); };
const rowBody = (html, path) => { const r = row(html, path), i = html.indexOf(r);
  const j = html.indexOf('<div class="set-row ', i + r.length); return html.slice(i, j < 0 ? undefined : j); };
const offNote = (html, path) => /class="set-help when-off">([^<]*)</.exec(rowBody(html, path))?.[1] || "";

// 语音识别: 直接转写 shows the cloud's settings only; the external service's appear with it
let pg = use({ stt: { provider: "openai" } });
for (const p of ["stt.url", "stt.offline", "stt.fallback"]) must(hidden(pg, p), "openai: shows " + p);
for (const p of ["stt.provider", "stt.languages", "stt.prompt", "stt.timeout_seconds"]) must(!hidden(pg, p), "openai: hides " + p);
pg = use({ stt: { provider: "http", url: "http://127.0.0.1:1/t", fallback: "" } });
for (const p of ["stt.url", "stt.offline", "stt.fallback"]) must(!hidden(pg, p), "http: hides " + p);
for (const p of ["stt.languages", "stt.prompt"]) must(hidden(pg, p), "http without fallback: shows " + p);
must(!hidden(use({ stt: { provider: "http", url: "http://127.0.0.1:1/t" } }), "stt.prompt"), "the fallback's prompt is hidden");
pg = use({ stt: { provider: "openai", offline: true, url: "http://127.0.0.1:1/t" } });  // offline does nothing there
for (const p of ["stt.url", "stt.offline", "stt.fallback"]) must(hidden(pg, p), "openai with offline: shows " + p);

// 群聊: on its page the judge's rows follow 主动发言 and 判断模式; in 高级群聊与总结设置 (a page of its own, where
// those switches aren't) they stay, with a note naming the switch
pg = use({ group: { auto: false } });
for (const p of ["group.judge_api", "group.reply_threshold", "group.wait_seconds"]) must(hidden(pg, p), "auto off: shows " + p);
for (const p of ["group.cooldown_minutes", "group.fact_thresholds", "group.judge_prompt", "group.auto_prompt"])
  must(!hidden(pg, p) && offNote(pg, p).includes("「主动发言」没开"), "auto off, 高级: hides or says nothing for " + p);
must(!hidden(pg, "group.mention_prompt") && !offNote(pg, "group.mention_prompt") && !hidden(pg, "group.auto"),
     "auto off: hides an @ setting");
pg = use({ group: { judge_api: "responses" } });
must(hidden(pg, "group.reply_threshold") && !hidden(pg, "group.judge_prompt") && !offNote(pg, "group.judge_prompt"),
     "responses: thresholds still shown");
must(!hidden(pg, "group.fact_thresholds") && offNote(pg, "group.fact_thresholds").includes("「判断模式」是「模型判断」"),
     "responses, 高级: 分项阈值 hidden or unexplained");
// a long prompt is a disclosure row; its editor, a page of its own, grows with the text (no box to scroll)
must(pg.includes('data-sub="prompt:group.judge_prompt"') && !pg.includes("<textarea"), "prompt not a disclosure row");
state.sub = "prompt:group.judge_prompt";
const editor = viewSysPage("group");
state.sub = null;
must(editor.includes('class="ios-ta grow f-val"') && editor.includes('data-path="group.judge_prompt"') && editor.includes('class="subnav"'),
     "prompt editor page");
pg = use({ group: { auto: false } }, { "g@chatroom": { group: { auto: true } } });
for (const p of ["group.reply_threshold", "group.wait_seconds", "group.cooldown_minutes"])
  must(!hidden(pg, p) && !offNote(pg, p), "a chat's own 主动发言 hides or flags the default it uses: " + p);
const media = () => { _folds.clear(); const h = renderSchemaSections("media", SYS_PAGES.media.sections);
  return h + [..._folds.values()].map(f => f.body).join(""); };
use({ emoji: { enabled: false } });
must(hidden(media(), "emoji.send_enabled"), "stickers off: shows 允许发送 under the switch");
must(!hidden(media(), "emoji.min_gap_seconds") && offNote(media(), "emoji.min_gap_seconds").includes("「识别收到的表情包」没开"),
     "stickers off, 高级: hides or says nothing");
use({ emoji: { enabled: false } }, { "g@chatroom": { emoji: { enabled: true } } });  // set by hand in config.local.toml
must(!hidden(media(), "emoji.send_enabled") && !offNote(media(), "emoji.min_gap_seconds"), "a chat's own [emoji] table is missed");

// live: 外部 HTTP 服务 picked (its save may still be turned down for a missing url) shows the url at once
use({ stt: { provider: "openai" } });
// when: the controls on the row's own page (data-when), as settingRow writes it
const ctl = (path, type, value, when) => fake[path] = { dataset: { scope: "sys", path, type, ...(when && { when }) },
  hidden: Boolean(when), querySelector: () => ({ value }) };
ctl("stt.provider", "enum", "http");
ctl("stt.url", "str", "", "stt.provider");
ctl("stt.fallback", "enum", "", "stt.provider");
ctl("stt.prompt", "str", "x", "stt.provider,stt.fallback");
refreshWhen();
must(!fake["stt.url"].hidden && !fake["stt.fallback"].hidden && fake["stt.prompt"].hidden, "live: " + JSON.stringify(
  Object.fromEntries(Object.entries(fake).map(([k, f]) => [k, f.hidden]))));

// iOS fold: a row folds shut, changed back half-way it plays back, and redraws wait until it is done
(async () => {
state.view = "system";
global.getComputedStyle = () => ({ height: "44px", minHeight: "44px", paddingTop: "9px", paddingBottom: "9px", marginTop: "0px", marginBottom: "0px" });
let finish, reversed = 0, frames;
const el = { hidden: false, style: {}, animate: (kf, opt) => { frames = kf; return {
  finished: new Promise(res => { finish = res; }), reverse() { reversed++; }, cancel() {} }; } };
setShown(el, false);
must(frames[0].height === "44px" && frames[1].height === "0px" && !el.hidden && _foldsRunning.size === 1, "fold start");
setShown(el, false);
setShown(el, true);
must(reversed === 1 && el._fold.show, "a change back reverses the running fold");
must(!canRedraw() && box.style.overflowAnchor === "none", "a redraw (and scroll anchoring) waits for the fold");
finish();
await new Promise(res => setTimeout(res, 0));
must(!el.hidden && !el._fold && !_foldsRunning.size && el.style.overflow === "", "after the fold: shown, cleaned up");
must(canRedraw() && box.style.overflowAnchor === "", "redraws and anchoring back after the fold");
state.view = undefined;

// 模型与密钥: every role is listed (what turns one on is on another page); one nothing calls says 未使用 and when
// it is used, and isn't counted in the badge or put on 概览's list
const role = (id, label, in_use, extra = {}) => ({ id, label, in_use, description: "", needs: "generate",
  defaults: { use: id === "reply" ? "openai/x" : "reply" }, provider: "openai", key_set: true, model: "x", ...extra });
const models = { providers: [{ id: "openai", label: "OpenAI", used_by: ["回复"], set: true, can: [] },
                                { id: "siliconflow", label: "SiliconFlow", used_by: [], set: false, can: [] }],
                 roles: [role("reply", "回复", true), role("summary", "语音总结", true),
                         role("stt", "语音转写", false, { provider: "siliconflow", key_set: false, defaults: { use: "siliconflow/s" } }),
                         role("judge", "发言判断（模型）", false)] };
state.config = { ...state.config, models, bot_running: true };
state.sub = null; _folds.clear();
const mp = viewSystemModels(state.config) + [..._folds.values()].map(f => f.body).join("");
for (const id of ["summary", "stt", "judge"]) must(mp.includes(`data-sub="role:${id}"`), "role not listed: " + id);
const roleBody = id => { const i = mp.indexOf(`data-sub="role:${id}"`); return mp.slice(i, mp.indexOf('data-sub="', i + 10)); };
must(roleBody("stt").includes("未使用") && roleBody("stt").includes("当前没在用：「识别模式」选直接转写"), "stt: not marked unused");
must(roleBody("judge").includes("「判断模式」选「模型判断」") && !roleBody("summary").includes("未使用"), "judge / summary marks");
must(mp.includes("默认同时服务回复、语音总结、发言判断（模型）；"), "主力模型 note");
must(sysCategoryBadges(state.config).models === 0, "an unused role's missing key counts in the badge");
must(!setupTodo().some(t => t.title.includes("SiliconFlow")), "概览 asks for a key nothing uses");
state.sub = "role:stt";
must(viewSystemModels(state.config).includes("模型选择") && viewSystemModels(state.config).includes('class="idlebox"'),
     "an unused role's page doesn't say so");
state.sub = null;

// a chat's 配置: its own 主动发言 decides
state.detail = { chat: "g@chatroom", is_group: true, name: "群", on: true, profile: { group: { auto: false } } };
state.config.local.chat_profiles = {};
_folds.clear();
const chatPg = viewChatConfig(state.detail, state.config) + [..._folds.values()].map(f => f.body).join("");
must(hidden(chatPg, "group.reply_threshold"), "chat auto off: shows 发言阈值 under the switch");
for (const p of ["group.wait_seconds", "group.judge_api"])  // its 高级设置: a page of its own
  must(!hidden(chatPg, p) && offNote(chatPg, p) === "当前不生效：「主动发言」没开", "chat auto off, 高级: " + p);
must(!hidden(chatPg, "group.auto") && !hidden(chatPg, "group.names"), "chat: hides an @ setting");
// a chat's row that only a 系统设定 switch turns off: it stays, and says where that switch is
must(!offNote(chatPg, "emoji.send_enabled"), "chat: 发送表情包 flagged while stickers are on");
state.config.shared.emoji.enabled = false;
_folds.clear();
const chatPgOff = viewChatConfig(state.detail, state.config);
must(!hidden(chatPgOff, "emoji.send_enabled") && offNote(chatPgOff, "emoji.send_enabled") === "当前不生效：系统设定里「识别收到的表情包」没开",
     "chat: 发送表情包 hidden by a 系统设定 switch, or not said where: " + offNote(chatPgOff, "emoji.send_enabled"));
})().catch(e => { console.error(e); process.exit(1); });
""".replace("__DEFAULTS__", json.dumps(defaults, ensure_ascii=False))
        run_ui_js(self, script, preamble=preamble)


class ChatPickerTest(unittest.TestCase):
    """The 「+」 picker: /api/agent/directory marks the chats already watched; its rows say so."""

    ROWS = [{"chat": "g@chatroom", "name": "一家人", "is_group": True, "at": 1.0},
            {"chat": "wxid_mom", "name": "妈妈", "is_group": False, "at": None},
            {"chat": "wxid_amy", "name": "Amy", "is_group": False, "at": None}]

    def test_marks_watched_chats_by_id_or_name(self):
        cfg = {"chats": ["妈妈"], "mention": [], "listen": ["g@chatroom"]}
        d = chats_api.chat_directory(cfg, fetch=lambda c: [dict(r) for r in self.ROWS])
        self.assertIsNone(d["error"])
        self.assertEqual([r["watched"] for r in d["chats"]], [True, True, False])

    def test_transport_errors_come_back_as_text(self):
        def no_account(c):
            raise SystemExit("agent-wechat has no account yet")
        def down(c):
            raise ConnectionError("refused")
        for fetch, want in ((no_account, "agent-wechat has no account yet"), (down, "读取微信通讯录失败：refused")):
            self.assertEqual(chats_api.chat_directory({}, fetch=fetch), {"chats": [], "error": want})

    def test_row_html(self):
        run_ui_js(self, """
const added = pickerRowHtml({ chat: "g@chatroom", name: "<b>群</b>", is_group: true, at: null, watched: true });
must(added.includes("pk-row added on") && added.includes("已添加"), added);
must(added.includes("&lt;b&gt;群&lt;/b&gt;") && added.includes("群聊"), "name escaped, group label: " + added);
const free = pickerRowHtml({ chat: "wxid_amy", name: "Amy", is_group: false, at: null, watched: false });
must(!free.includes(" on ") && free.includes(">Amy</span>") && !free.includes(">A</span>") && free.includes("单聊"), free);
picker.picked.add("wxid_amy");
must(pickerRowHtml({ chat: "wxid_amy", name: "Amy", is_group: false, at: null }).includes('aria-selected="true"'), "picked");
""")


class ApiRoutesTest(unittest.TestCase):
    def test_every_route_is_one_modules_and_reaches_a_patched_handler(self):
        """Each path belongs to one panel/api module, and a route calls the module's function as it is when the
        request comes: a test that patches it (to write into a temp dir) is what answers, never the real one."""
        from panel import api
        for table in ("GET", "POST"):
            paths = [p for m in api.MODULES for p in getattr(m, table)]
            self.assertEqual(len(paths), len(set(paths)), table)
        seen = []
        with patch.object(api.config, "save_system_config", lambda r: seen.append(r) or {"ok": True}), \
             patch.object(api.chats, "list_chats", return_value=[{"chat": "x"}]):
            code, raw, _ = request(server.Handler, "POST", "/api/agent/config/system", body=b'{"updates": {}}')
            self.assertEqual((code, seen), (200, [{"updates": {}}]))
            code, raw, _ = request(server.Handler, "GET", "/api/agent/chats")
            self.assertEqual((code, json.loads(raw)), (200, {"chats": [{"chat": "x"}]}))


class ServeTest(unittest.TestCase):
    def test_serve_creates_data_dir(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "data", "bot.db")
            sink = MagicMock()
            with patch.object(shared, "DATA", os.path.join(d, "data")), \
                 patch.object(shared, "_STORE", None), patch.object(server.usage, "set_sink", sink), \
                 patch("wxbot.app.housekeeping.start"), patch.object(server, "ThreadingHTTPServer") as srv:
                server.serve(0)
                self.addCleanup(sink.call_args[0][0].__self__.db.close)
                self.assertTrue(os.path.isfile(db))
                srv.return_value.serve_forever.assert_called_once()


class SourceQrEndpointsTest(unittest.TestCase):
    def setUp(self):
        from ai import keys
        from panel.api import sources

        auth_envs = [keys.NAMES[k] for s in sources.all_sources().values() for k in s.auth.keys]
        self.root, self.keys_file = isolate_keys(self, *auth_envs, "OPENAI_API_KEY",
                                                 initial='# test keys\nopenai_api_key = "sk-test"\n')
        with open(os.path.join(self.root, "config.toml"), "w", encoding="utf-8") as f:
            f.write("".join(f"[links.{s}]\nenabled = true\n" for s in ("bili", "weibo", "zhihu")))
        _, self.st = temp_store(self)
        for p in (patch.object(credentials, "ROOT", self.root),
                  patch.object(shared, "get_store", return_value=self.st),
                  patch.object(shared, "chat_name_map", return_value={})):
            p.start()
            self.addCleanup(p.stop)

    def _post(self, path: str, payload: dict):
        return request(server.Handler, "POST", path, body=json.dumps(payload).encode())

    def test_guards_and_validation(self):
        # Cross-site / bad content-type guards on generic source auth endpoint
        self.assertEqual(request(server.Handler, "POST", "/api/agent/source/qr/start",
                                 body=b"{}", host="evil.example:8766")[0], 403)
        self.assertEqual(request(server.Handler, "POST", "/api/agent/source/qr/start",
                                 body=b"{}", ctype="text/plain")[0], 403)

        # Unknown source and non-QR / no-auth source return 400
        self.assertEqual(self._post("/api/agent/source/qr/start", {"source": "no_such_site"})[0], 400)
        for path, body in (("/api/agent/source/qr/start", {"source": "xhs"}),
                           ("/api/agent/source/qr/poll", {"source": "xhs", "token": "t"}),
                           ("/api/agent/source/qr/cancel", {"source": "xhs", "token": "t"}),
                           ("/api/agent/source/logout", {"source": "xhs"})):
            self.assertEqual(self._post(path, body)[0], 400, path)

        # Env-provided keys block start, poll, and logout (including secondary multi-key env var)
        for env_k in ("BILIBILI_REFRESH_TOKEN", "BILIBILI_COOKIE"):
            with patch.dict(os.environ, {env_k: "from_env"}):
                self.assertEqual(self._post("/api/agent/source/qr/start", {"source": "bili"})[0], 400)
                self.assertEqual(self._post("/api/agent/source/qr/poll", {"source": "bili", "token": "t"})[0], 400)
                self.assertEqual(self._post("/api/agent/source/logout", {"source": "bili"})[0], 400)

    def test_secret_and_source_check_http_wiring(self):
        from ai import keys
        from panel.api import sources

        # QR-only site refuses manual cookie paste via /api/agent/secret
        self.assertEqual(self._post("/api/agent/secret", {"key": "bilibili_cookie", "value": "SESSDATA=x"})[0], 400)
        self.assertEqual(self._post("/api/agent/secret", {"key": "weibo_cookie", "remove": True})[0], 400)

        # Zhihu paste cancels any open login window, never echoes secret, and pairs with /source/check + /logout
        bare_zc0 = "2|1:0|10:1700000000|4:z_c0|92:SECRET_ZHIHU_B64=|abcdef0123"
        canceled = []
        with patch.object(sys, "platform", "darwin"), \
             patch.object(sources.get("zhihu").auth, "qr_cancel", side_effect=canceled.append):
            code, raw, _ = self._post("/api/agent/secret", {"key": "zhihu_cookie", "value": f"Cookie: {bare_zc0}\n"})
        self.assertEqual((code, canceled), (200, [""]))
        self.assertNotIn("SECRET_ZHIHU_B64", raw.decode("utf-8"))
        self.assertEqual(keys.get("zhihu_cookie"), bare_zc0)
        zh_desc = next(s for s in json.loads(raw)["config"]["sources"] if s["id"] == "zhihu")
        self.assertTrue(zh_desc["auth"]["set"] and zh_desc["qr_login"])
        self.assertEqual((zh_desc["auth"]["paste"]["key"], zh_desc["qr_mode"]), ("zhihu_cookie", "window"))

        with patch.object(sources.get("zhihu").auth, "check", return_value={"ok": True, "detail": "已登录：知乎用户"}):
            code, raw, _ = self._post("/api/agent/source/check", {"source": "zhihu"})
        self.assertEqual((code, json.loads(raw)["check"]["detail"]), (200, "已登录：知乎用户"))

        code, raw, _ = self._post("/api/agent/source/logout", {"source": "zhihu"})
        self.assertEqual((code, keys.get("zhihu_cookie")), (200, ""))

        code, raw, _ = self._post("/api/agent/secret", {"key": "openai_api_key", "value": "sk-updated"})
        self.assertEqual((code, keys.get("openai_api_key")), (200, "sk-updated"))
        self.assertNotIn("sk-updated", raw.decode("utf-8"))

    def test_qr_lifecycle_inline_svg_and_window_modes(self):
        from urllib.parse import unquote

        from ai import keys
        from panel.api import sources
        from wxbot.readers import bili, weibo

        runtime.set_store(self.st)
        self.addCleanup(runtime.set_store, None)

        # 1) Inline SVG mode (bili): start renders data-URL SVG, waiting doesn't write keys, ok saves + clears relogin
        bili_src = sources.get("bili")
        qr_key = "0123456789abcdef0123456789abcdef"
        qr_url = f"https://account.bilibili.com/h5/account-h5/auth/scan-web?navhide=1&qrcode_key={qr_key}&from="
        with patch.object(bili_src.auth, "qr_start", return_value={"token": qr_key, "url": qr_url}):
            code, raw, hdr = self._post("/api/agent/source/qr/start", {"source": "bili"})
        self.assertEqual(code, 200)
        self.assertTrue(hdr["Content-Type"].startswith("application/json"))
        body = json.loads(raw)
        self.assertEqual((body["ok"], body["source"], body["token"]), (True, "bili", qr_key))
        self.assertTrue(body["image"].startswith("data:image/svg+xml;charset=utf-8,"))
        svg = unquote(body["image"].split(",", 1)[1])
        self.assertIn("<svg", svg)
        self.assertIn("viewBox=", svg)

        self.assertEqual(self._post("/api/agent/source/qr/poll", {"source": "bili", "token": "bad!"})[0], 400)
        with patch.object(bili_src.auth, "qr_poll", return_value={"state": "waiting", "detail": "等待扫码"}):
            code, raw, _ = self._post("/api/agent/source/qr/poll", {"source": "bili", "token": qr_key})
        self.assertEqual((code, json.loads(raw)), (200, {"ok": True, "state": "waiting", "detail": "等待扫码"}))
        self.assertEqual(keys.get("bilibili_cookie"), "")

        bili._record_relogin(self.st, {}, "需要重新扫码登录（B站登录已失效）", 100.0)
        self.assertTrue(sources.descriptor(bili_src, {}, self.st)["attention"])
        sess_cookie = "SESSDATA=secret_qr_sess; bili_jct=secret_qr_jct; DedeUserID=999; DedeUserID__ckMd5=ck9; sid=s9"
        sess_rt = "secret_qr_refresh_token"

        def fake_bili_poll(tok):
            self.assertEqual(tok, qr_key)
            bili.save_session(sess_cookie, sess_rt)
            return {"state": "ok", "detail": "登录成功"}

        with patch.object(bili_src.auth, "qr_poll", side_effect=fake_bili_poll), \
             patch.object(bili_src.auth, "check", return_value={"ok": True, "detail": "已登录：测试UP主"}):
            code, raw, _ = self._post("/api/agent/source/qr/poll", {"source": "bili", "token": qr_key})
        text = raw.decode("utf-8")
        for secret in ("secret_qr_sess", "secret_qr_jct", "secret_qr_refresh_token", "bilibili_refresh_token"):
            self.assertNotIn(secret, text)
        res = json.loads(text)
        self.assertEqual((code, res["state"], res["check"]["detail"]), (200, "ok", "已登录：测试UP主"))
        self.assertEqual((keys.get("bilibili_cookie"), keys.get("bilibili_refresh_token")), (sess_cookie, sess_rt))
        b_desc = next(s for s in res["config"]["sources"] if s["id"] == "bili")
        self.assertFalse(b_desc["attention"])
        self.assertNotIn("relogin", b_desc)

        bili._record_relogin(self.st, {}, "需要重新扫码登录（B站登录已失效）", 200.0)
        code, raw, _ = self._post("/api/agent/source/logout", {"source": "bili"})
        self.assertEqual((code, keys.get("bilibili_cookie"), keys.get("bilibili_refresh_token"),
                          bili.relogin_needed(self.st)), (200, "", "", ""))
        b_after = next(s for s in json.loads(raw)["config"]["sources"] if s["id"] == "bili")
        self.assertFalse(b_after["auth"]["set"] or b_after["attention"])
        self.assertIsNone(b_after["last_check"])

        # 2) Window mode (weibo): start returns mode="window", cancel delegates, ok saves, logout fires on_logout
        wb_src = sources.get("weibo")
        tok = "weibo_win_tok_12345678"
        with patch.object(wb_src.auth, "qr_start", return_value={"token": tok, "mode": "window", "detail": "已打开登录窗口"}):
            code, raw, _ = self._post("/api/agent/source/qr/start", {"source": "weibo"})
        self.assertEqual((code, json.loads(raw)), (
            200, {"ok": True, "source": "weibo", "token": tok, "mode": "window", "image": "", "detail": "已打开登录窗口"}))

        canceled = []
        with patch.object(wb_src.auth, "qr_cancel", side_effect=canceled.append):
            code, raw, _ = self._post("/api/agent/source/qr/cancel", {"source": "weibo", "token": tok})
        self.assertEqual((code, json.loads(raw), canceled), (200, {"ok": True}, [tok]))
        self.assertEqual(self._post("/api/agent/source/qr/poll", {"source": "weibo", "token": "bad!"})[0], 400)

        with patch.object(wb_src.auth, "qr_poll", return_value={"state": "canceled", "detail": "已关闭登录窗口"}):
            code, raw, _ = self._post("/api/agent/source/qr/poll", {"source": "weibo", "token": tok})
        self.assertEqual((code, json.loads(raw), keys.get("weibo_cookie")),
                         (200, {"ok": True, "state": "canceled", "detail": "已关闭登录窗口"}, ""))

        runtime.record(wb_src.id, "登录已失效")
        wb_cookie = "SUB=_2A25_WB_SECRET; SUBP=0033_WB_SECRET; SSOLoginState=1796088340"

        def fake_wb_poll(t):
            self.assertEqual(t, tok)
            weibo.save_session(wb_cookie)
            return {"state": "ok", "detail": "登录成功"}

        with patch.object(sys, "platform", "darwin"), \
             patch.object(wb_src.auth, "qr_poll", side_effect=fake_wb_poll), \
             patch.object(wb_src.auth, "check", return_value={"ok": True, "detail": "已登录：微博测试号"}):
            code, raw, _ = self._post("/api/agent/source/qr/poll", {"source": "weibo", "token": tok})
        self.assertEqual(code, 200)
        self.assertNotIn("_2A25_WB_SECRET", raw.decode("utf-8"))
        res = json.loads(raw)
        self.assertEqual((res["state"], res["check"]["detail"], keys.get("weibo_cookie")),
                         ("ok", "已登录：微博测试号", wb_cookie))
        w_desc = next(s for s in res["config"]["sources"] if s["id"] == "weibo")
        self.assertFalse(w_desc["attention"])
        self.assertEqual((w_desc["qr_mode"], w_desc["auth"]["set"]), ("window", True))

        logged_out = []
        with patch.object(wb_src.auth, "on_logout", side_effect=logged_out.append):
            code, raw, _ = self._post("/api/agent/source/logout", {"source": "weibo"})
        self.assertEqual((code, keys.get("weibo_cookie"), len(logged_out)), (200, "", 1))
        self.assertFalse(next(s for s in json.loads(raw)["config"]["sources"] if s["id"] == "weibo")["auth"]["set"])

    def test_save_secret_and_logout_cancel_qr_session_before_modifying_keys(self):
        from ai import keys
        from panel.api import sources

        # 1) save_secret cancels active QR session BEFORE writing secrets/keys.toml
        zh_src = sources.get("zhihu")
        bare_zc0 = "2|1:0|10:1700000000|4:z_c0|92:ORDER_TEST_B64=|abcdef0123"
        events: list[str] = []
        orig_set_value = keys.set_value

        def spy_set_value(name, value):
            events.append(f"set_value:{name}")
            return orig_set_value(name, value)

        with patch.object(zh_src.auth, "qr_cancel", side_effect=lambda tok="": events.append(f"qr_cancel:{tok}")), \
             patch.object(credentials.ai_keys, "set_value", side_effect=spy_set_value):
            code, _, _ = self._post("/api/agent/secret", {"key": "zhihu_cookie", "value": bare_zc0})
        self.assertEqual(code, 200)
        self.assertEqual(events, ["qr_cancel:", "set_value:zhihu_cookie"])

        # 2) logout_source cancels active QR session & fires on_logout BEFORE clearing secrets/keys.toml
        events.clear()
        dy_src = sources.get("douyin")
        orig_set_values = keys.set_values

        def spy_set_values(mapping):
            events.append(f"set_values:{','.join(sorted(mapping))}")
            return orig_set_values(mapping)

        with patch.object(dy_src.auth, "qr_cancel", side_effect=lambda tok="": events.append(f"qr_cancel:{tok}")), \
             patch.object(dy_src.auth, "on_logout", side_effect=lambda _st: events.append("on_logout")), \
             patch.object(credentials.ai_keys, "set_values", side_effect=spy_set_values):
            code, _, _ = self._post("/api/agent/source/logout", {"source": "douyin"})
        self.assertEqual(code, 200)
        self.assertEqual(events, ["qr_cancel:", "on_logout", "set_values:douyin_cookie"])

    def test_remote_login_routes_csrf_linux_descriptor_and_no_manual_paste(self):
        from ai import keys
        from panel.api import sources
        from wxbot.readers import douyin

        # 1) CSRF / Host & Content-Type guards cover new /frame and /input routes
        for path in ("/api/agent/source/qr/frame", "/api/agent/source/qr/input"):
            self.assertEqual(request(server.Handler, "POST", path, body=b"{}", host="evil.example:8766")[0], 403, path)
            self.assertEqual(request(server.Handler, "POST", path, body=b"{}", ctype="text/plain")[0], 403, path)

        # 2) Non-remote source & invalid params return 400
        self.assertEqual(self._post("/api/agent/source/qr/frame", {"source": "bili", "token": "t"})[0], 400)
        self.assertEqual(self._post("/api/agent/source/qr/input", {"source": "bili", "token": "t", "events": []})[0], 400)
        for bad_after in (-1, "0", True):
            self.assertEqual(
                self._post("/api/agent/source/qr/frame", {"source": "douyin", "token": "tok_12345678", "after": bad_after})[0],
                400,
            )
        self.assertEqual(
            self._post("/api/agent/source/qr/input", {"source": "douyin", "token": "tok_12345678", "events": "bad"})[0],
            400,
        )

        # 3) On Linux: sources.descriptor() maps window -> remote, respects WXBOT_REMOTE_LOGIN_SITES,
        #    and weibo + douyin STILL reject manual Cookie paste!
        with patch.object(sys, "platform", "linux"):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WXBOT_REMOTE_LOGIN_SITES", None)
                for sid in ("zhihu", "weibo", "douyin"):
                    d = sources.descriptor(sources.get(sid), {}, self.st)
                    self.assertEqual((d["qr_login"], d.get("qr_mode")), (True, "remote"), sid)
                bili_d = sources.descriptor(sources.get("bili"), {}, self.st)
                self.assertTrue(bili_d["qr_login"])
                self.assertNotIn("qr_mode", bili_d)

            with patch.dict(os.environ, {"WXBOT_REMOTE_LOGIN_SITES": "zhihu"}, clear=False):
                zh_d = sources.descriptor(sources.get("zhihu"), {}, self.st)
                wb_d = sources.descriptor(sources.get("weibo"), {}, self.st)
                dy_d = sources.descriptor(sources.get("douyin"), {}, self.st)
                self.assertEqual((zh_d["qr_login"], zh_d.get("qr_mode")), (True, "remote"))
                self.assertEqual((wb_d["qr_login"], wb_d.get("qr_mode")), (False, None))
                self.assertEqual((dy_d["qr_login"], dy_d.get("qr_mode")), (False, None))

            # CRITICAL: weibo and douyin MUST continue rejecting manual Cookie paste on Linux
            for key in ("weibo_cookie", "douyin_cookie"):
                self.assertEqual(self._post("/api/agent/secret", {"key": key, "value": "sessionid=abc"})[0], 400, key)
                self.assertEqual(self._post("/api/agent/secret", {"key": key, "remove": True})[0], 400, key)
                self.assertNotIn("paste", sources.descriptor(sources.get(key.split("_")[0]), {}, self.st)["auth"])

            # 4) End-to-end HTTP routes for remote mode (douyin)
            dy_src = sources.get("douyin")
            tok = "douyin_remote_tok_123456"
            with patch.object(dy_src.auth, "qr_start", return_value={
                "token": tok, "mode": "remote", "width": 920, "height": 680, "detail": "已在面板打开远程登录",
            }):
                code, raw, _ = self._post("/api/agent/source/qr/start", {"source": "douyin"})
            self.assertEqual((code, json.loads(raw)), (200, {
                "ok": True, "source": "douyin", "token": tok, "mode": "remote",
                "width": 920, "height": 680, "image": "", "detail": "已在面板打开远程登录",
            }))

            frame_calls = []
            def fake_frame(t, after):
                frame_calls.append((t, after))
                return {
                    "state": "waiting", "changed": True, "seq": 1, "width": 920, "height": 680,
                    "url": "https://www.douyin.com/", "image": "data:image/jpeg;base64,AA==", "detail": "",
                }

            with patch.object(dy_src.auth, "qr_frame", side_effect=fake_frame):
                code, raw, _ = self._post("/api/agent/source/qr/frame", {"source": "douyin", "token": tok, "after": 0})
            self.assertEqual((code, frame_calls), (200, [(tok, 0)]))
            fbody = json.loads(raw)
            self.assertEqual((fbody["ok"], fbody["changed"], fbody["seq"], fbody["url"]),
                             (True, True, 1, "https://www.douyin.com/"))

            input_calls = []
            def fake_input(t, evs):
                input_calls.append((t, evs))
                return {"ok": True, "accepted": len(evs)}

            evs = [{"type": "mousedown", "x": 100, "y": 200, "button": "left"}, {"type": "mouseup", "x": 100, "y": 200, "button": "left"}]
            with patch.object(dy_src.auth, "qr_input", side_effect=fake_input):
                code, raw, _ = self._post("/api/agent/source/qr/input", {"source": "douyin", "token": tok, "events": evs})
            self.assertEqual((code, json.loads(raw), input_calls), (200, {"ok": True, "accepted": 2}, [(tok, evs)]))

            with patch.object(dy_src.auth, "qr_input", side_effect=ValueError("不支持的按键")):
                self.assertEqual(
                    self._post("/api/agent/source/qr/input", {"source": "douyin", "token": tok, "events": [{"type": "key", "key": "F12"}]})[0],
                    400,
                )

            dy_cookie = "sessionid=dy_remote_secret_1; ttwid=tt_1"
            def fake_dy_poll(t):
                self.assertEqual(t, tok)
                douyin.save_session(dy_cookie)
                return {"state": "ok", "detail": "登录成功"}

            with patch.object(dy_src.auth, "qr_poll", side_effect=fake_dy_poll), \
                 patch.object(dy_src.auth, "check", return_value={"ok": True, "detail": "已登录：抖音测试号"}):
                code, raw, _ = self._post("/api/agent/source/qr/poll", {"source": "douyin", "token": tok})
            self.assertEqual(code, 200)
            self.assertNotIn("dy_remote_secret_1", raw.decode("utf-8"))
            res = json.loads(raw)
            self.assertEqual((res["state"], res["check"]["detail"], keys.get("douyin_cookie")),
                             ("ok", "已登录：抖音测试号", dy_cookie))
            dy_desc = next(s for s in res["config"]["sources"] if s["id"] == "douyin")
            self.assertEqual((dy_desc["qr_mode"], dy_desc["auth"]["set"]), ("remote", True))

        with patch.object(sys, "platform", "win32"):
            d_win = sources.descriptor(sources.get("douyin"), {}, self.st)
            self.assertEqual((d_win["qr_login"], d_win.get("qr_mode")), (False, None))

    def test_remote_login_ui_modal_frames_input_batching_close_and_pagehide(self):
        with open(os.path.join(server.UI, "index.html"), encoding="utf-8") as f:
            index_html = f.read()
        self.assertIn('<div id="remoteLogin" class="rl-root" hidden></div>', index_html)

        preamble = r"""
const winListeners = {};
global.window = {
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
};
"""
        script = r"""
const docListeners = {};
const screenListeners = {};
let capturedPid = null, releasedPid = null;
const screenEl = {
  src: "",
  getBoundingClientRect: () => ({ left: 10, top: 20, width: 460, height: 340 }),
  addEventListener(ev, fn) { (screenListeners[ev] = screenListeners[ev] || []).push(fn); },
  setPointerCapture(id) { capturedPid = id; },
  releasePointerCapture(id) { releasedPid = id; },
};
const hostEl = { textContent: "" };
const statusEl = { innerHTML: "" };
const ovEl = { hidden: false, innerHTML: "" };
const frameEl = { style: { props: {}, setProperty(k, v) { this.props[k] = v; } } };
const textInEl = { value: "" };
const rootEl = {
  hidden: true,
  innerHTML: "",
  classList: { add() {}, remove() {} },
};
const qrRowEl = { dataset: { source: "douyin" }, innerHTML: "" };
const nodes = {
  "#remoteLogin": rootEl,
  "#rlScreen": screenEl,
  "#rlHost": hostEl,
  "#rlStatus": statusEl,
  "#rlOverlay": ovEl,
  "#rlFrame": frameEl,
  "#rlTextInput": textInEl,
  "#sourceQrRow": qrRowEl,
};
document.querySelector = sel => nodes[sel] || null;
document.addEventListener = (ev, fn) => { docListeners[ev] = fn; };
document.removeEventListener = ev => { delete docListeners[ev]; };

const toasts = [];
toast = msg => toasts.push(msg);
renderSidebar = () => {};
renderSystemHeader = () => {};
renderSystemConfig = () => {};

const fetchCalls = [];
fetch = async (url, opt) => { fetchCalls.push([url, opt]); return { ok: true, json: async () => ({ ok: true }) }; };

state.view = "system";
state.sysTab = "media";
state.sub = "source:douyin";
state.config = {
  sources: [{ id: "douyin", name: "抖音", qr_login: true, qr_mode: "remote", auth: { set: false, env: false } }],
  available_plugins: [],
  models: {},
};

(async () => {
  const inputBatches = [];
  const frameCalls = [];
  let pollCalls = 0;
  let releaseSecondFrame;
  const secondFrameGate = new Promise(r => { releaseSecondFrame = r; });

  api = async (url, body) => {
    if (url === "/api/agent/source/qr/start") {
      return { ok: true, source: "douyin", token: "tok_remote_1", mode: "remote", width: 920, height: 680, image: "", detail: "已打开远程登录" };
    }
    if (url === "/api/agent/source/qr/frame") {
      frameCalls.push(body);
      if (frameCalls.length === 1) {
        return {
          ok: true, state: "waiting", changed: true, seq: 1, width: 920, height: 680,
          url: "https://www.douyin.com/login?foo=1", image: "data:image/jpeg;base64,FRAME1", detail: "",
        };
      }
      await secondFrameGate;
      return {
        ok: true, state: "ok", changed: false, seq: 1, width: 920, height: 680,
        url: "https://www.douyin.com/login?foo=1", image: "", detail: "登录成功",
      };
    }
    if (url === "/api/agent/source/qr/input") {
      inputBatches.push(body.events);
      return { ok: true, accepted: body.events.length };
    }
    if (url === "/api/agent/source/qr/poll") {
      pollCalls++;
      return {
        ok: true, state: "ok", detail: "已登录：测试号", check: { ok: true, detail: "已登录：测试号" },
        config: { ...state.config, sources: [{ id: "douyin", name: "抖音", qr_login: true, qr_mode: "remote", auth: { set: true, env: false } }] },
      };
    }
    throw new Error("unexpected api: " + url);
  };

  await startSourceQr("douyin");
  // Wait for first frame response
  await new Promise(r => setTimeout(r, 10));
  must(!rootEl.hidden && _rl.open, "remote modal should open");
  must(rootEl.innerHTML.includes("抖音扫码登录") && rootEl.innerHTML.includes('class="rl-host'), "title + host pill");
  must(!rootEl.innerHTML.includes('id="rlHost" type='), "host pill must be read-only");
  must(rootEl.innerHTML.includes("刷新") && rootEl.innerHTML.includes("回登录页") && rootEl.innerHTML.includes("关闭"), "top controls");
  must(screenEl.src === "data:image/jpeg;base64,FRAME1", "screen src updated: " + screenEl.src);
  must(hostEl.textContent === "www.douyin.com", "host badge parsed: " + hostEl.textContent);
  must(ovEl.hidden === true, "loading overlay hidden after first frame");
  must(frameCalls.length >= 2 && frameCalls[0].after === 0 && frameCalls[1].after === 1, "frame seq advanced");

  // Slider drag: pointerdown maps 0.5x rect -> (100, 200), rapid moves batch over ~40ms, pointerup flushes immediately
  screenListeners.pointerdown[0]({ pointerId: 7, button: 0, clientX: 60, clientY: 120, preventDefault() {} });
  must(capturedPid === 7, "setPointerCapture");
  screenListeners.pointermove[0]({ pointerId: 7, clientX: 110, clientY: 120, preventDefault() {} });
  screenListeners.pointermove[0]({ pointerId: 7, clientX: 160, clientY: 120, preventDefault() {} });
  await new Promise(r => setTimeout(r, 55));
  screenListeners.pointermove[0]({ pointerId: 7, clientX: 210, clientY: 120, preventDefault() {} });
  screenListeners.pointerup[0]({ pointerId: 7, button: 0, clientX: 210, clientY: 120, preventDefault() {} });
  must(releasedPid === 7, "releasePointerCapture");
  await new Promise(r => setTimeout(r, 15));

  const flat = inputBatches.flat();
  must(flat[0].type === "mousedown" && flat[0].x === 100 && flat[0].y === 200 && flat[0].button === "left", "mapped mousedown: " + JSON.stringify(flat[0]));
  must(flat.some(e => e.type === "mousemove" && e.x === 200 && e.y === 200), "batched mousemove 1");
  must(flat.some(e => e.type === "mousemove" && e.x === 300 && e.y === 200), "batched mousemove 2");
  must(flat[flat.length - 1].type === "mouseup" && flat[flat.length - 1].x === 400 && flat[flat.length - 1].y === 200, "flushed mouseup");
  // The two rapid moves before the 40ms timer were batched into ONE request, not two
  const moveBatch = inputBatches.find(b => b.length >= 2 && b[0].type === "mousemove" && b[1].type === "mousemove");
  must(Boolean(moveBatch), "rapid pointermove events were batched: " + JSON.stringify(inputBatches));

  // Wheel + bottom text bar + control buttons
  inputBatches.length = 0;
  screenListeners.wheel[0]({ deltaX: 0, deltaY: 180, preventDefault() {} });
  textInEl.value = "123\x00456";
  sendRemoteText();
  must(textInEl.value === "", "input cleared after send");
  sendRemoteKey("Enter");
  sendRemoteKey("Backspace");
  sendRemoteControl("reload");
  sendRemoteControl("home");
  await new Promise(r => setTimeout(r, 15));
  const extra = inputBatches.flat();
  must(extra.some(e => e.type === "wheel" && e.dy === 180), "wheel forwarded");
  must(extra.some(e => e.type === "type" && e.text === "123456"), "text sanitized + sent");
  must(extra.some(e => e.type === "key" && e.key === "Enter"), "Enter key");
  must(extra.some(e => e.type === "key" && e.key === "Backspace"), "Backspace key");
  must(extra.some(e => e.type === "reload") && extra.some(e => e.type === "home"), "reload & home");

  // Completing login wakes poll immediately, closes modal, and does NOT send /cancel
  releaseSecondFrame();
  await new Promise(r => setTimeout(r, 20));
  must(pollCalls === 1, "poll invoked immediately on non-waiting frame: " + pollCalls);
  must(rootEl.hidden && !_rl.open && !_sourceQr.open, "modal closed on ok");
  must(state.config.sources[0].auth.set === true, "config refreshed");
  must(toasts.includes("已登录：测试号"), "toast shown");
  must(fetchCalls.length === 0, "ok must not send cancel");

  // Manual close via stopSourceQr(true) closes modal and notifies /cancel
  api = async url => {
    if (url.endsWith("/start")) return { ok: true, source: "douyin", token: "tok_remote_2", mode: "remote", width: 920, height: 680, image: "", detail: "" };
    return new Promise(() => {});
  };
  await startSourceQr("douyin");
  must(!rootEl.hidden && _sourceQr.token === "tok_remote_2", "second session open");
  stopSourceQr(true);
  must(rootEl.hidden && !_rl.open && !_sourceQr.open, "stopSourceQr closes modal");
  must(fetchCalls.length === 1 && fetchCalls[0][0] === "/api/agent/source/qr/cancel"
       && JSON.parse(fetchCalls[0][1].body).token === "tok_remote_2" && !fetchCalls[0][1].keepalive, "close sends cancel");

  // pagehide sends keepalive cancel for mode="remote"
  fetchCalls.length = 0;
  api = async url => {
    if (url.endsWith("/start")) return { ok: true, source: "douyin", token: "tok_remote_3", mode: "remote", width: 920, height: 680, image: "", detail: "" };
    return new Promise(() => {});
  };
  await startSourceQr("douyin");
  must(winListeners.pagehide && winListeners.pagehide.length > 0, "pagehide listener registered");
  for (const fn of winListeners.pagehide) fn();
  must(rootEl.hidden && !_sourceQr.open, "pagehide closes session");
  must(fetchCalls.length === 1 && fetchCalls[0][0] === "/api/agent/source/qr/cancel"
       && JSON.parse(fetchCalls[0][1].body).token === "tok_remote_3" && fetchCalls[0][1].keepalive === true,
       "pagehide sends keepalive cancel");
})().catch(e => { console.error(e); process.exit(1); });
"""
        run_ui_js(self, script, preamble=preamble)


class WechatLoginPanelTest(unittest.TestCase):
    def setUp(self):
        from panel.api import wechat as wechat_api

        self.wechat_api = wechat_api
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        with open(os.path.join(self.root.name, "config.toml"), "w", encoding="utf-8") as f:
            f.write('[wechat]\ntransport = "agent-wechat"\n')
        _, self.st = temp_store(self)
        self.st.set_state("bot_account", "wxid_bound_helper")
        for p in (patch.object(wechat_api, "ROOT", self.root.name),
                  patch.object(shared, "get_store", return_value=self.st),
                  patch.object(shared, "chat_name_map", return_value={})):
            p.start()
            self.addCleanup(p.stop)

    def _post(self, path: str, payload: dict):
        return request(server.Handler, "POST", path, body=json.dumps(payload).encode())

    def test_wechat_qr_http_routes_and_local_transport_guard(self):
        # Host / Content-Type CSRF guards
        self.assertEqual(request(server.Handler, "GET", "/api/agent/wechat/status", host="evil.example:8766")[0], 403)
        self.assertEqual(request(server.Handler, "POST", "/api/agent/wechat/qr/start",
                                 body=b"{}", ctype="text/plain")[0], 403)

        with patch.object(self.wechat_api.aw_auth, "account_status",
                          return_value={"transport": "agent-wechat", "state": "needs_login", "authenticated": False}):
            code, raw, _ = request(server.Handler, "GET", "/api/agent/wechat/status")
        body = json.loads(raw)
        self.assertEqual((code, body["state"], body["bound_account"]), (200, "needs_login", "wxid_bound_helper"))

        with patch.object(self.wechat_api.aw_auth, "qr_start",
                          return_value={"state": "waiting", "token": "acc1:op1", "image": "data:image/png;base64,AA=="}):
            code, raw, _ = self._post("/api/agent/wechat/qr/start", {"force_qr": True})
        self.assertEqual((code, json.loads(raw)["token"]), (200, "acc1:op1"))

        with patch.object(self.wechat_api.aw_auth, "qr_poll",
                          return_value={"state": "ok", "token": "acc1:op1", "account": "acc1",
                                        "username": "wxid_bound_helper", "nickname": "小号助手"}):
            code, raw, _ = self._post("/api/agent/wechat/qr/poll", {"token": "acc1:op1"})
        polled = json.loads(raw)
        self.assertEqual((code, polled["state"], polled["nickname"]), (200, "ok", "小号助手"))
        self.assertIn("config", polled)

        # another account than the one bot.db belongs to: the bot would refuse it, so it is no success
        other = {"account": "acc1", "username": "wxid_other", "nickname": "大号"}
        with patch.object(self.wechat_api.aw_auth, "qr_poll", return_value={"state": "ok", "token": "acc1:op1", **other}), \
             patch.object(self.wechat_api.aw_auth, "qr_start", return_value={"state": "ok", **other}), \
             patch.object(self.wechat_api.aw_auth, "account_status",
                          return_value={"transport": "agent-wechat", "state": "ready", "authenticated": True, **other}), \
             patch.object(self.wechat_api.aw_auth, "account_of", side_effect=["", "", "bot"]):
            answers = [self._post("/api/agent/wechat/qr/poll", {"token": "acc1:op1"}),
                       self._post("/api/agent/wechat/qr/start", {}),
                       request(server.Handler, "GET", "/api/agent/wechat/status")]
        for code, raw, _ in answers:
            got = json.loads(raw)
            self.assertEqual((code, got["state"], got["authenticated"]), (200, "wrong_account", False))
            self.assertIn("wxid_bound_helper", got["detail"])
            self.assertIn("大号（wxid_other）", got["detail"])
            self.assertNotIn("config", got)
        # scanning again can't change whose account it is: another agent-wechat account can, to be made or just chosen
        fixes = [json.loads(raw)["detail"] for _, raw, _ in answers]
        self.assertEqual(["accounts create" in f for f in fixes], [True, True, False])
        self.assertIn("改成 bot", fixes[2])

        canceled = []
        with patch.object(self.wechat_api.aw_auth, "qr_cancel", side_effect=lambda cfg, tok: canceled.append(tok) or {"ok": True}):
            code, raw, _ = self._post("/api/agent/wechat/qr/cancel", {"token": "acc1:op1"})
        self.assertEqual((code, canceled), (200, ["acc1:op1"]))

        with patch.object(self.wechat_api.aw_auth, "logout",
                          return_value={"transport": "agent-wechat", "state": "needs_login", "authenticated": False,
                                        "account": "acc1", "username": "wxid_bound_helper"}):
            code, raw, _ = self._post("/api/agent/wechat/logout", {})
        logged_out = json.loads(raw)
        self.assertEqual((code, logged_out["state"], logged_out["authenticated"]), (200, "needs_login", False))
        self.assertIn("config", logged_out)

        # signed out, yet still another user's agent-wechat account: scanning can't work, so it isn't just needs_login
        gone = {"transport": "agent-wechat", "state": "needs_login", "authenticated": False, "username": "wxid_other"}
        with patch.object(self.wechat_api.aw_auth, "account_status", return_value=gone), \
             patch.object(self.wechat_api.aw_auth, "logout", return_value=gone), \
             patch.object(self.wechat_api.aw_auth, "account_of", return_value=""):
            for _, raw, _ in (request(server.Handler, "GET", "/api/agent/wechat/status"),
                              self._post("/api/agent/wechat/logout", {})):
                self.assertEqual(json.loads(raw)["state"], "wrong_account")

        # When transport = "local", status returns state="local" and qr/start + logout reject with 400
        with open(os.path.join(self.root.name, "config.toml"), "w", encoding="utf-8") as f:
            f.write('[wechat]\ntransport = "local"\n')
        code, raw, _ = request(server.Handler, "GET", "/api/agent/wechat/status")
        self.assertEqual((code, json.loads(raw)["state"]), (200, "local"))
        self.assertEqual(self._post("/api/agent/wechat/qr/start", {})[0], 400)
        self.assertEqual(self._post("/api/agent/wechat/qr/poll", {"token": "acc1:op1"})[0], 400)
        self.assertEqual(self._post("/api/agent/wechat/logout", {})[0], 400)

    def test_wechat_login_ui_states_skip_and_precautions(self):
        preamble = r"""
const nodes = {
  "#wxLogin": { hidden: true, innerHTML: "", classList: { remove() {}, add() {}, toggle() {} } },
  "#sysBar": { innerHTML: "" },
  "#chatList": { innerHTML: "" },
  "#body": { innerHTML: "", classList: { toggle() {} } },
  "#hdr": { innerHTML: "" },
};
const storeMap = {};
global.sessionStorage = {
  getItem: k => storeMap[k] ?? null,
  setItem: (k, v) => { storeMap[k] = String(v); },
  removeItem: k => { delete storeMap[k]; },
};
"""
        script = r"""
document.querySelector = sel => nodes[sel] || null;
document.removeEventListener = () => {};

(async () => {
  state.config = { transport: "agent-wechat", bound_account: "wxid_helper_01", shared: { wechat: { transport: "agent-wechat" } },
                   shared_local: {}, shared_defaults: {}, local: {}, models: { providers: [], roles: [] }, sources: [], available_plugins: [] };

  state.chatsLoaded = true;
  const calls = [];
  api = async (url, body) => {
    calls.push([url, body]);
    if (url === "/api/agent/wechat/status") {
      return { ok: true, transport: "agent-wechat", state: "needs_login", authenticated: false, bound_account: "wxid_helper_01" };
    }
    if (url === "/api/agent/wechat/qr/start") {
      return { ok: true, state: "waiting", token: "acc:op1", image: "data:image/png;base64,iVBORw==", detail: "打开助手号微信扫一扫" };
    }
    throw new Error("unexpected " + url);
  };

  // 0) Reconnecting for too long (the bot says so in the config): opens once both answers are in, in either order
  {
    const realApi = api, realOpen = openWxLogin, config = state.config, view = state.view;
    const real = [loadRecent, renderSidebar, selectSystem, selectChat, redrawWxPage];
    const stuck = { ...config, bot_running: true, config_applied: { pid: 7 }, sender: { pid: 7, status: "needs_login", transport: "agent-wechat" } };
    let opened = 0;
    openWxLogin = () => { opened++; _wxQr.open = true; };
    loadRecent = async () => {}; renderSidebar = () => {}; selectSystem = () => {}; selectChat = () => {}; redrawWxPage = () => {};
    const later = (ms, v) => new Promise(r => setTimeout(() => r(v), ms));
    for (const [first, cfg, want] of [["status", stuck, 1], ["config", stuck, 1], ["status", { ...stuck, sender: { ...stuck.sender, status: "detached" } }, 0]]) {
      Object.assign(state, { config: null, wxAuth: null, view: "chat" });
      opened = 0; _wxQr.open = false;
      api = async url => url === "/api/agent/wechat/status"
        ? later(first === "status" ? 0 : 30, { ok: true, transport: "agent-wechat", state: "reconnecting", authenticated: false })
        : url === "/api/agent/config" ? later(first === "config" ? 0 : 30, cfg) : { chats: [] };
      await loadChats(false);
      await later(50);
      must(opened === want, `${first} first, bot ${cfg.sender.status}: opened ${opened} times`);
    }
    _wxQr.open = false;
    Object.assign(state, { config, view, wxAuth: null });
    api = realApi; openWxLogin = realOpen;
    [loadRecent, renderSidebar, selectSystem, selectChat, redrawWxPage] = real;
  }

  // 1) Auto-opens login overlay with Sequoia Aurora background, skip button, bound account hint, and 3 precautions
  await loadWxStatus({ allowAutoOpen: true });
  await new Promise(r => setImmediate(r));  // the QR code it asks for
  must(!nodes["#wxLogin"].hidden && _wxQr.open, "did not auto-open #wxLogin");
  const html = nodes["#wxLogin"].innerHTML;
  for (const needle of [
    "wxl-aurora",
    "先进入面板配置",
    "wxid_helper_01",
    "请勿使用日常主力大号",
    "新注册小号先养号，同网络扫码更稳",
    "登录后默认静默，不会自动回复任何人",
    "data:image/png;base64,iVBORw==",
  ]) {
    must(html.includes(needle), "missing in login view: " + needle);
  }
  must(!/undefined|NaN/.test(html), "undefined/NaN in wxLoginHtml");

  // 2) Scanned state renders "换号重扫"
  Object.assign(_wxQr, { state: "scanned", detail: "请在手机端确认" });
  const scannedHtml = wxLoginStageInnerHtml();
  must(scannedHtml.includes("扫码成功") && scannedHtml.includes("换号重扫"), "scanned overlay");

  // 3) Skipping hides overlay, remembers skip across status refreshes, and overview offers "去扫码"
  skipWxLogin(false);
  must(!_wxQr.open && wxLoginSkipped(), "skip state not recorded");
  await loadWxStatus({ allowAutoOpen: true });
  must(!_wxQr.open, "re-opened after user clicked skip");
  const todos = setupTodo();
  must(todos.some(t => t.title.includes("助手微信号还没登录") && t.go?.act === "wx_login"), "overview todo missing 去扫码");
  const storageHtml = viewSystemStorage(state.config);
  must(storageHtml.includes("助手微信号") && storageHtml.includes("扫码登录") && !/undefined|NaN/.test(storageHtml), "storage auth card");

  // 4) Signed in, though the bot's last report (up to 10 s old) still says it isn't: no more 还没登录
  state.config = { ...state.config, bot_running: true, config_applied: { pid: 7 }, sender: { pid: 7, status: "needs_login" } };
  state.wxAuth = { transport: "agent-wechat", state: "ready", authenticated: true, username: "wxid_helper_01" };
  must(!setupTodo().some(t => t.title.includes("还没登录")) && !overviewHtml().includes("去扫码"), "stale needs_login");
  // ...and the 10 s refresh reads the bot's report again until it has caught up
  let status = "needs_login";
  const seen = [];
  api = async url => {
    seen.push(url);
    if (url === "/api/agent/config") return { ...state.config, sender: { pid: 7, status } };
    return { ok: true, ...state.wxAuth };
  };
  status = "ready";
  await refreshWxLogin();
  must(senderState(state.config) === "ready", "bot's report not read again");
  seen.length = 0;
  await refreshWxLogin();
  must(!seen.length, "asked again at once, though the bot is ready");
  // ...then once a minute, so a page left open sees the account sign out or the daemon stop
  state.config.sender.status = "ready";
  const realNow = Date.now;
  let skew = 0;
  Date.now = () => realNow() + skew;
  for (const [st, word] of [["needs_login", "等你扫码登录"], ["reconnecting", "正在重新连接微信"], ["offline", "没连上微信"]]) {
    const ready = { ...state.wxAuth, state: "ready", authenticated: true };
    state.wxAuth = ready;
    must(overviewHtml().includes("就绪"), "not ready before " + st);
    api = async () => ({ ok: true, ...ready, state: st, authenticated: false });
    skew += 61000;
    await refreshWxLogin();
    must(state.wxAuth.state === st && overviewHtml().includes(word) && !overviewHtml().includes(">就绪"), "ready -> " + st + " not seen");
    skew += 10000;
    api = async url => url === "/api/agent/config" ? state.config : { ok: true, ...ready };
    await refreshWxLogin();
    must(state.wxAuth.authenticated, st + " -> ready not seen within 10 s");
  }
  Date.now = realNow;

  // 5) The wrong account is named, with a way to sign in again
  state.wxAuth = { transport: "agent-wechat", state: "wrong_account", authenticated: false, detail: "请换回原来的微信号" };
  must(setupTodo().some(t => t.title === "登录的微信号不对" && t.go?.arg === "storage"), "wrong account todo");
  must(overviewHtml().includes("登录的微信号不对"), "wrong account status");
  // ...which isn't scanning again (its agent-wechat account takes no other user) but the settings
  must(!overviewHtml().includes("去扫码"), "overview offers a scan that can't work");
  const wrongCard = wxStorageAuthCardHtml(state.config);
  must(wrongCard.includes("请换回原来的微信号") && !/扫码登录|重新扫码|退出登录/.test(wrongCard), "storage card: " + wrongCard);
  Object.assign(_wxQr, { state: "wrong_account", username: "wxid_other", nickname: "大号" });
  must(wxLoginStageInnerHtml().includes("大号（wxid_other）") && wxLoginStageInnerHtml().includes("skipWxLogin(true)")
       && !wxLoginStageInnerHtml().includes("startWxQr"), "wrong account overlay");

  // 6) Re-login with chats 开启, or chats not known (yet): no promise of silence
  Object.assign(state, { chats: [], chatsLoaded: false });
  Object.assign(_wxQr, { state: "ok" });
  must(!wxQuietHtml().includes("静默") && !wxLoginStatusHtml().includes("静默"), "silence promised before the chats are read");
  state.chatsLoaded = true;
  must(wxQuietHtml().includes("静默") && wxLoginStatusHtml().includes("静默"), "no chat on");
  state.chats = [{ chat: "g@chatroom", name: "群", on: true }];
  must(wxQuietHtml().includes("已开启的 1 个会话会恢复回复"), "notice");
  Object.assign(_wxQr, { state: "ok" });
  must(wxLoginStatusHtml().includes("1 个已开启的会话恢复回复"), "status");
  state.chats = [];

  // 7) iOS-style bottom red 退出登录 card in 概览 (and 存储与高级): signs out in place without popping open the QR screen
  nodes["#toast"] = { textContent: "", style: {}, classList: { remove() {}, add() {} } };
  _openUiDialog = async () => true;  // 退出登录's confirm, answered yes
  state.view = "system"; state.sysTab = "overview";
  state.wxAuth = { transport: "agent-wechat", state: "ready", authenticated: true, username: "wxid_helper_01" };
  const readyOv = overviewHtml();
  const quickIdx = readyOv.indexOf("常用入口"), logoutIdx = readyOv.indexOf('center-act danger" role="button" tabindex="0" onclick="logoutWx(this)">退出登录</div>');
  must(quickIdx > 0 && logoutIdx > quickIdx, "overview missing bottom iOS red 退出登录 card");
  const storageSecs = wxStorageAuthCardHtml(state.config).split("<section").slice(1);
  must(storageSecs.length === 2 && storageSecs[0].includes("助手微信号") && !storageSecs[0].includes("logoutWx")
    && storageSecs[1].includes('center-act danger" role="button" tabindex="0" onclick="logoutWx(this)">退出登录</div>')
    && !storageSecs[1].includes("ios-sec-hd"), "storage missing standalone red 退出登录 card");
  let duringLogout = 0;
  api = async url => {
    if (url === "/api/agent/wechat/logout") {
      duringLogout++;
      openWxLogin();  // a sign-in started now would outlive the page the sign-out closes
      must(!_wxQr.open, "sign-in page opened during the sign-out");
      await logoutWx(btn);  // nor twice
      return { ok: true, transport: "agent-wechat", state: "needs_login", authenticated: false, config: state.config };
    }
    throw new Error("unexpected " + url);
  };
  const btn = { textContent: "退出登录", classList: { add() {}, remove() {} } };
  await logoutWx(btn);
  must(duringLogout === 1, "signed out " + duringLogout + " times");
  must(!state.wxAuth.authenticated && !_wxQr.open && wxLoginSkipped() && !overviewHtml().includes("退出登录"), "logout state");
  must(btn.textContent === "退出中…" && !_wxLoggingOut, "signed out, the button is not handed back");
  const afterOv = overviewHtml();
  must(afterOv.includes("等你扫码登录") && afterOv.includes("去扫码") && !afterOv.includes("退出登录"), "overview after logout");
  // unsaved fields on the page: it is not redrawn, but the account's own parts are, so no live 退出登录 is left
  const signOut = async () => {
    state.wxAuth = { transport: "agent-wechat", state: "ready", authenticated: true, username: "wxid_helper_01" };
    api = async () => ({ ok: true, transport: "agent-wechat", state: "needs_login", authenticated: false });
    await logoutWx({ textContent: "退出登录", classList: { add() {}, remove() {} } });
  };
  const allNodes = document.querySelectorAll;
  document.querySelectorAll = sel => sel.includes("data-dirty") ? [{}] : [];
  state.sysTab = "storage";
  nodes["#wxAuthCard"] = { innerHTML: storageSecs.join("") };
  nodes["#body"].innerHTML = "the page as it was";
  await signOut();
  must(nodes["#body"].innerHTML === "the page as it was", "a page with unsaved fields was redrawn");
  must(nodes["#wxAuthCard"].innerHTML.includes("未扫码登录") && !nodes["#wxAuthCard"].innerHTML.includes("退出登录"),
       "storage kept a live 退出登录 after signing out");
  state.sysTab = "overview";
  let removed = 0;
  nodes[".overview-account"] = { remove() { removed++; } };
  await signOut();
  must(removed === 1 && nodes["#body"].innerHTML === "the page as it was", "overview kept a live 退出登录 after signing out");
  delete nodes[".overview-account"]; delete nodes["#wxAuthCard"];
  document.querySelectorAll = allNodes;
  // it fails: the button comes back, and the page asks what became of the account
  state.wxAuth = { transport: "agent-wechat", state: "ready", authenticated: true, username: "wxid_helper_01" };
  api = async url => {
    if (url.endsWith("/logout")) throw new Error("x");
    return { ok: true, transport: "agent-wechat", state: "needs_login", authenticated: false };
  };
  btn.textContent = "退出中…";
  await logoutWx(btn);
  must(btn.textContent === "退出登录" && !_wxLoggingOut, "button restored after a failed logout");
  await new Promise(r => setImmediate(r));
  must(!state.wxAuth.authenticated && !_wxQr.open, "status after a failed logout");
  // signed out, the bot's state is still read again until it has caught up
  for (const was of ["ready", "unknown"]) {
    state.config = { ...state.config, bot_running: true, config_applied: { pid: 7 },
                     sender: was === "unknown" ? { pid: 6, status: "ready" } : { pid: 7, status: was } };
    api = async url => url === "/api/agent/config" ? { ...state.config, sender: { pid: 7, status: "needs_login" } } : { ...state.wxAuth };
    await refreshWxLogin();
    must(senderState(state.config) === "needs_login", "bot's state after a logout, from " + was);
  }

  // 8) A saved device asks the phone: no code, and no scan to claim
  Object.assign(_wxQr, { open: true, state: "loading", token: "a:1", image: "" });
  _applyWxQrStep({ state: "approve", token: "a:1", image: "", detail: "请在手机上点「登录」" }, _wxQr.seq);
  must(wxLoginStageInnerHtml().includes("请在手机上确认") && wxLoginStageInnerHtml().includes("改用二维码")
       && !wxLoginStageInnerHtml().includes("扫码成功") && _wxQr.timer, "approve on the phone");
  stopWxQr({ notify: false });
})().catch(e => { console.error(e); process.exit(1); });
"""
        run_ui_js(self, script, preamble=preamble)

    def test_wechat_login_ui_polling(self):
        script = r"""
const writes = {};
const el = id => ({ hidden: true, classList: { remove() {}, add() {}, toggle() {} },
  set innerHTML(v) { writes[id] = (writes[id] || 0) + 1; }, get innerHTML() { return ""; } });
const nodes = {};
for (const id of ["#wxLogin", "#wxlQrStage", "#wxlStatus", "#wxlQuiet", "#sysBar", "#chatList"]) nodes[id] = el(id);
document.querySelector = sel => nodes[sel] || null;
document.removeEventListener = () => {};
const timers = [];
setTimeout = fn => timers.push(fn);
clearTimeout = () => {};
const fire = () => timers.pop()();

(async () => {
  state.config = { transport: "agent-wechat", sources: [], available_plugins: [], models: {} };
  const log = [];
  let cancelled;
  fetch = async url => { log.push(url); await new Promise(r => { cancelled = r; }); log.push("cancelled"); };
  let polls = [];
  api = async (url, body) => {
    log.push(url);
    if (url.endsWith("/start")) return { state: "waiting", token: "a:1", image: "data:x", detail: "扫" };
    if (url.endsWith("/status")) return { transport: "agent-wechat", state: "needs_login" };
    return polls.shift();
  };
  const waiting = { state: "waiting", token: "a:1", image: "data:x", detail: "扫" };
  const offline = { state: "offline", token: "a:1", detail: "超时" };

  _wxQr.open = true;
  await startWxQr(false);
  must(_wxQr.state === "waiting" && timers.length === 1, "started");

  // nothing new: nothing redrawn
  const drawn = writes["#wxlQrStage"];
  polls = [waiting];
  await fire();
  must(writes["#wxlQrStage"] === drawn, "redrawn though nothing changed");

  // one or two failures in a row are retried, the sign-in kept; a good answer starts the count over
  polls = [offline, offline, waiting, offline, offline, offline];
  for (let i = 0; i < 5; i++) { await fire(); must(_wxQr.state === "waiting", "gave up after poll " + i); }
  await fire();
  must(_wxQr.state === "offline" && _wxQr.token === "a:1" && !timers.length, "third failure in a row shows");
  // 重新连接 goes on with it
  polls = [{ state: "scanned", token: "a:1", detail: "已扫码" }];
  await reconnectWxQr();
  must(_wxQr.state === "scanned" && !log.some(u => u.includes("cancel")), "reconnect cancelled the sign-in");

  // after a scan, no QR code means the phone approved it
  polls = [{ state: "loading", token: "a:1", image: "", detail: "正在连接微信获取登录二维码…" }];
  await fire();
  must(_wxQr.state === "authenticating" && timers.length === 1, "finishing");

  // a new QR code waits until the old sign-in is cancelled
  log.length = 0;
  const again = startWxQr(true);
  await new Promise(r => setImmediate(r));
  must(log.length === 1 && log[0].endsWith("/cancel"), "started before the cancel: " + log);
  cancelled();
  await again;
  must(log[1] === "cancelled" && log[2].endsWith("/start"), "order: " + log);

  // the panel's data doesn't wait for a daemon that hangs
  stopWxQr({ notify: false });
  api = url => url.endsWith("/status") ? new Promise(() => {}) : Promise.resolve({ chats: [{ chat: "c1", name: "甲", on: true }], sources: [], available_plugins: [], models: {} });
  state.sel = "c1"; state.view = "chat";
  await loadChats(true);
  must(state.chats.length === 1, "loadChats waits for agent-wechat");
  must(state.chatsLoaded, "chatsLoaded");
  // chats that can't be read leave it at what is known
  Object.assign(state, { chats: [], chatsLoaded: false });
  const ok = api;
  api = url => url === "/api/agent/chats" ? Promise.reject(new Error("x")) : ok(url);
  await loadChats(true);
  must(!state.chatsLoaded, "unread chats taken for none");
})().catch(e => { console.error(e); process.exit(1); });
"""
        run_ui_js(self, script)

    def test_unified_glass_dialog_confirm_prompt_and_flows(self):
        script = r"""
let dlgInput = null;
const btn = dlg => ({ dataset: { dlg }, focus() { document.activeElement = this; } });
const okBtn = btn("ok"), cancelBtn = btn("cancel");
const listeners = {};
const root = {
  hidden: true,
  innerHTML: "",
  closing: false,
  classList: {
    add(c) { if (c === "closing") root.closing = true; },
    remove(c) { if (c === "closing") root.closing = false; },
  },
  querySelector: sel => sel === '[data-dlg="ok"]' ? okBtn : sel === '[data-dlg="cancel"]' ? cancelBtn : null,
  querySelectorAll: sel => sel === "textarea.ios-ta.grow" ? [dlgInput].filter(x => x?.tagName === "TEXTAREA")
    : [dlgInput, cancelBtn, okBtn].filter(Boolean),
};
document.addEventListener = (ev, fn) => { listeners[ev] = fn; };
document.removeEventListener = ev => { delete listeners[ev]; };
document.querySelector = sel => sel === "#uiDialog" ? root : sel === "#dlgInput" ? dlgInput : null;

(async () => {
  // 1) uiConfirm escapes HTML, renders danger button, ignores IME composition, and resolves on Enter / Escape / backdrop
  let p = uiConfirm({ title: "退出 <script> 登录？", body: "暂停收发 & 随时重登", okText: "退出登录", danger: true });
  must(!root.hidden && root.innerHTML.includes("&lt;script&gt;") && root.innerHTML.includes("暂停收发 &amp; 随时重登"), "escaped confirm");
  must(root.innerHTML.includes("danger-fill") && root.innerHTML.includes("退出登录"), "danger button");
  must(document.activeElement === cancelBtn, "a destructive confirm starts on 取消");
  listeners.keydown({ key: "Escape", isComposing: true, preventDefault() { throw new Error("composed key intercepted"); } });
  must(!root.hidden && _dlg.open, "IME composing key must not close dialog");
  listeners.keydown({ key: "Enter", repeat: true, target: okBtn, preventDefault() {} });
  must(_dlg.open, "a held-down Enter confirms nothing");

  // Dragging from inside dialog out to backdrop does not close; clicking backdrop directly cancels
  const inside = {};
  root.onmousedown({ target: inside });
  root.onclick({ target: root });
  must(_dlg.open, "drag-out must not cancel");
  root.onmousedown({ target: root });
  root.onclick({ target: root });
  must((await p) === false, "backdrop click cancels");

  // 2) Sequential dialogs: previous closing animation timer never hides the next dialog
  p = uiConfirm({ title: "第一次确认" });
  closeUiDialog(true);
  must((await p) === true, "first confirmed");
  const p2 = uiConfirm({ title: "第二次确认" });
  await new Promise(r => setTimeout(r, 180));
  must(!root.hidden && !root.closing && root.innerHTML.includes("第二次确认"), "stale close timer hid second dialog");
  must(document.activeElement === okBtn, "a plain confirm starts on its OK");
  listeners.keydown({ key: "Enter", target: okBtn, preventDefault() {} });
  must((await p2) === true, "Enter confirms");

  // a redraw held back while a dialog was up happens once it closes
  let redrawn = 0;
  state.view = "system";
  renderSystemConfig = () => { redrawn++; };
  p = uiConfirm({ title: "第三次确认" });
  _needRedraw = true;
  must(!canRedraw(), "no redraw under an open dialog");
  closeUiDialog(false);
  await p;
  await new Promise(r => setTimeout(r, 0));
  must(redrawn === 1 && !_needRedraw, "deferred redraw lost after the dialog closed");

  // 3) editFact uses multiline uiPrompt, Shift+Enter keeps editing, Enter saves trimmed text
  dlgInput = { value: "", tagName: "TEXTAREA", style: {}, scrollHeight: 90, focus() { document.activeElement = this; }, setSelectionRange() {} };
  const apiCalls = [];
  api = async (url, body) => { apiCalls.push([url, body]); return { ok: true }; };
  toast = () => {};
  refresh = async () => {};
  state.detail = { chat: "g@chatroom", facts: [{ id: 7, subject: "莫名其妙", content: "原始记忆内容" }] };
  const editRun = editFact(7);
  must(root.innerHTML.includes("is-prompt") && root.innerHTML.includes("<textarea") && root.innerHTML.includes("主体：莫名其妙"),
       "multiline fact prompt: " + root.innerHTML);
  dlgInput.value = "  更新后的完整记忆内容  ";
  listeners.keydown({ key: "Enter", shiftKey: true, target: dlgInput, preventDefault() { throw new Error("Shift+Enter blocked"); } });
  must(_dlg.open, "Shift+Enter stays in textarea");
  listeners.keydown({ key: "Enter", shiftKey: false, target: dlgInput, preventDefault() {} });
  await editRun;
  must(apiCalls.length === 1 && apiCalls[0][0] === "/api/agent/fact" && apiCalls[0][1].content === "更新后的完整记忆内容",
       "editFact saved updated text");
})().catch(e => { console.error(e); process.exit(1); });
"""
        run_ui_js(self, script)


if __name__ == "__main__":
    unittest.main()
