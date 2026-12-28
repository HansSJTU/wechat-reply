"""Real-time WeChat (macOS 4.x) message source of the local transport.

Watches the encrypted message databases with kqueue (no polling), decrypts only the changed
pages in memory, and hands every new message in the watched chats to a callback as a dict.
Read positions are persisted in the store, so a restart resumes where it stopped.
"""
import datetime
import glob
import hashlib
import json
import os
import queue
import re
import select
import threading
import time
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs

import zstandard

from ...core.config import is_group_chat
from ...core.log import log
from ...core.paths import HOME
from ...infra import net
from ...media import emoticons
from ...media.images import image_kind
from .. import base as transport_base
from ..base import (AVATAR_MAX_BYTES, QUOTED, TYPES, BaseContacts, Refused, Watch, build_with_retry, chat_directory_rows, deliver_event,
                    ensure_media_dir, format_quoted_finder, print_chat_list, save_chat_image, silk_to_wav,
                    voice_wav_path)
from .livedb import LiveDB
from .wxcrypto import MissingImageKey, decrypt_image, key_for_db

DOCS = os.path.expanduser("~/Library/Containers/com.tencent.xinWeChat/Data/Documents")
ZSTD = zstandard.ZstdDecompressor()


def account_dir():
    accs = glob.glob(DOCS + "/xwechat_files/wxid_*/")
    if not accs:
        raise SystemExit(f"no WeChat account under {DOCS} (missing permission to read WeChat's container?)")
    return max(accs, key=lambda p: os.stat(p + "db_storage").st_mtime)


def load_keys():
    with open(os.path.join(HOME, "secrets", "wechat_keys.json")) as f:
        return json.load(f)


def wait_for(path, seconds):
    """Bounded wait for a file WeChat is about to write (not a resident poll)."""
    end = time.time() + seconds
    while not os.path.exists(path) and time.time() < end:
        time.sleep(0.1)
    return os.path.exists(path)


def _int(text) -> int:
    """An XML number, 0 when missing or malformed."""
    try:
        return int((text or "").strip())
    except ValueError:
        return 0


def text_of(content, ct_flag):
    if content is None:
        return ""
    raw = content if isinstance(content, (bytes, bytearray)) else content.encode()
    if ct_flag == 4 or raw[:4] == b"\x28\xb5\x2f\xfd":
        raw = ZSTD.decompress(raw, max_output_size=16 << 20)
    return raw.decode("utf-8", "replace")


class Contacts(BaseContacts):
    def __init__(self, acc, keys):
        super().__init__()
        p = acc + "db_storage/contact/contact.db"
        self.db = LiveDB(p, key_for_db(p, keys, acc))

    def _load(self) -> dict[str, dict]:
        self.db.refresh()
        con = self.db.connect()
        try:
            return {u: dict(remark=r or "", nick=n or "", alias=a or "")
                    for u, r, n, a in con.execute("select username, remark, nick_name, alias from contact")}
        finally:
            con.close()


class Source(Watch):
    """kqueue-driven reader. `on_message(ev)` runs on one worker thread, in arrival order."""

    def __init__(self, cfg, store, on_message, on_wake=lambda: None, fetch_image=None):
        """fetch_image(me, cdn_url, aes_key, timeout) -> bytes | None: full-size image via WeChat."""
        self.store, self.on_message, self.on_wake = store, on_message, on_wake
        self.fetch_image = fetch_image
        self.started = time.time()
        self.acc = account_dir()
        self.keys = load_keys()
        self.me = re.sub(r"_[0-9a-f]{4}$", "", os.path.basename(self.acc.rstrip("/")))
        self.contacts = Contacts(self.acc, self.keys)
        self.contacts.reload(force=True)
        self._added_at: dict[str, float] = {}  # chats added by a config reload -> when
        self._reread: set[str] = set()  # of those, the ones whose read positions the scan thread is to drop
        self._init_watch(cfg)
        self.msgdbs, self.last = {}, {}
        self._pending_init = set(self.message_dbs())
        self._retry_dbs = set()
        self.mediadbs = {}
        self.events = queue.Queue()
        img = self.keys.get("image", {})
        self.img_key = img.get("aes_key", "").encode()
        self.img_xor = img.get("xor_key") or 0
        ensure_media_dir()
        threading.Thread(target=self._worker, name="source-worker", daemon=True).start()

    def _on_added(self, chat):
        """Read from now on, also a chat that was watched before: not what it said meanwhile."""
        self._added_at[chat] = time.time()
        self._reread.add(chat)

    # ---- detection -------------------------------------------------------
    @staticmethod
    def _shard_no(path):
        return int(re.search(r"_(\d+)\.db$", path).group(1))

    def message_dbs(self):
        return sorted(glob.glob(self.acc + "db_storage/message/message_[0-9]*.db"), key=self._shard_no)

    def media_dbs(self):
        """Newest shard first: that is where a just-arrived voice lands."""
        return sorted(glob.glob(self.acc + "db_storage/message/media_[0-9]*.db"), key=self._shard_no, reverse=True)

    def scan(self, initial=False):
        for path in self.message_dbs():
            is_init = initial or path in self._pending_init
            must_scan = is_init or path in self._retry_dbs
            db = self.msgdbs.get(path)
            try:
                if db is None:
                    db = self.msgdbs[path] = LiveDB(path, key_for_db(path, self.keys, self.acc))
                changed = db.refresh()
            except Exception as e:  # torn read during a checkpoint: next event retries
                log(f"refresh {os.path.basename(path)} failed: {e}")
                self._retry_dbs.add(path)
                continue
            if not changed and not must_scan:
                continue
            con = None
            try:
                con = db.connect()
                self._scan_db(path, con, is_init)
            except Exception as e:
                log(f"query {os.path.basename(path)} failed: {e}")
                db.reset()
                self._retry_dbs.add(path)
            else:
                self._pending_init.discard(path)
                self._retry_dbs.discard(path)
            finally:
                if con is not None:
                    con.close()

    def _scan_db(self, path, con, is_init):
        while self._reread:  # here, on the scan thread, which alone touches self.last
            t = "Msg_" + hashlib.md5(self._reread.pop().encode()).hexdigest()
            for k in [k for k in self.last if k[1] == t]:
                del self.last[k]
        id2user = dict(con.execute("select rowid, user_name from Name2Id"))
        tables = {r[0] for r in con.execute("select name from sqlite_master where type='table' and name like 'Msg_%'")}
        for user in set(self.targets):  # a config reload may replace it meanwhile
            t = "Msg_" + hashlib.md5(user.encode()).hexdigest()
            if t not in tables:
                continue
            k = (path, t)
            if k not in self.last:
                added = self._added_at.get(user)
                saved = None if added else self.store.cursor(self._cursor_key(k))
                if saved is None:
                    newest = con.execute(f"select coalesce(max(local_id), 0) from '{t}'").fetchone()[0]
                    if is_init and not added:  # first run for this chat: start at the newest message
                        saved = newest
                    else:  # added by a config reload: what arrived since then (a chat watched before must not
                        # replay what it said while it was not); a table or shard created while running: since
                        # the bot started, not history WeChat may have copied into it (sync, migration)
                        since = added - 2 if added else self.started - 60
                        first = con.execute(f"select min(local_id) from '{t}' where create_time >= ?",
                                            (int(since),)).fetchone()[0]
                        saved = newest if first is None else first - 1
                    self.store.set_cursor(self._cursor_key(k), saved)
                self.last[k] = saved
            rows = con.execute(
                f"select local_id, server_id, local_type, real_sender_id, create_time, message_content, "
                f"WCDB_CT_message_content, packed_info_data, source, WCDB_CT_source from '{t}' "
                f"where local_id > ? order by local_id",
                (self.last[k],)).fetchall()
            if rows:
                try:  # when WeChat wrote this transaction, to time our own pipeline
                    written = os.stat(path + "-wal").st_mtime
                except FileNotFoundError:
                    written = os.stat(path).st_mtime
            for r in rows:
                self.last[k] = r[0]
                self.events.put((k, user, id2user, r, written))

    @staticmethod
    def _cursor_key(k):
        return f"{os.path.basename(k[0])}/{k[1]}"

    # ---- event building (worker thread, keeps order) ----------------------
    def _worker(self):
        while True:
            k, user, id2user, r, written = self.events.get()
            # reading voice/image data can hit a torn read: retry here, since later rows move the cursor past it
            ev = build_with_retry(f"event {r[0]}", lambda: self.build(user, id2user, r))
            if ev is None:  # nothing was acted on, so a restart may safely deliver it again
                log(f"event {r[0]} dropped for this run; cursor not advanced")
                continue
            try:
                deliver_event(ev, self.on_message, self.store, written_at=written)
            except Exception as e:
                log(f"event failed: {e!r}")
            try:  # advance even if on_message raised: it may already have replied, a replay would reply twice
                self.store.set_cursor(self._cursor_key(k), r[0])
            except Exception as e:
                log(f"cursor update failed: {e!r}")

    def build(self, chat, id2user, r):
        local_id, server_id, ltype, sender_id, ctime, content, ct_flag, packed, src, src_flag = r
        base, sub = ltype & 0xFFFFFFFF, ltype >> 32
        text = text_of(content, ct_flag)
        sender = id2user.get(sender_id, "")
        is_group = is_group_chat(chat)
        if is_group:
            m = re.match(r"^([\w\-.@]+):\n", text)
            if m:
                sender, text = m.group(1), text[m.end():]
        ev = dict(chat=chat, chat_name=self.contacts.name(chat), is_group=is_group,
                  sender=sender, sender_name=self.contacts.name(sender), is_self=sender == self.me,
                  time=ctime, type=TYPES.get(base, str(base)), local_id=local_id, server_id=server_id,
                  reply=self.mode.get(chat, "never"))
        if base == 1 or base >= 10000:
            ev["text"] = text
            if ev["is_group"] and base == 1:
                src_text = text_of(src, src_flag)
                ev["mentions_me"], ev["at_others"] = self.mentions(text, src_text)
                if mids := self._mentioned_ids(src_text):
                    ev["mentioned_ids"] = mids
        elif base == 3:
            ev.update(self.image(chat, ctime, local_id, packed, text, is_self=ev["is_self"]))
        elif base == 34:
            ev.update(self.voice(chat, server_id, local_id, text))
        elif base == 43:
            ev.update(self.video(ctime, packed, text))
        elif base == 49:
            ev.update(self.appmsg(text, sub))
            if (fa := ev.get("file")):
                month = datetime.datetime.fromtimestamp(ctime).strftime("%Y-%m")  # host clock: WeChat's own folder name
                fa["month"] = month
                fa["dir"] = os.path.join(self.acc, "msg", "file", month)
            if ev["is_group"] and ev.get("quote"):  # a quoted reply: to the bot's message, or with an @
                q = ev["quote"]
                qid = q.get("sender_id")
                ev["quotes_me"] = (qid == self.me) if (qid and not is_group_chat(qid)) else (
                    q.get("sender") in self.my_names())
                src_text = text_of(src, src_flag)
                ev["mentions_me"], ev["at_others"] = self.mentions(ev.get("text") or "", src_text)
                if mids := self._mentioned_ids(src_text):
                    ev["mentioned_ids"] = mids
        elif base == 47:
            ev["emoji"] = emoticons.parse_emoji_xml(text)
        else:
            ev["xml"] = text
        return ev

    def _mentioned_ids(self, source_xml: str) -> list[str]:
        """Other group members' user IDs from `<atuserlist>` (order preserved, excluding self and @all)."""
        m = re.search(r"<atuserlist>(?:<!\[CDATA\[)?([^<\]]*)", source_xml or "")
        if not m:
            return []
        out: list[str] = []
        seen: set[str] = set()
        for raw in m.group(1).split(","):
            uid = raw.strip()
            if not uid or uid == self.me or uid == "notify@all" or uid in seen:
                continue
            seen.add(uid)
            out.append(uid)
        return out

    def mentions(self, text, source_xml):
        """(@ this account, @ someone else). Me: my wxid in the message's <atuserlist>, or "@<my name>" in
        the text. Someone else: any other wxid there, or @所有人 (an announcement, not a question to me)."""
        m = re.search(r"<atuserlist>(?:<!\[CDATA\[)?([^<\]]*)", source_xml or "")
        users = {u.strip() for u in m.group(1).split(",") if u.strip()} if m else set()
        me = self.me in users or any(f"@{n}" in text for n in self.my_names())
        others = bool(users - {self.me, "notify@all"}) or "notify@all" in users or "@所有人" in text
        return me, others

    def image(self, chat, ctime, local_id, packed, xml, is_self=False):
        m = re.search(rb"[0-9a-f]{32}", packed or b"")
        if not m:
            return {"image_error": "no file id in message"}
        md5 = m.group(0).decode()
        media = self.cfg.get("media", {})
        month = datetime.datetime.fromtimestamp(ctime).strftime("%Y-%m")  # host clock: WeChat's own folder name
        d = os.path.join(self.acc, "msg", "attach", hashlib.md5(chat.encode()).hexdigest(), month, "Img")
        # WeChat itself only downloads the full size when the image is opened in the client.
        wait_until = time.time() + float(media.get("image_wait_seconds", 0))
        while True:  # optional bounded wait for that (not a resident poll)
            full = [p for p in (f"{d}/{md5}_h.dat", f"{d}/{md5}.dat") if os.path.exists(p)]
            if full or time.time() >= wait_until:
                break
            time.sleep(0.2)
        img, origin = None, None
        thumb = f"{d}/{md5}_t.dat"
        if full:
            img = self._decrypt_file(full[0])
            origin = img and "local"
        elif self.should_fetch(chat, ctime, is_self=is_self):
            # The message row lands before the client has downloaded the thumbnail, and a request for
            # the same image while that runs is refused (-20003): let the thumbnail arrive first.
            wait_for(thumb, 5)
            img = self.fetch_full(local_id, xml, float(media.get("fetch_timeout_seconds", 10)))
            origin = img and "cdn"
            full = [] if img else [p for p in (f"{d}/{md5}_h.dat", f"{d}/{md5}.dat") if os.path.exists(p)]
            if full:  # meanwhile the client fetched it itself (chat open)
                img = self._decrypt_file(full[0])
                origin = img and "local"
        if img is None:
            if not wait_for(thumb, 3):
                return {"image_error": "file not downloaded yet", "image_id": md5}
            img, origin = self._decrypt_file(thumb), "thumbnail"  # may still be being written
            if img is None:
                return {"image_error": "image could not be decrypted", "image_id": md5}
        return save_chat_image(img, f"{local_id}_{md5}", origin)

    def _decrypt_file(self, path, tries=3):
        """Decrypted image bytes, or None (logged) for a missing key or a file WeChat is still writing:
        a bad image must not cost the whole message."""
        for attempt in range(tries):
            try:
                with open(path, "rb") as f:
                    data = f.read()
                if not data:
                    raise ValueError("empty image file")
                return decrypt_image(data, self.img_key, self.img_xor)
            except (OSError, ValueError) as e:
                err = e
                if isinstance(e, MissingImageKey):  # permanent: don't stall the source worker retrying
                    break
                if attempt + 1 < tries:
                    time.sleep(0.3)
        log(f"image {os.path.basename(path)}: {err}")
        return None

    def should_fetch(self, chat, ctime, is_self=False):
        """Fetch full size only for chats currently 开启, and not for own messages or old backlog."""
        return (self.fetch_image is not None and bool(self.cfg.get("media", {}).get("fetch_full", True))
                and self.is_fresh_on(chat, ctime, is_self=is_self))

    def fetch_full(self, local_id, xml, timeout):
        attr = lambda name: (re.search(rf'\b{name}="([0-9a-fA-F]+)"', xml or "") or [None, None])[1]
        url, key = attr("cdnmidimgurl"), attr("aeskey")
        if not (url and key):
            return None
        t0 = time.monotonic()
        deadline = t0 + timeout
        while True:
            try:
                img = self.fetch_image(self.me, url.lower(), key.lower(), max(1.0, deadline - time.monotonic()))
                break
            except Refused as e:  # usually the client is still fetching this image itself
                if time.monotonic() + 1 >= deadline:
                    log(f"image {local_id}: full size not fetched ({e})")
                    return None
                time.sleep(1)
            except Exception as e:  # WeChat-debug not running, ...
                log(f"image {local_id}: full size not fetched ({type(e).__name__}: {e})")
                return None
        ms = int((time.monotonic() - t0) * 1000)
        if not img or not image_kind(img):
            log(f"image {local_id}: full size not fetched within {timeout:g}s")
            return None
        log(f"image {local_id}: full size fetched ({len(img) // 1024} KB, {ms} ms)")
        return img

    def _voice_blob(self, path, sql, params):
        db = self.mediadbs.get(path)
        con = None
        try:
            if db is None:
                db = self.mediadbs[path] = LiveDB(path, key_for_db(path, self.keys, self.acc))
            db.refresh()
            con = db.connect()
            row = con.execute(sql, params).fetchone()
        except Exception as e:  # torn read during a checkpoint: drop the mirror, the next attempt re-reads
            log(f"voice lookup in {os.path.basename(path)} failed: {e}")
            if db is not None:
                db.reset()
            return None
        finally:
            if con is not None:
                con.close()
        return row[0] if row else None

    def voice(self, chat, server_id, local_id, xml):
        dur = re.search(r'voicelength="(\d+)"', xml)
        res = {"voice_ms": int(dur.group(1)) if dur else None}
        # local_id is per chat: match it only within this chat (media_*.db has its own Name2Id)
        local = "local_id = ? and chat_name_id = (select rowid from Name2Id where user_name = ?)"
        if server_id:
            sql = f"select voice_data from VoiceInfo where svr_id = ? or (svr_id = 0 and {local}) limit 1"
            params = (server_id, local_id, chat)
        else:  # own voice not yet acknowledged by the server
            sql = f"select voice_data from VoiceInfo where {local} limit 1"
            params = (local_id, chat)
        data = None
        shards = self.media_dbs()
        for attempt in range(20):  # the voice blob can land a moment after the message row (≤5 s, bounded)
            # first pass: every shard; retries: only the newest, where a late blob is written
            for p in shards if attempt == 0 else shards[:1]:
                data = self._voice_blob(p, sql, params)
                if data:
                    break
            if data:
                break
            time.sleep(0.25)
        if not data:
            return {**res, "voice_error": "voice data not found"}
        wav = voice_wav_path(chat, local_id)
        silk_to_wav(data, wav)
        return {**res, "voice_path": wav}

    def video(self, ctime, packed, xml):
        """Parse a user-sent <videomsg> (base == 43) and record its local MP4 path if WeChat saved it.
        Actual CDN download & AI summary happen in the background in Pipeline for 开启 chats only."""
        # packed_info_data of a video: field 4 { field 8: "<32-hex file name>" } (tag 0x42, length 0x20); any
        # other 32-hex run (an md5) must not win, so the anchored match comes first
        m = re.search(rb"\x42\x20([0-9a-f]{32})", packed or b"") or re.search(rb"([0-9a-f]{32})", packed or b"")
        file_id = m.group(1).decode() if m else ""
        month = datetime.datetime.fromtimestamp(ctime).strftime("%Y-%m")  # host clock: WeChat's own folder name
        local_path = os.path.join(self.acc, "msg", "video", month, f"{file_id}.mp4") if file_id else ""
        info = {"me": self.me, "file_id": file_id, "local_path": local_path}
        try:
            vm = ET.fromstring(xml).find("videomsg")
        except ET.ParseError:
            vm = None
        if vm is not None:
            info.update(
                cdn_url=(vm.attrib.get("cdnvideourl") or "").strip().lower(),
                aes_key=(vm.attrib.get("aeskey") or "").strip().lower(),
                length=_int(vm.attrib.get("length")),
                duration=_int(vm.attrib.get("playlength")),
                md5=(vm.attrib.get("md5") or "").strip().lower(),
                new_md5=(vm.attrib.get("newmd5") or "").strip().lower(),
                raw_cdn_url=(vm.attrib.get("cdnrawvideourl") or "").strip().lower(),
                raw_aes_key=(vm.attrib.get("cdnrawvideoaeskey") or "").strip().lower(),
                raw_length=_int(vm.attrib.get("rawlength")),
            )
        return {"video": info, "xml": xml}

    @staticmethod
    def _finder_feed(node):
        """Extract <finderFeed> metadata from an <appmsg> node (WeChat Channels shared card, app_type=51)."""
        ff = node.find("finderFeed")
        if ff is None:
            return None
        oid = (ff.findtext("objectId") or "").strip()
        if not oid:
            return None
        media = ff.find("mediaList/media")
        return {
            "object_id": oid,
            "nonce_id": (ff.findtext("objectNonceId") or "").strip(),
            "username": (ff.findtext("username") or "").strip(),
            "nickname": (ff.findtext("nickname") or "").strip(),
            "biz_nickname": (ff.findtext("bizNickname") or "").strip(),
            "desc": (ff.findtext("desc") or "").strip(),
            "duration": _int(media.findtext("videoPlayDuration")) if media is not None else 0,
            "media_type": _int(media.findtext("mediaType")) if media is not None else _int(ff.findtext("feedType")),
        }

    @staticmethod
    def quoted(kind, content):
        """What a quoted message said: its text, or a placeholder instead of an image's / file's XML."""
        content = re.sub(r"^[\w\-.@]+:\n", "", content or "")  # group quotes carry "wxid:\n"
        if kind in (None, "", "1"):
            return content
        if kind == "49":  # a quoted link / file / 视频号 / quoted reply: its title
            try:
                app = ET.fromstring(content).find("appmsg")
            except ET.ParseError:
                app = None
            if app is not None:
                if (ff := Source._finder_feed(app)):
                    return format_quoted_finder(ff["biz_nickname"] or ff["nickname"], ff["desc"])
                title = app.findtext("title")
                if title:
                    return title
            return "[链接/文件]"
        if kind == "47":
            info = emoticons.parse_emoji_xml(content)
            desc = info["official_desc"] or info["attached_text"]
            return f"[表情：{desc}]" if desc else "[表情]"
        return QUOTED.get(_int(kind), "[消息]")

    @staticmethod
    def _weapp_url(node, source_name: str = "") -> str:
        """Resolve supported Mini Program cards from <weappinfo><pagepath> via the site readers."""
        wa = node.find("weappinfo")
        if wa is None:
            return ""
        pagepath = (wa.findtext("pagepath") or "").strip()
        if not pagepath:
            return ""
        appid = (wa.findtext("appid") or "").strip().lower()
        uname = (wa.findtext("username") or "").strip().lower()
        path_part, _, query_part = pagepath.partition("?")
        path_low = path_part.lstrip("/").lower()
        qs = parse_qs(query_part)
        src_low = (source_name or "").lower()
        return transport_base.weapp_url(appid, uname, src_low, path_low, qs)

    @staticmethod
    def _file_attach(node) -> dict | None:
        """Extract <appattach> metadata from a file <appmsg> (app_type == 6)."""
        name = (node.findtext("title") or "").strip()
        att = node.find("appattach")
        if not name and att is None:
            return None
        size = _int(att.findtext("totallen")) if att is not None else 0
        ext = (att.findtext("fileext") or "").strip().lstrip(".").lower() if att is not None else ""
        if not ext and name:
            ext = os.path.splitext(name)[1].lstrip(".").lower()
        md5 = ((att.findtext("md5") if att is not None else None)
               or (att.findtext("filemd5") if att is not None else None)
               or node.findtext("md5") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{32}", md5):
            md5 = ""
        return {"name": name, "size": size, "ext": ext, "md5": md5}

    def appmsg(self, xml, sub):
        res = {"app_type": sub}
        try:
            root = ET.fromstring(xml)
            node = root.find("appmsg")
            if node is not None:
                res.update(title=node.findtext("title"), description=node.findtext("des"),
                           url=node.findtext("url"), app_type=int(node.findtext("type") or sub))
                src = (node.findtext("sourcedisplayname")
                       or root.findtext("appinfo/appname")
                       or node.findtext("appinfo/appname")
                       or node.findtext("weappinfo/sourcedisplayname")
                       or "").strip()
                if src:  # the 公众号 or source app (知乎 / 哔哩哔哩 / 微博 / …) a link came from
                    res["source_name"] = src
                if res["app_type"] in (33, 36):
                    wa_url = self._weapp_url(node, src)
                    cur_url = (res.get("url") or "").strip()
                    if wa_url and (not cur_url or "mp.weixin.qq.com" in cur_url or "support.weixin.qq.com" in cur_url):
                        res["url"] = wa_url
                if (ff := self._finder_feed(node)):  # 视频号 shared feed (app_type == 51)
                    res["finder"] = ff
                if res["app_type"] == 6 and (fa := self._file_attach(node)):
                    res["file"] = fa
                ref = node.find("refermsg")
                if ref is not None:  # quoted reply
                    q = dict(sender=ref.findtext("displayname"),
                             text=self.quoted(ref.findtext("type"), ref.findtext("content")))
                    if (chatusr := (ref.findtext("chatusr") or "").strip()):
                        q["sender_id"] = chatusr
                    res["quote"] = q
                    res["text"] = res.pop("title")
        except ET.ParseError:
            res["xml"] = xml
        return res

    # ---- watch loop --------------------------------------------------------
    def run(self):
        msg_dir = self.acc + "db_storage/message"
        kq = select.kqueue()
        watched = {}
        fflags = (select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_DELETE
                  | select.KQ_NOTE_RENAME | select.KQ_NOTE_ATTRIB)

        def sync():
            want = [msg_dir] + [p + s for p in self.message_dbs() for s in ("", "-wal")]
            for p in want:
                try:
                    ino = os.stat(p).st_ino
                except FileNotFoundError:
                    if p in watched:
                        os.close(watched.pop(p)[0])
                    continue
                if p in watched and watched[p][1] == ino:
                    continue
                if p in watched:
                    os.close(watched[p][0])
                fd = os.open(p, getattr(os, "O_EVTONLY", 0x8000))  # not exposed by every Python build
                kq.control([select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                                          flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR, fflags=fflags)], 0)
                watched[p] = (fd, ino)

        sync()
        self.scan(initial=True)  # also delivers anything that arrived while we were down
        log(f"ready: {len(self.msgdbs)} message db(s), {len(self.last)} watched chat table(s)")
        while True:
            kq.control(None, 16, None)  # block until WeChat writes; no timeout, no polling
            time.sleep(0.02)            # coalesce the burst of writes from one transaction
            kq.control(None, 64, 0)
            sync()
            self.contacts.reload()
            self.scan()
            self.on_wake()


def chat_directory() -> list[dict]:
    """The account's chats (base.chat_directory_rows): its conversations newest first, then its other friends
    and groups (contact.db local_type 1 / 2; 3 is a stranger met in a group)."""
    acc, keys = account_dir(), load_keys()
    me = re.sub(r"_[0-9a-f]{4}$", "", os.path.basename(acc.rstrip("/")))
    contacts = Contacts(acc, keys)
    contacts.reload(force=True)
    p = acc + "db_storage/session/session.db"
    s = LiveDB(p, key_for_db(p, keys, acc))
    s.refresh()
    con = s.connect()
    try:
        rows = con.execute("select username, sort_timestamp from SessionTable order by sort_timestamp desc").fetchall()
    finally:
        con.close()
    con = contacts.db.connect()
    try:
        known = [u for (u,) in con.execute("select username from contact where local_type in (1, 2) and delete_flag = 0")]
    finally:
        con.close()
    # sort_timestamp is a small ordinal for a session WeChat made without a message: no time to show
    return chat_directory_rows(((u, contacts.name(u), ts if ts and ts > 1e9 else None) for u, ts in rows),
                               ((u, contacts.name(u)) for u in known), me)


def avatars():
    """transport.avatars: contact.db has the address of each picture, on WeChat's public CDN."""
    acc = account_dir()
    contacts = Contacts(acc, load_keys())
    contacts.db.refresh()
    con = contacts.db.connect()
    try:
        urls = dict(con.execute("select username, small_head_url from contact where small_head_url <> ''"))
    finally:
        con.close()

    def fetch(user, fresh=False):
        url = urls.get(user)
        return net.get_bytes(net.https(url), AVATAR_MAX_BYTES, 10)[0] if url else None

    return fetch


def list_chats(q):
    print_chat_list(chat_directory(), q)
