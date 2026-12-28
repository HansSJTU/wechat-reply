"""The agent-wechat transport against a fake daemon (no network): event stream, message mapping, media, sends."""
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fake_history import record
from fake_transport import fake_transport
from helpers import MP4_BYTES

from wxbot import transport
from wxbot.app.understand import quote_note
from wxbot.core import config as wxcfg
from wxbot.core.store import Store
from wxbot.infra import runtime
from wxbot.media import emoticons, videos
from wxbot.transport import NotReady
from wxbot.transport import agent_wechat as aw
from wxbot.transport.agent_wechat import cli as aw_cli
from wxbot.transport.agent_wechat import client as aw_client
from wxbot.transport.agent_wechat import media as aw_media
from wxbot.transport.agent_wechat import messages as aw_messages
from wxbot.transport.agent_wechat import send as aw_send
from wxbot.transport.agent_wechat import transport as aw_transport
from wxbot.transport.base import KINDS

A = "acc1"
ME = "wxid_bot"


class Resp:
    def __init__(self, status=200, body=None, content=b"", lines=()):
        self.status_code, self._body, self.content, self._lines = status, body, content, list(lines)
        self.text = json.dumps(body) if body is not None else content.decode("latin1")

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def read(self):
        return self.content

    def iter_bytes(self):
        yield self.content

    def iter_lines(self):
        yield from self._lines

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeDaemon:
    """Routes by (method, path after /v1); a route is a Resp, a list of Resps (one per call) or a callable."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def _answer(self, method, url, **kw):
        path = url.split("/v1", 1)[1]
        self.calls.append((method, path, kw))
        r = self.routes.get((method, path))
        if r is None:
            return Resp(404, {"error": {"code": "not_found", "message": path}})
        if isinstance(r, list):
            r = r.pop(0) if len(r) > 1 else r[0]
        return r(**kw) if callable(r) else r

    def get(self, url, **kw):
        return self._answer("GET", url, **kw)

    def post(self, url, **kw):
        return self._answer("POST", url, **kw)

    def put(self, url, **kw):
        return self._answer("PUT", url, **kw)

    def delete(self, url, **kw):
        return self._answer("DELETE", url, **kw)

    def stream(self, method, url, **kw):
        return self._answer(method, url, **kw)

    def posted(self, path):
        return [kw for m, p, kw in self.calls if m == "POST" and p == path]


def base_routes(extra=None):
    r = {
        ("GET", "/accounts"): Resp(body={"items": [{"id": A, "alias": "bot", "authenticated": True,
                                                    "ownUsername": ME, "connection": "connected"}]}),
        ("GET", f"/accounts/{A}/contacts"): Resp(body={"items": [
            {"id": "wxid_mom", "nickname": "妈妈昵称", "remark": "妈妈", "alias": None},
            {"id": ME, "nickname": "小助手", "remark": None}], "nextCursor": None}),
        ("GET", f"/accounts/{A}/groups"): Resp(body={"items": [{"id": "fam@chatroom", "name": "一家人", "remark": None}],
                                                     "nextCursor": None}),
        ("GET", f"/accounts/{A}/groups/fam%40chatroom/members/wxid_aunt"): Resp(body={
            "groupId": "fam@chatroom", "username": "wxid_aunt", "state": "present", "coverage": "cached",
            "member": {"id": "wxid_aunt", "username": "wxid_aunt", "displayName": "小姨", "roomDisplayName": "小姨",
                       "nickname": "王芳", "mentionName": "小姨"}}),
        ("GET", f"/accounts/{A}"): Resp(body={"id": A, "authenticated": True, "ownUsername": ME}),
        ("GET", f"/accounts/{A}/events"): Resp(body={"items": [], "nextCursor": "4"}),
    }
    r.update(extra or {})
    return r


def cfg(**over):
    return {"chats": ["妈妈"], "mention": ["一家人"], "listen": [], "group": {"names": ["助手"]},
            "wechat": {"transport": "agent-wechat"}, **over}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.patches = [patch("wxbot.transport.base.DATA", d),
                        patch.object(aw_transport, "notice", lambda m: None), patch.object(time, "sleep", lambda s: None)]
        for p in self.patches:
            p.start()
        self.store = Store(os.path.join(d, "bot.db"))

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.store.db.close()
        self.tmp.cleanup()

    def make(self, routes, c=None):
        self.fake = FakeDaemon(routes)
        client = aw.Client("http://127.0.0.1:9", "tok", http=self.fake)
        return aw.AgentWeChat(c or cfg(), self.store, client=client)


class TestChatDirectory(unittest.TestCase):
    """The 「+」 picker's list: threads newest first, then friends and groups; no strangers or system contacts."""

    def test_threads_then_friends_and_groups(self):
        sys_cls = {"classification": {"category": "system"}}
        routes = base_routes({
            ("GET", f"/accounts/{A}/threads"): Resp(body={"items": [
                {"id": "fam@chatroom", "displayName": "一家人", "lastMessage": {"createdAt": "2026-12-04T10:00:00+00:00"}},
                {"id": "filehelper", "displayName": "文件传输助手", **sys_cls},
                {"id": "gh_news", "displayName": "某公众号"},
                {"id": "wxid_mom", "displayName": "妈妈", "lastMessage": {"createdAt": "2026-12-03T10:00:00+00:00"}},
            ], "nextCursor": None}),
            ("GET", f"/accounts/{A}/contacts"): Resp(body={"items": [
                {"id": "wxid_mom", "remark": "妈妈", "relation": "friend"},
                {"id": "wxid_zed", "nickname": "Zed", "relation": "friend"},
                {"id": "wxid_amy", "displayName": "amy", "relation": "friend"},
                {"id": "wxid_member", "nickname": "群友", "relation": "stranger"},
                {"id": "weixin", "nickname": "微信团队", "relation": "friend", **sys_cls},
                {"id": ME, "nickname": "小助手", "relation": "friend"},
            ], "nextCursor": None}),
            ("GET", f"/accounts/{A}/groups"): Resp(body={"items": [
                {"id": "fam@chatroom", "name": "一家人"}, {"id": "club@chatroom", "displayName": "读书会"}],
                "nextCursor": None}),
        })
        client = aw.Client("http://127.0.0.1:9", "t", http=FakeDaemon(routes))
        rows = aw_client.chat_directory(client, A, ME)
        self.assertEqual([r["chat"] for r in rows],
                         ["fam@chatroom", "wxid_mom", "club@chatroom", "wxid_amy", "wxid_zed"])
        self.assertEqual(rows[0], {"chat": "fam@chatroom", "name": "一家人", "is_group": True,
                                   "at": aw_client.epoch("2026-12-04T10:00:00+00:00")})
        self.assertIsNone(rows[2]["at"])
        self.assertEqual(rows[3]["name"], "amy")

    def test_transport_entry_needs_a_signed_in_account(self):
        routes = base_routes({("GET", "/accounts"): Resp(body={"items": [{"id": A, "authenticated": False}]})})
        with patch.object(aw_client.httpx, "Client", lambda **kw: FakeDaemon(routes)), \
             patch.object(aw_client, "load_token", lambda url: "t"):
            with self.assertRaises(RuntimeError):
                transport.chat_directory(cfg())


class TestConfig(unittest.TestCase):
    def test_kind_defaults_and_validation(self):
        self.assertEqual(transport.kind({}), "agent-wechat")
        self.assertEqual(transport.kind({"wechat": {"transport": "local"}}), "local")
        self.assertEqual(set(KINDS), {"agent-wechat", "local"})
        with self.assertRaises(ValueError):
            wxcfg.validate_config({"wechat": {"transport": "ipad"}})
        with self.assertRaises(ValueError):
            wxcfg.validate_config({"wechat": {"agent_wechat_url": 6174}})
        with self.assertRaises(ValueError):
            wxcfg.validate_config({"wechat": {"agent_wechat_url": "http://remote.example:6174"}})
        with self.assertRaises(ValueError):
            wxcfg.validate_config({"wechat": {"agent_wechat_url": "https://user:pass@remote.example"}})
        with self.assertRaises(ValueError):
            wxcfg.validate_config({"wechat": {"agent_wechat_url": "ftp://127.0.0.1:6174"}})
        wxcfg.validate_config({"wechat": {"transport": "local"}})
        wxcfg.validate_config({"wechat": {"agent_wechat_url": "http://127.0.0.1:6174/v1/"}})
        wxcfg.validate_config({"wechat": {"agent_wechat_url": "https://remote.example:6174/v1/"}})

    def test_is_group_chat_includes_wecom(self):
        self.assertTrue(wxcfg.is_group_chat("123@chatroom"))
        self.assertTrue(wxcfg.is_group_chat("456@im.chatroom"))
        self.assertFalse(wxcfg.is_group_chat("wxid_mom"))

    def test_shared_config_defaults_to_agent_wechat(self):
        import tomllib
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.toml"), "rb") as f:
            self.assertEqual(transport.kind(tomllib.load(f)), "agent-wechat")

    def test_token_from_keys_then_daemon_file_loopback_only(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "api-token"), "w") as f:
                f.write("file-token\n")
            with patch.dict(os.environ, {"AGENT_WECHAT_DATA_DIR": d}), patch("ai.keys.get", return_value=""):
                self.assertEqual(aw.load_token("http://127.0.0.1:6174"), "file-token")
                self.assertEqual(aw.load_token("http://localhost:6174"), "file-token")
                self.assertEqual(aw.load_token("https://remote.example:6174"), "")  # never leak local token off-host
            with patch("ai.keys.get", return_value="key-token"):
                self.assertEqual(aw.load_token("https://remote.example:6174"), "key-token")


class TestSse(unittest.TestCase):
    def test_events_parse_comments_ids_and_multiline_data(self):
        lines = [": hello", "", "id: 7", "data: {\"kind\": \"message.committed\",",
                 "data:  \"data\": {\"messageId\": \"m1\"}}", "", ": keepalive", "",
                 "data: {\"cursor\": \"8\", \"kind\": \"group.updated\", \"data\": {}}", ""]
        fake = FakeDaemon({("GET", f"/accounts/{A}/events/stream"): Resp(lines=lines)})
        evs = list(aw.Client("http://x", "t", http=fake).events(A, None))
        self.assertEqual([e["kind"] for e in evs], ["_open", "message.committed", "group.updated"])
        self.assertEqual(evs[1]["cursor"], "7")
        self.assertEqual(evs[1]["data"], {"messageId": "m1"})
        self.assertEqual(fake.calls[0][2]["params"], {"newest": "true"})  # no cursor: from now on
        list(aw.Client("http://x", "t", http=fake).events(A, 8))
        self.assertEqual(fake.calls[1][2]["params"], {"after": "8"})


class TestBuild(Base):
    def test_watch_resolves_remarks_and_groups(self):
        t = self.make(base_routes())
        self.assertEqual(t.me, ME)
        self.assertEqual(t.mode, {"wxid_mom": "always", "fam@chatroom": "mention"})
        self.assertEqual(t.contacts.name("fam@chatroom"), "一家人")
        self.assertEqual(t.my_names(), {"小助手", "助手"})

    def test_text_mentions_and_member_names(self):
        t = self.make(base_routes())
        msg = {"id": "m/1", "threadId": "fam@chatroom", "type": 1, "senderId": "wxid_aunt", "direction": "incoming",
               "body": "@小助手 明天下雨吗", "createdAt": "2026-12-01T08:00:00Z",
               "mentions": {"state": "known", "self": True, "all": False, "userIds": [ME]}}
        ev = t.build({**msg, "body": "@小助手 明天下雨吗", "mentions": {"state": "known", "self": True, "all": False, "userIds": [ME]}})
        self.assertEqual((ev["type"], ev["sender_name"], ev["local_id"], ev["message_id"]),
                         ("text", "王芳（小姨）", "m_1", "m/1"))
        self.assertEqual((ev["mentions_me"], ev["at_others"], ev["is_self"]), (True, False, False))
        self.assertNotIn("mentioned_ids", ev)
        ev = t.build({**msg, "body": "算算@妈妈\u2005和@小姨\u2005 @小助手",
                      "mentions": {"state": "known", "self": True, "all": False,
                                   "userIds": [ME, "wxid_mom", "wxid_aunt", "wxid_mom", "notify@all"]}})
        self.assertEqual(ev["mentioned_ids"], ["wxid_mom", "wxid_aunt"])
        ev = t.build({**msg, "body": "大家好", "mentions": {"state": "known", "self": False, "all": True, "userIds": []}})
        self.assertEqual((ev["mentions_me"], ev["at_others"]), (False, True))
        self.assertNotIn("mentioned_ids", ev)
        ev = t.build({**msg, "body": "@助手 在吗", "mentions": {"state": "unknown", "userIds": []}})
        self.assertTrue(ev["mentions_me"])  # by name when the mention list is unknown
        self.assertNotIn("mentioned_ids", ev)

    def test_member_names_are_own_name_then_group_nickname(self):
        member = lambda user, **m: Resp(body={"groupId": "fam@chatroom", "username": user, "state": "present",
                                              "coverage": "cached", "member": {"id": user, "username": user, **m}})
        t = self.make(base_routes({
            ("GET", f"/accounts/{A}/groups/fam%40chatroom/members/wxid_mom"):
                member("wxid_mom", displayName="老妈", roomDisplayName="老妈", nickname="妈妈昵称"),
            ("GET", f"/accounts/{A}/groups/fam%40chatroom/members/wxid_bob"):
                member("wxid_bob", displayName="鲍勃", roomDisplayName=None, nickname="鲍勃"),
            ("GET", f"/accounts/{A}/groups/fam%40chatroom/members/wxid_same"):
                member("wxid_same", displayName="阿三", roomDisplayName="阿三", nickname="阿三"),
        }))
        name = lambda u: t.contacts.member_name("fam@chatroom", u)
        self.assertEqual(name("wxid_aunt"), "王芳（小姨）")  # 群昵称 set: in brackets after the own name
        self.assertEqual(name("wxid_mom"), "妈妈（老妈）")  # a saved contact: the bot account's remark, then 群昵称
        self.assertEqual(t.contacts.member_aliases("fam@chatroom", "wxid_aunt"), ("王芳（小姨）", "王芳", "小姨"))
        self.assertEqual(t.contacts.member_aliases("fam@chatroom", "wxid_mom"), ("妈妈（老妈）", "妈妈", "妈妈昵称", "老妈"))
        self.assertEqual(t.contacts.member_aliases("fam@chatroom", "wxid_gone"), ())
        self.assertEqual(name("wxid_bob"), "鲍勃")  # no 群昵称
        self.assertEqual(name("wxid_same"), "阿三")  # 群昵称 equal to the own name
        self.assertEqual(name("wxid_gone"), "wxid_gone")  # lookup failed: the username, not cached
        self.assertEqual(t.contacts.member_name("wxid_mom", "wxid_mom"), "妈妈")  # not a group: the contact's name
        lookups = lambda: sum(p.endswith("/members/wxid_mom") for _, p, _ in self.fake.calls)
        self.assertEqual(lookups(), 1)  # the member record is cached per (group, member)
        t.contacts.by_user["wxid_mom"] = {**t.contacts.by_user["wxid_mom"], "remark": "老妈子"}
        self.assertEqual(name("wxid_mom"), "老妈子（老妈）")  # a new remark shows with no new lookup
        t.contacts.by_user.pop("wxid_mom")
        self.assertEqual(name("wxid_mom"), "妈妈昵称（老妈）")  # no longer saved: the own WeChat nickname
        self.assertEqual(lookups(), 1)
        t.contacts.invalidate_members(group_id="fam@chatroom")
        name("wxid_mom")
        self.assertEqual(lookups(), 2)  # a group event drops the cached record

    def test_member_aliases_never_wait_on_a_daemon_that_does_not_answer(self):
        t = self.make(base_routes())
        asked = lambda: [(p.rsplit("/", 1)[1], kw.get("timeout")) for _, p, kw in self.fake.calls if "/members/" in p]
        for _ in range(2):  # gone from the group (404): that member is not asked about again for a while
            self.assertEqual(t.contacts.member_aliases("fam@chatroom", "wxid_gone"), ())
        self.assertEqual(asked(), [("wxid_gone", 3.0)])

        def silent(**kw):
            raise httpx.ReadTimeout("no answer")
        for i in range(5):
            self.fake.routes[("GET", f"/accounts/{A}/groups/fam%40chatroom/members/wxid_{i}")] = silent
        self.fake.calls.clear()
        for i in range(5):
            self.assertEqual(t.contacts.member_aliases("fam@chatroom", f"wxid_{i}"), ())
        self.assertEqual(asked(), [("wxid_0", 3.0)])  # one wait, not one per member
        t.contacts.member_name("fam@chatroom", "wxid_1")  # a message's sender is still looked up each time
        self.assertEqual(asked()[-1], ("wxid_1", None))
        t.contacts.invalidate_members(group_id="fam@chatroom")
        t.contacts.member_aliases("fam@chatroom", "wxid_2")
        self.assertEqual(asked()[-1], ("wxid_2", 3.0))

    def test_quoted_member_is_named_like_a_sender(self):
        t = self.make(base_routes())
        common = {"threadId": "fam@chatroom", "type": 49, "senderId": "wxid_mom", "direction": "incoming",
                  "createdAt": "2026-12-01T08:00:00Z", "mentions": {"state": "known", "userIds": []}}
        q = t.build({**common, "id": "q2", "appMessageType": 57, "body": "好的 @小姨\u2005",
                     "mentions": {"state": "known", "userIds": [ME, "wxid_aunt"]},
                     "quote": {"senderName": "小姨", "senderId": "wxid_aunt", "embeddedText": "周末聚餐"}})
        self.assertEqual((q["quote"]["sender"], q["quotes_me"], q["mentioned_ids"]), ("王芳（小姨）", False, ["wxid_aunt"]))
        q = t.build({**common, "id": "q3", "appMessageType": 57, "body": "好的",
                     "quote": {"senderName": "小姨", "embeddedText": "周末聚餐"}})
        self.assertEqual(q["quote"]["sender"], "小姨")  # no senderId: the daemon's name as it is
        q = t.build({**common, "id": "q5", "appMessageType": 57, "body": "好的",
                     "quote": {"senderName": "老同学", "senderId": "wxid_gone", "embeddedText": "周末聚餐"}})
        self.assertEqual(q["quote"]["sender"], "老同学")  # lookup failed (left, not a contact): not the bare id
        dm = t.build({**common, "threadId": "wxid_mom", "id": "q4", "appMessageType": 57, "body": "好的",
                      "quote": {"senderName": "小姨", "senderId": "wxid_aunt", "embeddedText": "周末聚餐"}})
        self.assertEqual(dm["quote"]["sender"], "小姨")  # a 1:1 chat looks up no group member

    def test_app_messages(self):
        t = self.make(base_routes({("GET", f"/accounts/{A}/messages/f1/media"): Resp(body={"items": [
            {"kind": "file", "variant": "original", "filename": "报告.pdf", "advertisedByteLength": 1234,
             "state": "pending"}]})}))
        common = {"threadId": "fam@chatroom", "type": 49, "senderId": "wxid_aunt", "direction": "incoming",
                  "createdAt": "2026-12-01T08:00:00Z"}
        link = t.build({**common, "id": "l1", "appMessageType": 5, "body": "x",
                        "link": {"title": "标题", "description": "摘要", "url": "https://mp.weixin.qq.com/s/a",
                                 "sourceName": "某公众号"}})
        self.assertEqual((link["url"], link["title"], link["source_name"]), ("https://mp.weixin.qq.com/s/a", "标题", "某公众号"))
        quote = t.build({**common, "id": "q1", "appMessageType": 57, "body": "同意",
                         "quote": {"senderName": "小助手", "embeddedText": "明天见", "senderId": ME,
                                   "direction": "outgoing"}, "mentions": {"state": "known", "userIds": []}})
        self.assertEqual((quote["text"], quote["quote"]["text"], quote["quotes_me"]), ("同意", "明天见", True))
        finder = t.build({**common, "id": "v1", "appMessageType": 51, "body": "[Channels video] 某号: 猫 (0:30)",
                          "link": {"title": None, "description": "猫", "sourceName": "某号", "durationSeconds": 30}})
        self.assertEqual(finder["finder"], {"message_id": "v1", "nickname": "某号", "desc": "猫", "duration": 30,
                                            "media_type": 4})
        self.assertIsNotNone(t.finder_downloader(finder["finder"]))
        photo_finder = t.build({**common, "id": "v2", "appMessageType": 51, "body": "[Channels] 某号: 图文贴",
                                "link": {"title": None, "description": "图文贴", "sourceName": "某号", "durationSeconds": 15}})
        self.assertEqual(photo_finder["finder"]["media_type"], 2)
        self.assertIsNone(t.finder_downloader(photo_finder["finder"]))
        mp = t.build({**common, "id": "mp1", "appMessageType": 33, "body": "[Mini Program]\n哔哩哔哩\n视频标题\n简介",
                      "summary": {"kind": "mini_program", "appName": "哔哩哔哩", "title": "视频标题",
                                  "description": "简介", "isProfileCard": False}})
        self.assertEqual((mp["title"], mp["description"], mp["source_name"]), ("视频标题", "简介", "哔哩哔哩"))
        from wxbot.app.understand import understand
        self.assertEqual(understand(mp, None)[0], "[链接/文件] 视频标题 — 简介（哔哩哔哩）")
        note = t.build({**common, "id": "n1", "appMessageType": 24, "body": "[Note]\n清单\n护照",
                        "summary": {"kind": "note", "title": "清单", "excerpt": "护照"}})
        self.assertEqual((note["title"], note["description"]), ("清单", "护照"))
        fwd = t.build({**common, "id": "fw1", "appMessageType": 19, "body": "[Chat History]\n甲: 你好"})
        self.assertEqual(fwd["title"], "[Chat History]\n甲: 你好")
        f = t.build({**common, "id": "f1", "appMessageType": 6, "body": "报告.pdf"})
        self.assertEqual(f["file"], {"name": "报告.pdf", "size": 1234, "ext": "pdf", "md5": "", "message_id": "f1"})
        loc = t.build({**common, "id": "p1", "type": 48, "body": "公司 · 上海市"})
        self.assertEqual((loc["type"], loc["text"]), ("location", "公司 · 上海市"))

    def test_unconfirmed_group_member_is_not_cached(self):
        t = self.make(base_routes({
            ("GET", f"/accounts/{A}/groups/fam%40chatroom/members/wxid_new"): [
                Resp(body={"groupId": "fam@chatroom", "username": "wxid_new", "state": "unconfirmed",
                           "coverage": "cached", "member": None}),
                Resp(body={"groupId": "fam@chatroom", "username": "wxid_new", "state": "present",
                           "coverage": "cached", "member": {"displayName": "新成员"}})]}))
        self.assertEqual(t.contacts.member_name("fam@chatroom", "wxid_new"), "wxid_new")
        self.assertEqual(t.contacts.member_name("fam@chatroom", "wxid_new"), "新成员")
        self.assertEqual(t.contacts.member_name("fam@chatroom", "wxid_new"), "新成员")
        calls = [p for m, p, _ in self.fake.calls if p.endswith("/members/wxid_new")]
        self.assertEqual(len(calls), 2)

    def test_image_waits_for_the_full_copy_and_asks_once(self):
        jpg = b"\xff\xd8\xff" + b"0" * 100
        pending = Resp(body={"items": [{"kind": "image", "variant": "original", "state": "failed", "retryable": True}]})
        ready = Resp(body={"items": [{"kind": "image", "variant": "original", "state": "available",
                                      "contentUrl": f"/v1/accounts/{A}/media/a1/content", "byteLength": 103}]})
        t = self.make(base_routes({
            ("GET", f"/accounts/{A}/messages/i1/media"): [pending, pending, ready],
            ("POST", f"/accounts/{A}/messages/i1/media-transfers"): Resp(202, {"id": "job"}),
            ("GET", f"/accounts/{A}/media/a1/content"): Resp(content=jpg)}))
        self.store.set_enabled("wxid_mom", True, 0)
        import time as _t
        ev = t.build({"id": "i1", "threadId": "wxid_mom", "type": 3, "senderId": "wxid_mom", "direction": "incoming",
                      "createdAt": _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime())})
        self.assertEqual((ev["image_format"], ev["image_is_thumbnail"]), ("jpg", False))
        with open(ev["image_path"], "rb") as f:
            self.assertEqual(f.read(), jpg)
        self.assertEqual(len(self.fake.posted(f"/accounts/{A}/messages/i1/media-transfers")), 1)

    def test_download_skips_terminal_variant_and_falls_back_on_fetch_error(self):
        jpg = b"\xff\xd8\xff" + b"1" * 60
        thumb_jpg = b"\xff\xd8\xff" + b"2" * 40
        step1 = Resp(body={"items": [
            {"id": "a_orig", "kind": "image", "variant": "original", "state": "failed", "retryable": False},
            {"id": "a_std", "kind": "image", "variant": "standard", "state": "pending"}]})
        step2 = Resp(body={"items": [
            {"id": "a_orig", "kind": "image", "variant": "original", "state": "failed", "retryable": False},
            {"id": "a_std", "kind": "image", "variant": "standard", "state": "available",
             "contentUrl": f"/v1/accounts/{A}/media/a_std/content"}]})
        t = self.make(base_routes({
            ("GET", f"/accounts/{A}/messages/i2/media"): [step1, step2],
            ("POST", f"/accounts/{A}/messages/i2/media-transfers"): Resp(202, {"id": "job"}),
            ("GET", f"/accounts/{A}/media/a_std/content"): Resp(content=jpg)}))
        data, asset = t.download("i2", "image", 2.0, quality="normal")
        self.assertEqual((data, asset["id"]), (jpg, "a_std"))
        # Transfer pairs assetId with the selected asset's variant ("standard"), not mismatched "normal"
        self.assertEqual(self.fake.posted(f"/accounts/{A}/messages/i2/media-transfers")[0]["json"],
                         {"messageId": "i2", "assetId": "a_std", "quality": "standard"})

        # Oversized unknown-size original falls through to smaller known standard copy
        t_size = self.make(base_routes({
            ("GET", f"/accounts/{A}/messages/i_sz/media"): Resp(body={"items": [
                {"id": "a_big", "kind": "image", "variant": "original", "state": "available",
                 "contentUrl": f"/v1/accounts/{A}/media/a_big/content"},
                {"id": "a_sm", "kind": "image", "variant": "standard", "state": "available", "byteLength": len(jpg),
                 "contentUrl": f"/v1/accounts/{A}/media/a_sm/content"}]}),
            ("GET", f"/accounts/{A}/media/a_big/content"): Resp(content=b"\xff\xd8\xff" + b"9" * 500),
            ("GET", f"/accounts/{A}/media/a_sm/content"): Resp(content=jpg)}))
        data, asset = t_size.download("i_sz", "image", 2.0, max_bytes=200, allow_transfer=False)
        self.assertEqual((data, asset["id"]), (jpg, "a_sm"))

        # Zero timeout budget makes zero HTTP calls (including no thumbnail call)
        calls_before = len(self.fake.calls)
        self.assertEqual(t.download("i2", "image", 0.0, thumbnail_ok=True), (None, None))
        self.assertEqual(len(self.fake.calls), calls_before)

        # Available full variant returns 500 -> falls back to thumbnail instead of failing
        t2 = self.make(base_routes({
            ("GET", f"/accounts/{A}/messages/i3/media"): Resp(body={"items": [
                {"id": "a1", "kind": "image", "variant": "original", "state": "available",
                 "contentUrl": f"/v1/accounts/{A}/media/a1/content"},
                {"id": "a_th", "kind": "image", "variant": "thumbnail", "state": "available",
                 "contentUrl": f"/v1/accounts/{A}/media/a_th/content"}]}),
            ("GET", f"/accounts/{A}/media/a1/content"): Resp(500, {"error": {"code": "io", "message": "gone"}}),
            ("GET", f"/accounts/{A}/media/a_th/content"): Resp(content=thumb_jpg)}))
        data, asset = t2.download("i3", "image", 2.0, thumbnail_ok=True, allow_transfer=False)
        self.assertEqual((data, asset["variant"]), (thumb_jpg, "thumbnail"))

    def test_wecom_group_and_file_long_name_and_ffmpeg_timeout(self):
        routes = base_routes()
        routes[("GET", f"/accounts/{A}/contacts")] = Resp(body={"items": [
            {"id": "wxid_mom", "nickname": "妈妈昵称", "remark": "妈妈", "alias": None},
            {"id": "wxid_saved", "nickname": "已保存同事", "remark": None, "alias": None},
            {"id": ME, "nickname": "小助手", "remark": None}], "nextCursor": None})
        routes[("GET", f"/accounts/{A}/groups")] = Resp(body={"items": [
            {"id": "fam@chatroom", "name": "一家人", "remark": None},
            {"id": "work@im.chatroom", "name": "工作群", "remark": None}], "nextCursor": None})
        routes[("GET", f"/accounts/{A}/messages/f_long/media")] = Resp(body={"items": [
            {"kind": "file", "variant": "original", "state": "available",
             "contentUrl": f"/v1/accounts/{A}/media/fl/content"}]})
        routes[("GET", f"/accounts/{A}/media/fl/content")] = Resp(content=b"hello pdf")
        t = self.make(routes, cfg(mention=["一家人", "工作群"]))
        # Unsaved WeCom sender falls back to ID without calling /groups/.../members (upstream rejects @im.chatroom)
        ev = t.build({"id": "w1", "threadId": "work@im.chatroom", "type": 1, "senderId": "wxid_colleague",
                      "direction": "incoming", "body": "@助手 帮我看下", "createdAt": "2026-12-01T08:00:00Z",
                      "mentions": {"state": "known", "self": False, "all": False, "userIds": []}})
        self.assertEqual((ev["is_group"], ev["sender_name"], ev["mentions_me"]), (True, "wxid_colleague", True))
        self.assertFalse(any("work%40im.chatroom/members" in p for _, p, _ in self.fake.calls))
        # Saved contact in WeCom group still resolves from contacts
        ev2 = t.build({"id": "w2", "threadId": "work@im.chatroom", "type": 1, "senderId": "wxid_saved",
                       "direction": "incoming", "body": "收到", "createdAt": "2026-12-01T08:00:00Z"})
        self.assertEqual(ev2["sender_name"], "已保存同事")
        long_name = "超长文件名" * 60 + ".pdf"
        saved = t.fetch_file({"message_id": "f_long", "name": long_name}, max_bytes=10_000, timeout=1.0)
        self.assertIsNotNone(saved)
        self.assertTrue(saved.endswith(".pdf"))
        self.assertLessEqual(len(os.path.basename(saved).encode("utf-8")), 160)
        with open(saved, "rb") as f:
            self.assertEqual(f.read(), b"hello pdf")
        # Second fetch_file reuses cached copy without re-hitting daemon
        calls_before = len(self.fake.calls)
        self.assertEqual(t.fetch_file({"message_id": "f_long", "name": long_name}, max_bytes=10_000, timeout=1.0), saved)
        self.assertEqual(len(self.fake.calls), calls_before)

    def test_voice_wav_and_sticker_cache(self):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000), w.writeframes(b"\x00\x00" * 8000)
        gif = b"GIF89a" + b"1" * 40
        t = self.make(base_routes({
            ("GET", f"/accounts/{A}/messages/v1/media"): Resp(body={"items": [
                {"kind": "voice", "variant": "original", "state": "available", "contentUrl": "/v1/c/v"}]}),
            ("GET", "/c/v"): Resp(content=buf.getvalue()),
            ("GET", f"/accounts/{A}/messages/s1/media"): Resp(body={"items": [
                {"kind": "sticker", "variant": "original", "state": "available", "contentUrl": "/v1/c/s"}]}),
            ("GET", "/c/s"): Resp(content=gif)}))
        common = {"threadId": "wxid_mom", "senderId": "wxid_mom", "direction": "incoming"}
        ev = t.build({**common, "id": "v1", "type": 34, "createdAt": None})
        self.assertEqual(ev["voice_ms"], 500)
        self.assertTrue(ev["voice_path"].endswith("_voice.wav"))
        self.store.set_enabled("wxid_mom", True, 0)
        with patch("wxbot.media.emoticons.MEDIA_DIR", self.tmp.name):
            ev = t.build({**common, "id": "s1", "type": 47, "createdAt": None})
            import hashlib
            md5 = hashlib.md5(gif).hexdigest()
            self.assertEqual((ev["emoji"]["md5"], ev["emoji"]["file_len"]), (md5, len(gif)))
            self.assertTrue(os.path.exists(os.path.join(self.tmp.name, f"emoji_{md5}.gif")))


class TestRun(Base):
    def test_stream_delivers_watched_messages_and_saves_the_cursor(self):
        lines = ["data: " + json.dumps({"cursor": "5", "kind": "message.committed",
                                        "data": {"messageId": "x", "threadId": "wxid_stranger"}}), "",
                 "data: " + json.dumps({"cursor": "6", "kind": "message.committed",
                                        "data": {"messageId": "m1", "threadId": "wxid_mom"}}), ""]
        msg = {"id": "m1", "threadId": "wxid_mom", "type": 1, "senderId": "wxid_mom", "direction": "incoming",
               "body": "吃饭了吗", "createdAt": "2026-12-01T08:00:00Z"}
        t = self.make(base_routes({("GET", f"/accounts/{A}/events/stream"): Resp(lines=lines),
                                     ("GET", f"/accounts/{A}/messages/m1"): Resp(body=msg)}))
        got, ready = [], []
        t.on_ready = lambda first, at: ready.append(first)
        t._closed.wait = lambda _s: t._closed.set() or True  # one pass of the stream, then stop
        import threading
        import time as _t
        done = threading.Event()
        t.run(lambda ev: (got.append(ev), done.set()))
        self.assertTrue(done.wait(5))
        end = _t.monotonic() + 5
        while t._saved_cursor() != "6" and _t.monotonic() < end:
            done.wait(0.01)
        self.assertEqual(t._saved_cursor(), "6")
        self.assertEqual([e["text"] for e in got], ["吃饭了吗"])
        self.assertEqual(ready, [False])
        self.assertNotIn(("GET", f"/accounts/{A}/messages/x"), [(m, p) for m, p, _ in self.fake.calls])
        stream = [kw for m, p, kw in self.fake.calls if p == f"/accounts/{A}/events/stream"][0]
        self.assertEqual(stream["params"], {"after": "4"})  # first run: from the newest event, not "newest=true"
        kept = t.store.db.execute("select id, json_extract(event, '$.message_id') from events").fetchall()
        self.assertEqual(kept, [(got[0]["_event"], "m1")])

    def test_clean_eof_then_reopen_says_ready_again(self):
        t = self.make(base_routes({("GET", f"/accounts/{A}/events/stream"): Resp(lines=[])}))
        ready, status = [], []
        t.on_ready, t.on_status = (lambda first, at: ready.append(first)), status.append
        passes = []
        t._closed.wait = lambda _s: (passes.append(1), len(passes) >= 2 and t._closed.set())[1] or False
        t.run(lambda ev: None)
        self.assertEqual(ready, [False, False])
        self.assertEqual(status, ["ready", "detached", "ready", "detached"])

    def test_own_reply_echo_is_dropped_once_manual_sends_pass(self):
        t = self.make(base_routes({
            ("POST", f"/accounts/{A}/sends"): [
                Resp(202, {"id": "s1", "state": "accepted", "localMessageId": "o1"}),
                Resp(202, {"id": "s2", "state": "needs_review"}),
                Resp(400, {"error": {"code": "invalid_thread", "message": "bad"}}),
                Resp(202, {"id": "s4", "state": "failed", "errorCode": "blocked"})]}))
        t.send_text("wxid_mom", "好的")
        out = {"threadId": "wxid_mom", "type": 1, "direction": "outgoing", "createdAt": None}
        # ID-populated entry does NOT match a different message ID with the same text (manual send passes)
        self.assertFalse(t._is_echo({**out, "id": "o_manual", "body": "好的"}))
        self.assertTrue(t._is_echo({**out, "id": "o1", "body": "好的"}))
        self.assertFalse(t._is_echo({**out, "id": "o2", "body": "好的"}))  # once only
        self.assertFalse(t._is_echo({**out, "id": "o3", "body": "我自己打的"}))
        # ID-less / in-flight entry still matches once by chat and text
        t.send_text("wxid_mom", "再见")
        self.assertTrue(t._is_echo({**out, "id": "o9", "body": "再见"}))
        self.assertFalse(t._is_echo({**out, "id": "o10", "body": "再见"}))
        # 4xx and terminal failed sends remove their _sent entry so manual same-text is never dropped
        with self.assertRaises(aw.ApiError):
            t.send_text("wxid_mom", "失败文案")
        self.assertFalse(t._is_echo({**out, "id": "o11", "body": "失败文案"}))
        with self.assertRaises(aw.TerminalSendError):
            t.send_text("wxid_mom", "被拒文案")
        self.assertFalse(t._is_echo({**out, "id": "o12", "body": "被拒文案"}))

    def test_a_quote_reply_goes_out_plain_when_the_quote_is_refused(self):
        ok, sends = Resp(202, {"id": "s9", "state": "accepted", "localMessageId": "o9"}), ("POST", f"/accounts/{A}/sends")
        gone = Resp(404, {"error": {"code": "quote_target_unavailable", "message": "gone"}})
        recalled = Resp(410, {"error": {"code": "message_recalled", "message": "x"}})
        late = Resp(202, {"id": "s1", "state": "failed", "errorCode": "quote_target_unavailable"})  # recalled while queued
        target = {"message_id": "m1", "server_id": "777", "sender": "小姨", "text": "几点"}
        for answers, quoted in (([ok], True), ([gone, ok], None), ([recalled, ok], None), ([late, ok], None)):
            t = self.make(base_routes({sends: list(answers)}))
            r = t.send_text("fam@chatroom", "七点", quote=target)
            self.assertEqual(r.get("quoted"), quoted)
            posted = self.fake.posted(f"/accounts/{A}/sends")
            self.assertEqual(posted[0]["json"]["quote"], {"messageId": "m1", "serverId": "777"})
            self.assertEqual(posted[-1]["json"], {"threadId": "fam@chatroom", "text": "七点",
                                                  **({"quote": posted[0]["json"]["quote"]} if quoted else {})})
            self.assertEqual(len({p["headers"]["Idempotency-Key"] for p in posted}), len(answers))
            self.assertTrue(t._is_echo({"id": "o9", "threadId": "fam@chatroom", "type": 49, "appMessageType": 57,
                                        "direction": "outgoing", "body": "七点"}))
        # it may have gone out, or the quote isn't what is wrong (muted, no such chat): never sent a second time
        for answer in (Resp(500, {"error": {"code": "internal", "message": "x"}}),
                       Resp(404, {"error": {"code": "thread_not_found", "message": "x"}}),
                       Resp(202, {"id": "s1", "state": "failed", "errorCode": "service_rejected"})):
            t = self.make(base_routes({sends: answer}))
            with self.assertRaises((aw.ApiError, aw.TerminalSendError)):
                t.send_text("fam@chatroom", "七点", quote=target)
            self.assertEqual(len(self.fake.posted(f"/accounts/{A}/sends")), 1)

    def test_members_are_mentioned_by_id_and_a_refusal_sends_nothing(self):
        path = f"/accounts/{A}/sends"
        room = "fam@chatroom"
        t = self.make(base_routes({("POST", path): Resp(202, {"id": "s1", "state": "accepted"})}))
        t.ensure()
        t.send_text(room, "公布了", mentions=["wxid_a", "wxid_b"], idempotency_key="k")
        self.assertEqual(self.fake.posted(path)[-1]["json"],
                         {"threadId": room, "text": "公布了", "mentions": {"userIds": ["wxid_a", "wxid_b"]}})
        gone = Resp(409, {"error": {"code": "mention_member_unavailable", "message": "gone"}})
        late = Resp(202, {"id": "s1", "state": "failed", "errorCode": "mention_group_membership_unavailable"})
        older = Resp(400, {"error": {"code": "invalid_request", "message": "unknown field `mentions`"}})
        for refusal in (gone, late, older):
            t = self.make(base_routes({("POST", path): refusal}))
            t.ensure()
            with self.assertRaises(aw_transport.Unsupported):
                t.send_text(room, "公布了", mentions=["wxid_a"])
            self.assertEqual(len(self.fake.posted(path)), 1)
        with self.assertRaises(aw_transport.Unsupported):  # a WeCom group: the daemon has no members of it
            t.send_text("fam@im.chatroom", "公布了", mentions=["wxid_a"])
        self.assertEqual(len(self.fake.posted(path)), 1)
        t = self.make(base_routes({("POST", path): Resp(500, {"error": {"code": "internal", "message": "x"}})}))
        t.ensure()
        with self.assertRaises(aw.ApiError):  # it may have gone out
            t.send_text(room, "公布了", mentions=["wxid_a"])

    def test_the_echo_of_a_mention_has_the_names_in_front(self):
        t = self.make(base_routes())
        t.ensure()
        out = {"threadId": "fam@chatroom", "type": 1}
        for body, mentions, ours in (("@小雨\u2005@小明\u2005公布了", ["wxid_a", "wxid_b"], True), ("@小雨\u2005公布了", (), False),
                                     ("@小雨\u2005还没公布了", ["wxid_a"], False)):
            with t._track_sent("text", "fam@chatroom", "公布了", mentions):
                pass
            self.assertEqual(t._is_echo({**out, "id": "o1", "body": body}), ours, body)
            t._sent.clear()

    def test_everyone_in_a_group_but_the_bot(self):
        path = f"/accounts/{A}/groups/fam%40chatroom/members"
        t = self.make(base_routes({("GET", path): Resp(body={"items": [
            {"id": "wxid_a", "nickname": "陈明", "roomDisplayName": "小明"}, {"id": "wxid_x", "deleted": True},
            {"id": ME, "nickname": "助手"}], "nextCursor": None})}))
        t.ensure()
        self.assertEqual(t.contacts.members("fam@chatroom"), ["wxid_a"])
        self.assertEqual(t.contacts.member_aliases("fam@chatroom", "wxid_a")[0], "陈明（小明）")  # not asked for again
        self.assertEqual(t.contacts.members("wxid_mom"), [])

    def test_a_quote_replys_echo_before_its_id_is_known(self):
        t = self.make(base_routes({("POST", f"/accounts/{A}/sends"): Resp(202, {"id": "s2", "state": "needs_review"})}))
        t.send_text("fam@chatroom", "七点", quote={"message_id": "m1"})
        out = {"threadId": "fam@chatroom", "type": 49, "direction": "outgoing", "body": "七点"}
        self.assertFalse(t._is_echo({**out, "id": "o1", "appMessageType": 5}))  # a link with that title
        self.assertTrue(t._is_echo({**out, "id": "o2", "appMessageType": 57}))

    def test_typing_indicator(self):
        path = ("PUT", f"/accounts/{A}/threads/wxid_mom/typing")
        t = self.make(base_routes({path: Resp(body={"delivered": True, "status": "sent"})}))
        self.assertTrue(t.set_typing("wxid_mom", True))
        self.assertEqual(self.fake.calls[-1][2]["json"], {"active": True, "mode": "typing"})
        for answer in (Resp(body={"delivered": False, "status": "unsupported_thread"}), Resp(404, {})):  # or an older daemon
            self.assertFalse(self.make(base_routes({path: answer})).set_typing("wxid_mom", True))

    def test_media_sent_as_a_reply_says_what_it_answers(self):
        t = self.make(base_routes())
        self.store.add("fam@chatroom", "user", "王芳（小姨）：周末\n聚餐", type="text", server_id="501")
        self.store.add("fam@chatroom", "assistant", "[图片] 流程图", type="image", new_msg_id="502")
        msg = {"id": "m", "threadId": "fam@chatroom", "type": 43, "senderId": "wxid_u1", "direction": "incoming",
               "createdAt": None}
        quoted = lambda **q: t.build({**msg, "quote": {"type": 1, "state": "missing", "embeddedText": None, **q}})
        ev = quoted(serverId="501", senderId="wxid_aunt", direction="incoming")
        # ref: the quoted message's server ID, so a later reply can reach it past its history window
        self.assertEqual(ev["quote"], {"sender": "王芳（小姨）", "text": "周末 聚餐", "sender_id": "wxid_aunt", "ref": "501"})
        self.assertTrue(ev["at_others"])
        ev = quoted(serverId="502", senderId=ME, direction="outgoing")  # the bot's: context, not a call for it
        self.assertEqual(ev["quote"]["text"], "[图片] 流程图")
        self.assertFalse(ev.get("quotes_me") or ev.get("at_others"))
        self.assertNotIn("server_id", ev["quote"])
        q = quoted(serverId="50", senderId=ME, type=47)["quote"]  # not in our history: looked up again by the pipeline
        self.assertEqual((q["text"], q["server_id"]), ("[表情]", "50"))
        recalled = quoted(serverId="50", senderId=ME, state="recalled")["quote"]
        self.assertNotIn("server_id", recalled)
        self.assertNotIn("ref", recalled)  # a recalled message must not come back through a quote
        self.assertNotIn("quote", t.build({**msg, "quote": None}))
        # nobody's name known: no bare id, neither in the event nor in what the model reads
        ev = quoted(serverId="501", senderId="wxid_gone")
        self.assertEqual((ev["quote"]["sender"], quote_note(ev)), ("", "\n（引用 周末 聚餐）"))
        # a 1:1 chat names both sides, though the quote carries no name
        dm = {"threadId": "wxid_mom", "senderId": "wxid_mom"}
        for sid, who, bot in (("wxid_mom", "妈妈", None), (ME, "小助手", True)):
            ev = t.build({**msg, **dm, "quote": {"type": 3, "state": "missing", "serverId": "1", "senderId": sid}})
            self.assertEqual((ev["quote"]["sender"], ev["quote"].get("from_bot"), ev.get("at_others")), (who, bot, None))
            self.assertEqual(quote_note(ev), f"\n（引用 {who}：[图片]）")

    def test_a_quote_brings_back_nothing_said_while_off(self):
        t, chat = self.make(base_routes()), "fam@chatroom"
        self.store.add(chat, "user", "王芳（小姨）：关着时说的", at=1000, type="text", server_id="601")
        self.store.add(chat, "user", "王芳（小姨）：开着时说的", at=2000, type="text", server_id="602")
        msg = {"id": "m", "threadId": chat, "type": 47, "senderId": "wxid_aunt", "direction": "incoming", "createdAt": None}
        said = lambda sid: t.build({**msg, "quote": {"type": 1, "state": "missing", "serverId": sid,
                                                     "senderId": "wxid_aunt"}})["quote"]["text"]
        self.store.set_history_floor(chat, 1500)
        self.assertEqual((said("601"), said("602")), ("[消息]", "开着时说的"))
        self.store.set_enabled(chat, False)  # the floor moves only once the 开启 is handled
        self.assertEqual(said("602"), "[消息]")

    def test_article_through_the_account(self):
        path = ("GET", f"/accounts/{A}/messages/m1/article")
        t = self.make(base_routes({path: Resp(body={
            "title": "腌菜", "accountName": "西湖医院", "publishedAt": "2026-11-23T08:27:00Z", "url": "https://mp.weixin.qq.com/s/a",
            "markdown": "![图](https://mmbiz.qpic.cn/a)\n\n霉苋菜梗\n\n\n\n要腌满 20 天"})}))
        self.assertEqual(t.read_article("m1"), {
            "title": "腌菜", "source": "公众号：西湖医院", "date": "2026-11-23 16:27（北京时间）", "description": "",
            "text": "霉苋菜梗\n\n要腌满 20 天"})
        fresh = [Resp(401, {"error": {"code": "unauthorized", "message": ""}}), self.fake.routes[path]]
        t = self.make(base_routes({path: fresh}))
        with patch.object(t, "_reload_token", return_value=True):  # the daemon restarted with a new token
            self.assertEqual(t.read_article("m1")["title"], "腌菜")
        for answer in (Resp(502, {"error": {"code": "article_unavailable"}}), Resp(body={"title": "x", "markdown": ""})):
            self.assertIsNone(self.make(base_routes({path: answer})).read_article("m1"))

    def test_mentions_combine_known_list_with_typed_name(self):
        t = self.make(base_routes())
        msg = {"id": "m", "threadId": "fam@chatroom", "type": 1, "senderId": "wxid_aunt", "direction": "incoming",
               "createdAt": None}
        ev = t.build({**msg, "body": "@助手长 你好", "mentions": {"state": "known", "self": False, "userIds": ["wxid_x"]}})
        self.assertEqual((ev["mentions_me"], ev["at_others"]), (False, True))
        # Upstream sets state="known", userIds=[] for hand-typed @name (when <msgsource> exists without <atuserlist>)
        ev = t.build({**msg, "body": "@助手 明天见", "mentions": {"state": "known", "self": False, "userIds": []}})
        self.assertEqual((ev["mentions_me"], ev["at_others"]), (True, False))
        ev = t.build({**msg, "body": "@助手长 你好", "mentions": {"state": "unknown", "userIds": []}})
        self.assertFalse(ev["mentions_me"])  # @助手长 is not @助手

    def test_media_prefers_a_copy_that_fits_and_caps_video_duration(self):
        mp4 = b"\x00\x00\x00\x1cftypisom" + b"0" * 50
        t = self.make(base_routes({
            ("GET", f"/accounts/{A}/messages/v1/media"): Resp(body={"items": [
                {"id": "big", "kind": "video", "variant": "original", "state": "available", "byteLength": 10_000,
                 "contentUrl": "/v1/c/big"},
                {"id": "small", "kind": "video", "variant": "normal", "state": "available", "byteLength": 62,
                 "contentUrl": "/v1/c/small"}]}),
            ("GET", "/c/small"): Resp(content=mp4)}))
        data, asset = t.download("v1", "video", 1, max_bytes=1000)
        self.assertEqual((data, asset["id"]), (mp4, "small"))
        fetch = t.finder_downloader({"message_id": "v1"})
        with self.assertRaises(runtime.TooLong):
            fetch({"message_id": "v1", "duration": 900}, os.path.join(self.tmp.name, "v.mp4"),
                  {"video": {"max_duration_seconds": 300}})
        out_mp4 = os.path.join(self.tmp.name, "chat_vid.mp4")
        # Channels video with understated card duration (30s) still gets ffprobe-checked and rejected
        with patch.object(aw_media, "_probe_duration", return_value=400.0):
            with self.assertRaises(runtime.TooLong):
                fetch({"message_id": "v1", "duration": 30}, out_mp4, {"video": {"max_duration_seconds": 300}})
        self.assertFalse(os.path.exists(out_mp4))
        # Chat video (type 43) has no pre-download duration -> probed via ffprobe (unrounded) and skipped if unknown
        vfetch = t.video_downloader({"message_id": "v1"})
        with patch.object(aw_media, "_probe_duration", return_value=300.4):
            with self.assertRaises(runtime.TooLong):
                vfetch({"message_id": "v1"}, out_mp4, {"video": {"max_duration_seconds": 300}})
        self.assertFalse(os.path.exists(out_mp4))
        with patch.object(aw_media, "_probe_duration", return_value=0.0):
            with self.assertRaises(runtime.Skipped):
                vfetch({"message_id": "v1"}, out_mp4, {"video": {"max_duration_seconds": 300}})
        self.assertFalse(os.path.exists(out_mp4))

    def test_starts_without_any_chat_and_watches_the_first_one_added(self):
        """A new install has no chats when its account signs in: the bot must wait for one, not exit."""
        t = self.make(base_routes(), cfg(chats=[], mention=[]))
        self.assertEqual((t.targets, t.mode), (set(), {}))
        got = []
        ev = {"cursor": "9", "kind": "message.committed", "data": {"messageId": "m1", "threadId": "wxid_mom"}}
        self.assertTrue(t._handle(ev, got.append))  # nobody's chat is read before it is added
        self.assertEqual(got, [])
        self.assertEqual([p for _, p, _ in self.fake.calls if "/messages/" in p], [])

        self.assertEqual(t.reload_config(cfg(mention=[]))["added"], ["wxid_mom"])
        self.assertEqual(t.targets, {"wxid_mom"})

    def test_contact_updated_reloads_targets_and_worker_resilience(self):
        routes = base_routes()
        routes[("GET", f"/accounts/{A}/contacts")] = [
            Resp(body={"items": [{"id": ME, "nickname": "小助手"}], "nextCursor": None}),
            Resp(body={"items": [{"id": ME, "nickname": "小助手"},
                                 {"id": "wxid_mom", "nickname": "妈妈昵称", "remark": "妈妈"}], "nextCursor": None})]
        reloaded = []
        t = self.make(routes)
        t._contact_reload_cooldown = 0.0
        # Mimic main.py: on_contacts_reload applies reload_config using live_cfg
        live_cfg = [t.cfg]
        t.on_contacts_reload = lambda: (t.reload_config(live_cfg[0], refresh_contacts=False), reloaded.append(1))
        self.assertNotIn("wxid_mom", t.targets)
        # Singular `contact.updated` triggers coalesced off-worker refresh + callback
        self.assertTrue(t._handle({"cursor": "10", "kind": "contact.updated", "data": {"contactId": "wxid_mom"}},
                                  lambda ev: None))
        self.assertTrue(t._contacts_idle.wait(5))
        self.assertIn("wxid_mom", t.targets)
        self.assertEqual(reloaded, [1])
        # Contiguous watermark: cursor 11 fails transiently, cursor 12 succeeds -> saved cursor must NOT jump to 12!
        t._save_cursor("10")
        t._retry_base = 0.01
        routes[("GET", f"/accounts/{A}/messages/m_fail")] = [
            Resp(503, {"error": {"code": "busy", "message": "down"}}),
            Resp(503, {"error": {"code": "busy", "message": "down"}}),
            Resp(503, {"error": {"code": "busy", "message": "down"}}),
            Resp(body={"id": "m_fail", "threadId": "wxid_mom", "type": 1, "senderId": "wxid_mom",
                       "direction": "incoming", "body": "重试后补回", "createdAt": "2026-12-01T08:00:00Z"})]
        routes[("GET", f"/accounts/{A}/messages/m_dup")] = Resp(body={
            "id": "m_dup", "threadId": "wxid_mom", "type": 1, "senderId": "wxid_mom", "direction": "incoming",
            "body": "只收一次", "createdAt": "2026-12-01T08:00:00Z"})
        got = []
        ev11 = {"cursor": "11", "kind": "message.committed", "data": {"messageId": "m_fail", "threadId": "wxid_mom"}}
        ev12 = {"cursor": "12", "kind": "message.committed", "data": {"messageId": "m_dup", "threadId": "wxid_mom"}}
        t._process_event(ev11, got.append)
        t._process_event(ev12, got.append)
        self.assertEqual([e["text"] for e in got], ["只收一次"])
        self.assertEqual(t._saved_cursor(), "10")  # held at 10 while cursor 11 is unconfirmed
        # Retrying failed ev11 succeeds and releases the contiguous watermark to 12
        t._failed[0]["next_at"] = 0.0
        t._retry_failed(got.append)
        self.assertEqual([e["text"] for e in got], ["只收一次", "重试后补回"])
        self.assertEqual(t._saved_cursor(), "12")
        # Deduplication via _seen: second delivery of same messageId is skipped
        self.assertTrue(t._handle(ev12, got.append))
        self.assertEqual(len(got), 2)
        # _save_cursor_safe swallows DB lock error instead of crashing the worker
        with patch.object(t, "_save_cursor", side_effect=RuntimeError("database is locked")):
            self.assertFalse(t._save_cursor_safe("12"))

    def test_account_push_notified_ignored_and_runtime_identity_guard(self):
        self.assertFalse(aw_transport.is_account_state_event({"kind": "account.push", "data": {"state": "notified"}}))
        self.assertTrue(aw_transport.is_account_state_event({"kind": "account.updated", "data": {}}))
        self.assertTrue(aw_transport.is_account_state_event({"kind": "account.push", "data": {"state": "disconnected"}}))
        routes = base_routes()
        t = self.make(routes)
        # Runtime ownUsername swap marks identity mismatch and blocks both sending and ingestion
        routes[("GET", f"/accounts/{A}")] = Resp(body={"id": A, "authenticated": True, "ownUsername": "wxid_other"})
        self.assertFalse(t._account_ready())
        self.assertTrue(t._identity_mismatch)
        with self.assertRaises(NotReady):
            t.send_text("wxid_mom", "不应发送")
        self.assertFalse(t._handle({"cursor": "99", "kind": "message.committed",
                                    "data": {"messageId": "m99", "threadId": "wxid_mom"}}, lambda ev: None))
        # serverId change with wrong ownUsername aborts with SystemExit; empty ownUsername refuses reset with 409
        routes[("GET", "/status")] = Resp(body={"serverId": "srv-new"})
        t.store.set_state(t._server_id_key, "srv-old")
        with self.assertRaises(SystemExit):
            t._check_daemon_cursor("4")
        routes[("GET", f"/accounts/{A}")] = Resp(body={"id": A, "authenticated": False, "ownUsername": None})
        with self.assertRaises(aw.ApiError):
            t._check_daemon_cursor("4")

    def test_sign_out_is_logged_once_per_transition(self):
        routes = base_routes()
        t = self.make(routes)
        status, logged = [], []
        t.on_status = status.append
        t._watch_ready = lambda: None
        signed_in = routes[("GET", f"/accounts/{A}")]
        signed_out = Resp(body={"id": A, "authenticated": False, "ownUsername": ME})
        with patch.object(aw_transport, "log", logged.append):
            routes[("GET", f"/accounts/{A}")] = signed_out
            t._check_account()
            t._check_account()  # still signed out: no second line
            routes[("GET", f"/accounts/{A}")] = signed_in
            t._check_account()
            routes[("GET", f"/accounts/{A}")] = signed_out
            t._check_account()
        self.assertEqual(status, ["needs_login", "needs_login", "ready", "needs_login"])
        self.assertEqual(len(logged), 2)
        self.assertIn("signed out", logged[0])
        self.assertIn("monitor.py login", logged[0])

    def test_reconnecting_is_not_signed_out_until_it_takes_too_long(self):
        routes = base_routes()
        t = self.make(routes)
        status, logged = [], []
        t.on_status = status.append
        t._watch_ready = lambda: None
        routes[("GET", f"/accounts/{A}")] = Resp(body={"id": A, "authenticated": False, "ownUsername": ME,
                                                       "connection": "reconnecting"})
        clock = [1000.0]
        with patch.object(aw_transport, "log", logged.append), \
             patch.object(aw_transport.time, "monotonic", lambda: clock[0]):
            t._check_account()
            clock[0] += t._reconnect_grace - 1
            t._check_account()
            self.assertEqual((status, len(logged)), (["detached", "detached"], 1))
            self.assertIn("reconnecting", logged[0])
            self.assertNotIn("login", logged[0])
            clock[0] += 2  # WeChat may no longer take the saved login: the daemon still says reconnecting
            t._check_account()
            self.assertEqual((status[-1], len(logged)), ("needs_login", 2))
            self.assertIn("monitor.py login", logged[1])
            routes[("GET", f"/accounts/{A}")] = base_routes()[("GET", f"/accounts/{A}")]
            t._check_account()
            self.assertEqual((status[-1], t._reconnecting_since), ("ready", None))
            routes[("GET", f"/accounts/{A}")] = Resp(500, {"error": {"code": "internal", "message": "x"}})
            t._check_account()  # the daemon's trouble, not the sign-in's
            self.assertEqual(status[-1], "detached")

    def test_the_ready_watch_reports_a_reconnect_that_takes_too_long(self):
        routes = base_routes()
        t = self.make(routes)
        ready, status = threading.Event(), []
        t.on_ready = lambda first, at: ready.set()
        t.on_status = status.append
        answers = [("the account is reconnecting", "detached"), ("signed out", "needs_login"), ("signed out", "needs_login")]

        def account_ready():
            if not answers:
                return True
            t._not_ready = answers.pop(0)
            return False
        t._set_status("detached")
        with patch.object(t, "_account_ready", account_ready), \
             patch.object(t, "_closed", SimpleNamespace(wait=lambda s: False)):
            t._watch_ready()
            self.assertTrue(ready.wait(5))
        self.assertEqual(status, ["detached", "needs_login", "ready"])

    def test_a_bot_started_while_the_account_reconnects_asks_for_no_scan(self):
        status, notices = [], []
        routes = base_routes()
        back = Resp(body={"items": [{"id": A, "authenticated": False, "ownUsername": ME, "connection": "reconnecting"}]})
        routes[("GET", "/accounts")] = [back, routes[("GET", "/accounts")]]
        with patch.object(aw_transport, "notice", notices.append):
            t = aw.AgentWeChat(cfg(), self.store, client=aw.Client("http://127.0.0.1:9", "t", http=FakeDaemon(routes)),
                               on_status=status.append)
        self.assertEqual((t.me, status, notices), (ME, ["detached"], []))
        self.assertIsNone(t._reconnecting_since)  # the next reconnect gets its own grace

    def test_drawings_are_sent_as_originals(self):
        routes = base_routes({("POST", f"/accounts/{A}/uploads"): Resp(201, {"id": "src1"}),
                              ("POST", f"/accounts/{A}/sends"): Resp(202, {"job": {"id": "j1", "state": "completed"}})})
        t = self.make(routes)
        t.send_image("wxid_mom", b"\x89PNG\r\n\x1a\nfake")
        self.assertEqual(self.fake.posted(f"/accounts/{A}/sends")[0]["json"]["imageQuality"], "original")

    def test_report_pages_go_out_as_one_media_batch(self):
        # agent-wechat 4.9 `media_batch` (shape as a live send returned it): one parent job of kind "send_batch"
        # whose result.items[] fill in page by page; asSet merges 3+ into one set
        def item(i, state, **kw):
            return {"index": i, "kind": "image", "jobId": kw.get("job"), "state": state, "reason": kw.get("reason"),
                    "serverMessageId": kw.get("sid"), "messageId": kw.get("mid"), "retryable": False,
                    "sourceId": f"src{i + 1}"}

        def batch(state, items):
            return {"id": "b1", "kind": "send_batch", "state": state, "threadId": "wxid_mom",
                    "result": {"items": items, "mediaGroup": {"count": 3, "id": "g1"}, "messageIds": []}}

        ups = [Resp(201, {"id": f"src{i}"}) for i in (1, 2, 3)]
        routes = base_routes({
            ("POST", f"/accounts/{A}/uploads"): ups,
            ("POST", f"/accounts/{A}/sends"): Resp(202, batch("queued", [item(i, "pending") for i in range(3)])),
            ("GET", f"/accounts/{A}/jobs/b1"): [
                Resp(body=batch("running", [item(0, "accepted", job="j1", sid="s1", mid="m1"),
                                            item(1, "sending", job="j2"), item(2, "pending")])),
                Resp(body=batch("accepted", [item(0, "accepted", job="j1", sid="s1", mid="m1"),
                                             item(1, "failed", job="j2", reason="cdn_upload_failed"),
                                             item(2, "accepted", job="j3", sid="s3", mid="m3")])),
            ],
            **{("DELETE", f"/accounts/{A}/uploads/src{i}"): Resp(204, {}) for i in (1, 2, 3)},
        })
        t = self.make(routes)
        out = t.send_images("wxid_mom", [b"\x89PNG\r\n\x1a\np1", b"\x89PNG\r\n\x1a\np2", b"\x89PNG\r\n\x1a\np3"],
                            as_set=True)
        body = self.fake.posted(f"/accounts/{A}/sends")[0]["json"]
        self.assertEqual(body["kind"], "media_batch")
        self.assertEqual(body["threadId"], "wxid_mom")
        self.assertTrue(body["asSet"])
        self.assertEqual([(i["kind"], i["sourceId"], i["imageQuality"]) for i in body["items"]],
                         [("image", "src1", "original"), ("image", "src2", "original"), ("image", "src3", "original")])
        self.assertEqual(len(self.fake.posted(f"/accounts/{A}/uploads")), 3)
        # results follow the pages' order; a failed page says so, the rest are sent
        self.assertEqual((out[0]["client_msg_id"], out[0]["server_id"], out[0]["uncertain"]), ("j1", "s1", False))
        self.assertIn("cdn_upload_failed", out[1]["error"])
        self.assertEqual((out[2]["client_msg_id"], out[2]["server_id"], out[2]["local_message_id"]), ("j3", "s3", "m3"))
        # both sent pages are tracked so their echoes are dropped from the event stream
        self.assertTrue(t._is_echo({"id": "m1", "threadId": "wxid_mom", "type": 3}))
        self.assertTrue(t._is_echo({"serverId": "s3", "threadId": "wxid_mom", "type": 3}))
        # the failed page left nothing behind to wait for
        self.assertEqual(t._sent, [])
        # finished: the uploads are cleaned up
        deleted = {p for m, p, _ in self.fake.calls if m == "DELETE"}
        self.assertEqual(deleted, {f"/accounts/{A}/uploads/src{i}" for i in (1, 2, 3)})

    def test_a_page_still_sending_at_the_deadline_is_uncertain(self):
        pending = {"id": "b2", "kind": "send_batch", "state": "running", "result": {"items": [
            {"index": 0, "jobId": "j1", "state": "accepted", "serverMessageId": "s1", "messageId": "m1"},
            {"index": 1, "jobId": "j2", "state": "sending"}, {"index": 2, "jobId": None, "state": "pending"}]}}
        routes = base_routes({
            ("POST", f"/accounts/{A}/uploads"): [Resp(201, {"id": f"src{i}"}) for i in (1, 2, 3)],
            ("POST", f"/accounts/{A}/sends"): Resp(202, pending),
            ("GET", f"/accounts/{A}/jobs/b2"): Resp(body=pending),
        })
        t = self.make(routes)
        clock = iter(range(0, 10_000, 50))
        with patch.object(aw_send.time, "monotonic", lambda: next(clock)):
            out = t.send_images("wxid_mom", [b"a1", b"a2", b"a3"], as_set=True)
        self.assertEqual([r.get("uncertain") for r in out], [False, True, True])
        # still in flight: the uploads stay for the daemon to finish reading
        self.assertFalse([p for m, p, _ in self.fake.calls if m == "DELETE"])

    def test_a_set_needs_three_images(self):
        t = self.make(base_routes())
        with self.assertRaises(ValueError):
            t.send_images("wxid_mom", [b"a", b"b"], as_set=True)

    def test_waits_for_sign_in_and_fails_fast_on_bad_account(self):
        status = []
        empty = Resp(body={"items": []})
        signed_out = Resp(body={"items": [{"id": A, "authenticated": False, "ownUsername": None}]})
        routes = base_routes()
        routes[("GET", "/accounts")] = [empty, signed_out, routes[("GET", "/accounts")]]
        self.fake = FakeDaemon(routes)
        t = aw.AgentWeChat(cfg(), self.store, client=aw.Client("http://127.0.0.1:9", "t", http=self.fake),
                           on_status=status.append)
        self.assertEqual((t.me, status), (ME, ["needs_login", "needs_login"]))
        # Explicit typo'd agent_wechat_account raises SystemExit instead of waiting forever
        with self.assertRaises(SystemExit):
            aw.AgentWeChat(cfg(wechat={"transport": "agent-wechat", "agent_wechat_account": "missing"}),
                           self.store, client=aw.Client("http://127.0.0.1:9", "t", http=FakeDaemon(base_routes())))


class TestSend(unittest.TestCase):
    def setUp(self):
        p = patch.object(time, "sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)

    def client(self, routes):
        self.fake = FakeDaemon(routes)
        return aw.Client("http://127.0.0.1:9", "t", http=self.fake)

    def test_accepted_after_polling_with_an_idempotency_key(self):
        c = self.client({("POST", f"/accounts/{A}/sends"): Resp(202, {"id": "s1", "state": "queued"}),
                         ("GET", f"/accounts/{A}/sends/s1"): [Resp(body={"id": "s1", "state": "submitting"}),
                                                              Resp(body={"id": "s1", "state": "accepted",
                                                                         "clientId": "c9"})]})
        r = aw.send_text(c, A, "wxid_mom", "好的")
        self.assertEqual((r["client_msg_id"], r["task_id"]), ("c9", "s1"))
        sent = self.fake.posted(f"/accounts/{A}/sends")[0]
        self.assertEqual(sent["json"], {"threadId": "wxid_mom", "text": "好的"})
        self.assertTrue(sent["headers"]["Idempotency-Key"])

    def test_not_ready_and_failures(self):
        def refuse(**kw):
            raise httpx.ConnectError("refused")
        with self.assertRaises(NotReady):
            aw.send_text(self.client({("POST", f"/accounts/{A}/sends"): refuse}), A, "c", "t")
        offline = Resp(409, {"error": {"code": "account_not_connected", "message": "offline"}})
        with self.assertRaises(NotReady):
            aw.send_text(self.client({("POST", f"/accounts/{A}/sends"): offline}), A, "c", "t")
        auth_req = Resp(409, {"error": {"code": "auth_required", "message": "login"}})
        with self.assertRaises(NotReady):
            aw.send_text(self.client({("POST", f"/accounts/{A}/sends"): auth_req}), A, "c", "t")
        # Non-allowlisted 409 (e.g. thread_session_unavailable) is NOT NotReady
        conflict = Resp(409, {"error": {"code": "thread_session_unavailable", "message": "no session"}})
        with self.assertRaises(aw.ApiError):
            aw.send_text(self.client({("POST", f"/accounts/{A}/sends"): conflict}), A, "c", "t")
        bad = Resp(400, {"error": {"code": "invalid_thread", "message": "no"}})
        with self.assertRaises(aw.ApiError):
            aw.send_text(self.client({("POST", f"/accounts/{A}/sends"): bad}), A, "c", "t")
        failed = Resp(202, {"id": "s2", "state": "failed", "errorCode": "blocked"})
        with self.assertRaisesRegex(aw.TerminalSendError, "blocked"):
            aw.send_text(self.client({("POST", f"/accounts/{A}/sends"): failed}), A, "c", "t")
        cancelled = Resp(202, {"id": "s4", "state": "cancelled"})
        with self.assertRaisesRegex(aw.TerminalSendError, "cancelled"):
            aw.send_text(self.client({("POST", f"/accounts/{A}/sends"): cancelled}), A, "c", "t")
        review = Resp(202, {"id": "s3", "state": "needs_review"})
        r = aw.send_text(self.client({("POST", f"/accounts/{A}/sends"): review}), A, "c", "t")
        self.assertIn("needs_review", r["detail"])
        self.assertTrue(r["uncertain"])  # kept as uncertain, never resent

    def test_send_idempotency_recovery_and_401_retry(self):
        # ReadTimeout on POST -> retries by-idempotency-key lookup (404 then 200) and recovers without re-POSTing
        def read_timeout(**kw):
            raise httpx.ReadTimeout("timed out")
        c = self.client({
            ("POST", f"/accounts/{A}/sends"): read_timeout,
            ("GET", f"/accounts/{A}/sends/by-idempotency-key"): [
                Resp(404, {"error": {"code": "not_found", "message": ""}}),
                Resp(body={"id": "s_rec", "state": "accepted", "localMessageId": "lm1"})]})
        r = aw.send_text(c, A, "wxid_mom", "超时恢复")
        self.assertEqual((r["task_id"], r["local_message_id"], r["uncertain"]), ("s_rec", "lm1", False))
        self.assertEqual(len(self.fake.posted(f"/accounts/{A}/sends")), 1)

        # 503 daemon_stopping + 404 lookup -> confirmed not admitted -> raises NotReady
        c2 = self.client({
            ("POST", f"/accounts/{A}/sends"): Resp(503, {"error": {"code": "daemon_stopping", "message": "bye"}}),
            ("GET", f"/accounts/{A}/sends/by-idempotency-key"): Resp(404, {"error": {"code": "not_found", "message": ""}})})
        with self.assertRaises(NotReady):
            aw.send_text(c2, A, "wxid_mom", "未入队")

        # 503 daemon_stopping + 200 lookup -> already admitted -> recovers without NotReady / resend
        c3 = self.client({
            ("POST", f"/accounts/{A}/sends"): Resp(503, {"error": {"code": "daemon_stopping", "message": "bye"}}),
            ("GET", f"/accounts/{A}/sends/by-idempotency-key"): Resp(body={"id": "s_adm", "state": "accepted"})})
        r3 = aw.send_text(c3, A, "wxid_mom", "已入队")
        self.assertEqual(r3["task_id"], "s_adm")

        # 401 on POST -> reloads token via callback and retries once with the SAME Idempotency-Key
        c4 = self.client({("POST", f"/accounts/{A}/sends"): [
            Resp(401, {"error": {"code": "unauthorized", "message": "old token"}}),
            Resp(202, {"id": "s_ok", "state": "accepted"})]})
        def reload_tok():
            c4.set_token("new-tok")
            return True
        r4 = aw.send_text(c4, A, "wxid_mom", "换token", on_auth_error=reload_tok)
        self.assertEqual(r4["task_id"], "s_ok")
        posts = self.fake.posted(f"/accounts/{A}/sends")
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["headers"]["Idempotency-Key"], posts[1]["headers"]["Idempotency-Key"])
        self.assertEqual(posts[1]["headers"]["Authorization"], "Bearer new-tok")

        # 401 without token change maps to NotReady (always rejected pre-admission)
        c5 = self.client({("POST", f"/accounts/{A}/sends"): Resp(401, {"error": {"code": "unauthorized", "message": ""}})})
        with self.assertRaises(NotReady):
            aw.send_text(c5, A, "wxid_mom", "token无效", on_auth_error=lambda: False)

        # Still queued past SEND_WAIT_SECONDS -> atomic cancel succeeds -> raises NotReady
        c6 = self.client({
            ("POST", f"/accounts/{A}/sends"): Resp(202, {"id": "s_q", "state": "queued"}),
            ("GET", f"/accounts/{A}/sends/s_q"): Resp(body={"id": "s_q", "state": "queued"}),
            ("POST", f"/accounts/{A}/sends/s_q/cancel"): Resp(body={"id": "s_q", "state": "cancelled"})})
        with patch.object(aw_send, "SEND_WAIT_SECONDS", 0):
            with self.assertRaises(NotReady):
                aw.send_text(c6, A, "wxid_mom", "排队超时")
        self.assertEqual(len(self.fake.posted(f"/accounts/{A}/sends/s_q/cancel")), 1)

        # Status poll error (state -> unknown) still attempts atomic cancel
        c7 = self.client({
            ("POST", f"/accounts/{A}/sends"): Resp(202, {"id": "s_u", "state": "queued"}),
            ("GET", f"/accounts/{A}/sends/s_u"): Resp(500, {"error": {"code": "io", "message": "boom"}}),
            ("POST", f"/accounts/{A}/sends/s_u/cancel"): Resp(body={"id": "s_u", "state": "cancelled"})})
        with self.assertRaises(NotReady):
            aw.send_text(c7, A, "wxid_mom", "查询异常取消")
        self.assertEqual(len(self.fake.posted(f"/accounts/{A}/sends/s_u/cancel")), 1)

    def test_pick_account(self):
        none_r = {("GET", "/accounts"): Resp(body={"items": []})}
        with self.assertRaises(aw.NoAccountError):
            aw.pick_account(self.client(none_r), "")
        with self.assertRaises(aw.NoAccountError):  # zero accounts waits even when selector is configured
            aw.pick_account(self.client(none_r), "mybot")
        one = {("GET", "/accounts"): Resp(body={"items": [{"id": "b", "alias": "y", "authenticated": True}]})}
        self.assertEqual(aw.pick_account(self.client(one), "")["id"], "b")
        two = {("GET", "/accounts"): Resp(body={"items": [{"id": "a", "alias": "x", "authenticated": False},
                                                          {"id": "b", "alias": "y", "authenticated": True}]})}
        with self.assertRaises(SystemExit):  # refuses to guess among multiple accounts
            aw.pick_account(self.client(two), "")
        self.assertEqual(aw.pick_account(self.client(two), "x")["id"], "a")
        with self.assertRaises(SystemExit):
            aw.pick_account(self.client(two), "zz")

    def test_cli_login_needs_review_and_fresh_alias_creation(self):
        c = self.client({
            ("GET", "/accounts"): Resp(body={"items": [{"id": A, "authenticated": False}]}),
            ("POST", f"/accounts/{A}/auth/login"): Resp(202, {"id": "op1", "state": "pending"}),
            ("GET", f"/accounts/{A}/operations/op1"): Resp(body={
                "id": "op1", "state": "needs_review", "result": {"reason": "verify_device"}})})
        cli = aw.AgentWeChatCli(cfg(), client=c)
        with self.assertRaisesRegex(SystemExit, "needs_review.*verify_device"):
            cli.login(timeout=10)
        # Fresh daemon with explicit agent_wechat_account creates that alias during login
        c2 = self.client({
            ("GET", "/accounts"): [Resp(body={"items": []}),
                                   Resp(body={"items": [{"id": "a_new", "alias": "mybot", "authenticated": True,
                                                         "ownUsername": ME}]})],
            ("POST", "/accounts"): Resp(201, {"id": "a_new", "alias": "mybot"})})
        cli2 = aw.AgentWeChatCli(cfg(wechat={"transport": "agent-wechat", "agent_wechat_account": "mybot"}), client=c2)
        cli2.login(timeout=10)
        self.assertEqual(self.fake.posted("/accounts")[0]["json"], {"alias": "mybot"})

    def test_cli_qr_login_uses_the_auth_and_operations_routes(self):
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
        c = self.client({
            ("GET", "/accounts"): Resp(body={"items": [{"id": A, "authenticated": False}]}),
            ("POST", f"/accounts/{A}/auth/login"): Resp(202, {"id": "op1", "state": "pending"}),
            ("GET", f"/accounts/{A}/operations/op1"): [Resp(body={"id": "op1", "state": "pending"}),
                                                       Resp(body={"id": "op1", "state": "succeeded"})],
            ("GET", f"/accounts/{A}/operations/op1/qr"): Resp(content=png),
            ("GET", f"/accounts/{A}"): Resp(body={"id": A, "authenticated": True, "ownUsername": ME})})
        cli = aw.AgentWeChatCli(cfg(), client=c)
        with tempfile.TemporaryDirectory() as td, patch.object(aw_cli.base, "DATA", td), \
             patch.object(aw_cli.time, "sleep"):
            cli.login(timeout=10, force_qr=True)
            with open(os.path.join(td, "agent-wechat-login-qr.png"), "rb") as f:
                self.assertEqual(f.read(), png)
        self.assertFalse(hasattr(aw_cli, "subprocess"))  # never opens Preview.app with a raw PNG
        self.assertEqual(self.fake.posted(f"/accounts/{A}/auth/login")[0]["json"]["strategy"], "qr")
        self.assertFalse([p for _, p, _ in self.fake.calls if "login-attempts" in p])  # gone in agent-wechat 4.0

    def test_panel_auth_status_and_qr_lifecycle(self):
        from wxbot.transport.agent_wechat import auth as aw_auth

        png = b"\x89PNG\r\n\x1a\n" + b"qrbytes"
        # 1) Empty daemon -> needs_login on status, auto-creates alias on qr_start
        c_empty = self.client({
            ("GET", "/accounts"): [Resp(body={"items": []}),
                                   Resp(body={"items": []}),
                                   Resp(body={"items": [{"id": A, "alias": "bot", "authenticated": False}]})],
            ("POST", "/accounts"): Resp(201, {"account": {"id": A, "alias": "bot"}}),
            ("POST", f"/accounts/{A}/auth/login"): Resp(202, {"operation": {"id": "op_qr", "state": "pending"}}),
            ("GET", f"/accounts/{A}/operations/op_qr"): [
                Resp(body={"operation": {"id": "op_qr", "state": "pending"}}),
                Resp(body={"operation": {"id": "op_qr", "state": "pending"}}),
                Resp(body={"operation": {"id": "op_qr", "state": "awaiting_approval",
                                             "result": {"lanChallenge": "waiting_for_phone"}}}),
                Resp(body={"operation": {"id": "op_qr", "state": "succeeded"}}),
            ],
            ("GET", f"/accounts/{A}/operations/op_qr/qr"): [
                Resp(404, {"error": {"code": "not_ready", "message": "no qr yet"}}),
                Resp(content=png),
                Resp(content=png),
            ],
            ("GET", f"/accounts/{A}"): Resp(body={"account": {"id": A, "authenticated": True, "ownUsername": ME}}),
            ("DELETE", f"/accounts/{A}/operations/op_qr"): Resp(body={"id": "op_qr", "state": "cancelled"}),
        })
        st0 = aw_auth.account_status(cfg(), client=c_empty)
        self.assertEqual((st0["state"], st0["authenticated"]), ("needs_login", False))

        started = aw_auth.qr_start(cfg(), force_qr=True, client=c_empty)
        self.assertEqual((started["state"], started["token"], started["image"]), ("loading", f"{A}:op_qr", ""))
        self.assertEqual(self.fake.posted("/accounts")[0]["json"], {"alias": "bot"})
        self.assertEqual(self.fake.posted(f"/accounts/{A}/auth/login")[0]["json"]["strategy"], "qr")

        waiting = aw_auth.qr_poll(cfg(), started["token"], client=c_empty)
        self.assertEqual(waiting["state"], "waiting")
        self.assertTrue(waiting["image"].startswith("data:image/png;base64,"))

        scanned = aw_auth.qr_poll(cfg(), started["token"], client=c_empty)
        self.assertEqual(scanned["state"], "scanned")
        self.assertIn("同网校验", scanned["detail"])

        done = aw_auth.qr_poll(cfg(), started["token"], chat_names={ME: "阿呆助手"}, client=c_empty)
        self.assertEqual((done["state"], done["username"], done["nickname"]), ("ok", ME, "阿呆助手"))

        self.assertEqual(aw_auth.qr_cancel(cfg(), f"{A}:op_qr", client=c_empty), {"ok": True})
        self.assertEqual(self.fake.calls[-1][:2], ("DELETE", f"/accounts/{A}/operations/op_qr"))

        # 2) Multi-account ambiguity is config_error, which the login screen answers with 去设置
        two = {("GET", "/accounts"): Resp(body={"items": [{"id": "a1", "authenticated": False},
                                                          {"id": "a2", "authenticated": True}]})}
        c_two = self.client(two)
        st_two = aw_auth.account_status(cfg(), client=c_two)
        self.assertEqual((st_two["state"], st_two["authenticated"]), ("config_error", False))
        self.assertEqual(aw_auth.qr_start(cfg(), client=c_two)["state"], "config_error")
        self.assertEqual(self.fake.calls[-1][2]["timeout"], 5.0)  # the panel doesn't hang with the daemon
        with self.assertRaises(ValueError):
            aw_auth.qr_poll(cfg(), "bad token!", client=c_two)

    def test_panel_qr_start_waits_for_a_cancelled_sign_in_and_names_its_errors(self):
        from wxbot.transport.agent_wechat import auth as aw_auth

        accounts = {("GET", "/accounts"): Resp(body={"items": [{"id": A, "authenticated": False}]})}
        login, op = ("POST", f"/accounts/{A}/auth/login"), ("GET", f"/accounts/{A}/operations/op1")
        busy = Resp(409, {"error": {"code": "operation_in_progress", "message": "busy"}})
        started = Resp(202, {"operation": {"id": "op1", "state": "pending"}})
        pending = Resp(body={"operation": {"id": "op1", "state": "pending"}})
        with patch.object(aw_auth.time, "sleep") as sleep:
            got = aw_auth.qr_start(cfg(), client=self.client({**accounts, login: [busy, busy, started], op: pending}))
            self.assertEqual((got["state"], got["token"], sleep.call_count), ("loading", f"{A}:op1", 2))
            # still busy (another tab, the command line): says so, not that the daemon is down
            got = aw_auth.qr_start(cfg(), client=self.client({**accounts, login: busy}))
            self.assertEqual(got["state"], "error")
            self.assertIn("已有一个登录", got["detail"])
        for status, state in ((400, "error"), (401, "offline"), (503, "offline")):
            got = aw_auth.qr_start(cfg(), client=self.client({**accounts, login: Resp(status, {"error": {"code": "x"}})}))
            self.assertEqual(got["state"], state, status)
        # started, but its first look failed: the token still comes back, so it is polled (or cancelled)
        got = aw_auth.qr_start(cfg(), client=self.client({**accounts, login: started, op: Resp(503, {})}))
        self.assertEqual((got["state"], got["token"]), ("loading", f"{A}:op1"))

    def test_panel_qr_cancel_lets_the_next_sign_in_start(self):
        """The daemon runs one sign-in at a time and answers only its own routes: a cancel it doesn't know leaves the
        old one running, which holds the account (the bot can't read or send) for up to 5 minutes."""
        from wxbot.transport.agent_wechat import auth as aw_auth

        running = []

        def login(**kw):
            if running:
                return Resp(409, {"error": {"code": "operation_in_progress", "message": "busy"}})
            running.append("op1")
            return Resp(202, {"operation": {"id": "op1", "state": "starting"}})

        def cancel(**kw):
            running.clear()
            return Resp(body={"id": "op1", "state": "cancelled"})

        c = self.client({("GET", "/accounts"): Resp(body={"items": [{"id": A, "authenticated": False}]}),
                         ("POST", f"/accounts/{A}/auth/login"): login,
                         ("GET", f"/accounts/{A}/operations/op1"): Resp(body={"id": "op1", "state": "starting"}),
                         ("DELETE", f"/accounts/{A}/operations/op1"): cancel})
        with patch.object(aw_auth.time, "sleep"):
            first = aw_auth.qr_start(cfg(), client=c)
            aw_auth.qr_cancel(cfg(), first["token"], client=c)
            again = aw_auth.qr_start(cfg(), client=c)
            self.assertEqual((again["state"], again["token"]), ("loading", f"{A}:op1"))
            # a cancel the daemon refuses is logged, and the panel goes on
            with patch.object(aw_auth, "log") as log:
                self.assertEqual(aw_auth.qr_cancel(cfg(), f"{A}:gone", client=c), {"ok": True})
            self.assertIn("gone", log.call_args[0][0])

    def test_panel_qr_start_finds_the_sign_in_whose_answer_got_lost(self):
        from wxbot.transport.agent_wechat import auth as aw_auth

        ops, fails = {}, [1]

        def login(**kw):  # the daemon: one operation per key
            op = ops.setdefault(kw["headers"]["Idempotency-Key"], f"op{len(ops) + 1}")
            if fails and fails.pop():
                raise httpx.ReadTimeout("lost")
            return Resp(202, {"operation": {"id": op, "state": "starting"}})

        routes = {("GET", "/accounts"): Resp(body={"items": [{"id": A, "authenticated": False}]}),
                  ("POST", f"/accounts/{A}/auth/login"): login,
                  ("GET", f"/accounts/{A}/operations/op1"): Resp(body={"id": "op1", "state": "starting"})}
        got = aw_auth.qr_start(cfg(), client=self.client(routes))
        self.assertEqual((got["state"], got["token"], len(ops)), ("loading", f"{A}:op1", 1))
        # lost twice: the daemon doesn't answer
        fails[:] = [1, 1]
        c = self.client(routes)
        self.assertEqual(aw_auth.qr_start(cfg(), client=c)["state"], "offline")
        self.assertEqual(len(self.fake.posted(f"/accounts/{A}/auth/login")), 2)

    def test_panel_qr_poll_explains_the_phone_network_and_the_wrong_user(self):
        from wxbot.transport.agent_wechat import auth as aw_auth

        def poll(state, result):
            op = Resp(body={"id": "op1", "state": state, "result": result})
            return aw_auth.qr_poll(cfg(), f"{A}:op1", client=self.client({
                ("GET", f"/accounts/{A}/operations/op1"): op,
                ("GET", f"/accounts/{A}/operations/op1/qr"): Resp(content=b"\x89PNG")}))

        self.assertIn("同网校验", poll("awaiting_scan", {"lanChallenge": "waiting_for_phone"})["detail"])
        for lan in ("token_sent", "stopped", None):
            self.assertNotIn("同网", poll("awaiting_approval", {"lanChallenge": lan})["detail"], lan)
        for code, said in (("account_identity_mismatch", "原来的微信号"), ("login_lan_challenge_failed", "同网校验没有通过")):
            got = poll("failed", {"code": code, "retryable": False})
            self.assertEqual(got["state"], "error")
            self.assertIn(said, got["detail"])

    def test_panel_finds_the_account_of_a_wechat_user(self):
        from wxbot.transport.agent_wechat import auth as aw_auth

        c = self.client({("GET", "/accounts"): Resp(body={"items": [
            {"id": "a1", "alias": "bot", "ownUsername": "wxid_other"}, {"id": "a2", "ownUsername": ME}]})})
        self.assertEqual([aw_auth.account_of(cfg(), u, client=c) for u in ("wxid_other", ME, "wxid_x")], ["bot", "a2", ""])
        down = self.client({("GET", "/accounts"): Resp(503, {})})
        self.assertEqual(aw_auth.account_of(cfg(), ME, client=down), "")

    def test_panel_qr_poll_after_the_phone_approved(self):
        from wxbot.transport.agent_wechat import auth as aw_auth

        for body in ({"id": "op1", "state": "authenticating"},
                     {"id": "op1", "state": "running", "result": {"state": "authenticating"}}):
            c = self.client({("GET", f"/accounts/{A}/operations/op1"): Resp(body={"operation": body})})
            self.assertEqual(aw_auth.qr_poll(cfg(), f"{A}:op1", client=c)["state"], "authenticating")
        c = self.client({("GET", f"/accounts/{A}/operations/op1"): Resp(502, {})})
        self.assertEqual(aw_auth.qr_poll(cfg(), f"{A}:op1", client=c)["state"], "offline")  # the panel retries it

    def test_panel_status_while_the_account_reconnects(self):
        from wxbot.transport.agent_wechat import auth as aw_auth

        back = {("GET", "/accounts"): Resp(body={"items": [{"id": A, "authenticated": False, "ownUsername": ME,
                                                            "connection": "reconnecting"}]})}
        st = aw_auth.account_status(cfg(), client=self.client(back))
        self.assertEqual((st["state"], st["authenticated"]), ("reconnecting", False))

    def test_panel_logout_waits_for_operation_and_clears_auth(self):
        from wxbot.transport.agent_wechat import auth as aw_auth

        busy = Resp(409, {"error": {"code": "operation_in_progress", "message": "busy"}})
        c = self.client({
            ("GET", "/accounts"): Resp(body={"items": [{"id": A, "alias": "bot", "authenticated": True, "ownUsername": ME}]}),
            ("POST", f"/accounts/{A}/logout"): [busy, Resp(202, {"operation": {"id": "op_out", "state": "pending"}})],
            ("GET", f"/accounts/{A}/operations/op_out"): [
                Resp(body={"operation": {"id": "op_out", "state": "running"}}),
                Resp(body={"operation": {"id": "op_out", "state": "succeeded"}}),
            ],
            ("GET", f"/accounts/{A}"): Resp(body={"account": {"id": A, "alias": "bot", "authenticated": False, "ownUsername": ME}}),
        })
        with patch.object(aw_auth.time, "sleep"):
            out = aw_auth.logout(cfg(), chat_names={ME: "小号助手"}, client=c)
        self.assertEqual((out["state"], out["authenticated"], out["username"], out["nickname"]),
                         ("needs_login", False, ME, "小号助手"))
        posted = self.fake.posted(f"/accounts/{A}/logout")
        self.assertEqual(len(posted), 2)
        self.assertEqual(posted[0]["headers"]["Idempotency-Key"], posted[1]["headers"]["Idempotency-Key"])

        self.assertNotIn("warning", out)

    def test_panel_logout_says_what_really_happened(self):
        from wxbot.transport.agent_wechat import auth as aw_auth

        op = lambda st: Resp(202, {"id": "op_out", "state": st})
        signed_out = Resp(body={"id": A, "authenticated": False, "ownUsername": ME})

        def logout(post, authed=True, acc=signed_out, poll=None):
            c = self.client({("GET", "/accounts"): Resp(body={"items": [{"id": A, "authenticated": authed, "ownUsername": ME}]}),
                             ("POST", f"/accounts/{A}/logout"): post, ("GET", f"/accounts/{A}"): acc,
                             ("GET", f"/accounts/{A}/operations/op_out"): poll or Resp(503, {})})
            with patch.object(aw_auth.time, "sleep"):
                return aw_auth.logout(cfg(), client=c)

        # not signed in (reconnecting, say): asked all the same, as that is what stops it from reconnecting
        self.assertNotIn("warning", logout(op("succeeded"), authed=False))
        self.assertEqual(len(self.fake.posted(f"/accounts/{A}/logout")), 1)
        # accepted: signed out here whatever WeChat's server said, or didn't
        for got in (logout(op("failed")), logout(op("needs_review")), logout(op("queued")),
                    logout(op("succeeded"), acc=Resp(503, {}))):
            self.assertEqual((got["state"], got["authenticated"], got["username"]), ("needs_login", False, ME))
            self.assertIn("微信没有确认", got["warning"])
        # refused: nothing happened
        for post, said in ((Resp(409, {"error": {"code": "operation_in_progress"}}), "另一个退出"), (Resp(503, {}), "503")):
            with self.assertRaisesRegex(ValueError, said):
                logout(post)

    def test_panel_login_with_a_saved_device_asks_the_phone(self):
        from wxbot.transport.agent_wechat import auth as aw_auth

        for qr, state in ((False, "approve"), (True, "scanned")):
            c = self.client({("GET", f"/accounts/{A}/operations/op1"): Resp(body={
                "id": "op1", "state": "awaiting_approval", "result": {"qrAvailable": qr, "lanChallenge": None}})})
            got = aw_auth.qr_poll(cfg(), f"{A}:op1", client=c)
            self.assertEqual((got["state"], got["token"]), (state, f"{A}:op1"))


class TestEdges(Base):
    def test_daemon_reset_cursor_ahead_of_newest_and_server_id_change(self):
        t = self.make(base_routes({("GET", f"/accounts/{A}/events/stream"): Resp(lines=[])}))
        t._save_cursor("50000")
        t._closed.wait = lambda _s: t._closed.set() or True
        t.run(lambda ev: None)
        self.assertEqual(t._saved_cursor(), "4")  # reset down to daemon's newest before opening stream
        streams = [kw["params"] for m, p, kw in self.fake.calls if p == f"/accounts/{A}/events/stream"]
        self.assertEqual(streams, [{"after": "4"}])

        # serverId change resets saved cursor even if numeric cursor happened to be <= newest
        t2 = self.make(base_routes({
            ("GET", "/status"): Resp(body={"serverId": "srv-2"}),
            ("GET", f"/accounts/{A}/events"): Resp(body={"items": [], "nextCursor": "9"}),
            ("GET", f"/accounts/{A}/events/stream"): Resp(lines=[])}))
        t2.store.set_state(t2._server_id_key, "srv-1")
        t2._save_cursor("3")
        t2._closed.wait = lambda _s: t2._closed.set() or True
        t2.run(lambda ev: None)
        self.assertEqual(t2._saved_cursor(), "9")

    def test_410_expired_cursor_drains_full_retained_log_and_retries_on_error(self):
        def _events_route(items, min_after):
            def handler(**kw):
                params = kw.get("params") or {}
                limit = int(params.get("limit") or 100)
                if params.get("newest") == "true":
                    tail = items[-limit:]
                    return Resp(body={"items": tail, "nextCursor": tail[-1]["cursor"]})
                after = int(params.get("after") or 0)
                if after < min_after:
                    return Resp(410, {"error": {"code": "event_cursor_expired", "message": "pruned"}})
                page = [e for e in items if int(e["cursor"]) > after][:limit]
                return Resp(body={"items": page, "nextCursor": page[-1]["cursor"] if page else str(after)})
            return handler

        # Simulate real upstream store retaining events 100..350 (>200 events -> requires multi-page drain)
        retained = [
            {"cursor": str(s), "kind": "message.committed", "data": {"messageId": f"m{s}", "threadId": "wxid_mom"}}
            if s in (150, 340) else {"cursor": str(s), "kind": "account.push", "data": {"state": "notified"}}
            for s in range(100, 351)
        ]
        routes = base_routes({
            ("GET", f"/accounts/{A}/events"): _events_route(retained, 99),
            ("GET", f"/accounts/{A}/events/stream"): [
                Resp(410, {"error": {"code": "event_cursor_expired", "message": "gone"}}),
                Resp(lines=[])],
            ("GET", f"/accounts/{A}/messages/m150"): Resp(body={
                "id": "m150", "threadId": "wxid_mom", "type": 1, "senderId": "wxid_mom",
                "direction": "incoming", "body": "早期保留消息", "createdAt": "2026-12-01T08:00:00Z"}),
            ("GET", f"/accounts/{A}/messages/m340"): Resp(body={
                "id": "m340", "threadId": "wxid_mom", "type": 1, "senderId": "wxid_mom",
                "direction": "incoming", "body": "晚期保留消息", "createdAt": "2026-12-01T08:00:00Z"})})
        t = self.make(routes)
        t._save_cursor("5")
        got = []
        done = threading.Event()
        t._closed.wait = lambda _s: t._closed.set() or True
        t.run(lambda ev: (got.append(ev), len(got) >= 2 and done.set()))
        self.assertTrue(done.wait(5))
        end = time.monotonic() + 5
        while t._saved_cursor() != "350" and time.monotonic() < end:
            done.wait(0.01)
        self.assertEqual([e["text"] for e in got], ["早期保留消息", "晚期保留消息"])
        streams = [kw["params"] for m, p, kw in self.fake.calls if p == f"/accounts/{A}/events/stream"]
        self.assertEqual(streams, [{"after": "5"}, {"after": "350"}])

        # Transient error during 410 recovery preserves `after` (does NOT jump to head) and retries
        calls = {"n": 0}
        def flaky_events(**kw):
            calls["n"] += 1
            if calls["n"] == 2:  # fail the first recovery newest_cursor call
                return Resp(503, {"error": {"code": "busy", "message": "down"}})
            return Resp(body={"items": [], "nextCursor": "20"})
        routes2 = base_routes({
            ("GET", f"/accounts/{A}/events"): flaky_events,
            ("GET", f"/accounts/{A}/events/stream"): [
                Resp(lines=["event: error", 'data: {"error":{"code":"event_cursor_expired"}}', ""]),
                Resp(410, {"error": {"code": "event_cursor_expired", "message": "gone"}}),
                Resp(lines=[])]})
        t2 = self.make(routes2)
        t2._save_cursor("5")
        passes = []
        t2._closed.wait = lambda _s: (passes.append(1), len(passes) >= 2 and t2._closed.set())[1] or False
        t2.run(lambda ev: None)
        self.assertEqual(t2._saved_cursor(), "20")
        streams2 = [kw["params"] for m, p, kw in self.fake.calls if p == f"/accounts/{A}/events/stream"]
        self.assertEqual(streams2, [{"after": "5"}, {"after": "5"}, {"after": "20"}])

        # Sparse sequence IDs spanning > 10,000 still recover earliest retained row (1000..25000 step 200)
        sparse = [{"cursor": str(s), "kind": "account.push", "data": {"state": "notified"}}
                  for s in range(1000, 25001, 200)]
        t3 = self.make(base_routes({("GET", f"/accounts/{A}/events"): _events_route(sparse, 999)}))
        new_after, items = t3._recover_expired_cursor("5")
        self.assertEqual((new_after, items[0]["cursor"], len(items)), ("25000", "1000", len(sparse)))

    def test_loopback_client_ignores_http_proxy(self):
        with patch.dict(os.environ, {"HTTP_PROXY": "http://proxy.evil.example:8080", "NO_PROXY": ""}):
            c_local = aw.Client("http://127.0.0.1:6174", "secret")
            try:
                self.assertEqual(c_local.http._mounts, {})
            finally:
                c_local.http.close()

    def test_stream_401_reloads_token(self):
        t = self.make(base_routes({("GET", f"/accounts/{A}/events/stream"): [
            Resp(401, {"error": {"code": "unauthorized", "message": "rotated"}}),
            Resp(lines=[])]}))
        passes = []
        t._closed.wait = lambda _s: (passes.append(1), len(passes) >= 2 and t._closed.set())[1] or False
        with patch.object(aw_client, "load_token", return_value="rotated-tok"):
            t.run(lambda ev: None)
        stream_auths = [kw["headers"].get("Authorization")
                        for m, p, kw in self.fake.calls if p == f"/accounts/{A}/events/stream"]
        self.assertEqual(stream_auths, ["Bearer tok", "Bearer rotated-tok"])

    def test_url_and_token_scope(self):
        self.assertEqual(aw.settings({"wechat": {"agent_wechat_url": "http://127.0.0.1:6174/v1/"}})["url"],
                         "http://127.0.0.1:6174")
        self.assertEqual(aw.settings({"wechat": {"agent_wechat_url": "https://h:6174/v1/"}})["url"], "https://h:6174")
        with self.assertRaises(ValueError):
            aw.settings({"wechat": {"agent_wechat_url": "http://h:6174/v1/"}})
        fake = FakeDaemon({("GET", "/c/x"): Resp(content=b"ok")})
        c = aw.Client("https://h:6174", "secret", http=fake)
        c.get_bytes("/v1/c/x")
        self.assertIn("Authorization", fake.calls[-1][2]["headers"])
        fake.routes[("GET", "/c/y")] = Resp(content=b"ok")
        c.get_bytes("https://cdn.example/v1/c/y")
        self.assertNotIn("Authorization", fake.calls[-1][2]["headers"])
        self.assertLessEqual(len(aw_messages.safe_id("x" * 300)), 80)
        self.assertNotEqual(aw_messages.safe_id("x" * 300 + "a"), aw_messages.safe_id("x" * 300 + "b"))


class TestFiles(unittest.TestCase):
    def test_cache_key_tells_messages_apart_and_agent_wechat_error(self):
        from wxbot.features import files
        a = {"name": "notes.txt", "size": 10, "time": 100, "message_id": "m1"}
        self.assertNotEqual(files._cache_key(a), files._cache_key({**a, "message_id": "m2"}))
        old_fetcher = files._fetcher
        try:
            files.set_fetcher(lambda fi, max_bytes, timeout: None)
            res = files.read({"name": "report.pdf", "ext": "pdf", "size": 0, "message_id": "m_miss"},
                             {"files": {"wait_seconds": 0}})
            self.assertIn("agent-wechat", res["error"])
        finally:
            files.set_fetcher(old_fetcher)


class TestCrossCutting(unittest.TestCase):
    def test_uncertain_send_pipeline_history_and_flush_guards(self):
        from wxbot.app.pipeline import Pipeline
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                sent_log, mem_calls = [], []
                fail_flag = [False]
                def _send_text(chat, text, *, idempotency_key=None):
                    if fail_flag[0]:
                        raise NotReady("down")
                    sent_log.append((chat, text, idempotency_key))
                    return {"client_msg_id": "c1", "task_id": "s1", "uncertain": True, "detail": "send s1 needs_review"}
                tr = fake_transport(
                    kind="agent-wechat", can_send_stickers=False, supports_idempotency_key=True, held_notice="",
                    mode={"wxid_mom": "always"}, send_text=_send_text,
                    send_emoji=lambda chat, s: (_ for _ in ()).throw(AssertionError("no stickers after uncertain text")),
                )
                stop_path = os.path.join(d, "STOP")
                p = Pipeline({"chats": ["wxid_mom"], "reply": {"stop_file": stop_path}}, st, tr)
                p.memory = SimpleNamespace(on_message=lambda *a, **kw: mem_calls.append((a, kw)))
                p.delivery.deliver("wxid_mom", "回复文本", stickers=[{"md5": "abc", "media_path": ""}])
                self.assertEqual(len(mem_calls), 1)
                self.assertFalse(mem_calls[0][1]["is_on"])  # uncertain reply not memorized
                self.assertEqual(st.history("wxid_mom", 0), [])
                status = p.deliver_proactive("wxid_mom", "提醒文本", source="reminder", idempotency_key="k_fixed")
                self.assertEqual((status, sent_log[-1][2]), ("uncertain", "k_fixed"))
                self.assertFalse(mem_calls[1][1]["is_on"])
                st.log_proactive("wxid_mom", "reminder", "k1", status, "提醒文本")
                self.assertTrue(st.has_proactive_dedup("wxid_mom", "reminder", "k1"))
                self.assertEqual(st.proactive_count_since("wxid_mom", "reminder", 0), 1)

                # flush_pending respects STOP, chat switch-off (except allow_off), empty watch list, and newer pending
                sent_log.clear()
                fail_flag[0] = True
                p.delivery.deliver("wxid_mom", "被暂存的回复")
                fail_flag[0] = False
                with open(stop_path, "w") as f:
                    f.write("stop")
                p.delivery.flush_pending()
                self.assertEqual(sent_log, [])
                os.remove(stop_path)

                fail_flag[0] = True
                p.delivery.deliver("wxid_mom", "关掉前的回复")
                st.set_enabled("wxid_mom", False, 100)
                fail_flag[0] = False
                p.delivery.flush_pending()
                self.assertEqual(sent_log, [])

                fail_flag[0] = True
                p.delivery.deliver("wxid_mom", "好的，已关闭", memorize=False, allow_off=True)
                fail_flag[0] = False
                p.delivery.flush_pending()
                self.assertEqual(len(sent_log), 1)

                sent_log.clear()
                st.set_enabled("wxid_mom", True, 200)
                fail_flag[0] = True
                p.delivery.deliver("wxid_mom", "移除前暂存")
                tr.mode = {}
                fail_flag[0] = False
                p.delivery.flush_pending()
                self.assertEqual(sent_log, [])

                # Older flush retry failing with NotReady never overwrites a newer pending reply
                tr.mode = {"wxid_mom": "always"}
                t_old = time.time() - 10
                meta = {"auto": None, "at": None, "memorize": True, "stickers": None, "allow_off": False}
                p.delivery.pending["wxid_mom"] = (t_old, "old reply", meta)
                def _race_send(chat, text, **kw):
                    if text == "old reply":
                        with p.delivery.lock:
                            p.delivery.pending[chat] = (t_old + 5, "new reply", meta)
                    raise NotReady("still down")
                tr.send_text = _race_send
                with patch("wxbot.app.delivery.notice"):
                    p.delivery.flush_pending()
                self.assertEqual(p.delivery.pending["wxid_mom"][1], "new reply")
            finally:
                st.db.close()

    def test_proactive_scheduler_reuses_inflight_idempotency_key_after_crash(self):
        from wxbot.app.scheduler import ProactiveScheduler
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                now = 1_796_000_000.0
                cfg_p = {"chat_profiles": {"wxid_mom": {"proactive": True, "timezone": "Asia/Shanghai",
                                                        "quiet_hours": ["00:00", "00:00"]}}}
                rid = st.add_reminder("wxid_mom", "explicit", "吃药", now - 60, pre_check=False)
                seen_keys = []
                def crashing_deliver(chat, text, **kw):
                    seen_keys.append((text, kw.get("idempotency_key")))
                    raise SystemExit("simulated crash after POST")
                sched1 = ProactiveScheduler(cfg_p, st, None, crashing_deliver, is_chat_on=lambda c: True)
                with patch.object(sched1, "_draft_simple_reminder", return_value="记得吃药"):
                    with self.assertRaises(SystemExit):
                        sched1._process_reminder(st.get_reminder(rid), now)
                # Restart with a new scheduler instance: must reuse exact saved key & text without re-drafting!
                def ok_deliver(chat, text, **kw):
                    seen_keys.append((text, kw.get("idempotency_key")))
                    return "sent"
                # Restart during quiet hours still reconciles the existing inflight key instead of deferring it
                cfg_q = {"chat_profiles": {"wxid_mom": {"proactive": True, "timezone": "Asia/Shanghai",
                                                        "quiet_hours": ["00:00", "23:59"]}}}
                sched2 = ProactiveScheduler(cfg_q, st, None, ok_deliver, is_chat_on=lambda c: True)
                with patch.object(sched2, "_draft_simple_reminder", side_effect=AssertionError("should not re-draft")):
                    sched2._process_reminder(st.get_reminder(rid), now + 5)
                self.assertEqual(len(seen_keys), 2)
                self.assertTrue(seen_keys[0][1])
                self.assertEqual(seen_keys[0], seen_keys[1])  # identical (text, idempotency_key)
                self.assertEqual(st.get_reminder(rid)["status"], "sent")
                self.assertEqual(st.state_keys("proactive_inflight:"), [])  # over: nothing of it stays behind
            finally:
                st.db.close()

    def test_bind_bot_account_guards_populated_db(self):
        from wxbot.app import main as wxmain
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "bot.db"))
            try:
                st.add("wxid_mom", "user", "hi", at=100)
                st.event_add({"chat": "wxid_mom", "is_self": True, "sender": "wxid_old_bot"})
                class DummyW:
                    def __init__(self, me):
                        self.me = me
                    def close(self):
                        pass
                with patch.object(wxmain, "DATA", d):
                    # Different from the sender of what was sent by hand before -> SystemExit
                    with self.assertRaises(SystemExit):
                        wxmain._bind_bot_account(st, DummyW("wxid_wrong_bot"), "agent-wechat")
                    # Peer chat collision (logged in as watched friend!) -> SystemExit
                    with self.assertRaises(SystemExit):
                        wxmain._bind_bot_account(st, DummyW("wxid_mom"), "agent-wechat")
                    # Matching original account succeeds and binds bot_account
                    wxmain._bind_bot_account(st, DummyW("wxid_old_bot"), "agent-wechat")
                    self.assertEqual(st.get_state("bot_account"), "wxid_old_bot")
                    # Later switch to another account fails fast
                    with self.assertRaises(SystemExit):
                        wxmain._bind_bot_account(st, DummyW("wxid_other"), "agent-wechat")
            finally:
                st.db.close()

    def test_chat_view_video_fallback_and_rich_card(self):
        from panel import chat_view
        with tempfile.TemporaryDirectory() as d:
            media_dir = os.path.join(d, "media")
            os.makedirs(media_dir)
            tag = hashlib.md5(b"work@im.chatroom").hexdigest()[:8]
            fname = f"42_{tag}_vid_newmd5val.mp4"
            with open(os.path.join(media_dir, fname), "wb") as f:
                f.write(b"mp4")
            st = Store(os.path.join(d, "bot.db"))
            try:
                st.add("work@im.chatroom", "assistant", "待确认回复", at=1001, uncertain=True)
            finally:
                st.db.close()
            with patch.object(chat_view, "DATA", d), \
                 patch.object(chat_view, "VOICE_LIVE", os.path.join(d, "voice_stt_live.json")), \
                 patch.object(chat_view, "load_config", return_value={}), \
                 patch.object(chat_view, "_db", side_effect=lambda: sqlite3.connect(os.path.join(d, "bot.db"))):
                hit = chat_view._find_video_file(
                    "work@im.chatroom",
                    {"type": "video", "local_id": 42, "video": {"md5": "missingmd5", "new_md5": "newmd5val"}})
                self.assertEqual(hit, fname)
                record(d, [{
                        "chat": "work@im.chatroom", "chat_name": "工作群", "type": "app", "app_type": 33,
                        "sender": "u1", "sender_name": "同事", "time": 1000, "local_id": "mp1",
                        "reply": "mention", "title": "视频标题", "description": "简介", "source_name": "哔哩哔哩"
                    }])
                data = chat_view.chat("work@im.chatroom")
                self.assertTrue(data["is_group"])
                self.assertEqual(data["items"][0]["text"], "视频标题 — 简介（哔哩哔哩）")
                self.assertTrue(data["items"][1]["uncertain"])
                self.assertEqual(data["items"][1]["text"], "[发送状态未确认] 待确认回复")


class TestParityAndStickers(Base):
    def test_quote_variants_align_with_local(self):
        t = self.make(base_routes())
        common = {"threadId": "fam@chatroom", "type": 49, "appMessageType": 57, "senderId": "wxid_aunt",
                  "direction": "incoming", "body": "哈哈", "createdAt": "2026-12-01T08:00:00Z",
                  "mentions": {"state": "known", "userIds": []}}
        cases = [
            ({"state": "recalled", "type": 1, "senderName": "张三", "embeddedText": None}, "[原消息已撤回]"),
            ({"state": "embedded", "type": 3, "senderName": "张三", "embeddedImage": True}, "[图片]"),
            ({"state": "embedded", "type": 47, "senderName": "张三", "embeddedSticker": True}, "[表情]"),
            ({"state": "unsupported", "type": 43, "senderName": "张三"}, "[视频]"),
            ({"state": "embedded", "type": 49, "appMessageType": 51, "senderName": "张三",
              "embeddedLink": {"sourceName": "湖州发布", "description": "微塑料\n视频"}},
             "[视频号] 湖州发布：微塑料 视频"),
            ({"state": "embedded", "type": 49, "appMessageType": 5, "senderName": "张三",
              "embeddedLink": {"title": "一篇好文章", "url": "https://example.com/a"}},
             "一篇好文章"),
            ({"state": "embedded", "type": 49, "appMessageType": 33, "senderName": "张三",
              "embeddedText": "[Mini Program]\n哔哩哔哩\n视频标题",
              "embeddedSummary": {"kind": "mini_program", "appName": "哔哩哔哩", "title": "视频标题"}},
             "视频标题"),
            ({"state": "embedded", "type": 1, "senderId": "wxid_aunt", "senderName": "张三",
              "embeddedText": "wxid_aunt:\n明天见"}, "明天见"),
            ({"state": "embedded", "type": 1, "senderId": "wxid_aunt", "senderName": "张三",
              "embeddedText": "Agenda:\n明天见"}, "Agenda:\n明天见"),
        ]
        for idx, (q, want) in enumerate(cases):
            self.assertEqual(t.build({**common, "id": f"qv{idx}", "quote": q})["quote"]["text"], want)
        dm = t.build({**common, "id": "qv_dm", "threadId": "wxid_mom", "senderId": "wxid_mom",
                      "quote": {"state": "embedded", "type": 1, "senderId": "wxid_mom", "senderName": "妈妈",
                                "embeddedText": "Agenda:\n1. 买菜"}})
        self.assertEqual(dm["quote"]["text"], "Agenda:\n1. 买菜")

    def test_image_respects_fetch_full_false(self):
        thumb_jpg, full_jpg = b"\xff\xd8\xff" + b"t" * 40, b"\xff\xd8\xff" + b"f" * 80
        now_s = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        def _pending_thumb(full_state, retryable):
            full = {"id": "a_full", "kind": "image", "variant": "original", "state": full_state, "retryable": retryable}
            return [
                Resp(body={"items": [full, {"id": "a_th", "kind": "image", "variant": "thumbnail", "state": "pending"}]}),
                Resp(body={"items": [full, {"id": "a_th", "kind": "image", "variant": "thumbnail", "state": "available",
                                            "contentUrl": f"/v1/accounts/{A}/media/a_th/content"}]}),
            ]
        t = self.make(base_routes({
            ("GET", f"/accounts/{A}/messages/img_th/media"): Resp(body={"items": [
                {"id": "a_full", "kind": "image", "variant": "original", "state": "failed", "retryable": True},
                {"id": "a_th", "kind": "image", "variant": "thumbnail", "state": "available",
                 "contentUrl": f"/v1/accounts/{A}/media/a_th/content"}]}),
            ("GET", f"/accounts/{A}/media/a_th/content"): Resp(content=thumb_jpg),
            ("GET", f"/accounts/{A}/messages/img_th_wait/media"): _pending_thumb("failed", True),
            ("GET", f"/accounts/{A}/messages/img_exp_th_wait/media"): _pending_thumb("expired", False),
            ("GET", f"/accounts/{A}/messages/img_cached/media"): Resp(body={"items": [
                {"id": "a_cfull", "kind": "image", "variant": "original", "state": "available",
                 "contentUrl": f"/v1/accounts/{A}/media/a_cfull/content"}]}),
            ("GET", f"/accounts/{A}/media/a_cfull/content"): Resp(content=full_jpg),
        }), cfg(media={"fetch_full": False, "fetch_timeout_seconds": 10}))
        self.store.set_enabled("wxid_mom", True, 0)
        for mid in ("img_th", "img_th_wait", "img_exp_th_wait"):
            ev = t.build({"id": mid, "threadId": "wxid_mom", "type": 3, "senderId": "wxid_mom",
                          "direction": "incoming", "createdAt": now_s})
            self.assertEqual((ev["image_format"], ev["image_is_thumbnail"], ev["image_origin"]), ("jpg", True, "thumbnail"))
            self.assertEqual(self.fake.posted(f"/accounts/{A}/messages/{mid}/media-transfers"), [])
        self.fake.routes[("GET", f"/accounts/{A}/messages/img_exp_th_wait/media")] = _pending_thumb("expired", False)
        raw_exp, a_exp = t.download("img_exp_th_wait", "image", 5, thumbnail_ok=True, allow_transfer=True)
        self.assertEqual((raw_exp, a_exp["variant"]), (thumb_jpg, "thumbnail"))
        ev2 = t.build({"id": "img_cached", "threadId": "wxid_mom", "type": 3, "senderId": "wxid_mom",
                       "direction": "incoming", "createdAt": now_s})
        self.assertEqual((ev2["image_format"], ev2["image_is_thumbnail"]), ("jpg", False))

    def test_chat_video_duration_writeback_and_content_hash_cache(self):
        from wxbot.app.pipeline import Pipeline
        from wxbot.readers import channels

        runtime.clear_media()
        t = self.make(base_routes({
            ("GET", f"/accounts/{A}/messages/v_a/media"): Resp(body={"items": [
                {"kind": "video", "variant": "original", "state": "available",
                 "contentUrl": f"/v1/accounts/{A}/media/va/content"}]}),
            ("GET", f"/accounts/{A}/media/va/content"): Resp(content=MP4_BYTES),
            ("GET", f"/accounts/{A}/messages/v_b/media"): Resp(body={"items": [
                {"kind": "video", "variant": "original", "state": "available",
                 "contentUrl": f"/v1/accounts/{A}/media/vb/content"}]}),
            ("GET", f"/accounts/{A}/media/vb/content"): Resp(content=MP4_BYTES),
        }))
        self.store.set_enabled("fam@chatroom", True, 0)
        p = Pipeline(cfg(video={"enabled": True, "chat_videos": True, "max_duration_seconds": 60},
                         links={"finder": {"enabled": True}}),
                     self.store, t)
        p.memory = SimpleNamespace(
            on_message=lambda c, rid, at, role, text, is_on=False: self.store.add_memory_raw(rid, c, at, role, text) if is_on else None,
            build_tools=lambda *a, **kw: ([], {}), memory_data=lambda *a, **kw: "",
        )
        now = time.time()
        ev1 = {"chat": "fam@chatroom", "local_id": "v_a", "time": now, "type": "video", "video": {"message_id": "v_a"},
               "is_group": True, "sender": "wxid_aunt", "sender_name": "小姨", "reply": "mention", "is_self": False}
        ev2 = {**ev1, "local_id": "v_b", "time": now + 1, "video": {"message_id": "v_b"}}
        with patch.object(aw_media, "_probe_duration", return_value=14.6), \
             patch.object(videos, "missing_key", return_value=False), \
             patch.object(videos, "summarize_video", return_value="一只橘猫在跳箱子。") as sv:
            for ev in (ev1, ev2):
                p._ingest("fam@chatroom", ev)
                for d in ev.get("_media_done") or ():
                    self.assertTrue(d.wait(5))
        self.assertEqual(sv.call_count, 1)  # identical MP4 bytes deduplicate across message_ids
        want = "小姨：[视频（15秒）]\n简介：一只橘猫在跳箱子。"
        self.assertEqual([h["text"] for h in self.store.history("fam@chatroom", 0)], [want, want])
        self.assertEqual(self.store.db.execute("select text from memory_raw_docs where msg_id = ?",
                                               (ev1["_row_id"],)).fetchone()[0], want)

        # Channels (视频号) also deduplicates across distinct message_ids with identical MP4 bytes
        got_ch = []
        f1 = {"message_id": "v_a", "nickname": "某号", "desc": "猫视频", "duration": 15, "media_type": 4}
        f2 = {**f1, "message_id": "v_b"}
        with patch.object(aw_media, "_probe_duration", return_value=15.0), \
             patch.object(videos, "missing_key", return_value=False), \
             patch.object(channels, "summarize", return_value="视频号橘猫简介。") as sm:
            self.assertTrue(channels.describe(t.finder_downloader(f1), "fam@chatroom", "c1", f1, {}, lambda s, _: got_ch.append(s)).wait(5))
            self.assertTrue(channels.describe(t.finder_downloader(f2), "fam@chatroom", "c2", f2, {}, lambda s, _: got_ch.append(s)).wait(5))
        self.assertEqual((sm.call_count, got_ch), (1, ["视频号橘猫简介。", "视频号橘猫简介。"]))

        # Video cache key separates effective model, prompt, fps, and max_duration_seconds across chats
        runtime.clear_media()
        got_v = []
        cfgs = [
            {"models": {"video": {"use": "openrouter/bytedance-seed/seed-2.0-lite", "thinking": False}}},
            {"models": {"video": {"use": "ark/doubao-seed-2-1-lite", "thinking": True}}},
            {"video": {"summary_prompt": "提示B", "fps": 2.0, "max_frames": 20}},
            {"video": {"summary_prompt": "提示B", "max_duration_seconds": 10}},  # 15s > 10s -> skipped
        ]
        with patch.object(aw_media, "_probe_duration", return_value=15.0), \
             patch.object(videos, "missing_key", return_value=False), \
             patch.object(videos, "summarize_video", side_effect=["s1", "s2", "s3"]) as svk:
            for i, c_ov in enumerate(cfgs):
                self.assertTrue(videos.describe_video(
                    t.video_downloader({"message_id": "v_a"}), f"c{i}", f"m{i}",
                    {"message_id": "v_a"}, c_ov, lambda s, _: got_v.append(s)).wait(5))
        self.assertEqual((svk.call_count, got_v), (3, ["s1", "s2", "s3"]))

    def test_file_content_hash_cache_dedup(self):
        from wxbot.features import files
        from wxbot.media import docs

        files._files.clear()
        payload = "合同内容：2026年交付。".encode("utf-8")
        sha = hashlib.sha256(payload).hexdigest()
        t = self.make(base_routes({
            ("GET", f"/accounts/{A}/messages/fa/media"): Resp(body={"items": [
                {"kind": "file", "variant": "original", "filename": "a.txt", "advertisedByteLength": len(payload),
                 "state": "available", "contentUrl": f"/v1/accounts/{A}/media/fa/content"}]}),
            ("GET", f"/accounts/{A}/media/fa/content"): Resp(content=payload),
            ("GET", f"/accounts/{A}/messages/fb/media"): Resp(body={"items": [
                {"kind": "file", "variant": "original", "filename": "b.txt", "advertisedByteLength": len(payload),
                 "state": "available", "contentUrl": f"/v1/accounts/{A}/media/fb/content"}]}),
            ("GET", f"/accounts/{A}/media/fb/content"): Resp(content=payload),
            ("GET", f"/accounts/{A}/messages/fc/media"): Resp(body={"items": [
                {"kind": "file", "variant": "original", "filename": "c.txt", "byteLength": len(payload),
                 "sha256": sha, "state": "available", "contentUrl": f"/v1/accounts/{A}/media/fc/content"}]}),
            ("GET", f"/accounts/{A}/media/fc/content"): Resp(content=payload),
        }))
        files.set_fetcher(t.fetch_file)
        try:
            fa, fb = t.file_info("fa", "a.txt"), t.file_info("fb", "b.txt")
            with patch.object(docs, "extract", wraps=docs.extract) as ex:
                r1 = files.read(fa, {"files": {"wait_seconds": 1}})
                r2 = files.read(fb, {"files": {"wait_seconds": 1}})
            self.assertEqual(ex.call_count, 1)  # identical bytes across message_ids hit MD5 cache
            self.assertIn("2026年交付", r1["text"])
            self.assertEqual((r2["text"], r1["name"], r2["name"]), (r1["text"], "a.txt", "b.txt"))
            self.assertNotEqual(r1["path"], r2["path"])
            # sha256 from MediaAsset hits cache before fetch_file without leaking first chat's filename or path
            fc1 = t.file_info("fc", "c.txt")
            r3 = files.read(fc1, {"files": {"wait_seconds": 1}})
            calls_before = len(self.fake.calls)
            r4 = files.read({**fc1, "message_id": "fc_dup", "name": "other_chat_name.txt"}, {"files": {"wait_seconds": 1}})
            self.assertEqual((len(self.fake.calls), r4["text"], r4["name"]), (calls_before, r3["text"], "other_chat_name.txt"))
            self.assertNotIn("path", r4)
            # Hashless local files with same (dir, name, size, time) never cross-read text or leak path across chats
            fdir = os.path.join(self.tmp.name, "2026-04")
            os.makedirs(fdir, exist_ok=True)
            body_a, body_b = "会话A机密正文".encode("utf-8"), "会话B独立正文".encode("utf-8")
            pa, pb = os.path.join(fdir, "note.txt"), os.path.join(fdir, "note(1).txt")
            for p, data in ((pa, body_a), (pb, body_b)):
                with open(p, "wb") as f:
                    f.write(data)
            ra = files.read({"chat": "c1", "local_id": 10, "dir": fdir, "name": "note.txt", "time": 2000,
                             "size": len(body_a), "path": pa}, {"files": {"wait_seconds": 1}})
            rb = files.read({"chat": "c2", "local_id": 20, "dir": fdir, "name": "note.txt", "time": 2000,
                             "size": len(body_b), "path": pb}, {"files": {"wait_seconds": 1}})
            self.assertEqual((ra["text"].strip(), rb["text"].strip()), ("会话A机密正文", "会话B独立正文"))
        finally:
            files.set_fetcher(None)

    def test_send_emoji_saved_prepared_fallback_and_echo(self):
        import hashlib
        gif = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"
        md5_fav = hashlib.md5(gif).hexdigest()
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
        md5_png = hashlib.md5(png).hexdigest()
        png_path = os.path.join(self.tmp.name, f"emoji_{md5_png}.png")
        with open(png_path, "wb") as f:
            f.write(png)

        t = self.make(base_routes({
            ("POST", f"/accounts/{A}/sends"): [
                # 1. Saved sticker succeeds via MediaJob polling
                Resp(202, {"id": "job_s1", "kind": "sticker_send", "state": "queued"}),
                # 2. Saved PNG rejected (415) -> falls back to prepared upload
                Resp(415, {"error": {"code": "unsupported_sticker_send_format", "message": "not gif"}}),
                Resp(202, {"id": "job_p1", "kind": "sticker_send", "state": "available",
                           "serverMessageId": "srv_p1",
                           "result": {"serverAcceptance": "accepted", "serverMessageId": "srv_p1", "messageId": "m_p1"}}),
                # 3. Cached prep_id expired (410) -> re-prepares once and sends
                Resp(410, {"error": {"code": "sticker_preparation_expired", "message": "expired"}}),
                Resp(202, {"id": "job_p2", "kind": "sticker_send", "state": "available",
                           "serverMessageId": "srv_p2",
                           "result": {"serverAcceptance": "accepted", "serverMessageId": "srv_p2", "messageId": "m_p2"}}),
            ],
            ("GET", f"/accounts/{A}/jobs/job_s1"): [
                Resp(body={"id": "job_s1", "kind": "sticker_send", "state": "running"}),
                Resp(body={"id": "job_s1", "kind": "sticker_send", "state": "available", "serverMessageId": "srv_s1",
                           "result": {"serverAcceptance": "accepted", "serverMessageId": "srv_s1", "messageId": "m_s1"}}),
            ],
            ("POST", f"/accounts/{A}/uploads"): [Resp(201, {"id": "up_1"}), Resp(201, {"id": "up_2"})],
            ("POST", f"/accounts/{A}/sticker-preparations"): [
                Resp(202, {"id": "prep_1", "kind": "sticker_prepare", "state": "running"}),
                Resp(202, {"id": "prep_2", "kind": "sticker_prepare", "state": "available",
                           "result": {"id": "prep_2", "expiresAt": 9999999999}}),
            ],
            ("GET", f"/accounts/{A}/sticker-preparations/prep_1"): Resp(body={
                "id": "prep_1", "kind": "sticker_prepare", "state": "available",
                "result": {"id": "prep_1", "expiresAt": 9999999999}}),
            ("DELETE", f"/accounts/{A}/uploads/up_1"): Resp(body={"released": True}),
            ("DELETE", f"/accounts/{A}/uploads/up_2"): Resp(body={"released": True}),
        }))
        self.assertTrue(t.can_send_stickers)

        # 1. Saved sticker send + echo suppression
        r1 = t.send_emoji("wxid_mom", {"md5": md5_fav, "source": "wechat_fav", "media_path": ""})
        self.assertEqual((r1["client_msg_id"], r1["new_msg_id"], r1["uncertain"]), ("job_s1", "srv_s1", False))
        self.assertEqual(self.fake.posted(f"/accounts/{A}/sends")[0]["json"],
                         {"kind": "sticker", "threadId": "wxid_mom", "source": {"kind": "saved", "stickerId": md5_fav}})
        # Echo matches exact message/server ID once; manual text or other sticker still passes
        self.assertFalse(t._is_echo({"id": "m_manual", "threadId": "wxid_mom", "type": 47, "direction": "outgoing"}))
        self.assertTrue(t._is_echo({"id": "m_s1", "serverId": "srv_s1", "threadId": "wxid_mom", "type": 47,
                                    "direction": "outgoing"}))
        self.assertFalse(t._is_echo({"id": "m_s1", "serverId": "srv_s1", "threadId": "wxid_mom", "type": 47,
                                     "direction": "outgoing"}))

        # 2. Saved PNG rejected -> uploads, prepares with fit=True, cleans up upload, sends prepared
        r2 = t.send_emoji("wxid_mom", {"md5": md5_png, "source": "wechat_fav", "media_path": png_path})
        self.assertEqual((r2["new_msg_id"], r2["uncertain"]), ("srv_p1", False))
        self.assertEqual(self.fake.posted(f"/accounts/{A}/sends")[2]["json"],
                         {"kind": "sticker", "threadId": "wxid_mom",
                          "source": {"kind": "prepared", "preparationId": "prep_1"}})
        self.assertTrue(any(m == "DELETE" and p == f"/accounts/{A}/uploads/up_1" for m, p, _ in self.fake.calls))

        # 3. Received sticker reuses cached prep_1, gets 410 expired -> re-prepares prep_2 and succeeds
        r3 = t.send_emoji("wxid_mom", {"md5": md5_png, "source": "received", "media_path": png_path})
        self.assertEqual((r3["new_msg_id"], r3["uncertain"]), ("srv_p2", False))
        self.assertEqual(len(self.fake.posted(f"/accounts/{A}/uploads")), 2)

        # Sticker echo correlation: strict ID or MediaAsset.jobId match; concurrent CLI local_send is NEVER eaten!
        import threading
        t._sent.clear()
        self.fake.routes[("GET", f"/accounts/{A}/messages/m_cli_other/media")] = Resp(body={"items": [
            {"id": "a_cli", "kind": "sticker", "variant": "original", "state": "available", "jobId": "job_cli_other"}]})
        self.fake.routes[("GET", f"/accounts/{A}/messages/m_bot_late/media")] = Resp(body={"items": [
            {"id": "a_bot", "kind": "sticker", "variant": "original", "state": "available", "jobId": "job_bot_1"}]})
        done_unc = threading.Event()
        done_unc.set()
        t._sent.append({"kind": "sticker", "chat": "wxid_mom", "text": "", "at": 9999999999,
                        "ids": set(), "job_id": "job_bot_1", "done": done_unc})
        self.assertFalse(t._is_echo({"id": "tx1", "threadId": "wxid_mom", "type": 1, "body": "", "direction": "outgoing"},
                                    origin="local_send"))
        self.assertFalse(t._is_echo({"id": "st_manual", "threadId": "wxid_mom", "type": 47, "direction": "outgoing"},
                                    origin="sync"))
        self.assertFalse(t._is_echo({"id": "st_none", "threadId": "wxid_mom", "type": 47, "direction": "outgoing"}))
        # Concurrent CLI local_send has a different jobId -> NOT suppressed, and does NOT consume bot's entry
        self.assertFalse(t._is_echo({"id": "m_cli_other", "threadId": "wxid_mom", "type": 47, "direction": "outgoing"},
                                    origin="local_send"))
        self.assertEqual(len(t._sent), 1)
        # Bot's own uncertain sticker correlates via MediaAsset.jobId (including delayed /media projection)
        self.assertTrue(t._is_echo({"id": "m_bot_late", "threadId": "wxid_mom", "type": 47, "direction": "outgoing"},
                                   origin="local_send"))
        self.assertEqual(len(t._sent), 0)
        self.assertFalse(t._is_echo({"id": "m_bot_late", "threadId": "wxid_mom", "type": 47, "direction": "outgoing"},
                                    origin="local_send"))
        done_delay = threading.Event()
        done_delay.set()
        t._sent.append({"kind": "sticker", "chat": "wxid_mom", "text": "", "at": 9999999999,
                        "ids": set(), "job_id": "job_delay", "done": done_delay})
        self.fake.routes[("GET", f"/accounts/{A}/messages/m_delay_1/media")] = [
            Resp(body={"items": []}),
            Resp(body={"items": [{"id": "a_d", "kind": "sticker", "state": "available", "jobId": "job_delay"}]}),
        ]
        self.assertTrue(t._is_echo({"id": "m_delay_1", "threadId": "wxid_mom", "type": 47, "direction": "outgoing"},
                                   origin="local_send"))
        self.assertEqual(len(t._sent), 0)
        # Concurrent CLI text with identical body waits on in-flight send and does NOT consume bot's entry
        done_txt = threading.Event()
        entry_txt = {"kind": "text", "chat": "wxid_mom", "text": "好的", "at": 9999999999,
                     "ids": set(), "job_id": None, "done": done_txt}
        t._sent.append(entry_txt)
        def _finish_txt():
            time.sleep(0.05)
            with t._sent_lock:
                entry_txt["ids"].add("m_bot_txt")
            done_txt.set()
        th_t = threading.Thread(target=_finish_txt, daemon=True)
        th_t.start()
        self.assertFalse(t._is_echo({"id": "m_cli_txt", "threadId": "wxid_mom", "type": 1, "body": "好的",
                                     "direction": "outgoing"}, origin="local_send"))
        th_t.join(2)
        self.assertTrue(t._is_echo({"id": "m_bot_txt", "threadId": "wxid_mom", "type": 1, "body": "好的",
                                    "direction": "outgoing"}, origin="local_send"))
        self.assertEqual(len(t._sent), 0)

        # Upload / preparation never populates _sent before POST /sends, so manual stickers during prep pass through
        sent_during_upload = []
        png2 = b"\x89PNG\r\n\x1a\n" + b"Z" * 32
        md5_png2 = hashlib.md5(png2).hexdigest()
        png2_path = os.path.join(self.tmp.name, f"emoji_{md5_png2}.png")
        with open(png2_path, "wb") as f:
            f.write(png2)
        t2 = self.make(base_routes({
            ("POST", f"/accounts/{A}/uploads"): lambda **kw: (sent_during_upload.append(list(t2._sent)),
                                                              Resp(201, {"id": "up_x"}))[1],
            ("POST", f"/accounts/{A}/sticker-preparations"): Resp(202, {
                "id": "prep_x", "state": "available", "result": {"id": "prep_x", "expiresAt": 9999999999}}),
            ("DELETE", f"/accounts/{A}/uploads/up_x"): Resp(body={"released": True}),
            ("POST", f"/accounts/{A}/sends"): [
                # Upstream v3.7.0 Saved fallback errors: 409 sticker_source_not_allowed & async unsupported_media
                Resp(409, {"error": {"code": "sticker_source_not_allowed", "message": "empty cdn"}}),
                Resp(202, {"id": "job_px", "kind": "sticker_send", "state": "available", "serverMessageId": "srv_px",
                           "result": {"serverAcceptance": "accepted", "serverMessageId": "srv_px", "messageId": "m_px"}}),
                Resp(202, {"id": "job_um", "kind": "sticker_send", "state": "failed", "reason": "unsupported_media",
                           "result": {"serverAcceptance": "pending"}}),
                # Cached prep_x missing on daemon -> HTTP 404 not_found -> evicts & re-prepares
                Resp(404, {"error": {"code": "not_found", "message": "gone"}}),
                Resp(202, {"id": "job_px2", "kind": "sticker_send", "state": "available", "serverMessageId": "srv_px2",
                           "result": {"serverAcceptance": "accepted", "serverMessageId": "srv_px2", "messageId": "m_px2"}}),
            ],
        }))
        rx = t2.send_emoji("wxid_mom", {"md5": md5_png2, "source": "wechat_fav", "media_path": png2_path})
        self.assertEqual(rx["new_msg_id"], "srv_px")
        self.assertEqual(sent_during_upload, [[]])  # _sent was empty during upload/prepare!
        # Async worker failure reason="unsupported_media" also falls back, and 404 not_found rebuilds stale prep
        rx2 = t2.send_emoji("wxid_mom", {"md5": md5_png2, "source": "wechat_fav", "media_path": png2_path})
        self.assertEqual(rx2["new_msg_id"], "srv_px2")
        self.assertEqual(len(self.fake.posted(f"/accounts/{A}/uploads")), 2)

    def test_send_emoji_pack_download_retry_uncertain_cancel_and_timeout_recovery(self):
        from wxbot.app.pipeline import Pipeline
        from wxbot.transport import Unsupported

        md5_pack = "a" * 32
        t = self.make(base_routes({
            ("POST", f"/accounts/{A}/sends"): [
                # 1. Pack not yet downloaded -> 409 -> POST /sticker-downloads -> retry pack send
                Resp(409, {"error": {"code": "sticker_source_unavailable", "message": "not cached"}}),
                Resp(202, {"id": "job_pk", "kind": "sticker_send", "state": "available", "serverMessageId": "srv_pk",
                           "result": {"serverAcceptance": "accepted", "serverMessageId": "srv_pk", "messageId": "m_pk"}}),
                # 2. needs_review -> uncertain=True (never resent)
                Resp(202, {"id": "job_nr", "kind": "sticker_send", "state": "needs_review", "reason": "ambiguous",
                           "result": {"serverAcceptance": "uncertain"}}),
                # 3. Queued at timeout -> stays uncertain (NEVER calls /cancel on sticker MediaJob!)
                Resp(202, {"id": "job_q", "kind": "sticker_send", "state": "queued"}),
                # 4. Simulator 501 -> Unsupported
                Resp(501, {"error": {"code": "unsupported_simulator_operation", "message": "sim"}}),
                # 5. ReadTimeout on POST /sends -> recovers via by-idempotency-key
                lambda **kw: (_ for _ in ()).throw(httpx.ReadTimeout("slow")),
            ],
            ("POST", f"/accounts/{A}/sticker-downloads"): Resp(202, {"id": "dl_pk", "state": "available"}),
            ("POST", f"/accounts/{A}/sends/job_q/cancel"): lambda **kw: (_ for _ in ()).throw(
                AssertionError("must never cancel admitted sticker MediaJob")),
            ("GET", f"/accounts/{A}/sends/by-idempotency-key"): Resp(body={
                "id": "job_rec", "kind": "sticker_send", "state": "available", "serverMessageId": "srv_rec",
                "result": {"serverAcceptance": "accepted", "serverMessageId": "srv_rec", "messageId": "m_rec"}}),
        }))

        # 1. Pack download then send
        r1 = t.send_emoji("wxid_mom", {"md5": md5_pack, "source": "wechat_store", "product_id": "pack.1", "media_path": ""})
        self.assertEqual((r1["new_msg_id"], r1["uncertain"]), ("srv_pk", False))
        self.assertEqual(self.fake.posted(f"/accounts/{A}/sticker-downloads")[0]["json"],
                         {"packId": "pack.1", "stickerId": md5_pack})

        # 2. needs_review -> uncertain=True, excluded from Pipeline confirmed history & marked uncertain in panel
        p = Pipeline(cfg(), self.store, t)
        self.store.upsert_sticker(md5=md5_pack, source="wechat_fav", file_len=10, summary="笑死")
        p.delivery.deliver_stickers("wxid_mom", [self.store.get_sticker(md5_pack)])
        self.assertEqual(self.store.history("wxid_mom", 0), [])  # uncertain excluded from LLM history
        self.assertEqual(self.store.sticker_sends("wxid_mom", 0)[0], 1)  # still counts toward cooldown
        from panel import chat_view
        with patch.object(chat_view, "DATA", self.tmp.name), \
             patch.object(chat_view, "load_config", return_value=cfg()):
            cv = chat_view.chat("wxid_mom")
        emo_items = [it for it in cv["items"] if it.get("bot") and it.get("type") == "emoji"]
        self.assertEqual(len(emo_items), 1)
        self.assertTrue(emo_items[0].get("uncertain"))
        self.assertTrue(emo_items[0]["text"].startswith("[发送状态未确认] "))
        self.assertTrue(emo_items[0]["emoji_desc"].startswith("[发送状态未确认] "))

        # 3. Queued at timeout -> uncertain=True, ZERO /cancel calls, job_id retained for late echo correlation
        t._sent.clear()
        with patch.object(aw_send, "STICKER_SEND_WAIT_SECONDS", 0):
            r3 = t.send_emoji("wxid_mom", {"md5": md5_pack, "source": "wechat_fav", "media_path": ""})
        self.assertEqual((r3["client_msg_id"], r3["uncertain"]), ("job_q", True))
        self.assertEqual(self.fake.posted(f"/accounts/{A}/sends/job_q/cancel"), [])
        self.assertEqual(len(t._sent), 1)
        self.assertEqual(t._sent[0]["job_id"], "job_q")

        # 4. Simulator 501 -> Unsupported & _sent cleaned up
        t._sent.clear()
        with self.assertRaises(Unsupported):
            t.send_emoji("wxid_mom", {"md5": md5_pack, "source": "wechat_fav", "media_path": ""})
        self.assertEqual(t._sent, [])

        # 5. ReadTimeout recovers admission via by-idempotency-key
        r5 = t.send_emoji("wxid_mom", {"md5": md5_pack, "source": "wechat_fav", "media_path": ""})
        self.assertEqual((r5["client_msg_id"], r5["new_msg_id"], r5["uncertain"]), ("job_rec", "srv_rec", False))

        # 6. Transient status poll failure retries without cancelling; poll GET uses bounded timeout (<= 5s)
        t_poll = self.make(base_routes({
            ("POST", f"/accounts/{A}/sends"): Resp(202, {"id": "job_run", "kind": "sticker_send", "state": "running"}),
            ("GET", f"/accounts/{A}/jobs/job_run"): [
                lambda **kw: (_ for _ in ()).throw(httpx.ReadTimeout("transient")),
                Resp(body={"id": "job_run", "kind": "sticker_send", "state": "available", "serverMessageId": "srv_run",
                           "result": {"serverAcceptance": "accepted", "serverMessageId": "srv_run", "messageId": "m_run"}}),
            ],
            ("POST", f"/accounts/{A}/sends/job_run/cancel"): lambda **kw: (_ for _ in ()).throw(
                AssertionError("must not cancel on transient poll failure")),
        }))
        r6 = t_poll.send_emoji("wxid_mom", {"md5": md5_pack, "source": "wechat_fav", "media_path": ""})
        self.assertEqual((r6["new_msg_id"], r6["uncertain"]), ("srv_run", False))
        self.assertEqual(self.fake.posted(f"/accounts/{A}/sends/job_run/cancel"), [])
        poll_timeouts = [kw.get("timeout") for m, p, kw in self.fake.calls if m == "GET" and p == f"/accounts/{A}/jobs/job_run"]
        self.assertTrue(poll_timeouts and all(tm is not None and 0 < tm <= 5.0 for tm in poll_timeouts))

    def test_sync_stickers_saved_packs_and_cli(self):
        import hashlib


        gif_fav = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"
        md5_fav = hashlib.md5(gif_fav).hexdigest()
        gif_pack = b"GIF89a\x02\x00\x02\x00\x00\x00\x00;"
        md5_pack = hashlib.md5(gif_pack).hexdigest()

        pack_items_before = Resp(body={"packId": "pkg.cat", "items": [
            {"id": md5_pack, "packId": "pkg.cat", "ordinal": 1, "caption": "haha",
             "captions": [["en", "haha"], ["zh_CN", "哈哈"]], "original": None}]})
        pack_items_after = Resp(body={"packId": "pkg.cat", "items": [
            {"id": md5_pack, "packId": "pkg.cat", "ordinal": 1, "caption": "haha",
             "captions": [["en", "haha"], ["zh_CN", "哈哈"]],
             "original": {"id": "a_pk", "state": "available", "byteLength": len(gif_pack),
                          "contentUrl": f"/v1/accounts/{A}/media/a_pk/content"}}]})
        t = self.make(base_routes({
            ("POST", f"/accounts/{A}/sticker-syncs"): Resp(202, {"id": "sync_1", "state": "available"}),
            ("GET", f"/accounts/{A}/custom-stickers"): Resp(body={"revision": "r1", "freshness": "profile",
                                                                  "items": [{"id": md5_fav, "caption": None}]}),
            ("GET", f"/accounts/{A}/custom-stickers/{md5_fav}"): Resp(body={
                "id": md5_fav, "caption": None, "original": {"id": "a_fv", "state": "pending", "retryable": True}}),
            ("POST", f"/accounts/{A}/sticker-downloads"): [
                Resp(202, {"id": "dl_pack", "state": "available"}),
                Resp(202, {"id": "dl_fav", "state": "available",
                           "result": {"contentUrl": f"/v1/accounts/{A}/media/a_fv/content"}}),
            ],
            ("GET", f"/accounts/{A}/sticker-packs"): Resp(body={
                "coverage": "account_added",
                "items": [{"id": "pkg.cat", "name": "萌猫", "membership": "added", "contentReadiness": "unverified"}]}),
            ("GET", f"/accounts/{A}/sticker-packs/pkg.cat/stickers"): [pack_items_before, pack_items_after],
            ("GET", f"/accounts/{A}/media/a_pk/content"): Resp(content=gif_pack),
            ("GET", f"/accounts/{A}/media/a_fv/content"): Resp(content=gif_fav),
            ("POST", f"/accounts/{A}/sends"): Resp(202, {
                "id": "job_cli", "kind": "sticker_send", "state": "available", "serverMessageId": "srv_cli",
                "result": {"serverAcceptance": "accepted", "serverMessageId": "srv_cli", "messageId": "m_cli"}}),
        }))

        imported_sig: list = []
        with patch.object(emoticons, "tag_sticker_image", return_value={"summary": "小狗挥手", "tags": "打招呼 开心"}):
            st = aw.sync_stickers(t.client, A, self.store, cfg(), llm_cfg={"api_key": "k"}, media_dir=self.tmp.name,
                                  out_sig=imported_sig)
        self.assertEqual(st, {"fav_imported": 1, "store_imported": 1, "tagged": 1, "untagged": 0, "packs_downloaded": 1})
        self.assertEqual(self.fake.posted(f"/accounts/{A}/sticker-syncs")[0]["json"], {"scope": "all"})
        self.assertEqual(imported_sig, [("r1", (("pkg.cat", "available"),))])

        fav = self.store.get_sticker(md5_fav)
        self.assertEqual((fav["source"], fav["summary"], fav["file_len"], fav["sendable"]),
                         ("wechat_fav", "小狗挥手", len(gif_fav), True))
        self.assertTrue(os.path.isfile(fav["media_path"]))

        pk = self.store.get_sticker(md5_pack)
        self.assertEqual((pk["source"], pk["product_id"], pk["official_desc"], pk["file_len"]),
                         ("wechat_store", "pkg.cat", "萌猫：哈哈", len(gif_pack)))
        self.assertTrue(os.path.isfile(pk["media_path"]))

        ready = self.store.list_stickers(sendable_only=True, ready_only=True)
        self.assertEqual({x["md5"] for x in ready}, {md5_fav, md5_pack})

        # AgentWeChatCli pins resolved account across account_username() + send_emoji() (only one GET /accounts)
        self.fake.routes[("GET", "/accounts")] = [
            Resp(body={"items": [{"id": A, "alias": "bot", "authenticated": True, "ownUsername": ME}]}),
            Resp(body={"items": [{"id": "acc_other", "alias": "bot", "authenticated": True, "ownUsername": "wxid_other"}]}),
        ]
        acct_calls_before = sum(1 for m, p, _ in self.fake.calls if m == "GET" and p == "/accounts")
        cli = aw.AgentWeChatCli(cfg(), client=t.client)
        self.assertEqual(cli.account_username(), ME)
        with patch("builtins.print") as pr:
            cli.send_emoji("wxid_mom", fav)
        self.assertEqual(pr.call_args.args[0]["new_msg_id"], "srv_cli")
        acct_calls_after = sum(1 for m, p, _ in self.fake.calls if m == "GET" and p == "/accounts")
        self.assertEqual(acct_calls_after - acct_calls_before, 1)

        # LocalCli pins account_dir() across account_username() + sync_emoji()
        from wxbot.transport.local import emoticon as local_emo
        from wxbot.transport.local import source as local_src
        from wxbot.transport.local import transport as local_tr
        local_cli = local_tr.LocalCli(cfg())
        fake_contacts = type("C", (), {"reload": lambda self, force=False: None, "resolve": lambda self, w: {}})()
        with patch.object(local_src, "account_dir", return_value="/tmp/wxid_local_1_dead") as ad, \
             patch.object(local_src, "load_keys", return_value={}), \
             patch.object(local_src, "Contacts", return_value=fake_contacts), \
             patch.object(local_emo, "sync_emoticon_db", return_value={"fav_imported": 0}) as sed, \
             patch.object(local_emo, "backfill_received_stickers", return_value={}), \
             patch("builtins.print"):
            self.assertEqual(local_cli.account_username(), "wxid_local_1")
            local_cli.sync_emoji(self.store, cfg(), 5, True)
        self.assertEqual(ad.call_count, 1)
        self.assertEqual(sed.call_args.args[1], "/tmp/wxid_local_1_dead")

        # LocalCli.send_emoji refuses to send when running WeChat-debug is logged into a different account
        class _FakeNative:
            pid = 4242
            def __init__(self):
                self.sent = []
            def ensure(self):
                pass
            def send_emoji(self, *a, **kw):
                self.sent.append(a)
                return {"clientMessageId": "c1", "newMsgId": "n1"}
            def close(self):
                pass
        fn_bad = _FakeNative()
        with patch.object(local_tr, "NativeSender", return_value=fn_bad), \
             patch.object(local_tr, "_pid_accounts", return_value={"wxid_wrong"}):
            with self.assertRaises(SystemExit):
                local_cli.send_emoji("wxid_mom", fav)
        self.assertEqual(fn_bad.sent, [])
        fn_ok = _FakeNative()
        with patch.object(local_tr, "NativeSender", return_value=fn_ok), \
             patch.object(local_tr, "_pid_accounts", return_value={"wxid_local_1"}), \
             patch("builtins.print"):
            local_cli.send_emoji("wxid_mom", fav)
        self.assertEqual(len(fn_ok.sent), 1)

        # Pack detail or item-fetch timeout withholds out_sig so background sync retries on next tick
        md5_item_fail = "b" * 32
        slow = lambda **kw: (_ for _ in ()).throw(httpx.ReadTimeout("slow"))
        for extra in (
            {("GET", f"/accounts/{A}/sticker-packs/pkg.x/stickers"): slow},
            {("GET", f"/accounts/{A}/sticker-packs/pkg.x/stickers"): Resp(body={"items": [
                 {"id": md5_item_fail, "caption": "图",
                  "original": {"state": "available", "byteLength": 10,
                               "contentUrl": f"/v1/accounts/{A}/media/a_item_fail/content"}}]}),
             ("GET", f"/accounts/{A}/media/a_item_fail/content"): slow},
        ):
            t_err = self.make(base_routes({
                ("GET", f"/accounts/{A}/custom-stickers"): Resp(body={"revision": "r9", "items": []}),
                ("GET", f"/accounts/{A}/sticker-packs"): Resp(body={"items": [
                    {"id": "pkg.x", "name": "包", "membership": "added", "contentReadiness": "available"}]}),
                **extra,
            }))
            sig_fail: list = []
            aw.sync_stickers(t_err.client, A, self.store, cfg(), llm_cfg=None, remote_sync=False,
                             media_dir=self.tmp.name, out_sig=sig_fail)
            self.assertEqual(sig_fail, [])

        # Saved import skips >50 leading unavailable items when max_attempts=0 (CLI full scan) and captures exact revision
        bads = [f"{i:032x}" for i in range(1, 56)]
        good_gif = b"GIF89a\x03\x00\x03\x00\x00\x00\x00;"
        md5_good = hashlib.md5(good_gif).hexdigest()
        starve_routes = {
            ("GET", f"/accounts/{A}/custom-stickers"): [
                Resp(body={"revision": "r2", "items": [{"id": b, "caption": None} for b in bads]
                           + [{"id": md5_good, "caption": None}]}),
                Resp(body={"revision": "r3", "items": []}),  # newer revision after import must NOT overwrite out_sig!
            ],
            ("GET", f"/accounts/{A}/custom-stickers/{md5_good}"): Resp(body={
                "id": md5_good, "original": {"state": "available",
                                             "contentUrl": f"/v1/accounts/{A}/media/a_good/content"}}),
            ("GET", f"/accounts/{A}/media/a_good/content"): Resp(content=good_gif),
            ("GET", f"/accounts/{A}/sticker-packs"): Resp(body={"items": []}),
        }
        for b in bads:
            starve_routes[("GET", f"/accounts/{A}/custom-stickers/{b}")] = Resp(body={
                "id": b, "original": {"state": "unavailable", "retryable": False}})
        t_starve = self.make(base_routes(starve_routes))
        skips: set[str] = set()
        sig2: list = []
        with patch.object(emoticons, "tag_sticker_image", return_value={"summary": "后面的好表情", "tags": "开心"}):
            st2 = aw.sync_stickers(t_starve.client, A, self.store, cfg(), llm_cfg={"api_key": "k"}, tag_limit=1,
                                   remote_sync=False, media_dir=self.tmp.name, skip_ids=skips,
                                   max_attempts=0, out_sig=sig2)
        self.assertEqual((st2["tagged"], st2["untagged"]), (1, 0))
        self.assertEqual(len(skips), 55)
        self.assertEqual(sig2, [("r2", ())])  # recorded r2 (actually imported), NOT r3!
        self.assertEqual(self.store.get_sticker(md5_good)["summary"], "后面的好表情")

        # Sticker CLI enforces bot.db account binding before reading/writing catalog
        from ai import usage
        from wxbot.app import main as wxmain
        self.store.set_state("bot_account", "wxid_other_bot")
        with usage.use_sink(None), patch.object(wxmain, "DATA", self.tmp.name), \
             patch("wxbot.transport.for_cli", return_value=cli):
            with self.assertRaises(SystemExit):
                wxmain.sync_emoji_cmd(cfg(), 10, True)
            with self.assertRaises(SystemExit):
                wxmain.send_emoji_cmd(cfg(), "wxid_mom", md5_fav[:8])

    def test_coalescer_bare_media_array_pack_retry_error_and_local_unspaced_mention(self):
        import threading
        from types import SimpleNamespace

        from wxbot.transport.local.source import Source

        # 1. Coalescer marks idle atomically under lock so a trigger between exit and finally is never lost
        calls = []
        closed = threading.Event()
        done_second = threading.Event()
        coalescer = aw_transport._Coalescer(
            "test-coalescer", closed, lambda: (calls.append(1), done_second.set() if len(calls) >= 2 else None))
        coalescer._running = True
        coalescer.idle.clear()

        class _InterleavingLock:
            def __init__(self):
                self._l = threading.Lock()
                self._fired = False

            def __enter__(self):
                self._l.acquire()

            def __exit__(self, *exc):
                self._l.release()
                if not self._fired:
                    self._fired = True
                    coalescer.trigger()

        coalescer._lock = _InterleavingLock()
        coalescer._run()
        self.assertTrue(done_second.wait(2.0))
        self.assertTrue(coalescer.idle.wait(2.0))
        self.assertEqual(len(calls), 2)

        # 2. list_assets accepts a bare JSON array as well as {"items": [...]}
        bare_client = SimpleNamespace(get=lambda *a, **kw: [{"kind": "image", "state": "available"}])
        self.assertEqual(len(aw_media.list_assets(bare_client, A, "m1")), 1)

        # 3. _try_pack_send propagates the retry's actual failure (not the earlier sticker_source_unavailable)
        fake_c = SimpleNamespace(post=lambda *a, **kw: {"state": "available"})
        with patch.object(aw_send, "_submit_sticker_send", side_effect=[
            aw.ApiError(409, "sticker_source_unavailable", "missing bytes"),
            aw.TerminalSendError("rejected after download", code="send_rejected"),
        ]):
            with self.assertRaises(aw.TerminalSendError) as cm:
                aw_send._try_pack_send(fake_c, A, "wxid_mom", "pack.1", "a" * 32, local=None)
        self.assertEqual(cm.exception.code, "send_rejected")
        # ...and a daemon shutting down during that retry is NotReady (held), not a final ApiError
        with patch.object(aw_send, "_submit_sticker_send", side_effect=[
            aw.ApiError(409, "sticker_source_unavailable", "missing bytes"),
            aw.ApiError(503, "daemon_stopping", "shutting down"),
        ]):
            with self.assertRaises(NotReady):
                aw_send._try_pack_send(fake_c, A, "wxid_mom", "pack.1", "a" * 32, local=None)

        # 4. Local transport preserves unspaced Chinese typed mentions
        src = Source.__new__(Source)
        src.cfg = {"group": {"names": ["小助手"]}}
        src.me = "wxid_self"
        src.contacts = SimpleNamespace(by_user={})
        self.assertEqual(src.mentions("@小助手帮我看一下", ""), (True, False))
        self.assertEqual(
            src._mentioned_ids("<msgsource><atuserlist><![CDATA[wxid_self,wxid_wife,notify@all,wxid_wife]]></atuserlist></msgsource>"),
            ["wxid_wife"],
        )

        # 5. Unknown chat image signature falls back to .bin
        from wxbot.transport import base as tr_base
        saved_img = tr_base.save_chat_image(b"BM unknown format", "u1", "agent-wechat")
        self.assertEqual(saved_img["image_format"], "bin")
        self.assertTrue(saved_img["image_path"].endswith("u1.bin"))


if __name__ == "__main__":
    unittest.main()
