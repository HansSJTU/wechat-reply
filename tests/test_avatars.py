"""People's WeChat pictures in /agent: fetched by the transports, kept by panel/avatars.py, drawn by avatars.js."""
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fake_http import request
from helpers import JPEG_BYTES, run_ui_js
from test_agent_wechat import FakeDaemon, Resp, base_routes

from panel import avatars, server
from panel.api import chats as chats_api
from wxbot import transport
from wxbot.transport.agent_wechat import client as aw_client
from wxbot.transport.base import member_label, split_member_label
from wxbot.transport.local import source

PIC = "/accounts/acc1/avatars/wxid_mom"
MISSING = Resp(404, {"error": {"code": "media_not_cached", "message": ""}})
JOB = Resp(202, {"id": "j1", "state": "queued"})


class TransportAvatarTest(unittest.TestCase):
    def fetch(self, routes, **kw):
        fake = FakeDaemon(base_routes(routes))
        with patch.object(aw_client.httpx, "Client", lambda **k: fake), \
             patch.object(aw_client, "load_token", lambda url: "t"), patch.object(aw_client.time, "sleep", lambda s: None):
            return fake, transport.avatars({"wechat": {"transport": "agent-wechat"}})("wxid_mom", **kw)

    def test_a_saved_picture_needs_no_request_to_wechat(self):
        fake, data = self.fetch({("GET", PIC): Resp(content=JPEG_BYTES)})
        self.assertEqual(data, JPEG_BYTES)
        self.assertFalse(fake.posted(PIC + "/refresh"))

    def test_a_missing_or_old_picture_is_requested_first(self):
        done = {("POST", PIC + "/refresh"): JOB,
                ("GET", "/accounts/acc1/operations/j1"): Resp(body={"id": "j1", "state": "succeeded"})}
        fake, data = self.fetch({**done, ("GET", PIC): [MISSING, Resp(content=JPEG_BYTES)]})
        self.assertEqual((data, len(fake.posted(PIC + "/refresh"))), (JPEG_BYTES, 1))
        fake, data = self.fetch({**done, ("GET", PIC): Resp(content=JPEG_BYTES)}, fresh=True)
        self.assertEqual((data, len(fake.posted(PIC + "/refresh"))), (JPEG_BYTES, 1))

    def test_no_picture_after_a_failed_request(self):
        _, data = self.fetch({("GET", PIC): MISSING, ("POST", PIC + "/refresh"): JOB,
                              ("GET", "/accounts/acc1/operations/j1"): Resp(body={"id": "j1", "state": "failed"})})
        self.assertIsNone(data)

    def test_local_transport_downloads_the_address_in_the_contact_book(self):
        def connect():
            con = sqlite3.connect(":memory:")
            con.execute("create table contact (username, small_head_url)")
            con.executemany("insert into contact values (?, ?)", [("wxid_mom", "http://pic.example/132"), ("wxid_dad", "")])
            return con

        contacts = SimpleNamespace(db=SimpleNamespace(refresh=lambda: None, connect=connect))
        get = MagicMock(return_value=(JPEG_BYTES, "image/jpeg"))
        with patch.object(source, "account_dir"), patch.object(source, "load_keys"), \
             patch.object(source, "Contacts", return_value=contacts), patch.object(source.net, "get_bytes", get):
            fetch = source.avatars()
            self.assertEqual(fetch("wxid_mom"), JPEG_BYTES)
            self.assertIsNone(fetch("wxid_dad"))
        self.assertEqual(get.call_args.args[0], "https://pic.example/132")

    def test_member_label_splits_back(self):
        self.assertEqual(split_member_label(member_label("小雨", "雨姐")), ("小雨", "雨姐"))
        self.assertEqual(split_member_label("小雨"), ("小雨",))


class PanelAvatarTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.fetch = MagicMock(return_value=JPEG_BYTES)
        for p in (patch.object(avatars, "DIR", os.path.join(td.name, "avatars")), patch.object(avatars, "_queue", {}),
                  patch.object(avatars, "_failed", {}), patch.object(avatars, "_running", False),
                  patch.object(avatars.threading, "Thread"),  # the tests run _work() themselves
                  patch.object(avatars.transport, "avatars", return_value=self.fetch),
                  patch.object(avatars, "load_config", dict), patch.object(avatars, "log_throttled")):
            p.start()
            self.addCleanup(p.stop)

    def test_first_fetched_in_the_background_then_served(self):
        for _ in range(2):
            self.assertEqual(request(server.Handler, "GET", "/avatar/wxid_mom")[0], 202)
        self.fetch.assert_not_called()
        avatars._work()
        self.fetch.assert_called_once_with("wxid_mom", fresh=False)
        code, body, hdr = request(server.Handler, "GET", "/avatar/wxid_mom")
        self.assertEqual((code, body, hdr["Content-Type"]), (200, JPEG_BYTES, "image/jpeg"))
        self.assertIn("max-age", hdr["Cache-Control"])
        self.assertFalse(avatars._queue)

    def test_an_old_picture_is_shown_while_it_is_fetched_again(self):
        avatars.get("wxid_mom")
        avatars._work()
        path = avatars._path("wxid_mom")
        old = avatars.time.time() - avatars.REFRESH - 60
        os.utime(path, (old, old))
        self.assertEqual(avatars.get("wxid_mom")[0], JPEG_BYTES)
        self.fetch.return_value = None  # it fails: the old one stays
        avatars._work()
        self.fetch.assert_called_with("wxid_mom", fresh=True)
        self.assertEqual(avatars.get("wxid_mom")[0], JPEG_BYTES)
        os.utime(path, (1, 1))
        avatars._expire()
        self.assertFalse(os.path.exists(path))

    def test_a_failure_is_not_repeated_at_once_and_does_not_stop_the_others(self):
        bad = {"wxid_none": None, "wxid_page": b"<html>not a picture", "wxid_off": RuntimeError("offline"),
               "wxid_exit": SystemExit("no account")}

        def fetch(user, fresh):
            r = bad.get(user, JPEG_BYTES)
            if isinstance(r, BaseException):
                raise r
            return r

        self.fetch.side_effect = fetch
        for user in (*bad, "wxid_mom"):
            avatars.get(user)
        avatars._work()
        for user in bad:
            self.assertEqual(request(server.Handler, "GET", f"/avatar/{user}")[0], 404, user)
        self.assertFalse(avatars._queue)  # none asked for again yet
        self.assertEqual(avatars.get("wxid_mom")[0], JPEG_BYTES)

    def test_an_unreadable_cache_does_not_stop_the_queue(self):
        avatars.get("wxid_mom")
        with patch.object(avatars.os, "scandir", side_effect=PermissionError):
            avatars._work()
        self.assertFalse(avatars._running)
        self.assertEqual(avatars.get("wxid_mom")[0], JPEG_BYTES)

    def test_only_an_id_is_looked_up(self):
        for path in ("/avatar/", "/avatar/..%2Fbot.db", "/avatar/a%20b", "/avatar/" + "a" * 200):
            self.assertEqual(request(server.Handler, "GET", path)[0], 404, path)
        self.assertFalse(avatars._queue)

    def test_another_website_cannot_make_the_bot_look_people_up(self):
        h = SimpleNamespace(path="/avatar/wxid_mom", headers={"Sec-Fetch-Site": "cross-site"}, _foreign=lambda: False,
                            _get_api=lambda q: {}, _send=MagicMock())
        server.Handler.do_GET(h)
        self.assertEqual(h._send.call_args.args[0], 403)
        self.assertFalse(avatars._queue)

    def test_members_come_with_every_name_they_had(self):
        names = {"wxid_a": ["小雨", "小雨（雨姐）"], "wxid_b": ["wxid_b"]}
        with patch.object(chats_api.chat_view, "group_members", return_value=names):
            self.assertEqual(chats_api._group_members("c@chatroom"), [
                {"id": "wxid_b", "name": "wxid_b", "aka": ["wxid_b"]},
                {"id": "wxid_a", "name": "小雨（雨姐）", "aka": ["小雨", "小雨（雨姐）", "雨姐"]}])


class AvatarPageTest(unittest.TestCase):
    def test_every_place_shows_the_picture_by_id_over_the_initials(self):
        run_ui_js(self, """
const has = (html, id) => html.includes(`src="/avatar/${encodeURIComponent(id)}"`);
const group = {is_group:true, name:"读书会", chat:"1@chatroom"};
const row = chatAvatar({sender:"小雨", sender_id:"wxid_a"}, group);
must(has(row, "wxid_a") && row.includes(">小<"), "a member, with the initials below");
must(has(chatAvatar({sender:"小禾", sender_id:"wxid_h"}, {name:"小禾", chat:"wxid_h"}), "wxid_h"), "a 1:1 chat");
for (const i of [{bot:true, sender_id:"wxid_bot"}, {self:true, sender_id:"wxid_bot"}])
  must(!chatAvatar(i, group).includes("<img"), "the bot keeps its icon, a manual message 我");
must(!chatAvatar({sender:"小雨"}, group).includes("<img"), "no ID, no request");
must(has(pickerRowHtml({chat:"1@chatroom", name:"读书会", is_group:true}), "1@chatroom"), "the picker");
must(avatarHtml("1@chatroom", "读书会").includes(" group") && !row.includes(" group"), "a group's grid keeps its corners");
must(!avatarHtml('"><b>', "x").includes("<b>"), "escaped");
""")

    def test_a_memory_shows_the_member_it_names_and_never_a_guess(self):
        run_ui_js(self, """
const d = {is_group:true, chat:"1@chatroom", members:[
  {id:"a", name:"小雨（雨姐）", aka:["小雨","小雨（雨姐）","雨姐"]}, {id:"b", name:"阿明", aka:["阿明","小林"]},
  {id:"c", name:"小林", aka:["小林"]}, {id:"e", name:"阿哲（队长）", aka:["阿哲","队长"]}, {id:"f", name:"阿树（队长）", aka:["阿树","队长"]}]};
const want = {"小雨（雨姐）":"a", "小雨":"a", "雨姐":"a", "阿明":"b", "小林":"", "队长":"", "小雨妈妈":"", "全群":""};
for (const [name, id] of Object.entries(want)) must(memberIdByName(d, name) === id, name);
must(memberIdByName({name:"小禾", chat:"wxid_h"}, "小禾") === "wxid_h" && !memberIdByName({name:"小禾", chat:"wxid_h"}, "妈妈"), "1:1");
resetFacts(d.chat);
const html = viewFacts({...d, facts:[["小雨","member"],["周末聚餐","ongoing"]]
  .map(([subject,category],id) => ({id, subject, category, content:"内容", status:"active", updated_at:id}))});
must(html.split("<img").length === 2 && html.includes('data-avatar="a"'), "people only");
""")

    def test_two_members_by_one_name_are_two_runs(self):
        run_ui_js(self, """
const a = {kind:"msg", time:100, sender:"小林", sender_id:"wxid_a"}, b = {...a, time:110, sender_id:"wxid_b"};
must(continuesRun({...a, time:110}, a) && !continuesRun(b, a), "told apart by ID");
const old = {kind:"msg", time:100, sender:"小林"};
must(continuesRun({...old, time:110}, old), "by name without one");
""")

    def test_all_places_of_a_person_wait_together_and_change_at_once(self):
        run_ui_js(self, """
(async () => {
const timers = [], asked = [];
let status = 202;
global.setTimeout = (fn, ms) => { timers.push({fn, ms}); return timers.length; };
global.clearTimeout = n => { timers[n - 1].fn = null; };
global.fetch = async url => { asked.push(url); return {status}; };
const img = id => { const cls = new Set(); return {dataset:{avatar:id}, src:"", classList:{add:c => cls.add(c), contains:c => cls.has(c)}}; };
const log = img("a"), mem = img("a"), pick = img("a"), other = img("b"), all = [log, mem, pick, other];
document.querySelectorAll = () => all;
all.slice(0, 3).forEach(avatarMissed);
must(timers.length === 1, "one timer for the three");
for (let i = 0; i < 40; i++) await timers.at(-1).fn();  // a long queue: it keeps asking, not too often
must(asked.length === 40 && timers.at(-1).ms === 10000 && !log.src, "as long as the panel says it is coming");
status = 200;
await timers.at(-1).fn();
must([log, mem, pick].every(i => i.src === "/avatar/a") && !other.src && !avatarWaits.size, "all of them, nobody else");

status = 404;
avatarMissed(other);
let n = timers.length;
await timers.at(-1).fn();
must(timers.length === n && !other.src && !avatarWaits.size, "no picture: it stops");
avatarMissed(img("b"));
must(timers.length === n + 1, "drawn again later, it is asked for again");
other.src = "";
avatarLoaded(img("b"));
must(!timers.at(-1).fn && other.src === "/avatar/b", "the first to load brings the others");
})().catch(e => { console.error(e); process.exit(1); });
""")
