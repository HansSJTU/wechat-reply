"""What every transport shares: the errors a send can raise, which chats are watched, and the message log.

A transport connects the bot to one WeChat account. It reads that account's new messages as event dicts
(fields in README.md, "Reply bot"), sends text (and stickers where it can), and fetches the media a
message refers to. The pipeline, memory and scheduler only ever talk to a transport, never to WeChat.

The interface is `Transport` below (`wxbot/transport/local/transport.py`, `wxbot/transport/agent_wechat/transport.py`).

Callbacks given at construction: on_ready(first: bool, at: float) when sending becomes possible (first: the
very first send context after WeChat started, which the local transport takes from a manual send), and
on_status(status) with "attached" | "ready" | "detached" | "needs_login" for the /agent panel.
"""
import datetime
import hashlib
import ipaddress
import os
import re
import threading
import time
import wave
from collections.abc import Callable
from typing import Protocol
from urllib.parse import urlsplit

from ..core import schema
from ..core.config import is_group_chat
from ..core.log import log
from ..core.paths import DATA
from ..infra.runtime import atomic_write
from ..media.images import image_kind, normalize_image

KINDS = ("agent-wechat", "local")
DEFAULT_KIND = "agent-wechat"
DEFAULT_AGENT_WECHAT_URL = "http://127.0.0.1:6174"
TYPES = {1: "text", 3: "image", 34: "voice", 42: "card", 43: "video", 47: "emoji", 48: "location",
         49: "app", 50: "call", 10000: "system", 10002: "system"}
QUOTED = {3: "[图片]", 34: "[语音]", 42: "[名片]", 43: "[视频]", 47: "[表情]", 48: "[位置]", 49: "[链接/文件]"}
BUILD_ATTEMPTS = 3


class Transport(Protocol):
    """What the pipeline, memory and scheduler use of a transport."""
    kind: str                         # "local" | "agent-wechat"
    can_send_stickers: bool
    can_send_images: bool
    can_open_red_packets: bool
    supports_idempotency_key: bool    # send_text takes idempotency_key=
    can_quote: bool                   # send_text takes quote=
    can_mention: bool                 # send_text takes mentions=
    held_notice: str                  # the macOS notification while replies wait for NotReady to clear

    @property
    def me(self) -> str: ...          # the bot account's username
    @property
    def contacts(self): ...           # .name(user), .resolve(names) -> set, .by_user, .reload(force=False)
    @property
    def mode(self) -> dict[str, str]: ...  # watched chats -> "always" | "mention" | "never" (Watch)
    @property
    def targets(self): ...

    def reload_config(self, cfg, *, refresh_contacts: bool = True) -> dict:
        """Apply a new config's chat lists without a restart."""

    def run(self, on_message: Callable[[dict], None]) -> None:
        """Block, calling on_message(ev) for every new message of a watched chat."""

    def ensure(self) -> None: ...
    def status(self) -> dict: ...
    def close(self) -> None: ...

    def settle_ready(self, timeout: float) -> None:
        """Wait briefly for a send context that is about to appear (local only)."""

    def send_text(self, chat: str, text: str) -> dict:
        """{"client_msg_id", "task_id"?, "detail"}; raises NotReady when nothing was submitted (the pipeline
        holds the reply), anything else is final. With can_quote, quote={"message_id", "server_id"} replies to that
        message; "quoted" in the result says whether WeChat took it as one (else it went out as plain text). With can_mention,
        mentions=[member IDs] @s them in a group: their names go in front of `text`. Unsupported, and nothing sent, when
        one of them can't be."""

    def set_typing(self, chat: str, active: bool) -> bool:
        """Show (or clear) 正在输入… in a 1:1 chat; False when it isn't shown there. Never raises."""

    def send_emoji(self, chat: str, sticker) -> dict:
        """{"client_msg_id", "new_msg_id"}; raises Unsupported where it can't."""

    def send_image(self, chat: str, data: bytes, *, mime: str = "image/png", filename: str = "image.png") -> dict:
        """{"client_msg_id", "new_msg_id", "detail"?}; raises NotReady when nothing was submitted, Unsupported where
        it can't."""

    def send_images(self, chat: str, images: list[bytes], *, mime: str = "image/png", as_set: bool = False) -> list[dict]:
        """Several images in one go, in order (`as_set`: 3+ shown merged as one set): one send_image-shaped result
        per image, {"error"} for one that did not go out; raises NotReady when nothing was submitted, Unsupported
        where it can't."""

    def inspect_red_packet(self, message_id: str) -> dict:
        """Cover status / wishing of a red packet without opening it; raises Unsupported where unavailable."""

    def open_red_packet(self, message_id: str) -> dict:
        """Open an eligible ordinary red packet at most once; raises NotReady / Unsupported where unavailable."""

    def video_downloader(self, video):
        """A chat video's download(video, out_path, cfg) -> {"path", "size", "duration", "origin"}, or None
        when it cannot be downloaded."""

    def finder_downloader(self, finder):
        """Likewise for a 视频号 card."""

    def read_article(self, message_id: str) -> dict | None:
        """The 公众号 article a link card shares, read through the account's own session: {title, source, date,
        description, text}, or None when it can't be read. Never raises."""

    def fetch_file(self, file_info: dict, max_bytes: int, timeout: float) -> str | None:
        """A local path for a file not on this disk."""

    def fetch_record_image(self, message_id: str, item: str, max_bytes: int, timeout: float) -> bytes | None:
        """A picture inside a forwarded chat record, by its item ID (the event's `record`), or None."""

    def list_chats(self, query) -> None:
        """Print the account's chats (monitor.py chats; chat_directory_rows)."""

    def start_background(self, get_cfg, is_chat_on) -> None:
        """Work alongside run() (local: the sticker catalog)."""


_weapp_resolver = None  # set once by wxbot.app.bootstrap.load_all(): the site readers' Mini Program table


def set_weapp_resolver(resolve) -> None:
    """`resolve(appid, username, source_name_lower, pagepath_lower, query) -> web URL or ""`."""
    global _weapp_resolver
    _weapp_resolver = resolve


def weapp_url(appid: str, uname: str, src_low: str, path_low: str, qs: dict) -> str:
    """The web page a supported Mini Program card (<weappinfo>) stands for, else ""."""
    if _weapp_resolver is None:
        raise RuntimeError("registries not loaded: call wxbot.app.bootstrap.load_all()")
    return _weapp_resolver(appid, uname, src_low, path_low, qs)


def is_loopback_url(url: str) -> bool:
    """True when `url` targets a loopback host (127.0.0.0/8, ::1, localhost)."""
    host = (urlsplit(url).hostname or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_agent_wechat_url(url: str) -> str:
    """Normalize and validate an agent-wechat daemon URL: http(s), host required, no userinfo, HTTPS off loopback."""
    cleaned = (url or DEFAULT_AGENT_WECHAT_URL).strip().rstrip("/")
    if cleaned.endswith("/v1"):
        cleaned = cleaned[:-3]
    p = urlsplit(cleaned)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError(f"wechat.agent_wechat_url 必须是有效的 http(s) 地址，而不是 {url!r}")
    if p.username or p.password:
        raise ValueError("wechat.agent_wechat_url 不能包含用户名或密码")
    if p.scheme == "http" and not is_loopback_url(cleaned):
        raise ValueError("非本机 wechat.agent_wechat_url 必须使用 https://")
    return cleaned


AVATAR_MAX_BYTES = 2 << 20


class NotReady(RuntimeError):
    """Nothing can be sent right now (no send context, daemon down, signed out); nothing was submitted."""


class Refused(RuntimeError):
    """WeChat refused a request (e.g. a download already in progress); retrying later may work."""


class Unsupported(RuntimeError):
    """This transport cannot do that (e.g. send stickers)."""


def kind(cfg) -> str:
    """The configured transport: `[wechat] transport`."""
    k = ((cfg or {}).get("wechat") or {}).get("transport") or DEFAULT_KIND
    if k not in KINDS:
        raise ValueError(f"[wechat] transport 必须是 {' / '.join(KINDS)}，而不是 {k!r}")
    return k


def chat_modes(contacts, cfg) -> dict[str, str]:
    """Reply mode per watched chat: always / only when this account is @-mentioned / never (record only)."""
    mode = {u: "never" for u in contacts.resolve(cfg.get("listen") or [])}
    mode.update({u: "mention" for u in contacts.resolve(cfg.get("mention") or [])})
    mode.update({u: "always" for u in contacts.resolve(cfg.get("chats") or [])})
    return mode


def resolve_names(by_user: dict[str, dict], wanted, fields=("remark", "nick", "alias")) -> set[str]:
    """Usernames whose username or one of `fields` equals an entry of `wanted`; an unknown entry is used as a
    username (and logged)."""
    out = set()
    for w in wanted:
        hits = [u for u, c in by_user.items() if w == u or any(w == c.get(f) for f in fields)]
        if not hits:
            log(f"warning: chat '{w}' not found in contacts; using it as a username")
            hits = [w]
        out.update(hits)
    return out


def member_label(name: str, group_nick: str = "") -> str:
    """How a group member is shown: `原名（群昵称）`, or just `原名` without a 群昵称 (or one equal to it). 原名
    (remark or own WeChat nickname) stays the same while 群昵称 keep changing, so a chat's `members` (群成员说明)
    can name people by it."""
    name, nick = (name or "").strip(), (group_nick or "").strip()
    if not name or nick == name:
        return nick or name
    return f"{name}（{nick}）" if nick else name


def split_member_label(label: str) -> tuple[str, ...]:
    """member_label's 原名 and 群昵称, or just the name."""
    m = re.fullmatch(r"(.+?)（(.+)）", label)
    return m.groups() if m else (label,)


class BaseContacts:
    """Shared contact-book lookup and 5-minute TTL cache; subclasses implement `_load() -> dict`."""

    def __init__(self):
        self.by_user: dict[str, dict] = {}
        self.loaded = 0.0

    def _load(self) -> dict[str, dict]:
        raise NotImplementedError

    def reload(self, force=False):
        if not force and time.time() - self.loaded < 300:
            return
        self.by_user = self._load()
        self.loaded = time.time()

    def name(self, user):
        c = self.by_user.get(user)
        return (c and (c["remark"] or c["nick"] or c["alias"])) or user

    def members(self, room: str) -> list[str]:
        """The IDs of a group's members but this account; [] when they can't be had."""
        return []

    def member_aliases(self, room: str, user: str) -> tuple[str, ...]:
        """Known display names for `user` in `room` (remark, nickname, alias), excluding bare user id."""
        if not user:
            return ()
        c = self.by_user.get(user) or {}
        out: list[str] = []
        for val in (c.get("remark"), c.get("nick"), c.get("alias")):
            s = (val or "").strip()
            if s and s != user and s not in out:
                out.append(s)
        return tuple(out)

    def resolve(self, wanted):
        return resolve_names(self.by_user, wanted)


class Watch:
    """The watched chats and their reply modes, from `chats` / `mention` / `listen`. A transport sets
    `self.contacts` first, then calls `_init_watch(cfg)`; `_on_added(chat)` runs for chats a reload adds."""

    def _init_watch(self, cfg):
        self._watch_lock = threading.RLock()
        self.cfg = cfg
        self.mode, self.targets = self._compute_targets(cfg)
        if not self.targets:  # a new install, just signed in: the first chat is added in the panel, by a reload
            log("watching no chats yet: add one in the panel (http://127.0.0.1:8766/agent)")
            return
        log("watching:", ", ".join(f"{self.contacts.name(u)} ({u}) [{self.mode[u]}]" for u in sorted(self.targets)))

    def _compute_targets(self, cfg) -> tuple[dict[str, str], set[str]]:
        mode = chat_modes(self.contacts, cfg)
        return mode, set(mode)

    def _on_added(self, chat):
        pass

    def reload_config(self, cfg, *, refresh_contacts: bool = True) -> dict:
        """Apply updated config live: refreshes watched chats/modes without restarting."""
        lock = getattr(self, "_watch_lock", None)
        if lock is None:
            lock = self._watch_lock = threading.RLock()
        with lock:
            wanted = [w for k in ("chats", "mention", "listen") for w in (cfg.get(k) or [])]
            if refresh_contacts and any(w not in self.contacts.by_user for w in wanted):
                try:
                    self.contacts.reload(force=True)
                except Exception as e:
                    log(f"contacts reload failed during config reload: {e}")
            new_mode, new_targets = self._compute_targets(cfg)
            added, removed = new_targets - self.targets, self.targets - new_targets
            changed_mode = {u for u in new_targets & self.targets if new_mode[u] != self.mode[u]}
            for u in added:
                self._on_added(u)
            self.cfg, self.mode, self.targets = cfg, new_mode, new_targets
            if not new_targets:
                log("warning: config reload left chats / mention / listen empty; watching no chats")
            elif added or removed or changed_mode:
                log("watching updated:", ", ".join(
                    f"{self.contacts.name(u)} ({u}) [{new_mode[u]}]" for u in sorted(new_targets)))
            return {"added": sorted(added), "removed": sorted(removed), "changed_mode": sorted(changed_mode)}

    def my_names(self):
        """What group members see as this account: its nickname plus `[group] names`."""
        nick = (self.contacts.by_user.get(self.me) or {}).get("nick")
        return {n for n in [nick, *self.cfg.get("group", {}).get("names", [])] if n}

    def is_fresh_on(self, chat: str, created_at: float, *, is_self: bool = False) -> bool:
        """Worth fetching full media / stickers: a 开启 chat, someone else's message, not old backlog."""
        return (not is_self and self.store.is_on(chat, self.mode.get(chat))
                and time.time() - created_at <= float(self.cfg.get("reply", {}).get("max_age_seconds", 600)))


def ensure_media_dir() -> str:
    d = os.path.join(DATA, "media")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def voice_wav_path(chat: str, local_id) -> str:
    """Per-chat WAV path under data/media/ so two chats with the same local_id never collide."""
    return os.path.join(ensure_media_dir(), f"{local_id}_{hashlib.md5(chat.encode()).hexdigest()[:8]}_voice.wav")


def silk_to_wav(data: bytes, out: str) -> None:
    """WeChat SILK v3 (optional leading 0x02 + `#!SILK_V3`) -> 24 kHz mono WAV."""
    import pilk

    base = out[:-4]
    try:
        with open(base + ".silk", "wb") as f:
            f.write(data[1:] if data[:1] == b"\x02" else data)
        pilk.decode(base + ".silk", base + ".pcm", pcm_rate=24000)
        with open(base + ".pcm", "rb") as f:
            pcm = f.read()
        with wave.open(out, "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(24000), w.writeframes(pcm)
    finally:
        for ext in (".silk", ".pcm"):
            try:
                os.remove(base + ext)
            except FileNotFoundError:
                pass


def save_chat_image(img: bytes, stem: str, origin: str) -> dict:
    """Convert WXGF to JPEG if needed, write atomically under data/media/, and return the event image fields."""
    conv, kind = normalize_image(img)
    if conv:
        img = conv
    else:
        kind = image_kind(img)
    kind = kind or "bin"
    out = os.path.join(ensure_media_dir(), f"{stem}.{kind}")
    atomic_write(out, img)
    return {"image_path": out, "image_is_thumbnail": origin == "thumbnail", "image_origin": origin,
            "image_format": kind}


def format_quoted_finder(who: str, desc: str) -> str:
    """Quoted 视频号 card line shared by local and agent-wechat."""
    who, desc = (who or "").strip(), " ".join((desc or "").split())
    body = f"{who}：{desc}" if (who and desc) else (desc or who)
    return f"[视频号] {body}" if body else "[视频号]"


def build_with_retry(label: str, fn):
    """Run an event builder up to `BUILD_ATTEMPTS` times (sleeping 1s on transient failure); None if exhausted."""
    for attempt in range(BUILD_ATTEMPTS):
        try:
            return fn()
        except Exception as e:
            log(f"{label} build failed ({attempt + 1}/{BUILD_ATTEMPTS}): {e!r}")
            if attempt + 1 < BUILD_ATTEMPTS:
                time.sleep(1.0)
    return None


def deliver_event(ev: dict, on_message, store, *, written_at: float | None = None):
    """Stamp latency metrics, keep `ev` in bot.db (`_event`: its row in events), and dispatch it to the pipeline."""
    now = time.time()
    ev["latency_ms"] = int((now - ev["time"]) * 1000)
    ev["pipeline_ms"] = int((now - written_at) * 1000) if written_at is not None else None
    try:
        ev["_event"] = store.event_add(ev)
    except Exception as e:  # it is answered all the same; only the chat view misses it
        log(f"[{ev['chat']}] message {ev.get('local_id')} not kept for the chat view: {type(e).__name__}: {e}")
    on_message(ev)


# WeChat's own service accounts: never a chat a person would add
SERVICE_USERS = frozenset({
    "filehelper", "fmessage", "medianote", "weixin", "floatbottle", "qmessage", "qqmail", "tmessage", "newsapp",
    "notifymessage", "notification_messages", "brandsessionholder", "brandservicesessionholder", "mphelper",
    "qqsafe", "voipmsg", "voicevoipmsg", "masssendapp", "feedsapp", "lbsapp", "shakeapp", "facebookapp",
    "qqfriend", "blogapp", "linkedinplugin", "officialaccounts", "opencustomerservicemsg", "exmail_tool",
    "pc_share", "cardpackage", "appbrandcustomerservicemsg", "appbrand_notify_message", "downloaderapp",
    "conversationboxservice", "service_notification", "@placeholder_foldgroup",
})


def is_pickable_chat(cid: str) -> bool:
    """A chat a person could add in the panel: not a WeChat service account or an official account (gh_…)."""
    return bool(cid) and cid not in SERVICE_USERS and not cid.startswith(("gh_", "@"))


def chat_directory_rows(recent, rest, me: str = "") -> list[dict]:
    """The account's chats, `{"chat", "name", "is_group", "at"}`: `recent` `(id, name, ts_or_none)` rows in their
    order (newest conversation first), then `rest` `(id, name)` (the other friends and groups) by name. Each chat
    once; service accounts and the account itself left out."""
    out, seen = [], {me}
    for cid, name, ts in recent:
        if cid not in seen and is_pickable_chat(cid):
            seen.add(cid)
            out.append({"chat": cid, "name": name or cid, "is_group": is_group_chat(cid), "at": ts})
    later = []
    for cid, name in rest:
        if cid not in seen and is_pickable_chat(cid):
            seen.add(cid)
            later.append({"chat": cid, "name": name or cid, "is_group": is_group_chat(cid), "at": None})
    return out + sorted(later, key=lambda r: (not r["is_group"], r["name"].casefold()))


def print_chat_list(rows: list[dict], query: str | None = None):
    """Print `chat_directory_rows` for `monitor.py chats`."""
    for r in rows:
        cid, name, ts = r["chat"], r["name"], r["at"]
        if query and query not in name and query not in cid:
            continue
        when = datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else ""
        print(f"{when:12} {name}  [{cid}]")


def _check_transport(val, label):
    if val is not None and val not in KINDS:
        raise ValueError(f"{label} 必须是 {' / '.join(KINDS)}")


def _check_daemon_url(val, label):
    if not isinstance(val, str):
        raise ValueError(f"{label} 必须是字符串")
    if val:
        validate_agent_wechat_url(val)


schema.register(schema.Section("wechat", (
    schema.Field("transport", check=_check_transport), schema.Field("agent_wechat_url", check=_check_daemon_url),
    schema.Field("agent_wechat_account", "str"))))
schema.register(schema.Section("media", (
    schema.Field("fetch_full", "bool"), schema.Field("fetch_timeout_seconds", "num", lo=1),
    schema.Field("image_wait_seconds", "num", lo=0), schema.Field("record_max_images", "num", lo=0))))
