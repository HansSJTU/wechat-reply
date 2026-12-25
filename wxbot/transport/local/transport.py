"""The local transport: the official macOS client's databases (Source) plus the Frida sender (NativeSender)."""
import os
import re
import subprocess
import time

from ...core.config import chat_llm_cfg
from ...core.log import log
from ...core.notify import notice
from ...media import emoticons
from ..base import NotReady, Unsupported, chat_modes
from . import channels_cdn, emoticon, source
from .sender import NativeSender
from .source import Source, list_chats


class LocalTransport:
    kind = "local"
    can_send_stickers = True
    can_send_images = False
    can_open_red_packets = False
    supports_idempotency_key = False  # send_text(chat, text) only
    can_quote = False
    can_mention = False
    held_notice = "微信机器人有待发的回复：请在调试版微信里手动发一条文字"

    def __init__(self, cfg, store, *, dry_run=False, on_ready=None, on_status=None):
        self.store, self.dry_run = store, dry_run
        self.on_ready = on_ready or (lambda first, at: None)
        self._on_message = None
        self._last_attach_try = 0.0
        self.sender = NativeSender(on_event=self._on_sender_event, on_status=on_status)
        self.source = Source(cfg, store, self._dispatch, self._on_wake,
                             fetch_image=None if dry_run else self.sender.download_image)

    # ---- what the bot reads ----------------------------------------------------
    @property
    def me(self):
        return self.source.me

    @property
    def contacts(self):
        return self.source.contacts

    @property
    def mode(self):
        return self.source.mode

    @property
    def targets(self):
        return self.source.targets

    def reload_config(self, cfg, *, refresh_contacts: bool = True) -> dict:
        return self.source.reload_config(cfg, refresh_contacts=refresh_contacts)

    def _dispatch(self, ev):
        if self._on_message is not None:
            self._on_message(ev)

    def run(self, on_message):
        self._on_message = on_message
        if not self.dry_run:
            try:
                self.sender.ensure()  # attach now, so the first manual send after start is captured
            except NotReady as e:
                log(f"sender: {e}; will attach when WeChat-debug writes again")
        self.source.run()

    def start_background(self, get_cfg, is_chat_on):
        """The bot account's stickers from emoticon.db, kept in sync while the bot runs."""
        if self.dry_run:
            return
        import threading
        threading.Thread(target=_sync_stickers, args=(get_cfg, self.store, self.source, is_chat_on),
                         name="emoji-sync", daemon=True).start()

    def _on_wake(self):
        """A DB write: if WeChat-debug came back, attach so the next manual send is captured."""
        if self.dry_run or self.sender.status().get("attached"):
            return
        if time.time() - self._last_attach_try < 10:
            return
        self._last_attach_try = time.time()
        try:
            self.sender.ensure()
            notice("微信机器人已连接，请在调试版微信里手动发一条文字以启用回复")
        except NotReady:
            pass
        except Exception as e:
            log(f"sender attach failed: {type(e).__name__}: {e}")

    def _on_sender_event(self, ev):
        """From Frida's message thread; never call into the agent from here."""
        if isinstance(ev, dict) and ev.get("type") == "seed_ready":
            # the first capture after an attach is the activation send: the pipeline keeps it out of the history
            self.on_ready(ev.get("seedCount") == 1, ev["at"] / 1000.0)

    # ---- sending ---------------------------------------------------------------
    def ensure(self):
        self.sender.ensure()

    def status(self) -> dict:
        return self.sender.status()

    def close(self):
        self.sender.close()

    def settle_ready(self, timeout: float):
        """kqueue may see a manual send's DB write a few ms before Frida reports its seed."""
        if self.sender.script is not None and not self.sender.seed_ready.is_set():
            self.sender.seed_ready.wait(timeout)

    def send_text(self, chat, text) -> dict:
        r = self.sender.send_text(chat, text)
        return {"client_msg_id": r["clientMessageId"], "task_id": r.get("taskId"),
                "detail": f"task {r.get('taskId')}, result {r.get('result')}"}

    def set_typing(self, chat, active) -> bool:
        return False

    def read_article(self, message_id):
        return None

    def send_emoji(self, chat, st) -> dict:
        r = self.sender.send_emoji(chat, st["md5"], st["file_len"], st["emoji_type"], data=emoticons.raw_bytes(st))
        return {"client_msg_id": r["clientMessageId"], "new_msg_id": r["newMsgId"]}

    def send_image(self, chat, data: bytes, *, mime: str = "image/png", filename: str = "image.png") -> dict:
        raise Unsupported("local transport cannot send images")

    def send_images(self, chat, images: list[bytes], *, mime: str = "image/png", as_set: bool = False) -> list[dict]:
        raise Unsupported("local transport cannot send images")

    def inspect_red_packet(self, message_id: str) -> dict:
        raise Unsupported("local transport cannot inspect red packets")

    def open_red_packet(self, message_id: str) -> dict:
        raise Unsupported("local transport cannot open red packets")

    # ---- media ------------------------------------------------------------------
    def video_downloader(self, video):
        """WeChat's own copy of a chat video, else its CDN download through WeChat-debug."""
        has_cdn = ((video.get("cdn_url") and video.get("aes_key"))
                   or (video.get("raw_cdn_url") and video.get("raw_aes_key")))
        if not (channels_cdn._local_video(video) or has_cdn):
            return None
        return lambda v, out, cfg: channels_cdn.download_chat_video(self.sender, v, out, cfg)

    def finder_downloader(self, finder):
        if not (finder.get("object_id") and finder.get("nonce_id")):
            return None
        return lambda f, out, cfg: channels_cdn.download(self.sender, f, out, cfg)

    def fetch_file(self, file_info, max_bytes, timeout):
        return None  # files.locate finds WeChat's own copy under msg/file/

    def fetch_record_image(self, message_id, item, max_bytes, timeout):
        return None  # not read from the client's files: a record comes as its text preview only


def _sync_stickers(get_cfg, store, source, is_chat_on):
    """The bot account's emoticon.db whenever it changes; once at start, while the catalog is empty, the
    stickers received in 开启 chats."""
    import os


    def sig(p):
        try:
            st = os.stat(p)
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except FileNotFoundError:
            return None

    em_db = os.path.join(source.acc, "db_storage", "emoticon", "emoticon.db")
    last_sig, backfilled = None, False
    while True:
        cfg = get_cfg()
        ecfg, lcfg = emoticons.settings(cfg), chat_llm_cfg(cfg, "")
        try:
            cur = (sig(em_db), sig(em_db + "-wal"))
            if ecfg["enabled"] and ecfg["sync_emoticon_db"] and cur != last_sig:
                st = emoticon.sync_emoticon_db(store, source.acc, source.keys, cfg, llm_cfg=lcfg)
                if not (st["tagged"] and st["untagged"]):  # else the next batch runs in a minute
                    last_sig = cur
                if any(st.values()):
                    log(f"emoji: synced emoticon.db ({st})")
            if ecfg["enabled"] and ecfg["collect_received"] and not backfilled:
                backfilled = True
                if not store.list_stickers(ready_only=True, limit=1):
                    on_chats = {c for c in source.targets if is_chat_on(c)}
                    bf = emoticon.backfill_received_stickers(store, source.acc, source.keys, on_chats, cfg,
                                                             llm_cfg=lcfg, limit=25)
                    log(f"emoji: backfilled received stickers ({bf})")
        except Exception as e:
            log(f"emoji: sync failed: {type(e).__name__}: {e}")
        time.sleep(60)


def _pid_accounts(pid: int) -> set[str]:
    """WeChat account usernames whose `db_storage` is currently open by `pid`."""
    try:
        out = subprocess.check_output(["lsof", "-w", "-nP", "-Fn", "-p", str(pid)],
                                      text=True, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        return set()
    hits = set()
    for line in out.splitlines():
        if line.startswith("n") and (m := re.search(r"/xwechat_files/([^/]+)/db_storage/", line)):
            if m.group(1) != "all_users":
                hits.add(re.sub(r"_[0-9a-f]{4}$", "", m.group(1)))
    return hits


class LocalCli:
    """monitor.py chats / send / login with the local transport."""
    kind = "local"

    def __init__(self, cfg):
        self.cfg = cfg
        self._acc: str | None = None

    def _account_dir(self) -> str:
        if self._acc is None:
            self._acc = source.account_dir()  # looked up per call: tests stand in a fake account
        return self._acc

    def account_username(self) -> str:
        return re.sub(r"_[0-9a-f]{4}$", "", os.path.basename(self._account_dir().rstrip("/")))

    def list_chats(self, query):
        list_chats(query)

    def send_text(self, to, text, wait):
        s = NativeSender()
        s.ensure()
        try:
            if not s.seed_ready.is_set():
                print("Waiting for one manual text send from WeChat-debug …", flush=True)
                if not s.seed_ready.wait(wait):
                    raise SystemExit("no send context captured; nothing sent")
            print(s.send_text(to, text))
        finally:
            s.close()

    def send_emoji(self, to, st):
        want = self.account_username()
        data = emoticons.raw_bytes(st)
        s = NativeSender()
        s.ensure()
        try:
            if (active := _pid_accounts(s.pid)) != {want}:
                found = ", ".join(sorted(active)) or "unknown"
                raise SystemExit(f"WeChat-debug pid {s.pid} is logged in as {found!r}, not {want!r}")
            print(s.send_emoji(to, st["md5"], st["file_len"], st["emoji_type"], data=data))
        finally:
            s.close()

    def sync_emoji(self, store, cfg, tag_limit, no_vision):

        acc, keys = self._account_dir(), source.load_keys()
        contacts = source.Contacts(acc, keys)
        contacts.reload(force=True)
        on_chats = {u for u, m in chat_modes(contacts, cfg).items() if store.is_on(u, m)}
        lcfg = None if no_vision else chat_llm_cfg(cfg, "")
        print(f"emoticon.db: {emoticon.sync_emoticon_db(store, acc, keys, cfg, llm_cfg=lcfg, tag_limit=tag_limit)}")
        bf = emoticon.backfill_received_stickers(store, acc, keys, on_chats, cfg, llm_cfg=lcfg, limit=tag_limit)
        print(f"received (开启 chats={len(on_chats)}): {bf}")

    def login(self, force_qr=False):
        raise SystemExit("The local transport has no login of its own: log in to WeChat-debug, then capture the "
                         "database key once (README.md, \"Local transport\").")

