"""Pictures inside forwarded chat records: from the daemon's items to the 简介 and read_record_images."""
import json
import threading
import time
from unittest.mock import patch

from fake_transport import fake_transport
from test_agent_wechat import A, Base, FakeDaemon, Resp, base_routes, cfg

from wxbot import features
from wxbot.app.pipeline import Pipeline
from wxbot.features import records
from wxbot.infra import runtime
from wxbot.transport import agent_wechat as aw

JPG = b"\xff\xd8\xff" + b"0" * 100
TEXT = "[Chat History] Group Chat History\n小周: [Image]\n小周: [Image]\n小周: 周末特价"


def message(mid="r1", items=None, **over):
    items = [{"id": "0", "kind": "image"}, {"id": "1", "kind": "image"},
             {"id": "2", "kind": "text", "text": "周末特价"}] if items is None else items
    return {"id": mid, "threadId": "wxid_mom", "type": 49, "appMessageType": 19, "senderId": "wxid_mom",
            "direction": "incoming", "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "body": TEXT,
            "chatHistory": {"title": "Group Chat History", "items": items, "truncated": False}, **over}


def item_routes(mid, item, content=JPG):
    base = f"/accounts/{A}/messages/{mid}/items/{item}"
    pending = Resp(body={"items": [{"id": f"a{item}", "kind": "image", "variant": "original", "state": "pending"},
                                   {"id": f"t{item}", "kind": "image", "variant": "thumbnail", "state": "available",
                                    "contentUrl": f"/v1/accounts/{A}/media/t{item}/content"}]})
    ready = Resp(body={"items": [{"id": f"a{item}", "kind": "image", "variant": "original", "state": "available",
                                  "contentUrl": f"/v1/accounts/{A}/media/a{item}/content"}]})
    return {("GET", base + "/media"): [pending, ready], ("POST", base + "/media-transfers"): Resp(202, {"id": "job"}),
            ("GET", f"/accounts/{A}/media/a{item}/content"): Resp(content=content)}


class TestRecordTransport(Base):
    def make(self, routes, config=None):
        self.fake = FakeDaemon(routes)
        client = aw.Client("http://127.0.0.1:6174", "tok", http=self.fake)
        t = aw.AgentWeChat(config or cfg(), self.store, client=client)
        t.ensure()
        return t

    def test_pictures_of_a_record_are_kept_by_item(self):
        t = self.make(base_routes())
        ev = t.build(message())
        self.assertEqual(ev["record"], {"message_id": "r1", "images": ["0", "1"]})
        self.assertEqual(ev["title"], TEXT)
        nested = [{"id": "0", "kind": "chat_history", "items": [{"id": "0_1", "kind": "image"}]},
                  {"id": "1", "kind": "chat_history", "chatHistory": {"items": [{"id": "1_0", "kind": "image"}]}},
                  {"id": "2", "kind": "image"}]
        self.assertEqual(t.build(message(items=nested))["record"]["images"], ["0_1", "1_0", "2"])
        self.assertNotIn("record", t.build(message(items=[{"id": "0", "kind": "text", "text": "好"}])))
        self.assertNotIn("record", t.build(message(chatHistory=None)))

    def test_a_picture_is_downloaded_from_its_item_and_never_as_a_thumbnail(self):
        t = self.make(base_routes(item_routes("r1", "0")))
        self.assertEqual(t.fetch_record_image("r1", "0", 1_000_000, 5), JPG)
        self.assertEqual(self.fake.posted(f"/accounts/{A}/messages/r1/items/0/media-transfers")[0]["json"],
                         {"messageId": "r1", "assetId": "a0", "quality": "original"})
        # 自动下载原图 off: nothing is transferred, and the few KB of a thumbnail are not passed off as the picture
        t = self.make(base_routes(item_routes("r1", "0")), cfg(media={"fetch_full": False}))
        self.assertIsNone(t.fetch_record_image("r1", "0", 1_000_000, 5))
        self.assertEqual([c for c in self.fake.calls if c[0] == "POST" or "/media/" in c[1]], [])


class TestRecordReading(Base):
    CHAT = "wxid_mom"

    def setUp(self):
        super().setUp()
        runtime.clear_media()
        self.asked, self.fetched = [], []
        self.images = {"0": JPG, "1": JPG}
        self.addCleanup(records.set_fetcher, records._fetcher)
        self.addCleanup(runtime.clear_media)
        records.set_fetcher(lambda mid, item, max_bytes, timeout:
                            self.fetched.append((mid, item)) or self.images.get(item))
        p = patch("wxbot.infra.llm.complete", side_effect=self.complete)
        p.start()
        self.addCleanup(p.stop)

    def complete(self, lcfg, role, instructions, inp, timeout=None):
        self.asked.append({"role": role, "instructions": instructions, "content": inp[0]["content"]})
        return "菜单：凉面 6 元，水饺 8 元。" if len(self.asked) == 1 else "第 2 张：水饺 8 元。"

    def ingest(self, config=None, **over):
        """The message through the pipeline's own recording, up to its background reading; its history row."""
        c = config or cfg()
        self.store.set_enabled(self.CHAT, True, 0)
        pipe = Pipeline(c, self.store, fake_transport())
        ev = {"chat": self.CHAT, "is_group": False, "sender": self.CHAT, "sender_name": "妈妈", "is_self": False,
              "time": time.time(), "type": "app", "app_type": 19, "local_id": "r1", "server_id": "9", "message_id": "r1",
              "title": TEXT, "record": {"message_id": "r1", "images": ["0", "1"]}, "reply": "always", **over}
        pipe._ingest(self.CHAT, ev)
        for d in ev.get("_media_done") or ():
            self.assertTrue(d.wait(5))
        return ev, self.store.history(self.CHAT, 0)[-1]

    def turn(self, row, config=None):
        ctx = features.TurnContext(cfg=config or cfg(), lcfg={}, chat=self.CHAT, profiles={}, history=[row])
        return features.reply_feature("records").prepare_turn(ctx)

    def test_brief_lands_in_history_and_a_question_looks_again(self):
        ev, row = self.ingest()
        self.assertTrue(ev["_media_done"])  # the reply waits for it
        self.assertTrue(row["text"].endswith("\n简介：菜单：凉面 6 元，水饺 8 元。"))
        self.assertEqual(self.store.briefs(row["id"]), ["菜单：凉面 6 元，水饺 8 元。"])
        self.assertEqual(self.asked[0]["role"], "link_summary")
        self.assertIn("周末特价", self.asked[0]["content"][0]["text"])  # the record's own words go along
        self.assertEqual(sum(p["type"] == "input_image" for p in self.asked[0]["content"]), 2)

        c = self.turn(row)
        self.assertEqual(c.guide, records.INSTRUCTIONS)
        out = c.handlers["read_record_images"](which=1, question="水饺多少钱")
        self.assertEqual((out["image_answer"], out["image_count"]), ("第 2 张：水饺 8 元。", 2))
        self.assertEqual(self.fetched, [("r1", "0"), ("r1", "1")])  # one after the other; kept from the 简介, not fetched again
        self.assertIn("error", c.handlers["read_record_images"](which=2, question="x"))
        self.assertIn("error", c.handlers["read_record_images"](which=1, question=" "))

    def test_pictures_that_cannot_be_had_leave_no_brief_and_say_so(self):
        self.images = {}
        _, row = self.ingest()
        self.assertEqual(row["text"], f"[链接/文件] {TEXT}")
        self.assertEqual(self.asked, [])  # nothing to look at: no model call, nothing made up
        out = self.turn(row).handlers["read_record_images"](which=1, question="有什么菜")
        self.assertIn("图片没能下载下来", out["error"])
        self.images = {"1": JPG}  # one of two: the answer names the one it did not see
        out = self.turn(row).handlers["read_record_images"](which=1, question="有什么菜")
        self.assertIn("第 1 张没看到", out["image_answer"])

    def test_switched_off_the_model_is_told_it_cannot_see_them(self):
        off = cfg(media={"record_max_images": 0})
        ev, row = self.ingest(off)
        self.assertNotIn("_media_done", ev)
        c = self.turn(row, off)
        self.assertEqual((c.specs, c.guide), ([], records.INSTRUCTIONS_OFF))
        self.assertEqual((self.fetched, self.asked), ([], []))
        self.assertEqual(self.turn({"text": "你好"}).guide, "")  # no record in the chat: nothing is said of them

    def test_only_where_they_can_be_fetched(self):
        local = cfg(wechat={"transport": "local"})  # a record from before the switch is still in the history
        ev, row = self.ingest(local)
        self.assertNotIn("_media_done", ev)
        c = self.turn(row, local)
        self.assertEqual((c.specs, c.guide), ([], records.INSTRUCTIONS_OFF))

    def test_a_link_in_it_and_its_pictures_share_one_chain(self):
        gate = threading.Event()

        def read(url, c, **kw):
            gate.wait(5)
            return {"url": url, "error": "HTTP 403"}
        with patch("wxbot.features.links.fetch", side_effect=read):
            _, row = self.ingest(title=TEXT + "\nhttps://example.com/menu")
            p = self.progress(row, lambda p: len(p["steps"]) == 2)
            self.assertEqual((p["state"], self.chain(p)), ("running", {"读取链接": "run", "看转发里的图": "ok"}))
            gate.set()
            p = self.progress(row, lambda p: p["state"] != "running")
        self.assertEqual((p["state"], self.chain(p)), ("done", {"读取链接": "bad", "看转发里的图": "ok"}))  # one of them went well
        self.assertIn("HTTP 403", p["note"])

    def progress(self, row, until):
        """What the chat view is shown once it is as `until` wants it, or after 5 seconds."""
        for _ in range(500):
            with self.store.lock:
                p = json.loads(self.store.db.execute("select meta from messages where id = ?", (row["id"],)).fetchone()[0])["progress"]
            if until(p):
                break
            threading.Event().wait(0.01)  # time.sleep is patched out here
        return p

    @staticmethod
    def chain(p):
        return {s["name"]: s["state"] for s in p["steps"]}

    def test_a_chat_that_is_off_and_old_messages_fetch_nothing(self):
        self.ingest(time=time.time() - 3600)
        self.store.set_enabled(self.CHAT, False, time.time())
        pipe = Pipeline(cfg(), self.store, fake_transport())
        pipe._ingest(self.CHAT, {"chat": self.CHAT, "is_group": False, "sender": self.CHAT, "sender_name": "妈妈",
                                 "is_self": False, "time": time.time(), "type": "app", "app_type": 19,
                                 "local_id": "r2", "message_id": "r2", "title": TEXT, "reply": "never",
                                 "record": {"message_id": "r2", "images": ["0"]}})
        self.assertEqual((self.fetched, self.asked), ([], []))
