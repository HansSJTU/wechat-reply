"""L1: what background work shares: the steps a message's reading shows in the chat view, a single-flight
cache, size caps, media file paths and atomic writes, live progress files, and each source's read health."""
import contextlib
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from collections import OrderedDict

from ..core.log import log
from ..core.paths import DATA
from . import textutil


class Gone(RuntimeError):
    """The page says the post does not exist or was deleted: no fallback request will find it either."""


class Skipped(RuntimeError):
    """A video left alone on purpose (over a size or length cap): a skipped step in the chat view's chain,
    not a failure of the source."""


class TooBig(Skipped):
    """A download over its size cap; `size` is 0 when that only showed while downloading."""

    def __init__(self, size: int, cap: int):
        super().__init__(f"{textutil.format_size(size)}，超过下载上限 {textutil.format_size(cap)}" if size else f"超过下载上限 {textutil.format_size(cap)}")


class TooLong(Skipped):
    """A video over its duration cap."""

    def __init__(self, duration: int, cap: int):
        super().__init__(f"视频 {duration} 秒，超过时长上限 {cap} 秒")


def check_size(size: int, cap: int) -> None:
    if cap > 0 and size > cap:
        raise TooBig(size, cap)


def check_length_header(headers, cap: int) -> None:
    """TooBig before a download starts when its Content-Length says so; a missing, repeated ("123, 123") or
    odd header is left to the streaming check."""
    if (cl := (headers.get("content-length") or "").strip()).isdigit():
        check_size(int(cl), cap)


# ---- the steps of a message's background reading -----------------------------------
class Steps:
    """The chain of steps the /agent chat view shows under a message: start(name) begins a step (the running
    one ends as done), rename(name) relabels the running one, note(text) says more about it (shown on hover),
    skip(why[, name]) / fail(why) end the running step (or a new `name` step at once) as
    skipped / failed, finish(note, failed) ends the whole thing. Each change hands the full picture,
    {state: running|done|failed, at, note, steps: [{name, start, end, state: run|ok|skip|bad, note}]},
    to `save`."""

    def __init__(self, save, clock=time.time):
        self._save, self._clock, self.steps = save, clock, []

    def _close(self, now, state, why=""):
        if self.steps and self.steps[-1]["state"] == "run":
            self.steps[-1].update(state=state, end=now, **({"note": why[:200]} if why else {}))

    def _open(self, now, name):
        self._close(now, "ok")
        self.steps.append({"name": name, "start": now, "state": "run"})

    def _emit(self, now, state="running", note=""):
        out = {"state": state, "at": now, "note": note[:240], "steps": [dict(s) for s in self.steps]}
        self._save({k: v for k, v in out.items() if v})

    def _time(self):
        return round(self._clock(), 1)

    def start(self, name):
        now = self._time()
        self._open(now, name)
        self._emit(now)

    def rename(self, name):
        """Relabel the running step (e.g. once a read knows how many answers it got)."""
        if self.steps and self.steps[-1]["state"] == "run" and self.steps[-1]["name"] != name:
            self.steps[-1]["name"] = name
            self._emit(self._time())

    def note(self, text):
        """A note on the running step (sizes, the model), kept when it ends as done; skip / fail replace it."""
        if self.steps and self.steps[-1]["state"] == "run" and text and self.steps[-1].get("note") != text[:200]:
            self.steps[-1]["note"] = text[:200]
            self._emit(self._time())

    def skip(self, why, name=None):
        now = self._time()
        if name:  # a step skipped at once: one save, no "running" moment in between
            self._open(now, name)
        self._close(now, "skip", why)
        self._emit(now)

    def fail(self, why):
        now = self._time()
        self._close(now, "bad", why)
        self._emit(now)

    def finish(self, note="", failed=False):
        now = self._time()
        self._close(now, "bad" if failed else "ok")
        self._emit(now, "failed" if failed else "done", note)


class SharedSteps:
    """The one chain of a message that has several things read at the same time (a forwarded record's link and its
    pictures): each reader has Steps of its own from `steps()`, and `save` gets them put together. It runs until the
    last is done, and has failed only if all of them did."""

    def __init__(self, save):
        self._save, self._parts, self._lock = save, [], threading.Lock()

    def steps(self) -> Steps:
        part = {}  # stays empty, and out of the chain, for a reader that finds nothing to do
        with self._lock:
            self._parts.append(part)
        return Steps(lambda progress: self._put(part, progress))

    def _put(self, part, progress):
        with self._lock:
            part.clear()
            part.update(progress)
            parts = [p for p in self._parts if p]
            states = {p["state"] for p in parts}
            out = {"state": "running" if "running" in states else "failed" if states == {"failed"} else "done",
                   "at": max(p["at"] for p in parts), "note": "；".join(p["note"] for p in parts if p.get("note"))[:240],
                   "steps": sorted((s for p in parts for s in p.get("steps") or ()), key=lambda s: s["start"])}
            self._save({k: v for k, v in out.items() if v})


class _NoSteps(Steps):
    """Steps nobody watches (read_link, tests): every call is a no-op."""

    def __init__(self):
        super().__init__(lambda _: None)

    def start(self, name): pass
    def rename(self, name): pass
    def note(self, text): pass
    def skip(self, why, name=None): pass
    def fail(self, why): pass
    def finish(self, note="", failed=False): pass


NO_STEPS = _NoSteps()


def is_mp4(data: bytes) -> bool:
    return len(data) >= 16 and data[4:8] == b"ftyp"


# ---- in-memory single-flight cache --------------------------------------------
class Cache:
    """LRU of (time, value) by key, where one worker computes a key at a time and the others wait for it."""

    def __init__(self, size: int = 64):
        self.size = size
        self.lock = threading.Lock()
        self.data: "OrderedDict[str, tuple[float, object]]" = OrderedDict()
        self.inflight: dict[str, threading.Event] = {}

    def clear(self):
        with self.lock:
            self.data.clear()
            self.inflight.clear()

    def _fresh(self, key, ttl):
        hit = self.data.get(key)
        if hit is None or time.time() - hit[0] >= ttl:
            return None
        self.data.move_to_end(key)
        return hit[1]

    def get(self, key, ttl):
        with self.lock:
            return self._fresh(key, ttl)

    def drop(self, key) -> None:
        with self.lock:
            self.data.pop(key, None)

    def busy(self, key) -> bool:
        with self.lock:
            return key in self.inflight

    def claim(self, key, ttl, wait, take_over=False):
        """(None, value) for a fresh entry; (event, None) when the caller is to compute it and then finish();
        (None, None) when another worker is still on it after `wait` seconds, unless `take_over`."""
        waited = False
        while True:
            with self.lock:
                if (value := self._fresh(key, ttl)) is not None:
                    return None, value
                ev = self.inflight.get(key)
                if ev is None or (waited and take_over):
                    mine = self.inflight[key] = threading.Event()
                    return mine, None
            if waited:
                return None, None
            ev.wait(wait)
            waited = True

    def finish(self, key, mine, value=None):
        """Store `value` (unless None) and release the claim."""
        with self.lock:
            if value is not None:
                self.data[key] = (time.time(), value)
                while len(self.data) > self.size:
                    self.data.popitem(last=False)
            if self.inflight.get(key) is mine:
                del self.inflight[key]
        mine.set()


# video / image 简介 of 小红书, 抖音, 微博, 知乎, 今日头条, 腾讯新闻, 哔哩哔哩, 视频号 and chat videos: {kind, summary, path}
MEDIA = Cache(128)
# a post's downloaded images (media/images.py), kept a while so a question about it (read_link's `question`) right
# after its 简介 does not download them again, and waits for a download already under way: a few posts only, since
# 18 images in base64 are several MB. "<key>#<how many>" -> [(1-based index, input_image part)]
IMAGES = Cache(4)


def clear_media():
    """Forget every media 简介 and kept image (tests)."""
    MEDIA.clear()
    IMAGES.clear()


# ---- media files ---------------------------------------------------------------
def media_path(chat: str, local_id, kind: str, ident: str) -> str:
    """data/media/<local_id>_<md5(chat)[:8]>_<kind>_<ident>.mp4 (expired by housekeeping video_days)."""
    root = os.path.join(DATA, "media")
    os.makedirs(root, mode=0o700, exist_ok=True)
    return os.path.join(root, media_name(chat, local_id, kind, ident))


def media_name(chat: str, local_id, kind: str, ident: str) -> str:
    """The file name media_path gives (the chat view finds a saved video by it)."""
    safe = "".join(c for c in str(ident or "") if c.isalnum())[:32] or kind
    return f"{local_id or 0}_{hashlib.md5((chat or '').encode()).hexdigest()[:8]}_{kind}_{safe}.mp4"


def atomic_write(path: str, data: bytes) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".tmp_", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


_LIVE_LOCKS: dict[str, threading.Lock] = {}
_LIVE_LOCKS_LOCK = threading.Lock()


def read_live(path: str) -> dict:
    """{key: entry} of a file of things in progress (update_live); {} when there is none yet."""
    try:
        with open(path, encoding="utf-8") as f:
            live = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in live.items() if isinstance(v, dict)} if isinstance(live, dict) else {}


def update_live(path: str, key: str, entry: dict | None, keep: float) -> None:
    """Set (entry, with its own `at`) or drop (None) `key` in the JSON file of things in progress at `path`
    (voices being transcribed, replies being written: the chat view reads it while the bot writes). Entries whose
    `at` is `keep` seconds old go too: ones a stopped bot left behind. The lock spans read, change and write, so
    two chats updating at once both land."""
    with _LIVE_LOCKS_LOCK:
        lock = _LIVE_LOCKS.setdefault(path, threading.Lock())
    with lock:
        live = read_live(path)
        if entry is None and key not in live:
            return
        now = time.time()
        live = {k: v for k, v in live.items() if now - (v.get("at") or 0) < keep and k != key}
        if entry is not None:
            live[key] = entry
        atomic_write(path, json.dumps(live, ensure_ascii=False).encode())


def own_copy(src: str | None, dst: str) -> str | None:
    """A cached MP4 was saved under the message that first shared it: give this message its own file (a hard
    link, so no extra disk; a copy across filesystems). Falls back to the shared path."""
    if not src or not os.path.exists(src):
        return src
    if os.path.abspath(src) == os.path.abspath(dst) or os.path.exists(dst):
        return dst
    try:
        os.link(src, dst)
    except OSError:
        try:
            shutil.copyfile(src, dst)
        except OSError as e:
            log(f"media: could not copy cached video to {os.path.basename(dst)}: {e}")
            return src
    return dst


HEALTH_KEY = "source_health:"   # + id in bot.db watcher_state: {ok_at, error_at, error, url} of the latest reads


# ---- the latest reads (written by the bot) and login checks (run from the panel), shown in the panel ----

_store = None


def set_store(store) -> None:
    global _store
    _store = store


def record(sid: str, error: str = "", url: str = "") -> None:
    """Remember the latest success / failure of a source's reads (`sid`: its id in 系统插件), so the panel shows a
    cookie that stopped working. A failing store is logged, never raised: bookkeeping must not break a read."""
    if _store is None:  # the panel and tests read without the bot's store
        return
    try:
        with _store.transaction():  # two reads finishing at once must not drop each other's word
            cur = _store.get_state(HEALTH_KEY + sid) or {}
            cur.update({"error_at": time.time(), "error": error[:300], "url": url[:200]} if error else {"ok_at": time.time()})
            _store.set_state(HEALTH_KEY + sid, cur)
    except Exception as e:
        log(f"sources: record failed: {type(e).__name__}: {e}")


class tracking(contextlib.ContextDecorator):
    """`with tracking("finder"): ...` or `@tracking("video")`: record a source's work (a 视频号 download, an Ark
    summary) as a success or failure; a video skipped on purpose (over a cap) is neither."""

    def __init__(self, sid: str):
        self.sid = sid

    def __enter__(self):
        return self

    def __exit__(self, kind, e, tb):
        if kind is None:
            record(self.sid)
        elif issubclass(kind, Exception) and not issubclass(kind, Skipped):
            record(self.sid, f"{kind.__name__}: {e}")
        return False


def forget_error(sid: str, store) -> None:
    """Login or key changed: the last read error was about the old one."""
    with store.transaction():
        health = store.get_state(HEALTH_KEY + sid) or {}
        if health.pop("error_at", None) is not None:
            health.pop("error", None)
            health.pop("url", None)
            store.set_state(HEALTH_KEY + sid, health)
