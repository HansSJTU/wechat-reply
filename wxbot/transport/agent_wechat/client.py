"""Daemon HTTP/SSE client, auth/config helpers, account selection, and contacts for agent-wechat."""
import contextlib
import datetime
import json
import os
import threading
import time
import uuid
from urllib.parse import quote

import httpx

from ai import keys

from ...core.log import log, log_throttled
from ...core.paths import BOT_CMD
from ...infra import runtime
from ..base import DEFAULT_AGENT_WECHAT_URL as DEFAULT_URL
from ..base import (AVATAR_MAX_BYTES, BaseContacts, NotReady, Unsupported, chat_directory_rows, is_loopback_url, member_label,
                    print_chat_list)
from ..base import validate_agent_wechat_url as validate_url

STICKER_JOB_WAIT_SECONDS = 30
JOB_PENDING = ("queued", "running", "pending", "preparing", "downloading", "uploading", "submitting", "projecting")
JOB_OK = ("available", "accepted", "succeeded", "completed")
JOB_TERMINAL_BAD = ("failed", "cancelled", "expired", "unsupported")
ALIAS_TIMEOUT_SECONDS = 3.0  # Contacts.member_aliases: for one member
ALIAS_RETRY_SECONDS = 60.0
STREAM_READ_TIMEOUT = 120  # the daemon sends keepalive comments; silence this long means the stream is dead


def settings(cfg) -> dict:
    w = (cfg or {}).get("wechat") or {}
    return {"url": validate_url(w.get("agent_wechat_url") or DEFAULT_URL),
            "account": (w.get("agent_wechat_account") or "").strip()}


def token_file() -> str:
    """Find the daemon token under its data directory for this platform."""
    data = os.environ.get("AGENT_WECHAT_DATA_DIR")
    if not data:
        if os.name == "nt":
            base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
        else:
            base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        data = os.path.join(base, "agent-wechat")
    return os.path.join(data, "api-token")


def load_token(url: str = DEFAULT_URL) -> str:
    """Explicit agent_wechat_token (secrets/keys.toml or env), else the local daemon's token file on loopback only."""
    if (t := keys.get("agent_wechat_token")):
        return t
    if not is_loopback_url(url):  # never send the local daemon's owner token to a remote host
        return ""
    try:
        with open(token_file()) as f:
            return f.read().strip()
    except OSError:
        return ""


def epoch(rfc3339) -> float:
    if not rfc3339:
        return time.time()
    try:
        return datetime.datetime.fromisoformat(rfc3339.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def unwrap(obj: dict, key: str) -> dict:
    """Unwrap an envelope like `{"account": {...}}` / `{"job": {...}}`, or return `obj` as-is."""
    return sub if isinstance(sub := obj.get(key), dict) else obj


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"HTTP {status} {code}: {message}".strip())
        self.status, self.code = status, code


class NoAccountError(RuntimeError):
    """The daemon has no accounts yet (`monitor.py login` creates one)."""


class TerminalSendError(RuntimeError):
    """The daemon definitively failed or cancelled the send (nothing went out)."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


def is_not_ready(e: ApiError) -> bool:
    """Pre-admission refusal codes meaning the account/daemon cannot accept sends right now."""
    c = (e.code or "").lower()
    return (e.status == 401
            or (e.status == 409 and c in ("auth_required", "account_not_connected"))
            or (e.status == 503 and c in ("daemon_stopping", "media_queue_full")))


def call_with_auth(fn, on_auth_error=None):
    """Run one daemon HTTP call, reloading the API token and retrying once on 401."""
    try:
        return fn()
    except ApiError as e:
        if e.status == 401 and on_auth_error and on_auth_error():
            return fn()
        raise


@contextlib.contextmanager
def map_daemon_errors():
    """Map daemon connection / simulator / pre-admission errors to NotReady / Unsupported."""
    try:
        yield
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise NotReady(f"agent-wechat daemon not reachable ({e})") from e
    except ApiError as e:
        if e.status == 501 and e.code == "unsupported_simulator_operation":
            raise Unsupported(str(e)) from e
        if is_not_ready(e):
            raise NotReady(str(e)) from e
        raise


def poll_get(client, path: str, deadline: float, on_auth_error=None):
    """One bounded GET within `deadline` (recomputing remaining time on 401 token retry); None if expired."""
    def _once():
        rem = deadline - time.monotonic()
        return None if rem <= 0 else client.get(path, timeout=min(5.0, rem))
    return call_with_auth(_once, on_auth_error)


def wait_media_job(client, account, job: dict, *, path_prefix: str = "jobs",
                   timeout: float = STICKER_JOB_WAIT_SECONDS, on_auth_error=None) -> dict:
    """Poll a daemon MediaJob until it leaves pending states or `timeout` elapses."""
    job = unwrap(job, "job")
    jid, state = job.get("id"), job.get("state")
    deadline = time.monotonic() + max(0.0, float(timeout))
    path = f"/accounts/{account}/{path_prefix}/{quote(str(jid), safe='')}" if jid else ""
    while state in JOB_PENDING and jid:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(0.3, rem))
        r = poll_get(client, path, deadline, on_auth_error)
        if r is None:
            break
        job = unwrap(r, "job")
        state = job.get("state")
    return job


class Client:
    """The daemon's /v1 API. `http` is an httpx.Client (tests pass a fake)."""

    def __init__(self, url: str, token: str, http=None):
        self.url = url.rstrip("/")
        # Never inherit HTTP_PROXY / ALL_PROXY for loopback URLs so the local owner token cannot leak to a proxy.
        self.http = http or httpx.Client(timeout=httpx.Timeout(30.0, connect=3.0),
                                         trust_env=not is_loopback_url(self.url))
        self.set_token(token)

    def set_token(self, token: str):
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}

    def _u(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return self.url + (path if path.startswith("/v1/") else "/v1" + path)

    @staticmethod
    def _check(r):
        if r.status_code < 400:
            return r
        try:
            body = r.json()
        except ValueError:
            body = {}
        err = unwrap(body, "error") if isinstance(body, dict) else {}
        raise ApiError(r.status_code, str(err.get("code") or ""), str(err.get("message") or r.text[:200]))

    def _request(self, method: str, path: str, *, headers=None, timeout=None, **kw):
        kw["headers"] = self.headers if headers is None else headers
        if timeout is not None:
            kw["timeout"] = timeout
        return self._check(getattr(self.http, method)(self._u(path), **kw)).json()

    def get(self, path, *, timeout=None, **params):
        return self._request("get", path, timeout=timeout,
                             params={k: v for k, v in params.items() if v is not None})

    def post(self, path, body=None, key=None, *, timeout=None):
        headers = {**self.headers, "Idempotency-Key": key} if key else self.headers
        return self._request("post", path, headers=headers, timeout=timeout,
                             json={} if body is None else body)

    def put(self, path, body, *, timeout=None):
        return self._request("put", path, timeout=timeout, json=body)

    def post_file(self, path, filename: str, data: bytes, content_type: str = "application/octet-stream", *,
                  timeout=None):
        return self._request("post", path, timeout=timeout,
                             files={"file": (filename, data, content_type)})

    def delete(self, path, *, timeout=None):
        return self._request("delete", path, timeout=timeout)

    def get_bytes(self, path, max_bytes=0, *, timeout=None, deadline=None) -> bytes:
        url = self._u(path)
        headers = self.headers if url.startswith(self.url + "/") else {}  # the token never leaves the daemon
        kw = {"headers": headers}
        if timeout is not None:
            kw["timeout"] = timeout
        with self.http.stream("GET", url, **kw) as r:
            if r.status_code >= 400:
                r.read()
                self._check(r)
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf += chunk
                if max_bytes and len(buf) > max_bytes:
                    raise runtime.TooBig(len(buf), max_bytes)
                if deadline is not None and time.monotonic() > deadline:
                    raise httpx.ReadTimeout("download deadline exceeded")
            return bytes(buf)

    def pages(self, path, **params):
        """Every item of a paginated list ({"items", "nextCursor"})."""
        cursor = None
        while True:
            page = self.get(path, cursor=cursor, **params)
            yield from page.get("items") or []
            cursor = page.get("nextCursor")
            if not cursor:
                return

    def newest_cursor(self, account):
        """The cursor of the account's newest event (None: the log is empty): where "from now on" starts."""
        return self.get(f"/accounts/{account}/events", newest="true", limit=1).get("nextCursor")

    def events(self, account, after):
        """The account's event stream: dicts {cursor, kind, data}, from after `after` (None: from now on)."""
        params = {"after": str(after)} if after else {"newest": "true"}
        timeout = httpx.Timeout(30.0, connect=3.0, read=STREAM_READ_TIMEOUT)
        with self.http.stream("GET", self._u(f"/accounts/{account}/events/stream"), params=params,
                              headers={**self.headers, "Accept": "text/event-stream"}, timeout=timeout) as r:
            if r.status_code >= 400:
                r.read()
                self._check(r)
            yield {"kind": "_open"}
            fields: dict[str, str] = {}
            for line in r.iter_lines():
                if line == "":
                    if "data" in fields:
                        try:
                            ev = json.loads(fields["data"])
                        except ValueError:
                            ev = None
                        if isinstance(ev, dict):
                            ev.setdefault("cursor", fields.get("id"))
                            ev.setdefault("kind", fields.get("event"))
                            yield ev
                    fields = {}
                    continue
                if line.startswith(":"):  # keepalive comment
                    continue
                k, _, v = line.partition(":")
                v = v[1:] if v.startswith(" ") else v
                fields[k] = fields[k] + "\n" + v if k == "data" and k in fields else v


def recover_expired_cursor(client, account: str, old_after) -> tuple[str, list[dict]]:
    """Find the earliest retained event boundary after `old_after` and drain the retained log in ascending order."""
    newest = client.newest_cursor(account)
    if not newest or not str(newest).isdigit():
        return str(newest or "0"), []
    hi = int(newest)
    old_num = int(old_after) if old_after and str(old_after).isdigit() else 0
    # Search the full [old_num, hi] span (log2 iterations): upstream retains 10,000 rows, which may span
    # more than 10,000 sequence IDs when merged/pruned progress events leave sequence gaps.
    lo = min(old_num, hi)

    def _readable(pos: int) -> bool:
        try:
            client.get(f"/accounts/{account}/events", after=str(pos), limit=1)
            return True
        except ApiError as e:
            if e.status == 410:
                return False
            raise

    if _readable(lo):
        start = lo
    elif not _readable(hi):
        return str(hi), []
    else:
        left, right = lo, hi
        while left + 1 < right:
            mid = (left + right) // 2
            if _readable(mid):
                right = mid
            else:
                left = mid
        start = right

    log(f"agent-wechat: event cursor {old_after} expired (~{max(0, start - old_num)} event(s) pruned); "
        f"recovering retained events from {start} to {newest}")

    collected: list[dict] = []
    seen_cursors: set[str] = set()
    cur = str(start)
    for _ in range(60):  # 60 * 200 = 12,000 >= upstream 10,000 event cap
        page = client.get(f"/accounts/{account}/events", after=cur, limit=200)
        batch = page.get("items") or []
        nxt = str(page.get("nextCursor") or cur)
        for item in batch:
            c = str(item.get("cursor") or "")
            if c and (c in seen_cursors or (c.isdigit() and int(c) <= old_num)):
                continue
            if c:
                seen_cursors.add(c)
            collected.append(item)
        if len(batch) < 200 or nxt == cur:
            cur = nxt
            break
        cur = nxt
    return cur, collected


def _account_label(a: dict) -> str:
    bits = [a["id"]]
    if a.get("alias"):
        bits.append(f"alias={a['alias']}")
    if a.get("ownUsername"):
        bits.append(a["ownUsername"])
    return " ".join(bits)


def pick_account(client, wanted: str, *, timeout=None) -> dict:
    """The configured account (ID or alias), else the sole account. Refuses to guess among multiple accounts."""
    items = [a for a in client.get("/accounts", timeout=timeout).get("items") or []
             if isinstance(a, dict) and a.get("id")]
    if not items:
        raise NoAccountError(f"agent-wechat has no account yet: run `{BOT_CMD} login`")
    if wanted:
        hit = [a for a in items if wanted in (a["id"], a.get("alias"))]
        if not hit:
            raise SystemExit(f"agent-wechat has no account {wanted!r} ([wechat] agent_wechat_account); "
                             f"it has: {', '.join(_account_label(a) for a in items)}")
        return hit[0]
    if len(items) > 1:
        raise SystemExit("agent-wechat has multiple accounts; set [wechat] agent_wechat_account to the bot's account "
                         f"so it never signs in as the wrong one: {', '.join(_account_label(a) for a in items)}")
    return items[0]


def chat_directory(client, account, me: str = "") -> list[dict]:
    """The account's chats (base.chat_directory_rows): its threads newest first, then its other friends and
    groups. Strangers (relation other than friend) and WeChat's system contacts are left out."""
    def _sys(x):
        return ((x.get("classification") or {}).get("category") or "") == "system"

    def _recent():
        for t in client.pages(f"/accounts/{account}/threads", limit=200):
            if (tid := t.get("id")) and not _sys(t):
                last = (t.get("lastMessage") or {}).get("createdAt") or ""
                yield tid, t.get("displayName") or tid, epoch(last) if last else None

    def _rest():
        for c in client.pages(f"/accounts/{account}/contacts", limit=200):
            if c.get("id") and not c.get("deleted") and c.get("relation") == "friend" and not _sys(c):
                yield c["id"], c.get("remark") or c.get("displayName") or c.get("nickname") or c["id"]
        for g in client.pages(f"/accounts/{account}/groups", limit=200):
            if g.get("id") and not g.get("deleted"):
                yield g["id"], g.get("remark") or g.get("displayName") or g.get("name") or g["id"]

    return chat_directory_rows(list(_recent()), list(_rest()), me)


def avatar(client, account, user: str, *, fresh: bool = False) -> bytes | None:
    """The picture of a person or group. The daemon serves only the ones it has saved, so one it lacks (or any, when
    `fresh`) is first requested from WeChat, which takes a second or two."""
    path = f"/accounts/{account}/avatars/{quote(user, safe='')}"

    def _saved():
        try:
            return client.get_bytes(path, AVATAR_MAX_BYTES, timeout=10)
        except ApiError as e:
            if e.status == 404:
                return None
            raise

    if not fresh and (data := _saved()):
        return data
    job = client.post(f"{path}/refresh", key=f"avatar:{uuid.uuid4()}")
    job = wait_media_job(client, account, job, path_prefix="operations")
    return _saved() if job.get("state") in JOB_OK else None


def list_chats(client, account, query, me=""):
    print_chat_list(chat_directory(client, account, me), query)


class Contacts(BaseContacts):
    """Names from the daemon's saved contacts and groups; group members on demand."""

    def __init__(self, client, account, me=""):
        super().__init__()
        self.client, self.account, self.me = client, account, me
        self._members: dict[tuple[str, str], dict] = {}  # the daemon's member record; the label is built per call
        self._members_lock = threading.Lock()
        self._alias_skip: dict[tuple[str, str] | None, float] = {}  # member_aliases: not asked again until (None: anyone)

    def _load(self) -> dict[str, dict]:
        a = self.account
        by = {}
        for c in self.client.pages(f"/accounts/{a}/contacts", limit=200):
            if c.get("id") and not c.get("deleted"):
                by[c["id"]] = {"remark": c.get("remark") or "", "nick": c.get("nickname") or "",
                               "alias": c.get("alias") or ""}
        for g in self.client.pages(f"/accounts/{a}/groups", limit=200):
            if g.get("id") and not g.get("deleted"):
                by[g["id"]] = {"remark": g.get("remark") or "", "nick": g.get("name") or g.get("displayName") or "",
                               "alias": ""}
        if self.me and self.me not in by:
            try:
                c = self.client.get(f"/accounts/{a}/contacts/{quote(self.me, safe='')}")
                by[self.me] = {"remark": "", "nick": c.get("nickname") or c.get("displayName") or "", "alias": ""}
            except Exception as e:  # the bot's own name only: the contacts load without it
                log(f"agent-wechat: own contact not loaded ({type(e).__name__}: {e})")
        return by

    def invalidate_members(self, *, group_id: str | None = None, contact_id: str | None = None):
        with self._members_lock:
            if group_id:
                self._members = {k: v for k, v in self._members.items() if k[0] != group_id}
            elif contact_id:
                self._members = {k: v for k, v in self._members.items() if k[1] != contact_id}
            else:
                self._members.clear()
            self._alias_skip.clear()

    def _member_record(self, room, user, *, timeout=None) -> dict | None:
        """Fetch and cache the daemon's group member record for `(room, user)`, or None if unavailable."""
        # Upstream /groups/{id}/members only accepts @chatroom (rejects WeCom @im.chatroom with invalid_group_identity).
        if not user or not str(room).endswith("@chatroom"):
            return None
        key = (room, user)
        with self._members_lock:
            m = self._members.get(key)
        if m is not None:
            return m
        try:
            r = self.client.get(f"/accounts/{self.account}/groups/{quote(room, safe='')}/members/"
                                f"{quote(user, safe='')}", timeout=timeout)
        except Exception as e:
            if timeout is not None and not isinstance(e, ApiError):  # no answer: the next member would wait as long
                self._alias_skip[None] = time.monotonic() + ALIAS_RETRY_SECONDS
            log_throttled("agent-wechat:member", f"agent-wechat: group member lookup failed ({type(e).__name__}: {e})",
                          every=300)
            return None  # not cached: a later message tries again
        # NativeGroupMemberLookup wraps the member under "member" (null when state is "unconfirmed")
        m = r.get("member") if "member" in r else r
        if not m or not isinstance(m, dict):
            return None  # unconfirmed / incomplete saved list: a later message tries again
        return self._keep_member(key, m)

    def _keep_member(self, key, m: dict) -> dict | None:
        m = {k: m.get(k) for k in ("remark", "nickname", "displayName", "roomDisplayName")}
        if not any(m.values()):
            return None
        with self._members_lock:
            self._members[key] = m
        return m

    def members(self, room: str) -> list[str]:
        """The daemon's saved list; it keeps each one's names for member_aliases()."""
        if not str(room).endswith("@chatroom"):
            return []
        try:
            found = {m["id"]: m for m in self.client.pages(f"/accounts/{self.account}/groups/{quote(room, safe='')}/members", limit=200)
                     if m.get("id") and not m.get("deleted")}
        except Exception as e:
            log_throttled("agent-wechat:members", f"agent-wechat: group members not loaded ({type(e).__name__}: {e})", every=300)
            return []
        for uid, m in found.items():
            self._keep_member((room, uid), m)
        return [uid for uid in found if uid != self.me]

    def member_name(self, room, user):
        """A group member's name, `原名（群昵称）` (base.member_label): 原名 is a saved contact's remark, else their own
        WeChat nickname (`nickname`); 群昵称 is `roomDisplayName`. The daemon's `displayName` is the 群昵称 when one is
        set, so it is only the last resort. Only the daemon's member record is cached (per group and member); the
        remark is read from the contacts each call, so a remark changed on the bot account shows once they reload."""
        m = self._member_record(room, user)
        if m is None:
            return self.name(user)
        c = self.by_user.get(user) or {}
        own = c.get("remark") or m.get("remark") or m.get("nickname") or c.get("nick") or m.get("displayName")
        return member_label(own or "", m.get("roomDisplayName") or "") or self.name(user)

    def member_aliases(self, room: str, user: str) -> tuple[str, ...]:
        """All known display names for `user` in `room`: combined label, remark, nickname, group nickname, alias.
        A reply asks this of many members in a row, so the daemon gets little time for each, and one it had nothing on
        (or, when it doesn't answer at all, anyone) is not asked about again for ALIAS_RETRY_SECONDS."""
        if not user:
            return ()
        key, now = (room, user), time.monotonic()
        with self._members_lock:
            m = self._members.get(key)
        if m is None and now >= max(self._alias_skip.get(key, 0.0), self._alias_skip.get(None, 0.0)):
            m = self._member_record(room, user, timeout=ALIAS_TIMEOUT_SECONDS)
            if m is None:
                self._alias_skip[key] = now + ALIAS_RETRY_SECONDS
        m = m or {}
        c = self.by_user.get(user) or {}
        own = c.get("remark") or m.get("remark") or m.get("nickname") or c.get("nick") or m.get("displayName")
        combined = member_label(own or "", m.get("roomDisplayName") or "") if m else ""
        candidates = (
            combined,
            c.get("remark"), m.get("remark"),
            m.get("nickname"), c.get("nick"),
            m.get("roomDisplayName"), m.get("displayName"),
            c.get("alias"),
        )
        out: list[str] = []
        for val in candidates:
            s = (val or "").strip()
            if s and s != user and s not in out:
                out.append(s)
        return tuple(out)
