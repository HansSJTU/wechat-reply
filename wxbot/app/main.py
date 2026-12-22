"""Command line: run the bot, sign in, list chats, or send one text by hand."""
import argparse
import errno
import json
import os
import select
import signal
import sys
import threading
import time

from ai import usage

from .. import __version__
from ..core.config import MOVED, load_config, local_config_path, validate_config
from ..core.log import log
from ..core.paths import DATA, PACKAGED, ROOT, SETUP_CMD
from ..features import deep_analysis
from ..infra import runtime
from ..readers import sites
from . import bootstrap


def _last_self_sender() -> str:
    """Most recent non-empty sender of an `is_self` message in data/messages.jsonl, or ''."""
    path = os.path.join(DATA, "messages.jsonl")
    if not os.path.isfile(path):
        return ""
    last = ""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if isinstance(m, dict) and m.get("is_self") and m.get("sender"):
                    last = str(m["sender"])
    except OSError:
        return ""
    return last


def _bind_bot_account(store, wechat, kind: str):
    """Ensure data/bot.db belongs to `wechat.me`, guarding against attaching an existing DB to the wrong account."""
    bound = store.get_state("bot_account")
    if bound and wechat.me and bound != wechat.me:
        wechat.close()
        store.checkpoint()
        raise SystemExit(
            f"bot.db belongs to WeChat account {bound!r}, not {wechat.me!r} (transport={kind}). "
            f"Sign in to {bound!r} (or set [wechat] agent_wechat_account), or back up/reset data/bot.db before switching accounts.")
    if wechat.me and not bound:
        if store.has_messages():
            prev_self = _last_self_sender()
            if (prev_self and prev_self != wechat.me) or store.has_chat(wechat.me):
                wechat.close()
                store.checkpoint()
                raise SystemExit(
                    f"Existing data/bot.db appears to belong to a different WeChat account "
                    f"({prev_self or 'peer chat collision'}), not {wechat.me!r}. "
                    "Sign in with the original bot account, or back up/reset data/bot.db before switching accounts.")
            log(f"binding existing bot.db to WeChat account {wechat.me!r}")
        store.set_state("bot_account", wechat.me)


def _is_chat_on(store, transport, chat):
    mode = transport.mode  # one snapshot: a config reload replaces it
    return chat in mode and store.is_on(chat, mode[chat])


def _file_sig(path: str):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except FileNotFoundError:
        return None


def _file_mtime(path: str) -> float | None:
    try:
        return os.path.getmtime(path)
    except FileNotFoundError:
        return None


def _unconverted(cfg: dict) -> list[str]:
    """The settings of `cfg` scripts/convert_config_tables.py has yet to move. Nothing reads them, so what they
    switched off would come on."""
    tbl = lambda k: t if isinstance(t := cfg.get(k), dict) else {}
    return [f"links.{k}" for k in sites.flat_keys(tbl("links"))] + [
        f"channels.{k}" for k in tbl("channels") if ("channels", k) not in MOVED]


class ConfigReloader:
    """Applies edits of config.toml / config.local.toml to the running bot. kqueue watches both files and their
    directory (the /agent page replaces the file atomically), so like the message source nothing polls."""

    def __init__(self, base_path: str, store, on_reload):
        self.base_path = os.path.abspath(base_path)
        self.local_path = local_config_path(self.base_path)
        self.store = store
        self.on_reload = on_reload
        self._last_fp = self._fingerprint()
        self._stop = threading.Event()
        self._wake_r, self._wake_w = os.pipe() if hasattr(select, "kqueue") else (None, None)  # stop() writes here to end the blocking wait

    def _fingerprint(self):
        return _file_sig(self.base_path), _file_sig(self.local_path)

    def record_status(self, *, ok: bool, error: str = ""):
        """For the /agent page: which config the bot runs (by the files' mtimes) and whether the last load worked."""
        from ..core.store import CONFIG_APPLIED_KEY
        self.store.set_state(CONFIG_APPLIED_KEY, {
            "applied_at": time.time(), "local_mtime": _file_mtime(self.local_path),
            "base_mtime": _file_mtime(self.base_path), "pid": os.getpid(), "ok": ok, "error": error})

    def wait_until_converted(self, cfg: dict) -> dict:
        """`cfg`, once it holds no setting in the old layout: the bot starts with what the owner switched off still
        off, or not at all. Meanwhile the log and the panel say what to run; the process stays up for that (the
        panel shows no message of a stopped bot's), and goes on by itself when the file is converted."""
        said = ""
        while left := _unconverted(cfg):
            why = (f"这些设置还是旧写法，现在启动会当它们没写（关掉的功能可能又打开）：{'、'.join(left)}。机器人在等你转换："
                   f"{f'运行 {SETUP_CMD}' if PACKAGED else '在项目目录运行 uv run scripts/convert_config_tables.py'}，之后它会自己启动")
            if why != said:
                log(f"not starting yet: {why}")
                said = why
            self.record_status(ok=False, error=why)
            while (fp := self._fingerprint()) == self._last_fp:
                time.sleep(1)
            self._last_fp = fp
            try:
                cfg = load_config(self.base_path)
            except (ValueError, OSError) as e:  # being edited: look again when it changes
                log(f"config not readable ({type(e).__name__}: {e}); still waiting")
        return cfg

    def record_start(self, cfg: dict) -> bool:
        """The config the bot starts with, checked as every later edit is: a setting it rejects shows in the log and
        the panel's header instead of passing silently. The bot still starts; fixing the file clears it."""
        try:
            validate_config(cfg)
        except Exception as e:
            log(f"config has errors, running with it as read: {type(e).__name__}: {e}")
            self.record_status(ok=False, error=f"{type(e).__name__}: {e}")
            return False
        self.record_status(ok=True)
        return True

    def check_once(self) -> bool:
        """Reload if either file changed since the last look. True when a new config was applied."""
        fp = self._fingerprint()
        if fp == self._last_fp:
            return False
        self._last_fp = fp
        try:
            new_cfg = load_config(self.base_path)
            validate_config(new_cfg)
            self.on_reload(new_cfg)
        except Exception as e:
            log(f"config reload failed ({type(e).__name__}: {e}); keeping the previous config")
            self.record_status(ok=False, error=f"{type(e).__name__}: {e}")
            return False
        self.record_status(ok=True)
        return True

    def start(self):
        threading.Thread(target=self._watch, name="config-reloader", daemon=True).start()

    def stop(self):
        if not self._stop.is_set():
            self._stop.set()
            if self._wake_w is not None:
                os.write(self._wake_w, b"x")

    def _watch(self):
        if self._wake_r is None:
            while not self._stop.wait(1):
                self.check_once()
            return
        kq = select.kqueue()
        kq.control([select.kevent(self._wake_r, select.KQ_FILTER_READ, select.KQ_EV_ADD)], 0)
        watched = {}  # path -> (fd, inode)

        def arm():  # (re)open each path; an atomic replace gives the file a new inode
            for p in (os.path.dirname(self.local_path), self.base_path, self.local_path):
                try:
                    ino = os.stat(p).st_ino
                except FileNotFoundError:  # deleted: watch it again once it is back (its inode may be reused)
                    if p in watched:
                        os.close(watched.pop(p)[0])
                    continue
                if p in watched:
                    if watched[p][1] == ino:
                        continue
                    os.close(watched[p][0])
                fd = os.open(p, getattr(os, "O_EVTONLY", 0x8000))
                kq.control([select.kevent(fd, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                                          select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_DELETE
                                          | select.KQ_NOTE_RENAME)], 0)
                watched[p] = (fd, ino)

        arm()
        self.check_once()  # an edit between __init__ and arm() raised no event
        while not self._stop.is_set():
            kq.control(None, 8, None)
            time.sleep(0.05)  # an editor's save can be several writes
            kq.control(None, 64, 0)
            if self._stop.is_set():
                break
            arm()
            try:
                self.check_once()
            except Exception as e:  # e.g. bot.db busy: the next edit tries again
                log(f"config reloader: {type(e).__name__}: {e}")
        for fd, _ in watched.values():
            os.close(fd)
        kq.close()
        os.close(self._wake_r)
        os.close(self._wake_w)


_MONITOR_LOCK_FD: int | None = None


def _acquire_monitor_lock(data_dir: str, *, timeout: float = 1.5, interval: float = 0.05) -> int:
    """Acquire an exclusive non-blocking flock on `<data_dir>/monitor.lock` (Linux single-instance & liveness)."""
    import fcntl

    lock_path = os.path.join(data_dir, "monitor.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lock_path, 0o600)
    except OSError:
        pass
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except (BlockingIOError, OSError) as e:
            if not isinstance(e, BlockingIOError) and e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                os.close(fd)
                raise
            if time.monotonic() >= deadline:
                os.close(fd)
                raise SystemExit("已有另一个机器人进程正在运行（monitor.lock 已被占用）") from None
            time.sleep(interval)


def _release_monitor_lock(fd: int | None) -> None:
    global _MONITOR_LOCK_FD
    if fd is None:
        return
    if _MONITOR_LOCK_FD == fd:
        _MONITOR_LOCK_FD = None
    try:
        os.close(fd)
    except OSError:
        pass


def run(cfg, dry_run, config_path: str = os.path.join(ROOT, "config.toml")):
    global _MONITOR_LOCK_FD
    from .. import transport as transport_mod
    from ..core.config import resolve_chat_profiles
    from ..core.store import PROFILE_IDS_KEY, SENDER_STATUS_KEY, Store
    from ..features import files
    from ..features.memory import MemoryManager
    from ..readers import bili
    from . import housekeeping
    from .pipeline import Pipeline
    from .scheduler import ProactiveScheduler

    os.makedirs(DATA, mode=0o700, exist_ok=True)
    os.chmod(DATA, 0o700)
    lock_fd = _acquire_monitor_lock(DATA) if sys.platform == "linux" else None
    if lock_fd is not None:
        _MONITOR_LOCK_FD = lock_fd
    try:
        store = Store(os.path.join(DATA, "bot.db"))
        reloader = ConfigReloader(config_path, store, lambda new_cfg: _apply_reload(new_cfg))
        cfg = reloader.wait_until_converted(cfg)
        # the panel tells a running bot by this pid: record it before the transport, which may wait for a login
        reloader.record_start(cfg)
        live_cfg = [cfg]
        usage.set_sink(store.record_usage)  # a dry run still calls the models
        runtime.set_store(store)  # last read per 系统插件, for the /agent panel
        # rotate data/monitor.log, expire old data/media, keep the bot's Bilibili login fresh (a dry run reads links too)
        wake = housekeeping.start(lambda: live_cfg[0], on_tick=lambda: bili.maybe_refresh_cookie(store, live_cfg[0]))
        bili.set_refresh_hook(store, wake)
        kind = transport_mod.kind(cfg)
        pipeline = memory = scheduler = None
        reload_lock = threading.Lock()
        wechat = transport_mod.create(
            cfg, store, dry_run=dry_run,
            on_ready=lambda first, at: pipeline and pipeline.on_ready(first, at),
            on_status=lambda s: store.set_state(SENDER_STATUS_KEY, {"status": s, "transport": kind, "at": time.time(),
                                                                    "pid": os.getpid()}),
            on_contacts_reload=lambda: _on_contacts_reload())
        _bind_bot_account(store, wechat, kind)
        files.set_fetcher(wechat.fetch_file)
        pipeline = Pipeline(cfg, store, wechat, dry_run=dry_run)

        def _resolve_and_record(cur_cfg):
            profile_ids: dict[str, list[str]] = {}
            profs = resolve_chat_profiles(cur_cfg, contacts=wechat.contacts, key_map=profile_ids)
            store.set_state(PROFILE_IDS_KEY, profile_ids)
            store.set_state("chat_names", {c: wechat.contacts.name(c) for c in set(profs) | wechat.targets})
            unwatched = [c for c in profs if c not in wechat.targets]
            if unwatched:  # never read: memory and reminders would silently do nothing
                log("warning: [chat_profiles] lists chats that are not in chats / mention / listen, so they are not "
                    "watched and get no memory or reminders: "
                    + ", ".join(f"{wechat.contacts.name(c)} ({c})" for c in unwatched))
            return profs

        profiles = _resolve_and_record(cfg)
        is_chat_on = lambda c: _is_chat_on(store, wechat, c)
        memory = MemoryManager(cfg, store, profiles=profiles, is_chat_on=is_chat_on)
        pipeline.profiles = profiles
        pipeline.memory = memory
        scheduler = ProactiveScheduler(cfg, store, memory, pipeline.deliver_proactive,
                                       profiles=profiles, is_chat_on=is_chat_on, dry_run=dry_run,
                                       shadow=bool((cfg.get("proactive") or {}).get("dry_run", False)))

        def _on_contacts_reload():
            with reload_lock:
                if not (pipeline and memory and scheduler):
                    return
                cur_cfg = live_cfg[0]
                wechat.reload_config(cur_cfg, refresh_contacts=False)
                new_profiles = _resolve_and_record(cur_cfg)
                memory.reload_config(cur_cfg, new_profiles)
                pipeline.reload_config(cur_cfg, new_profiles)
                scheduler.reload_config(cur_cfg, new_profiles)
                if new_profiles:
                    scheduler.start()
                log(f"contacts synced ({len(wechat.targets)} watched chat(s), {len(new_profiles)} profile(s))")

        def _apply_reload(new_cfg):
            with reload_lock:
                if (new_cfg.get("wechat") or {}) != (live_cfg[0].get("wechat") or {}):
                    log(f"[wechat] changed: it applies after a restart (still on {kind!r} with the old settings)")
                live_cfg[0] = new_cfg
                wechat.reload_config(new_cfg)
                new_profiles = _resolve_and_record(new_cfg)
                memory.reload_config(new_cfg, new_profiles)
                pipeline.reload_config(new_cfg, new_profiles)
                scheduler.reload_config(new_cfg, new_profiles)
                if new_profiles:
                    scheduler.start()
                log(f"config reloaded ({len(wechat.targets)} watched chat(s), {len(new_profiles)} profile(s))")

        reloader.start()

        def stop(*_):  # launchd and the launcher may both deliver SIGTERM; act on the first only
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            # Watchdog: before this, a stopped bot outlived its launcher (a leftover thread kept the
            # interpreter alive, and later SIGTERMs were ignored), so every restart left one more
            # copy reading the same chats.
            threading.Thread(target=lambda: (time.sleep(5), os._exit(0)), daemon=True).start()
            sys.exit(0)
        signal.signal(signal.SIGTERM, stop)
        if profiles:
            scheduler.start()
        from ..infra.reply_steps import clear
        clear()  # no reply in flight yet: a 正在回复 left by a bot killed mid-reply goes
        deep_analysis.clear_live()
        if hasattr(wechat, "start_background"):
            wechat.start_background(lambda: live_cfg[0], is_chat_on)
        log(f"bot running on {kind}" + (" (dry run: replies are logged, not sent)" if dry_run else ""))
        code = 0
        try:
            pipeline.resume()  # before anything new comes in
            wechat.run(pipeline.on_message)
        except SystemExit as e:  # stop() on SIGTERM exits 0; a message means a startup problem
            if isinstance(e.code, str):
                log(f"bot stopped: {e.code}")
            code = e.code if isinstance(e.code, int) else (1 if e.code else 0)
        except BaseException as e:  # a crash must not look like a clean stop to launchd
            import traceback
            log(f"bot crashed: {type(e).__name__}: {e}\n{traceback.format_exc()}")
            code = 1
        finally:
            reloader.stop()
            scheduler.stop()
            pipeline.close()  # before the transport: a reply that fails because of the stop is one to write again
            wechat.close()
            store.checkpoint()
            log("bot stopped")
            os._exit(code)  # don't wait for non-daemon threads (Frida, workers): they kept the process alive
    except BaseException:
        _release_monitor_lock(lock_fd)
        raise


def send(cfg, to, text, wait):
    from .. import transport
    transport.for_cli(cfg).send_text(to, text, wait)


def login(cfg, force_qr):
    from .. import transport
    transport.for_cli(cfg).login(force_qr=force_qr)


def transport_cmd(cfg):
    """Print the configured transport, and for agent-wechat its daemon URL (scripts/setup.sh reads this)."""
    from .. import transport
    kind = transport.kind(cfg)
    if kind != "agent-wechat":
        return print(kind)
    from ..transport.agent_wechat import settings
    print(kind, settings(cfg)["url"])


def _bind_cli_account(store, cli, kind: str):
    """Apply the same bot.db account binding guard as `run()` before sticker CLI commands read/write bot.db."""
    from types import SimpleNamespace
    me = cli.account_username() if hasattr(cli, "account_username") else ""
    _bind_bot_account(store, SimpleNamespace(me=me, close=lambda: None), kind)


def send_emoji_cmd(cfg, to, md5):
    from .. import transport
    from ..core.store import Store

    cli = transport.for_cli(cfg)
    store = Store(os.path.join(DATA, "bot.db"))
    try:
        _bind_cli_account(store, cli, transport.kind(cfg))
        hits = [x for x in store.list_stickers(limit=1_000_000) if md5 and x["md5"].startswith(md5.lower())]
    finally:
        store.db.close()
    if len(hits) != 1:
        raise SystemExit(f"{len(hits)} catalog stickers match {md5!r}: run sync-emoji, or give more of the MD5")
    cli.send_emoji(to, hits[0])


def sync_emoji_cmd(cfg, tag_limit, no_vision):
    from .. import transport
    from ..core.store import Store

    os.makedirs(DATA, mode=0o700, exist_ok=True)
    cli = transport.for_cli(cfg)
    store = Store(os.path.join(DATA, "bot.db"))
    usage.set_sink(store.record_usage)
    try:
        _bind_cli_account(store, cli, transport.kind(cfg))
        cli.sync_emoji(store, cfg, tag_limit, no_vision)
        ready = store.list_stickers(sendable_only=True, ready_only=True, limit=1_000_000)
        print(f"ready to send: {len(ready)}")
        for x in ready[:30]:
            tags = f" [{x['tags']}]" if x["tags"] else ""
            print(f"  {x['md5'][:8]} ({x['source']:12s}, {x['file_len']:7d}B): {x['summary'] or x['official_desc']}{tags}")
    finally:
        store.db.close()


def main():
    ap = argparse.ArgumentParser()  # named after the command: monitor.py, or wechat-reply (wechat_reply.py)
    ap.add_argument("--version", action="version", version=f"wechat-reply {__version__}")
    ap.add_argument("--config", default=os.path.join(ROOT, "config.toml"))
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="run the bot (default)")
    r.add_argument("--dry-run", action="store_true", help="log replies instead of sending them")
    lg = sub.add_parser("login", help="sign the bot account in (agent-wechat: scan a QR code)")
    lg.add_argument("--qr", action="store_true", help="skip the saved sign-in and always show a QR code")
    sub.add_parser("transport", help="print the configured transport (and the agent-wechat daemon URL)")
    c = sub.add_parser("chats", help="list chats")
    c.add_argument("query", nargs="?")
    s = sub.add_parser("send", help="send one text (local: waits for a manual send as seed)")
    s.add_argument("--to", required=True, help="exact username, e.g. wxid_xxxxxxxx")
    s.add_argument("--text", required=True)
    s.add_argument("--wait", type=int, default=300)
    se = sub.add_parser("send-emoji", help="send one sticker (type 47) from the bot.db catalog")
    se.add_argument("--to", required=True, help="exact username, e.g. wxid_xxxxxxxx or filehelper")
    se.add_argument("--md5", required=True, help="MD5 (or a unique prefix) of a sticker in the bot.db catalog")
    sy = sub.add_parser("sync-emoji", help="sync favorite & store stickers into bot.db and vision-tag them")
    sy.add_argument("--tag-limit", type=int, default=30, help="max untagged stickers to send to vision LLM")
    sy.add_argument("--no-vision", action="store_true", help="import metadata only without vision LLM calls")
    a = ap.parse_args()
    bootstrap.load_all()
    cfg = load_config(a.config)
    if a.cmd == "chats":
        from .. import transport
        return transport.for_cli(cfg).list_chats(a.query)
    if a.cmd == "login":
        return login(cfg, a.qr)
    if a.cmd == "transport":
        return transport_cmd(cfg)
    if a.cmd == "send":
        return send(cfg, a.to, a.text, a.wait)
    if a.cmd == "send-emoji":
        return send_emoji_cmd(cfg, a.to, a.md5)
    if a.cmd == "sync-emoji":
        return sync_emoji_cmd(cfg, a.tag_limit, a.no_vision)
    run(cfg, getattr(a, "dry_run", False), config_path=a.config)
