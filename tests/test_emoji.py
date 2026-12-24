"""Offline unit tests for WeChat stickers (type 47): parsing, download/decrypt, catalog & emoticon.db sync,
CGI 175 send_emoji, LLM tools/cooldowns, the pipeline flows, config and the /agent panel."""
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fake_history import record
from fake_transport import fake_transport
from helpers import close_panel_store, run_ui_js, temp_store

from panel import chat_view
from panel.api import config as config_api
from panel.api import shared
from panel.api import stickers as stickers_api
from wxbot import features
from wxbot.app.pipeline import Pipeline
from wxbot.app.understand import understand
from wxbot.core import config as wxcfg
from wxbot.core.paths import ROOT
from wxbot.core.pb import field, parse
from wxbot.features import emoji
from wxbot.media import emoticons
from wxbot.transport import NotReady
from wxbot.transport.local import emoticon
from wxbot.transport.local.sender import NativeSender
from wxbot.transport.local.source import Source

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
GIF_1X1 = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
MD5_PNG = hashlib.md5(PNG_1X1).hexdigest()
MD5_GIF = hashlib.md5(GIF_1X1).hexdigest()
AES_HEX = "0123456789abcdef0123456789abcdef"

STORE_EMOJI_XML = (
    'wxid_friend:\n'
    f'<msg><emoji fromusername="wxid_friend" type="1" md5="{MD5_PNG}" len="{len(PNG_1X1)}" '
    f'cdnurl="http://wxapp.tc.qq.com/275/20304/stodownload?m={MD5_PNG}&amp;hy=SH" aeskey="{AES_HEX}" '
    f'desc="ChIKBXpoX2NuEgnlk4jlk4jlk4gKCQoFemhfdHcSAAoLCgdkZWZhdWx0EgA=" attachedtext="笑死" /></msg>'
)


def _encrypt(plain: bytes) -> bytes:
    key = bytes.fromhex(AES_HEX)
    pad = padding.PKCS7(128).padder()
    enc = Cipher(algorithms.AES(key), modes.CBC(key)).encryptor()
    return enc.update(pad.update(plain) + pad.finalize()) + enc.finalize()


def _sendemoji_resp(ret=0, start_pos=0, total_len=0, new_msg_id=0) -> bytes:
    item = field(1, ret) + field(2, start_pos) + field(3, total_len) + field(4, "") + field(5, 0) + field(6, new_msg_id)
    return field(1, field(1, 0)) + field(2, 1) + field(3, item)


class TestParsing(unittest.TestCase):
    def test_parse_xml_and_desc(self):
        info = emoticons.parse_emoji_xml(STORE_EMOJI_XML)
        self.assertEqual((info["md5"], info["file_len"], info["emoji_type"]), (MD5_PNG, len(PNG_1X1), 1))
        self.assertEqual((info["official_desc"], info["attached_text"]), ("哈哈哈", "笑死"))
        self.assertIn("&hy=SH", info["cdn_url"])
        self.assertEqual(emoticons.parse_emoji_xml(f'<msg><emoji md5="{MD5_GIF}"/></msg>')["emoji_type"], 0)
        self.assertEqual(emoticons.decode_desc("ChEKB2RlZmF1bHQSBuaNguiEuA=="), "捂脸")  # default when zh_cn absent
        self.assertEqual(emoticons.decode_desc("", "Cgnlk4jlk4jlk4gQ7t2z/AU="), "哈哈哈")  # emojiattr fallback
        self.assertFalse(emoticons.is_real_md5("dice_emoticon_md5"))

    def test_display_and_reply_text(self):
        self.assertEqual(Source.quoted("47", STORE_EMOJI_XML), "[表情：哈哈哈]")
        self.assertEqual(understand({"type": "emoji", "emoji": emoticons.parse_emoji_xml(STORE_EMOJI_XML)}, None),
                         ("[表情包] 哈哈哈（笑死）", None))
        self.assertEqual(understand({"type": "emoji", "emoji": {"md5": MD5_GIF}}, None), ("[表情]", None))
        # the marker and an echo of the bot's own "[表情包] …" history rows never go out as text
        self.assertEqual(emoji.clean_reply("[表情包] 小猫鼓掌\n太棒了 [仅表情]"), "太棒了")
        self.assertEqual(emoji.clean_reply("[表情包]功能真好用"), "[表情包]功能真好用")


class TestDownload(unittest.TestCase):
    def test_encrypted_original_first_then_cache(self):
        st = {"md5": MD5_GIF, "cdn_url": "http://wxapp.tc.qq.com/cdn", "encrypt_url": "http://wxapp.tc.qq.com/enc",
              "aes_key": AES_HEX}
        with tempfile.TemporaryDirectory() as d, \
                patch("wxbot.infra.net.get_bytes", return_value=(_encrypt(GIF_1X1), "")) as gb:
            r = emoticons.download_sticker(st, media_dir=d)
            self.assertEqual((r["format"], r["raw_len"]), ("gif", len(GIF_1X1)))
            self.assertEqual(gb.call_args.args[0], st["encrypt_url"])
            self.assertEqual(emoticons.download_sticker(st, media_dir=d), r)  # from the cache
            self.assertEqual(gb.call_count, 1)

    def test_thumbnail_never_stands_in_for_the_full_file(self):
        def fake_get(url, **kw):
            if "cdn" in url:
                raise RuntimeError("HTTP 404")
            return PNG_1X1, ""

        st = {"md5": MD5_GIF, "cdn_url": "http://x/cdn", "thumb_url": "http://x/thumb"}
        with tempfile.TemporaryDirectory() as d, patch("wxbot.infra.net.get_bytes", side_effect=fake_get):
            r = emoticons.download_sticker(st, media_dir=d)
            self.assertTrue(r["path"].endswith(f"emoji_{MD5_GIF}_thumb.png"))
            self.assertEqual(r["raw_len"], 0)
            self.assertIsNone(emoticons.cached_media_path(MD5_GIF, d))
            self.assertFalse(emoticons._described({"summary": "x", "media_path": r["path"]}))  # full file tried again

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_animated_gif_becomes_a_frame_grid(self):
        with tempfile.TemporaryDirectory() as d:
            anim = os.path.join(d, "anim.gif")
            subprocess.run(["ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=c=black:s=120x120:d=0.5:r=10,drawbox=x=10:y=10:w=50:h=50:color=red:t=fill",
                            anim], check=True)
            mime, data, is_grid = emoticons.prepare_vision_image(anim)
            self.assertEqual((mime, is_grid), ("image/jpeg", True))
            self.assertTrue(data.startswith(b"\xff\xd8"))


class TestSendEmojiCGI(unittest.TestCase):
    def _send(self, s, fake, *args, **kw):
        with patch.object(s, "uin", return_value=1), patch.object(s, "call_cgi", side_effect=fake):
            return s.send_emoji(*args, **kw)

    def test_known_md5_is_sent_without_upload(self):
        res = self._send(NativeSender(), lambda *a, **k: _sendemoji_resp(0, 10, 10, 987), "filehelper", MD5_PNG, 10, 1)
        self.assertEqual((res["newMsgId"], res["uploaded"]), (987, False))

    def test_unknown_md5_is_uploaded_in_chunks(self):
        raw = b"GIF89a" + os.urandom(70000)
        got = bytearray()

        def fake(cgi_id, uri, req, timeout=15.0):
            item = dict((fn, v) for fn, _, v in parse(dict((fn, v) for fn, _, v in parse(req))[3]))
            got.extend(dict((fn, v) for fn, _, v in parse(item[4])).get(2, b""))
            done = len(got) >= len(raw)
            return _sendemoji_resp(0, len(got), len(raw), 555 if done else 0)

        res = self._send(NativeSender(), fake, "wxid_u", hashlib.md5(raw).hexdigest(), len(raw), 2, data=raw)
        self.assertEqual((res["newMsgId"], res["uploaded"], bytes(got)), (555, True, raw))

    def test_errors(self):
        s = NativeSender()
        with self.assertRaises(ValueError):
            s.send_emoji("filehelper", "dice_emoticon_md5", 100, 2)
        with self.assertRaisesRegex(RuntimeError, "ret=-1"):
            self._send(s, lambda *a, **k: _sendemoji_resp(-1), "filehelper", MD5_PNG, 10, 1)


class TestCatalog(unittest.TestCase):
    def test_upsert_keeps_user_choices_until_favorited(self):
        _, st = temp_store(self)
        st.upsert_sticker(MD5_PNG, source="received", default_sendable=False, summary="熊猫头捂脸", bump_seen=True)
        st.upsert_sticker(MD5_PNG, source="received", summary="", official_desc="捂脸", bump_seen=True)
        row = st.get_sticker(MD5_PNG)
        self.assertEqual((row["sendable"], row["summary"], row["official_desc"], row["seen_count"]),
                         (False, "熊猫头捂脸", "捂脸", 2))
        st.upsert_sticker(MD5_PNG, source="wechat_fav")  # the user favorited it
        self.assertEqual((st.get_sticker(MD5_PNG)["sendable"], st.get_sticker(MD5_PNG)["source"]), (True, "wechat_fav"))
        st.update_sticker_meta(MD5_PNG, sendable=False)
        st.upsert_sticker(MD5_PNG, source="received")
        self.assertFalse(st.get_sticker(MD5_PNG)["sendable"])

    def test_tools_cooldowns_and_caps(self):
        _, st = temp_store(self)
        st.upsert_sticker(MD5_PNG, file_len=120, summary="熊猫头捂脸无奈", tags="捂脸 无奈")
        st.upsert_sticker(MD5_GIF, file_len=500, source="wechat_fav", summary="小猫狂笑拍桌", tags="大笑 开心")
        self.assertEqual([h["md5"] for h in st.search_stickers("拍桌 开心")], [MD5_GIF])
        ecfg = {**emoticons.DEFAULTS, "max_per_hour": 2}
        now = 10000.0
        tools, handlers, planned = emoji.build_tools("c1", st, ecfg, live_batch=[], now=now)
        self.assertEqual({t["name"] for t in tools}, {"send_sticker", "search_stickers"})
        self.assertNotIn(MD5_GIF[:8], str(tools))  # searched, never listed
        self.assertIn("换几个近义词", handlers["search_stickers"](query="没有的词")["note"])
        self.assertEqual(handlers["search_stickers"](query="捂脸")["stickers"][0]["id"], MD5_PNG[:8])
        self.assertTrue(handlers["send_sticker"](sticker_id=MD5_PNG[:8])["ok"])
        self.assertFalse(handlers["send_sticker"](sticker_id=MD5_GIF[:8])["ok"])  # max_per_turn
        self.assertEqual(planned[0]["md5"], MD5_PNG)

        # 180s gap for plain text, 30s when replying to a sticker; 2 per hour at most
        st.add("c1", "assistant", "[表情包] 熊猫头捂脸无奈", at=now, type="emoji", emoji_md5=MD5_PNG)
        self.assertEqual(st.replies_since("c1", 0), 0)  # a sticker is not a reply of its own
        build = lambda batch, t: emoji.build_tools("c1", st, ecfg, live_batch=batch, now=t)[0]
        self.assertEqual(build([{"type": "text"}], now + 60), [])
        self.assertTrue(build([{"type": "emoji"}], now + 60))
        st.add("c1", "assistant", "[表情包] 小猫狂笑拍桌", at=now + 65, type="emoji", emoji_md5=MD5_GIF)
        self.assertEqual(build([{"type": "emoji"}], now + 120), [])

    def test_the_list_of_abilities_says_when_it_has_to_wait(self):
        _, st = temp_store(self)
        st.upsert_sticker(MD5_PNG, file_len=120, summary="熊猫头捂脸无奈")
        now = 10000.0

        def turn(at, kind="text"):
            ctx = features.TurnContext(cfg={"emoji": dict(emoticons.DEFAULTS)}, lcfg={}, chat="c1", profiles={}, history=[],
                                       live_batch=[{"type": kind}], now=at, store=st, can_send_stickers=True)
            feat = features.reply_feature("emoji")
            return "刚发过" in feat.abilities[0].text(ctx), bool(feat.prepare_turn(ctx).specs)

        self.assertEqual(turn(now), (False, True))
        st.add("c1", "assistant", "[表情包] 熊猫头捂脸无奈", at=now, type="emoji", emoji_md5=MD5_PNG)
        self.assertEqual(turn(now + 60), (True, False))
        self.assertEqual(turn(now + 60, "emoji"), (False, True))
        self.assertEqual(turn(now + 200), (False, True))

    def test_emoticon_db_sync_imports_favorites_only(self):
        d, st = temp_store(self)
        db_path = os.path.join(d, "db_storage", "emoticon", "emoticon.db")
        os.makedirs(os.path.dirname(db_path))
        fav, cached, tagged = MD5_PNG, MD5_GIF, "a" * 32
        con = sqlite3.connect(db_path)
        con.executescript("""
            create table kNonStoreEmoticonTable(type, md5, caption, product_id, aes_key, thumb_url, cdn_url,
                                                extern_url, encrypt_url);
            create table kFavEmoticonOrderTable(md5); create table kCustomEmoticonOrderTable(md5);
            create table kStoreEmoticonPackageTable(package_id_, package_name_);
            create table kStoreEmoticonCaptionsTable(package_id_, md5_, language_, caption_);
            create table kStoreEmoticonFilesTable(package_id_, md5_, type_, emoticon_size_);
            insert into kStoreEmoticonPackageTable values ('p1', '兔斯基');
            insert into kStoreEmoticonCaptionsTable values ('p1', 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', 'zh_cn', '晕');
            insert into kStoreEmoticonFilesTable values ('p1', 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', 2, 900);
        """)
        con.executemany("insert into kNonStoreEmoticonTable (type, md5, cdn_url) values (2, ?, 'http://x')",
                        [(fav,), (cached,), (tagged,)])
        con.executemany("insert into kFavEmoticonOrderTable values (?)", [(fav,), (tagged,)])
        con.commit()
        con.close()
        done = os.path.join(d, "done.gif")
        open(done, "wb").close()
        st.upsert_sticker(tagged, source="wechat_fav", summary="已识别", media_path=done)
        fake_db = lambda path, key: SimpleNamespace(refresh=lambda: None, connect=lambda: sqlite3.connect(path))
        with patch("wxbot.transport.local.emoticon.LiveDB", fake_db), patch("wxbot.transport.local.emoticon.key_for_db"), \
                patch.object(emoticons, "_ensure_described", return_value={"summary": "新", "media_path": done}) as ens:
            stats = emoticon.sync_emoticon_db(st, d, {}, llm_cfg={"model": "m"})
        self.assertEqual(stats, {"fav_imported": 2, "store_imported": 1, "tagged": 1, "untagged": 0})
        self.assertIsNone(st.get_sticker(cached))  # cached by WeChat, not a favorite
        self.assertEqual([c.args[0]["md5"] for c in ens.call_args_list], [fav])  # only the untagged one
        self.assertEqual(st.get_sticker("b" * 32)["official_desc"], "兔斯基：晕")


class TestPipelineEmojiFlow(unittest.TestCase):
    def _cfg(self):
        return {
            "reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600, "max_per_minute": 10},
            "llm": {"system_prompt": "sys", "group_prompt": "grp", "web_search": False},
            "group": {"auto": True, "wait_seconds": 0.05, "names": ["助手"], "judge_prompt": "{names}"},
            "summary": {"auto": False},
            "emoji": {"wait_seconds": 5, "min_gap_seconds": 0},
        }

    def _ev(self, chat, **kw):
        return {"chat": chat, "is_group": False, "sender": chat, "sender_name": "好友", "is_self": False,
                "time": time.time(), "local_id": kw.pop("local_id", 1), **kw}

    def test_off_chat_stays_offline(self):
        _, st = temp_store(self)
        pipe = Pipeline(self._cfg(), st, fake_transport())
        ev = self._ev("wxid_off", type="emoji", reply="never", emoji=emoticons.parse_emoji_xml(STORE_EMOJI_XML))
        with patch("wxbot.media.emoticons.download_sticker") as dl, patch("wxbot.media.emoticons.tag_sticker_image") as tag:
            pipe._ingest("wxid_off", ev)
            pipe._respond("wxid_off", [ev])
        dl.assert_not_called()
        tag.assert_not_called()
        self.assertEqual(st.history("wxid_off", 0)[0]["text"], "[表情包] 哈哈哈（笑死）")

    def test_on_chat_recognizes_and_replies_with_stickers(self):
        d, st = temp_store(self)
        st.upsert_sticker(MD5_GIF, file_len=len(GIF_1X1), source="wechat_fav", summary="小猫鼓掌欢呼")
        png = os.path.join(d, f"emoji_{MD5_PNG}.png")
        with open(png, "wb") as f:
            f.write(PNG_1X1)
        send_text = MagicMock(return_value={"client_msg_id": 11, "task_id": 1, "detail": "ok"})
        send_emoji = MagicMock(return_value={"client_msg_id": "em1", "new_msg_id": 999})
        pipe = Pipeline(self._cfg(), st, fake_transport(send_text=send_text, send_emoji=send_emoji))

        def run(ev, reply_text):
            def fake_reply(lcfg, history, **kw):
                kw["tool_handlers"]["send_sticker"](sticker_id=MD5_GIF[:8])
                return reply_text(history)

            send_text.reset_mock()
            send_emoji.reset_mock()
            with patch("wxbot.app.prompts.reply", side_effect=fake_reply):
                pipe._ingest("wxid_on", ev)
                pipe._respond("wxid_on", [ev])

        # an incoming sticker without a type is recognized before the reply; sticker-only answer
        ev = self._ev("wxid_on", type="emoji", reply="always", local_id=10,
                      emoji={"md5": MD5_PNG, "file_len": len(PNG_1X1), "cdn_url": "http://x"})
        with patch("wxbot.media.emoticons.download_sticker", return_value={"path": png, "format": "png", "raw_len": 0}), \
                patch("wxbot.media.emoticons.tag_sticker_image", return_value={"summary": "熊猫头拍手叫好", "tags": "鼓掌"}):
            run(ev, lambda history: self.assertIn("熊猫头拍手叫好", history[-1]["text"]) or emoji.EMOJI_ONLY)
        send_text.assert_not_called()
        self.assertEqual(send_emoji.call_args.args[1]["md5"], MD5_GIF)
        self.assertEqual(st.get_sticker(MD5_PNG)["emoji_type"], 1)  # inferred from the PNG

        run(self._ev("wxid_on", type="text", text="中奖了", reply="always", local_id=11), lambda h: "太棒了")
        send_text.assert_called_once_with("wxid_on", "太棒了")
        send_emoji.assert_called_once()

        run(self._ev("wxid_on", type="text", text="算了", reply="always", local_id=12), lambda h: "")  # [不回]
        send_text.assert_not_called()
        send_emoji.assert_not_called()

    def test_recognized_sticker_triggers_group_judge(self):
        d, st = temp_store(self)
        png = os.path.join(d, f"emoji_{MD5_PNG}.png")
        with open(png, "wb") as f:
            f.write(PNG_1X1)
        st.upsert_sticker(MD5_PNG, file_len=len(PNG_1X1), summary="打工人趴桌配文“不想上班”", media_path=png)
        send_text = MagicMock(return_value={"client_msg_id": 22, "task_id": 2, "detail": "ok"})
        pipe = Pipeline(self._cfg(), st, fake_transport(send_text=send_text))
        ev = self._ev("g@chatroom", is_group=True, sender="u1", sender_name="小明", type="emoji", reply="mention",
                      emoji={"md5": MD5_PNG, "emoji_type": 1})
        verdict = {"api": "decisions", "to": "group", "kind": "chat", "reply": True, "reason": "life_chat", "p": 0.9, "rule": "chat"}
        with patch("wxbot.app.prompts.judge", return_value=verdict) as judge, \
                patch("wxbot.app.prompts.reply", return_value="周一综合症犯了"):
            pipe._ingest("g@chatroom", ev)
            pipe._respond("g@chatroom", [ev])
        self.assertIn("不想上班", judge.call_args.args[2])
        send_text.assert_called_once_with("g@chatroom", "周一综合症犯了")

    def test_held_text_keeps_its_stickers(self):
        _, st = temp_store(self)
        st.upsert_sticker(MD5_GIF, file_len=len(GIF_1X1), summary="开心")
        send_text = MagicMock(side_effect=[NotReady("no seed"), {"client_msg_id": 33, "task_id": 3, "detail": "ok"}])
        send_emoji = MagicMock(return_value={"client_msg_id": "em2", "new_msg_id": 888})
        pipe = Pipeline(self._cfg(), st, fake_transport(send_text=send_text, send_emoji=send_emoji))
        with patch("wxbot.app.delivery.notice"):
            pipe.delivery.deliver("wxid_u", "你好", stickers=[st.get_sticker(MD5_GIF)])
        send_emoji.assert_not_called()
        pipe.delivery.flush_pending()
        send_emoji.assert_called_once()


class TestConfigAndPanel(unittest.TestCase):
    def test_config(self):
        cfg = {"emoji": {"min_gap_seconds": 60}, "chat_profiles": {"c1": {"emoji": False}}}
        wxcfg.validate_config(cfg)
        self.assertFalse(wxcfg.chat_emoji_cfg(cfg, "c1")["send_enabled"])
        self.assertTrue(wxcfg.chat_emoji_cfg(cfg, "c2")["send_enabled"])
        for bad in ({"emoji": {"max_per_turn": 0}}, {"chat_profiles": {"c1": {"emoji": "yes"}}}):
            with self.assertRaises(ValueError):
                wxcfg.validate_config(bad)

    def test_panel_and_chat_view(self):
        d, st = temp_store(self)
        db_p, img = os.path.join(d, "bot.db"), os.path.join(d, f"emoji_{MD5_GIF}.gif")
        with open(img, "wb") as f:
            f.write(GIF_1X1)
        st.upsert_sticker(MD5_GIF, file_len=len(GIF_1X1), summary="猫猫点赞", media_path=img)
        st.add("c1", "assistant", "[表情包] 猫猫点赞", at=1000.0, type="emoji", emoji_md5=MD5_GIF, emoji_path=img)

        close_panel_store()
        self.addCleanup(close_panel_store)
        stickers_api.mutate_sticker({"md5": MD5_GIF, "sendable": False, "tags": "赞 666",
                                    "summary": " 猫猫\n点赞 "}, db_path=db_p)
        item = stickers_api.list_stickers(db_path=db_p)[0]
        self.assertEqual((item["image"], item["sendable"], item["tags"]), (os.path.basename(img), False, "赞 666"))
        self.assertEqual(item["summary"], "猫猫 点赞")  # one line: the reply prompt lists one sticker per line
        self.assertEqual(item["last_seen_at"], 0.0)
        self.assertGreater(item["created_at"], 0)
        self.assertIn("attached_text", item)

        record(d, [{"chat": "c1", "chat_name": "测试", "is_group": False, "sender": "c1", "sender_name": "测试",
                    "is_self": False, "time": 999.0, "type": "emoji", "local_id": 1, "emoji": {"md5": MD5_GIF},
                    "reply": "always"}])
        with patch.object(chat_view, "DATA", d), patch.object(chat_view, "load_config", return_value={}):
            msgs = [i for i in chat_view.chat("c1")["items"] if i["kind"] == "msg"]
        self.assertEqual([(m["emoji_img"], m["emoji_desc"]) for m in msgs], [(os.path.basename(img), "猫猫 点赞")] * 2)

    def test_stickers_view_renders(self):
        """系统设定 → 表情包 in node: the [emoji] settings, the catalog with its gaps, filters and sorting."""
        _, st = temp_store(self)
        st.upsert_sticker(MD5_GIF, source="wechat_fav", file_len=10, summary="猫猫点赞", tags="赞", at=100.0)
        st.upsert_sticker(MD5_PNG, file_len=0, official_desc="哈哈", attached_text="笑死", bump_seen=True, at=200.0)
        st.upsert_sticker("c" * 32, file_len=20, at=300.0)
        with patch("panel.api.shared.chat_name_map", return_value={}), \
             patch.object(shared, "get_store", return_value=st):
            cfg = config_api.config_view(root=ROOT)
            stickers = stickers_api.list_stickers()
        run_ui_js(self, f"""
state.config = {json.dumps(cfg, ensure_ascii=False)};
state.stickers = {json.dumps(stickers, ensure_ascii=False)};
const cat = stkCatalogHtml();
const pageAndFolds = view => {{ _folds.clear(); const h = view(); return h + [..._folds.values()].map(f => f.body).join(""); }};
const media = pageAndFolds(() => viewSystemMedia(state.config));
for (const want of ['data-path="emoji.min_gap_seconds"', 'data-path="emoji.enabled"', "识别收到的表情包",
                    'data-path="emoji.send_enabled"', "高级图片与表情包设置"])
  must(media.includes(want), "media missing " + want);
for (const want of ["缺原图", "缺描述", "官方：哈哈 · 文字：笑死", "无官方文字", "收藏"])
  must(cat.includes(want), "catalog missing " + want);
must(!/undefined|NaN/.test(cat + media), "undefined in the view");
for (const page of Object.keys(SYS_PAGES).filter(p => p !== "media"))
  must(!pageAndFolds(() => viewSysPage(page)).includes('data-path="emoji.'), "[emoji] also on the " + page + " page");
const byMd5 = Object.fromEntries(state.stickers.map(s => [s.md5.slice(0, 1), s]));
must(JSON.stringify(stkGaps(byMd5["{MD5_PNG[0]}"])) === '["nofile"]', "png: only the file is missing");
must(JSON.stringify(stkGaps(byMd5["c"])) === '["nodesc"]', "c: only the description is missing");
const ids = (filter, q = "", sort = "default") =>
  stkSorted(state.stickers.filter(s => stkMatches(s, {{ q, filter }})), sort).map(s => s.md5.slice(0, 1)).join("");
must(ids("nofile") === "{MD5_PNG[0]}" && ids("nodesc") === "c" && ids("wechat_fav") === "{MD5_GIF[0]}", "filters");
must(ids("all", "笑死") === "{MD5_PNG[0]}" && ids("all", "猫猫 赞") === "{MD5_GIF[0]}", "search");
must(ids("all", "", "new") === "c{MD5_PNG[0]}{MD5_GIF[0]}" && ids("all", "", "seen")[0] === "{MD5_PNG[0]}", "sorting");
state.config = {{ error: "bad toml" }};
must(viewSystemMedia(state.config).includes("语法错误") && stkCatalogHtml().includes("缺原图"),
     "a broken config hides only the settings, not the sticker catalog");
""")


if __name__ == "__main__":
    unittest.main()
