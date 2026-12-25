"""Resident agent-wechat transport: SSE event stream, cursor/410 recovery, retries, echo tracking, and sync."""
import contextlib
import json
import queue
import threading
import time
from urllib.parse import quote

import httpx

from ...core.log import log, log_throttled
from ...core.notify import notice
from ...core.paths import BOT_CMD
from ..base import BUILD_ATTEMPTS, NotReady, Unsupported, Watch, build_with_retry, deliver_event, ensure_media_dir
from . import client as client_mod
from . import media, messages, send, stickers
from .client import (ApiError, Client, Contacts, NoAccountError, TerminalSendError, call_with_auth, epoch, list_chats,
                     pick_account, recover_expired_cursor, unwrap)

SEEN_LIMIT = 200  # recent message IDs kept in bot.db to deduplicate replays across restarts / 410 recovery


def is_account_state_event(ev: dict) -> bool:
    """True for account.* events that may reflect sign-in/connection changes (skips noisy push notifications)."""
    kind = ev.get("kind") or ""
    if not kind.startswith("account."):
        return False
    return not (kind == "account.push" and isinstance(data := ev.get("data"), dict) and data.get("state") == "notified")


class _Coalescer:
    """Run `fn` on a background thread, coalescing bursts into one follow-up run (with optional cooldown)."""

    def __init__(self, name: str, closed: threading.Event, fn, *, cooldown=lambda: 0.0):
        self._name, self._closed, self._fn, self._cooldown = name, closed, fn, cooldown
        self._lock = threading.Lock()
        self._running = self._pending = False
        self.idle = threading.Event()
        self.idle.set()

    def trigger(self):
        with self._lock:
            if self._running:
                self._pending = True
                return
            self._running = True
            self.idle.clear()
        threading.Thread(target=self._run, name=self._name, daemon=True).start()

    def _run(self):
        done = False
        try:
            while not self._closed.is_set():
                self._fn()
                with self._lock:
                    if not self._pending or self._closed.is_set():
                        self._running = self._pending = False
                        self.idle.set()
                        done = True
                        return
                    self._pending = False
                cd = self._cooldown()
                if cd > 0 and self._closed.wait(cd):
                    with self._lock:
                        self._running = self._pending = False
                        self.idle.set()
                        done = True
                        return
        finally:
            if not done:
                with self._lock:
                    self._running = self._pending = False
                    self.idle.set()


class AgentWeChat(Watch):
    kind = "agent-wechat"
    can_send_stickers = True
    can_send_images = True
    can_open_red_packets = True
    supports_idempotency_key = True
    can_quote = True
    can_mention = True
    held_notice = "微信机器人有待发的回复：agent-wechat 没连上或没登录（打开 http://127.0.0.1:8766/agent 扫码登录）"
    _retry_base = 2.0
    _retry_max_age = 300.0
    _contact_reload_cooldown = 15.0
    _reconnect_grace = 120.0  # a saved sign-in still "reconnecting" after this long is taken as signed out

    def __init__(self, cfg, store, *, dry_run=False, on_ready=None, on_status=None, on_contacts_reload=None, client=None):
        s = client_mod.settings(cfg)
        self.url = s["url"]
        self.client = client or Client(self.url, client_mod.load_token(self.url))
        self.store, self.dry_run = store, dry_run
        self.on_ready = on_ready or (lambda first, at: None)
        self.on_status = on_status or (lambda status: None)
        self.on_contacts_reload = on_contacts_reload
        self.started = time.time()
        self._connected: bool | None = None
        self._identity_mismatch = False
        self._status: str | None = None  # last status sent to on_status
        self._not_ready = ("", "detached")  # (why, status) of the last _account_ready() that said no
        self._not_ready_said = ""  # the last such reason logged, until the account is ready again
        self._reconnecting_since: float | None = None
        self._closed = threading.Event()
        self._events: queue.Queue = queue.Queue()
        self._failed: list[dict] = []
        self._failed_lock = threading.Lock()
        self._max_seen_cursor: str | None = None
        self._sent: list[dict] = []  # the bot's recent sends, to drop their echo from the event stream
        self._sent_lock = threading.Lock()
        self._prep_cache: dict[str, tuple[str, float]] = {}  # content sha256 -> (preparationId, expires_at)
        self._prep_lock = threading.Lock()
        self._watching_ready = threading.Lock()
        self._account_coalescer = _Coalescer("agent-wechat-account", self._closed, self._check_account_if_connected)
        self._contacts_coalescer = _Coalescer("agent-wechat-contacts", self._closed, self._refresh_contacts,
                                              cooldown=lambda: self._contact_reload_cooldown)
        self._contacts_idle = self._contacts_coalescer.idle
        acc = self._wait_signed_in(s)
        self.account, self.me = acc["id"], acc["ownUsername"]
        self._seen = self._load_seen()
        self.contacts = Contacts(self.client, self.account, self.me)
        self.contacts.reload(force=True)
        self._init_watch(cfg)
        ensure_media_dir()

    @property
    def cursor_key(self):
        return f"agent-wechat/{self.account}/cursor"

    @property
    def _server_id_key(self):
        return f"agent-wechat/{self.account}/server_id"

    @property
    def _seen_key(self):
        return f"agent-wechat/{self.account}/seen"

    def _reload_token(self) -> bool:
        """Reload the API token from keys / loopback token file; returns True when the header actually changed."""
        old = self.client.headers.get("Authorization")
        self.client.set_token(client_mod.load_token(self.url))
        return self.client.headers.get("Authorization") != old

    def _set_state_safe(self, key: str, value, label: str) -> bool:
        try:
            self.store.set_state(key, value)
            return True
        except Exception as e:
            log(f"agent-wechat: could not persist {label}: {type(e).__name__}: {e}")
            return False

    def _saved_cursor(self):
        return self.store.get_state(self.cursor_key)

    def _save_cursor(self, cursor):
        """Overwritten, not max()-ed: a reset daemon (or an expired cursor) starts lower again."""
        self.store.set_state(self.cursor_key, str(cursor) if cursor else None)

    def _save_cursor_safe(self, cursor) -> bool:
        try:
            self._save_cursor(cursor)
            return True
        except Exception as e:
            log(f"agent-wechat: could not persist cursor {cursor}: {type(e).__name__}: {e}")
            return False

    def _has_failed(self) -> bool:
        with self._failed_lock:
            return bool(self._failed)

    def _load_seen(self) -> dict[str, None]:
        raw = self.store.get_state(self._seen_key)
        if not raw:
            return {}
        try:
            return dict.fromkeys(str(x) for x in json.loads(raw)[-SEEN_LIMIT:] if x)
        except (ValueError, TypeError) as e:
            log(f"agent-wechat: seen-message list unreadable, starting empty ({type(e).__name__}: {e})")
            return {}

    def _remember_seen(self, mid: str):
        if not mid or mid in self._seen:
            return
        self._seen[mid] = None
        while len(self._seen) > SEEN_LIMIT:
            del self._seen[next(iter(self._seen))]
        self._set_state_safe(self._seen_key, json.dumps(list(self._seen)), "seen IDs")

    def _wait_signed_in(self, s) -> dict:
        """The account, once the daemon is up and it is signed in: a bot started first waits for both."""
        said = None
        while True:
            if not self.client.headers:  # the daemon writes its token on first start, maybe after ours
                self._reload_token()
            try:
                acc = pick_account(self.client, s["account"])
                if acc.get("authenticated") and acc.get("ownUsername"):
                    self._reconnecting_since = None
                    return acc
                if self._reconnecting(acc):
                    why, status = "the account is reconnecting", "detached"
                else:
                    why, status = f"the account is not signed in: run `{BOT_CMD} login`", "needs_login"
            except NoAccountError as e:  # no account (yet): `monitor.py login` creates and signs it in
                why, status = str(e), "needs_login"
            except ApiError as e:
                if e.status == 401:
                    self._reload_token()
                why, status = f"agent-wechat refused the request ({e})", "detached"
            except httpx.TransportError as e:
                why, status = f"agent-wechat daemon not reachable at {s['url']} ({e})", "detached"
            if why != said:
                log(f"agent-wechat: {why}; waiting")
                self._set_status(status)
                if status == "needs_login":
                    notice("微信机器人需要登录：打开 http://127.0.0.1:8766/agent 用助手号扫码")
                said = why
            time.sleep(10)

    def _fetch_account(self) -> dict:
        return unwrap(self.client.get(f"/accounts/{self.account}", timeout=5.0), "account")

    def _verify_identity(self):
        """Ensure the daemon's account is authenticated and belongs to the same WeChat ownUsername we started with."""
        acc = self._fetch_account()
        own = acc.get("ownUsername") or ""
        if own and self.me and own != self.me:
            self._identity_mismatch = True
            raise SystemExit(
                f"agent-wechat account {self.account} switched WeChat identity ({self.me!r} -> {own!r}); "
                "refusing to continue against the wrong account")
        if self.me and (not acc.get("authenticated") or not own):
            self._identity_mismatch = True
            raise ApiError(409, "auth_required",
                           f"agent-wechat account {self.account} not signed in as {self.me!r} after daemon reset")
        self._identity_mismatch = False

    def _check_daemon_cursor(self, after):
        """Detect a reset daemon (new serverId, or saved cursor ahead of newest_cursor) before opening SSE."""
        try:
            sid = self.client.get("/status", timeout=5.0).get("serverId")
        except Exception as e:  # the stream's own connect reports an unreachable daemon
            log(f"agent-wechat: /status for the reset check failed ({type(e).__name__}: {e})")
            sid = None
        if sid:
            prev_sid = self.store.get_state(self._server_id_key)
            if prev_sid and prev_sid != sid:
                self._verify_identity()
                log(f"agent-wechat: daemon serverId changed ({prev_sid} -> {sid}); resetting event cursor")
                after = None
            if prev_sid != sid:
                self._set_state_safe(self._server_id_key, str(sid), "serverId")
        if not after:
            after = self.client.newest_cursor(self.account) or "0"
            if not self._has_failed():
                self._save_cursor_safe(after)
            return after
        if str(after).isdigit():
            newest = self.client.newest_cursor(self.account)
            if newest and str(newest).isdigit() and int(after) > int(newest):
                self._verify_identity()
                log(f"agent-wechat: saved cursor {after} is ahead of daemon newest {newest} "
                    "(daemon reset); resetting cursor")
                after = str(newest)
                if not self._has_failed():
                    self._save_cursor_safe(after)
        return after

    def _recover_expired_cursor(self, old_after) -> tuple[str, list[dict]]:
        return recover_expired_cursor(self.client, self.account, old_after)

    # ---- receiving ---------------------------------------------------------------------------------------------
    def run(self, on_message):
        threading.Thread(target=self._worker, args=(on_message,), name="agent-wechat-worker", daemon=True).start()
        after = self._saved_cursor()
        backoff, expired = 1.0, 0
        while not self._closed.is_set():
            try:
                after = self._check_daemon_cursor(after)
                for ev in self.client.events(self.account, after):
                    kind = ev.get("kind") or ""
                    if kind == "_open":
                        log(f"agent-wechat: event stream open (after {after})")
                        expired = 0
                        self._set_connected(True)
                        continue
                    if kind == "error":
                        err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
                        code = str(err.get("code") or "")
                        if code == "event_cursor_expired":
                            raise ApiError(410, code, str(err.get("message") or "in-band stream cursor expired"))
                        log(f"agent-wechat: event stream error: {ev}")
                        break
                    backoff, expired = 1.0, 0
                    if ev.get("cursor"):
                        after = ev["cursor"]
                    if is_account_state_event(ev):  # signed out / reconnected: check off the SSE thread
                        self._account_coalescer.trigger()
                    self._events.put(ev)
                log("agent-wechat: event stream closed by the daemon")
                self._set_connected(False)
            except ApiError as e:
                if e.status == 410 and not expired:  # the daemon dropped events older than our cursor
                    try:
                        new_after, items = self._recover_expired_cursor(after)
                    except (ApiError, httpx.HTTPError) as re_err:
                        log(f"agent-wechat: cursor recovery failed ({re_err}); keeping cursor {after} to retry")
                        self._set_connected(False)
                    else:
                        after = new_after
                        for item in items:
                            if is_account_state_event(item):
                                self._account_coalescer.trigger()
                            self._events.put(item)
                        if not items and not self._has_failed():
                            self._save_cursor_safe(after)
                        expired = 1
                        continue
                if e.status == 401:
                    self._reload_token()
                log(f"agent-wechat: event stream: {e}")
                self._set_connected(False)
            except httpx.HTTPError as e:
                log(f"agent-wechat: event stream lost ({type(e).__name__}: {e})")
                self._set_connected(False)
            except Exception as e:  # e.g. non-JSON 2xx or malformed daemon payload: backoff, never crash the bot
                log(f"agent-wechat: unexpected event stream error ({type(e).__name__}: {e})")
                self._set_connected(False)
            if self._closed.wait(backoff):
                break
            backoff = min(backoff * 2, 60.0)

    def _set_connected(self, up: bool):
        if up == self._connected:
            return
        self._connected = up
        if up:
            self._check_account()
        else:
            self._set_status("detached")

    def _set_status(self, status: str):
        self._status = status
        self.on_status(status)

    def _reconnecting(self, acc: dict) -> bool:
        """The daemon is signing the account back in with its saved login (after a restart): no scan is needed.
        It says so for a login WeChat no longer takes too, so only believe it for a while."""
        if acc.get("authenticated") or acc.get("connection") != "reconnecting":
            self._reconnecting_since = None
            return False
        now = time.monotonic()
        if self._reconnecting_since is None:
            self._reconnecting_since = now
        return now - self._reconnecting_since < self._reconnect_grace

    def _account_ready(self) -> bool:
        try:
            acc = self._fetch_account()
        except ApiError as e:
            if e.status == 401:
                self._reload_token()
            self._not_ready = f"agent-wechat refused the account check ({e})", "detached"
            return False
        except Exception as e:
            self._not_ready = f"account check failed ({type(e).__name__}: {e})", "detached"
            return False
        own = acc.get("ownUsername") or ""
        if self._reconnecting(acc):
            self._not_ready = "the account is reconnecting", "detached"
            return False
        if acc.get("authenticated") and own and self.me and own != self.me:
            if not self._identity_mismatch:
                log(f"agent-wechat: account {self.account} switched WeChat identity ({self.me!r} -> {own!r}); "
                    "refusing to send")
            self._identity_mismatch = True
            self._not_ready = f"account switched WeChat identity to {own!r}", "needs_login"
            return False
        if not acc.get("authenticated") or (self.me and own != self.me):
            self._not_ready = f"the account is signed out: run `{BOT_CMD} login`", "needs_login"
            return False
        self._identity_mismatch = False
        self._not_ready_said = ""
        return True

    def _say_not_ready(self):
        why, status = self._not_ready
        if why != self._not_ready_said:
            self._not_ready_said = why
            log(f"agent-wechat: cannot send, {why}; holding replies until it can")
        self._set_status(status)

    def _check_account(self):
        """Sending works once the account is signed in: say so (held replies go out), else watch until it is."""
        if self._account_ready():
            self._set_status("ready")
            self.on_ready(False, time.time())
        else:
            self._say_not_ready()
            self._watch_ready()

    def _check_account_if_connected(self):
        if not self._connected:
            return
        try:
            self._check_account()
        except Exception as e:
            log(f"agent-wechat: account check failed ({type(e).__name__}: {e})")

    def _refresh_contacts(self):
        try:
            self.contacts.reload(force=True)
            if self.on_contacts_reload:
                self.on_contacts_reload()
            else:
                self.reload_config(self.cfg, refresh_contacts=False)
        except Exception as e:
            log(f"agent-wechat: contacts refresh failed ({type(e).__name__}: {e})")

    def _watch_ready(self):
        """After a refused send or a sign-out: poll the account until it can send again, then on_ready (once)."""
        if not self._watching_ready.acquire(blocking=False):
            return

        def watch():
            try:
                while not self._closed.wait(15):
                    if self._account_ready():
                        log("agent-wechat: the account can send again")
                        self._set_status("ready")
                        self.on_ready(False, time.time())
                        return
                    if self._not_ready[1] != self._status:  # e.g. reconnecting for too long: needs a scan
                        self._say_not_ready()
            finally:
                self._watching_ready.release()
        threading.Thread(target=watch, name="agent-wechat-ready", daemon=True).start()

    def _next_retry_wait(self) -> float | None:
        with self._failed_lock:
            if not self._failed:
                return None
            soonest = min(item["next_at"] for item in self._failed)
        return max(0.01, min(1.0, soonest - time.monotonic()))

    def _process_event(self, ev, on_message):
        if ev is None:
            return
        ok = False
        try:
            ok = self._handle(ev, on_message)
        except Exception as e:
            log(f"agent-wechat: event {ev.get('cursor')} ({ev.get('kind')}) failed: {type(e).__name__}: {e}")
        if (cur := ev.get("cursor")):
            self._max_seen_cursor = str(cur)
        if ok:
            if self._max_seen_cursor and not self._has_failed():
                self._save_cursor_safe(self._max_seen_cursor)
        else:
            now = time.monotonic()
            with self._failed_lock:
                self._failed.append({"ev": ev, "first_at": now, "next_at": now + self._retry_base, "attempts": 1})

    def _retry_failed(self, on_message):
        now = time.monotonic()
        with self._failed_lock:
            due = [item for item in self._failed if item["next_at"] <= now]
        if not due:
            return
        for item in due:
            ev = item["ev"]
            ok = False
            try:
                ok = self._handle(ev, on_message)
            except Exception as e:
                log(f"agent-wechat: retry of event {ev.get('cursor')} failed: {type(e).__name__}: {e}")
            if ok or now - item["first_at"] >= self._retry_max_age:
                if not ok:
                    mid = (ev.get("data") or {}).get("messageId")
                    log(f"agent-wechat: giving up on event {ev.get('cursor')} ({mid}) after "
                        f"{now - item['first_at']:.0f}s; message may be lost")
                with self._failed_lock:
                    if item in self._failed:
                        self._failed.remove(item)
            else:
                item["attempts"] += 1
                item["next_at"] = time.monotonic() + min(self._retry_base * (2 ** (item["attempts"] - 1)), 30.0)
        if self._max_seen_cursor and not self._has_failed():
            self._save_cursor_safe(self._max_seen_cursor)

    def _worker(self, on_message):
        while not self._closed.is_set() or not self._events.empty():
            try:
                ev = self._events.get(timeout=self._next_retry_wait())
            except queue.Empty:
                self._retry_failed(on_message)
                continue
            if ev is None:
                break
            self._process_event(ev, on_message)
            self._retry_failed(on_message)

    def _handle(self, ev, on_message) -> bool:
        kind, data = ev.get("kind") or "", ev.get("data") or {}
        if kind.startswith(("contacts.", "contact.", "group.")):
            if kind.startswith("group.") and data.get("groupId"):
                self.contacts.invalidate_members(group_id=str(data["groupId"]))
            elif kind.startswith("contact.") and data.get("contactId"):
                self.contacts.invalidate_members(contact_id=str(data["contactId"]))
            else:
                self.contacts.invalidate_members()
            self._contacts_coalescer.trigger()
            return True
        if kind != "message.committed":
            return True
        if self._identity_mismatch:
            return False  # refuse ingestion while account identity does not match self.me
        mid, chat = data.get("messageId"), data.get("threadId")
        if not mid or (chat and chat not in self.targets):
            return True
        mid_s = str(mid)
        if mid_s in self._seen:
            return True
        msg = None
        for attempt in range(BUILD_ATTEMPTS):
            try:
                msg = self.client.get(f"/accounts/{self.account}/messages/{quote(mid_s, safe='')}")
                break
            except (ApiError, httpx.HTTPError) as e:
                if isinstance(e, ApiError) and e.status == 404:
                    log(f"agent-wechat: message {mid_s} not found (404); skipping")
                    return True
                if isinstance(e, ApiError) and e.status == 401:
                    self._reload_token()
                log(f"agent-wechat: message {mid_s} not fetched ({attempt + 1}/{BUILD_ATTEMPTS}): {e}")
                if attempt + 1 == BUILD_ATTEMPTS:
                    return False  # transient: worker holds watermark and retries
                time.sleep(1.0)
        if msg.get("threadId") not in self.targets:
            return True
        if msg.get("direction") == "outgoing" and self._is_echo(msg, origin=data.get("origin")):
            self._remember_seen(mid_s)
            return True  # the bot's own reply, already in the history
        try:
            self.contacts.reload()
        except Exception as e:  # stale names are better than a lost message
            log(f"agent-wechat: contacts not refreshed ({type(e).__name__}: {e})")
        built = build_with_retry(f"agent-wechat: message {mid_s}", lambda: self.build(msg))
        if built is None:
            return False
        deliver_event(built, on_message, self.store,
                      written_at=epoch(ev["createdAt"]) if ev.get("createdAt") else None)
        self._remember_seen(mid_s)
        return True

    def build(self, msg) -> dict:
        return messages.build_message(
            msg, contacts=self.contacts, me=self.me, mode=self.mode, my_names=self.my_names,
            fetch_image=lambda ev: media.fetch_image(
                self.download, ev, self.cfg, fresh_on=self.is_fresh_on(ev["chat"], ev["time"], is_self=ev["is_self"])),
            fetch_voice=lambda ev: media.fetch_voice(self.download, ev),
            fetch_sticker=lambda ev: media.fetch_incoming_sticker(
                self.download, ev, self.cfg, fresh_on=self.is_fresh_on(ev["chat"], ev["time"], is_self=ev["is_self"])),
            fetch_file_info=lambda mid, body: media.fetch_file_info(self.client, self.account, mid, body),
            # while 关闭 not even looked up: a 开启 just before this message may not have set the history floor yet
            said=lambda chat, sid: self.store.said(chat, sid) if self.store.is_on(chat, self.mode.get(chat)) else "",
        )

    # ---- media ---------------------------------------------------------------------------------------------
    def download(self, mid, kind, timeout, *, max_bytes=0, quality="best", thumbnail_ok=False, allow_transfer=True,
                 item=""):
        return media.download_asset(self.client, self.account, mid, kind, timeout, max_bytes=max_bytes,
                                    quality=quality, thumbnail_ok=thumbnail_ok, allow_transfer=allow_transfer, item=item)

    def file_info(self, mid, body):
        return media.fetch_file_info(self.client, self.account, mid, body)

    def read_article(self, message_id):
        try:
            path = f"/accounts/{self.account}/messages/{quote(str(message_id), safe='')}/article"
            a = call_with_auth(lambda: self.client.get(path, timeout=30.0), self._reload_token)
        except Exception as e:
            log(f"agent-wechat: article of message {message_id} not read ({type(e).__name__}: {e})")
            return None
        return messages.article(a)

    def fetch_file(self, file_info, max_bytes, timeout):
        return media.fetch_file(self.download, file_info, max_bytes, timeout)

    def fetch_record_image(self, message_id, item, max_bytes, timeout):
        return media.fetch_record_image(self.download, message_id, item, self.cfg, max_bytes, timeout)

    def video_downloader(self, video):
        return media.make_video_downloader(self.download, "best") if video.get("message_id") else None

    def finder_downloader(self, finder):
        if not (finder.get("message_id") and finder.get("media_type", 4) == 4):
            return None
        return media.make_video_downloader(self.download, "normal")

    # ---- sending -----------------------------------------------------------------------------------------------
    def ensure(self):
        pass

    def status(self) -> dict:
        return {"attached": bool(self._connected)}

    def close(self):
        self._closed.set()
        self._events.put(None)

    def settle_ready(self, timeout):
        pass

    @contextlib.contextmanager
    def _track_sent(self, kind: str, chat: str, text: str = "", mentions=()):
        """Register an outgoing send immediately before POST /sends so early echoes correlate deterministically."""
        entry = {"kind": kind, "chat": chat, "text": text, "mentions": bool(mentions), "at": time.time(), "ids": set(),
                 "job_id": None, "done": threading.Event()}
        with self._sent_lock:
            self._sent = [e for e in self._sent if time.time() - e["at"] < 300] + [entry]

        class _Tracker:
            def admitted(self_t, job_id):
                if job_id:
                    with self._sent_lock:
                        entry["job_id"] = str(job_id)

            def finish(self_t, r: dict):
                with self._sent_lock:
                    if r.get("error"):  # this one (a page of a batch) never went out: no echo will come
                        if entry in self._sent:
                            self._sent.remove(entry)
                    else:
                        entry["ids"].update(str(i) for i in (r.get("local_message_id"), r.get("server_id")) if i)
                entry["done"].set()

        try:
            yield _Tracker()
        except BaseException as e:
            if isinstance(e, (NotReady, TerminalSendError, Unsupported)) or (isinstance(e, ApiError) and 400 <= e.status < 500):
                with self._sent_lock:
                    if entry in self._sent:
                        self._sent.remove(entry)
            if isinstance(e, NotReady):
                self._watch_ready()
            raise
        finally:
            entry["done"].set()

    def send_text(self, chat, text, *, quote=None, mentions=(), idempotency_key=None) -> dict:
        if self._identity_mismatch:
            raise NotReady("agent-wechat account identity mismatch")
        with self._track_sent("text", chat, text, mentions) as tr:
            r = send.send_text(self.client, self.account, chat, text, quote=quote, mentions=mentions, on_auth_error=self._reload_token,
                               idempotency_key=idempotency_key)
            tr.finish(r)
            return r

    def set_typing(self, chat, active) -> bool:
        if self._identity_mismatch:
            return False
        try:
            path, body = f"/accounts/{self.account}/threads/{quote(chat, safe='')}/typing", {"active": active, "mode": "typing"}
            r = call_with_auth(lambda: self.client.put(path, body, timeout=3.0), self._reload_token)
            return bool(r.get("delivered"))
        except Exception as e:  # only a nicety: an older daemon, or one that is down, has none
            log_throttled("agent-wechat:typing", f"agent-wechat: typing indicator not sent ({type(e).__name__}: {e})")
            return False

    def _is_echo(self, msg, *, origin=None) -> bool:
        """An outgoing message the bot sent itself. Matches exact IDs first; waits briefly for matching
        in-flight sends before falling back (body for text, MediaAsset.jobId for images and stickers)."""
        ids = {str(i) for i in (msg.get("id"), msg.get("serverId")) if i}
        chat, body, now = msg.get("threadId"), msg.get("body") or "", time.time()
        mtype = int(msg.get("type") or 0)
        if mtype == 49 and int(msg.get("appMessageType") or 0) == 57:
            mtype = 1  # a quote reply: sent as text
        media_kind = {3: "image", 47: "sticker"}.get(mtype)

        def _pop_id() -> bool:
            hit = next((e for e in self._sent if e["ids"] and (e["ids"] & ids)), None)
            if hit is not None:
                self._sent.remove(hit)
                return True
            return False

        def _matches_pending(e: dict) -> bool:
            if e["ids"] or e["chat"] != chat or now - e["at"] >= 300:
                return False
            if mtype == 1:
                return e.get("kind", "text") == "text" and (
                    e["text"] == body or bool(e.get("mentions")) and body.startswith("@") and body.endswith("\u2005" + e["text"]))
            return media_kind is not None and e.get("kind") == media_kind

        with self._sent_lock:
            if _pop_id():
                return True
            if (mtype == 1 and origin in (None, "local_send")) or (media_kind and origin == "local_send"):
                pending = [e["done"] for e in self._sent if _matches_pending(e) and not e["done"].is_set()]
            else:
                return False

        if pending:
            deadline = time.monotonic() + 1.0
            for ev in pending:
                if (rem := deadline - time.monotonic()) <= 0:
                    break
                ev.wait(rem)

        with self._sent_lock:
            if _pop_id():
                return True
            if mtype == 1:
                hit = next((e for e in self._sent if _matches_pending(e)), None)
                if hit is not None:
                    self._sent.remove(hit)
                    return True
                return False
            has_jobs = any(_matches_pending(e) and e.get("job_id") for e in self._sent)

        if has_jobs and msg.get("id"):
            for attempt in range(2):
                try:  # Upstream projects asset.jobId == MediaJob.id right after message.committed (sticker_send.rs:363).
                    assets = media.list_assets(self.client, self.account, str(msg["id"]), timeout=2.0)
                    err = False
                except Exception:
                    assets, err = (), True
                asset_jobs = {str(a["jobId"]) for a in assets if a.get("jobId")}
                with self._sent_lock:
                    if _pop_id():
                        return True
                    if asset_jobs:
                        hit = next((e for e in self._sent if e.get("kind") == media_kind
                                    and e.get("job_id") in asset_jobs), None)
                        if hit is not None:
                            self._sent.remove(hit)
                            return True
                if err or asset_jobs or attempt:
                    break
                time.sleep(0.15)
        return False

    def send_emoji(self, chat, st) -> dict:
        if self._identity_mismatch:
            raise NotReady("agent-wechat account identity mismatch")
        try:
            return send.send_sticker(self.client, self.account, chat, st, prep_cache=self._prep_cache,
                                     prep_lock=self._prep_lock, on_auth_error=self._reload_token,
                                     track_send=self._track_sent)
        except NotReady:
            self._watch_ready()
            raise

    def send_image(self, chat, data: bytes, *, mime: str = "image/png", filename: str = "image.png") -> dict:
        if self._identity_mismatch:
            raise NotReady("agent-wechat account identity mismatch")
        try:
            return send.send_image(self.client, self.account, chat, data, mime=mime, filename=filename,
                                   quality="original",  # standard is a q60 JPEG, hard on a drawing's small text
                                   on_auth_error=self._reload_token, track_send=self._track_sent)
        except NotReady:
            self._watch_ready()
            raise

    def send_images(self, chat, images: list[bytes], *, mime: str = "image/png", as_set: bool = False) -> list[dict]:
        if self._identity_mismatch:
            raise NotReady("agent-wechat account identity mismatch")
        try:
            return send.send_images(self.client, self.account, chat, images, mime=mime, quality="original",
                                    as_set=as_set, on_auth_error=self._reload_token, track_send=self._track_sent)
        except NotReady:
            self._watch_ready()
            raise

    def inspect_red_packet(self, message_id: str) -> dict:
        if self._identity_mismatch:
            raise NotReady("agent-wechat account identity mismatch")
        try:
            return send.inspect_red_packet(self.client, self.account, message_id, on_auth_error=self._reload_token)
        except NotReady:
            self._watch_ready()
            raise

    def open_red_packet(self, message_id: str) -> dict:
        if self._identity_mismatch:
            raise NotReady("agent-wechat account identity mismatch")
        try:
            return send.open_red_packet(self.client, self.account, message_id, on_auth_error=self._reload_token)
        except NotReady:
            self._watch_ready()
            raise

    def start_background(self, get_cfg, is_chat_on):
        """Keep the bot account's Saved stickers and added official packs synced with bot.db."""
        if self.dry_run:
            return
        threading.Thread(
            target=stickers.sync_loop,
            args=(self.client, self.account, self.store, self._closed, get_cfg),
            kwargs={"is_ready": lambda: not self._identity_mismatch and self._account_ready(),
                    "on_auth_error": self._reload_token},
            name="emoji-sync", daemon=True,
        ).start()

    def list_chats(self, query):
        list_chats(self.client, self.account, query, self.me)
