"""SQLite state (data/bot.db): read cursors, conversation history, per-chat memory, and proactive state.

Native sends never appear in WeChat's own database, so the bot's replies are recorded here
and nowhere else. monitor.py and the local pages (panel/server.py: /agent) share this DB
under WAL mode with a busy timeout.
"""
import contextlib
import copy
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable

from .config import is_group_chat
from .log import log

SCHEMA = """
create table if not exists cursors (key text primary key, local_id integer not null);
create table if not exists messages (
  id integer primary key,
  chat text not null,
  time real not null,
  role text not null check (role in ('user', 'assistant')),
  text text not null default '',
  image_path text,
  meta text
);
create index if not exists messages_chat_time on messages (chat, time);

-- Every message of a watched chat as the transport gave it (JSON), with what the bot made of it: its transcription,
-- the group judge's verdict (on the last message of a burst), and its row in `messages`, the line the model reads
create table if not exists events (
  id integer primary key,
  key text unique,
  chat text not null,
  event text not null,
  msg_id integer,
  stt text,
  decision text
);
create index if not exists events_chat on events (chat, id);
create table if not exists history_floor (chat text primary key, since real not null);
create table if not exists switches (chat text primary key, on_ integer not null, at real not null);

-- Messages taken from the transport whose turn is not over yet, for a restart to pick up (wxbot/app/pipeline.py)
create table if not exists inbox (
  id integer primary key autoincrement,
  key text not null unique,
  chat text not null,
  event text not null,
  state text not null default 'queued' check (state in ('queued', 'held', 'sending')),
  resumed integer not null default 0,
  at real not null
);

-- Long-term per-chat memory (allowlisted chats, 开启 messages only)
create table if not exists memory_facts (
  id integer primary key,
  chat text not null,
  category text not null check (category in ('member', 'fact', 'ongoing', 'preference')),
  subject text not null default '',
  content text not null,
  valid_until real,
  status text not null default 'active' check (status in ('active', 'archived')),
  source_msg_id integer,
  created_at real not null,
  updated_at real not null
);
create index if not exists memory_facts_chat on memory_facts (chat, status, category);

create table if not exists memory_episodes (
  id integer primary key,
  chat text not null,
  period_start real not null,
  period_end real not null,
  day text not null,
  title text not null,
  summary text not null,
  entities text not null default '',
  source_type text not null default 'auto',
  created_at real not null
);
create index if not exists memory_episodes_chat_day on memory_episodes (chat, day);
create index if not exists memory_episodes_chat_end on memory_episodes (chat, period_end);

-- Strictly isolated raw index: only populated for 开启 messages of memory-enabled chats
create table if not exists memory_raw_docs (
  msg_id integer primary key,
  chat text not null,
  time real not null,
  role text not null default 'user',
  text text not null
);
create index if not exists memory_raw_docs_chat_time on memory_raw_docs (chat, time);

create table if not exists memory_cursors (
  chat text primary key,
  last_msg_id integer not null default 0,
  last_extract_at real not null default 0,
  last_compact_day text not null default ''
);

-- Proactive reminders & solar/lunar anniversaries, and scheduled plugin pushes (e.g. kind 'weather': written
-- and kept in sync by plugins, keyed by source_key; payload holds the event)
create table if not exists reminders (
  id integer primary key,
  chat text not null,
  kind text not null,
  title text not null,
  target_who text not null default '',
  trigger_at real,
  calendar_type text not null default 'solar' check (calendar_type in ('solar', 'lunar')),
  repeat_rule text,
  pre_check integer not null default 1,
  allow_quiet_hours integer not null default 0,
  status text not null default 'pending',
  source_msg_id integer,
  context_note text not null default '',
  created_at real not null,
  updated_at real not null,
  last_fired_at real,
  source_key text,
  payload text not null default ''
);
create index if not exists reminders_due on reminders (status, trigger_at);
create index if not exists reminders_chat on reminders (chat, status, trigger_at);
create unique index if not exists reminders_source on reminders (chat, source_key) where source_key is not null;

-- Per-chat dynamic plugin watchlist (e.g. market tickers, news keywords/feeds, or future plugins)
create table if not exists watch_items (
  id integer primary key,
  chat text not null,
  watcher text not null,
  item_key text not null,
  label text not null default '',
  params text not null default '{}',
  enabled integer not null default 1,
  created_at real not null,
  unique (chat, watcher, item_key)
);
create index if not exists watch_items_chat on watch_items (chat, watcher, enabled);

-- Proactive delivery audit log & dedup store
create table if not exists proactive_log (
  id integer primary key,
  chat text not null,
  source text not null,
  dedup_key text not null,
  status text not null,
  summary text not null default '',
  reason text not null default '',
  created_at real not null
);
create index if not exists proactive_log_dedup on proactive_log (chat, source, dedup_key, created_at);
create index if not exists proactive_log_chat_time on proactive_log (chat, created_at);

-- Persistent watcher snapshots / checkpoints (e.g. last weather snapshot, seen news ids)
create table if not exists watcher_state (
  key text primary key,
  value text not null,
  updated_at real not null
);

-- Sticker / emoji catalog (type 47): synced from WeChat emoticon.db + received in 开启 chats
create table if not exists stickers (
  md5 text primary key,
  file_len integer not null default 0,
  emoji_type integer not null default 2,
  product_id text not null default '',
  source text not null default 'received',
  official_desc text not null default '',
  attached_text text not null default '',
  summary text not null default '',
  tags text not null default '',
  media_path text not null default '',
  cdn_url text not null default '',
  encrypt_url text not null default '',
  aes_key text not null default '',
  extern_url text not null default '',
  thumb_url text not null default '',
  sendable integer not null default 1,
  seen_count integer not null default 0,
  sent_count integer not null default 0,
  last_seen_at real not null default 0,
  last_sent_at real not null default 0,
  created_at real not null,
  updated_at real not null
);
create index if not exists stickers_sendable on stickers (sendable, updated_at desc);

-- Model API calls and their tokens (ai.usage), written by monitor.py and the local pages
create table if not exists model_usage (
  id integer primary key,
  at real not null,
  provider text not null,
  api text not null,
  model text not null,
  kind text not null,
  feature text not null,
  action text not null,
  chat text not null,
  input_tokens integer not null,
  output_tokens integer not null,
  cached_tokens integer not null,
  reasoning_tokens integer not null,
  latency_ms integer not null,
  ok integer not null,
  error text not null default ''
);
create index if not exists model_usage_at on model_usage (at);
"""

STICKER_SOURCE_RANK = {"received": 0, "wechat_store": 1, "wechat_fav": 2}
# watcher_state key: {[chat_profiles] key: [chat ids]} as the running bot resolved them (the panel uses it)
PROFILE_IDS_KEY = "chat_profiles:ids"
# watcher_state key: last config load/reload reported by the running bot ({applied_at, local_mtime, base_mtime, pid, ok, error})
CONFIG_APPLIED_KEY = "config:applied"
SENDER_STATUS_KEY = "sender:status"  # {status: attached | ready | detached, at, pid}: for the /agent 概览

_QUERY_SPLIT = re.compile(r"[\s,，。、;；:：?!？！/()（）\[\]【】\"'“”‘’]+")


def _query_terms(query: str) -> list[str]:
    """Lowercased search terms, each once."""
    return list(dict.fromkeys(p.lower() for p in _QUERY_SPLIT.split(query or "") if p.strip()))


def _history_row(r) -> dict | None:
    """A messages row as the reply's history sees it; None for an unconfirmed send of the bot's."""
    rid, t, role, x, i, meta = r
    mm = None
    if meta:
        try:
            mm = json.loads(meta)
        except ValueError:
            mm = None
    mm = mm if isinstance(mm, dict) else {}
    if role == "assistant" and mm.get("uncertain"):
        return None  # unconfirmed send: keep out of confirmed LLM assistant context
    row = dict(id=rid, time=t, role=role, text=x, image_path=i)
    if isinstance(mm.get("file"), dict):
        f = mm["file"]
        row["file"] = {**f, "time": f.get("time") or t}
    if isinstance(mm.get("svg"), str) and mm["svg"]:
        row["svg"] = mm["svg"]
    if sid := mm.get("server_id") or mm.get("new_msg_id"):
        row["server_id"] = str(sid)
    if isinstance(mm.get("record"), dict):  # a forwarded chat record with pictures (features/records.py)
        row["record"] = mm["record"]
    if mm.get("quote_ref"):
        row["quote_ref"] = str(mm["quote_ref"])
    if isinstance(mm.get("media"), dict):  # a 视频号 or chat video: what deep analysis needs to fetch it again
        row["media"] = {**mm["media"], **({"video_path": mm["video_path"]} if mm.get("video_path") else {})}
    return row


_CREATE_TABLE_RE = re.compile(r"create\s+(?:virtual\s+)?table\b", re.I)


def _strip_sql_comments(sql: str) -> str:
    s = sql.lstrip()
    while s.startswith(("--", "/*")):
        if s.startswith("--"):
            s = s.partition("\n")[2]
        else:
            _, sep, rest = s[2:].partition("*/")
            s = rest if sep else ""
        s = s.lstrip()
    return s


def _split_sql(sql: str) -> list[str]:
    """Split a DDL script into single statements so it can run inside BEGIN IMMEDIATE
    (unlike Connection.executescript, which implicitly commits any open transaction)."""
    stmts: list[str] = []
    buf = ""
    for chunk in sql.split(";"):
        if not buf and not chunk.strip():
            continue
        buf = f"{buf}{chunk};"
        if sqlite3.complete_statement(buf):
            if _strip_sql_comments(buf).strip("; \t\r\n"):
                stmts.append(buf)
            buf = ""
    if _strip_sql_comments(buf).strip("; \t\r\n"):
        stmts.append(buf)
    return stmts


def _migrate_v1(db: sqlite3.Connection) -> None:
    """Baseline v1 anchor for pre-versioning (user_version == 0) databases.

    To evolve the schema later, update `SCHEMA` to the latest layout, append `_migrate_vN(db)`
    to `MIGRATIONS` (which bumps `SCHEMA_VERSION`), and update the schema digest test in
    `tests/test_store_migrations.py`.

    Invariants for future migrations:
    - Migrations run inside a `BEGIN IMMEDIATE` transaction; use `db.execute(...)` only (never
      `db.executescript(...)`, which implicitly commits).
    - Path 2 creates any missing tables from the latest `SCHEMA` BEFORE running `MIGRATIONS[ver:]`,
      then creates indexes AFTER. Therefore, a migration that `ALTER TABLE ... ADD COLUMN` on a
      table introduced after v1 must tolerate that column already existing (e.g. check
      `PRAGMA table_info(<table>)` first) so multi-step upgrades from v1 stay idempotent.
    """


def _migrate_v2(db: sqlite3.Connection) -> None:
    """v2 adds the `inbox` table, which SCHEMA creates; no existing table changes."""


_BRIEF_LINE = re.compile(r"\n简介(?:（[^）]*）)?：([^\n]+)")


def _read_jsonl(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:  # one damaged byte must not stop the upgrade
            lines = f.read().split("\n")  # not splitlines(): a message may hold a U+2028
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:  # blank, or cut off by a crash
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def _migrate_v3(db: sqlite3.Connection) -> None:
    """v3 keeps in `events` what messages.jsonl, voice_stt.jsonl and group_decisions.jsonl held, and a message's 简介
    in its meta (`briefs`) besides its text. Takes the files beside this database over, once; they stay as they are,
    and nothing reads or writes them any more."""
    path = next((f for _, name, f in db.execute("pragma database_list") if name == "main"), "")
    folder = os.path.dirname(path) if path else None
    for mid, text, meta in db.execute("select id, text, meta from messages where text like '%简介%' "
                                      "and (meta is null or json_valid(meta))").fetchall():
        if briefs := [b.strip() for b in _BRIEF_LINE.findall(text)]:
            db.execute("update messages set meta = ? where id = ?",
                       (json.dumps({**json.loads(meta or "{}"), "briefs": briefs}, ensure_ascii=False), mid))
    if folder is None:
        return
    rows = {}  # (chat, local_id) -> its row in messages
    for mid, chat, lid in db.execute("select id, chat, json_extract(meta, '$.local_id') from messages "
                                     "where json_valid(meta)").fetchall():
        if lid is not None:
            rows[chat, str(lid)] = mid
    stt = {r["key"]: r for r in _read_jsonl(os.path.join(folder, "voice_stt.jsonl")) if r.get("key")}
    decisions: dict[tuple, dict] = {}
    for r in _read_jsonl(os.path.join(folder, "group_decisions.jsonl")):
        if r.get("chat") and r.get("ids"):
            at = r["chat"], str(r["ids"][-1])
            if (d := _decided(decisions.get(at), {k: v for k, v in r.items() if k not in ("chat", "new")})):
                decisions[at] = d
    n = 0
    dump = lambda v: json.dumps(v, ensure_ascii=False) if v else None
    for ev in _read_jsonl(os.path.join(folder, "messages.jsonl")):
        if not ev.get("chat"):
            continue
        at = ev["chat"], str(ev.get("local_id"))
        heard = stt.get(os.path.basename(ev["voice_path"])) if ev.get("voice_path") else None
        n += db.execute("insert into events (key, chat, event, msg_id, stt, decision) values (?, ?, ?, ?, ?, ?) "
                        "on conflict(key) do nothing",
                        (Store.event_key(ev), ev["chat"], dump(ev), rows.get(at),
                         dump(heard if heard and heard.get("chat") == ev["chat"] else None),
                         dump(decisions.get(at)))).rowcount
    if n:
        log(f"bot.db: took over {n} messages from messages.jsonl, with their transcriptions and verdicts; "
            "the .jsonl files are no longer used")


def _decided(cur: dict | None, new: dict) -> dict | None:
    """The judge's verdict on a burst after `new`: a verdict, or an error, stands by itself; a bare `skipped` (the reply
    model backed out) is said of the verdict before it."""
    if new.get("verdict") is None and not new.get("error"):
        return {**cur, "skipped": new.get("skipped")} if cur else None
    return new


MIGRATIONS = (_migrate_v1, _migrate_v2, _migrate_v3)
SCHEMA_VERSION = len(MIGRATIONS)


class _LockedConnection(sqlite3.Connection):
    """Connection whose close() serializes with Store.lock so a background thread executing a
    query cannot race close() and segfault CPython's _sqlite3 extension."""

    _store_lock = None

    def close(self) -> None:
        lock = self._store_lock
        if lock is None:
            super().close()
            return
        with lock:
            super().close()


class Store:
    NO_CHANGE = object()

    def __init__(self, path):
        if path != ":memory:":  # a fresh checkout has no data/ yet
            os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None, timeout=10.0, factory=_LockedConnection
        )
        self.db._store_lock = self.lock
        try:
            self.db.execute("pragma busy_timeout=5000")
            self._check_version(self._user_version(), len(MIGRATIONS))
            self._enable_wal()
            self._apply_migrations()
        except BaseException:
            self.db.close()
            raise

    def _enable_wal(self) -> None:
        # Switching a fresh DB from rollback journal to WAL upgrades SHARED -> EXCLUSIVE, which can
        # return SQLITE_BUSY immediately (bypassing busy_timeout) if two processes open at once.
        for attempt in range(8):
            try:
                self.db.execute("pragma journal_mode=wal")
                return
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() or attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1))

    def _user_version(self) -> int:
        return int(self.db.execute("pragma user_version").fetchone()[0])

    def _has_table(self, name: str) -> bool:
        return self.db.execute(
            "select 1 from sqlite_master where type = 'table' and name = ?", (name,)
        ).fetchone() is not None

    @staticmethod
    def _check_version(ver: int, target: int) -> None:
        if ver > target:
            raise RuntimeError(
                f"Database schema version {ver} is newer than supported version {target}; "
                "upgrade wxbot before opening this database."
            )
        if ver < 0:
            raise RuntimeError(f"Invalid database schema version {ver} (expected 0..{target}).")

    def _apply_migrations(self, migrations=None, schema: str | None = None) -> None:
        """Bring the database up to `len(migrations)` via PRAGMA user_version (multi-process safe)."""
        steps = MIGRATIONS if migrations is None else tuple(migrations)
        ddl = SCHEMA if schema is None else schema
        target = len(steps)
        with self.lock:
            ver = self._user_version()
            self._check_version(ver, target)
            if ver == target:
                return
            with self.transaction():
                # Re-read under BEGIN IMMEDIATE in case another process already upgraded the DB.
                ver = self._user_version()
                self._check_version(ver, target)
                if ver == target:
                    return
                stmts = _split_sql(ddl)
                if ver == 0 and not self._has_table("messages"):
                    # Path 1: fresh empty database -> build latest schema directly.
                    for stmt in stmts:
                        self.db.execute(stmt)
                    self.db.execute(f"pragma user_version = {target}")
                    return
                # Path 2: existing database -> ensure new tables exist, run pending migrations, then indexes.
                tables = [s for s in stmts if _CREATE_TABLE_RE.match(_strip_sql_comments(s))]
                others = [s for s in stmts if not _CREATE_TABLE_RE.match(_strip_sql_comments(s))]
                for stmt in tables:
                    self.db.execute(stmt)
                for step, fn in enumerate(steps[ver:], start=ver + 1):
                    fn(self.db)
                    self.db.execute(f"pragma user_version = {step}")
                for stmt in others:
                    self.db.execute(stmt)

    REMINDER_COLS = ("id, chat, kind, title, target_who, trigger_at, calendar_type, repeat_rule, pre_check, "
                     "allow_quiet_hours, status, source_msg_id, context_note, created_at, updated_at, "
                     "last_fired_at, source_key, payload")
    FACT_COLS = "id, chat, category, subject, content, valid_until, status, source_msg_id, created_at, updated_at"
    EPISODE_COLS = "id, chat, period_start, period_end, day, title, summary, entities, source_type, created_at"
    STICKER_COLS = (
        "md5, file_len, emoji_type, product_id, source, official_desc, attached_text, summary, tags, "
        "media_path, cdn_url, encrypt_url, aes_key, extern_url, thumb_url, sendable, "
        "seen_count, sent_count, last_seen_at, last_sent_at, created_at, updated_at"
    )

    @contextlib.contextmanager
    def transaction(self):
        """Run multiple writes atomically on the single connection under the store lock."""
        with self.lock:
            if self.db.in_transaction:
                yield
                return
            self.db.execute("begin immediate")
            try:
                yield
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("rollback")
                raise
            else:
                if self.db.in_transaction:
                    self.db.execute("commit")

    # ---- existing cursor / message / switch state --------------------------
    def cursor(self, key):
        with self.lock:
            row = self.db.execute("select local_id from cursors where key = ?", (key,)).fetchone()
        return row and row[0]

    def set_cursor(self, key, local_id):
        with self.lock:
            self.db.execute("insert into cursors values (?, ?) on conflict(key) do update set "
                            "local_id = max(local_id, excluded.local_id)", (key, local_id))

    def add(self, chat, role, text, image_path=None, at=None, **meta):
        with self.lock:
            cur = self.db.execute("insert into messages (chat, time, role, text, image_path, meta) values (?,?,?,?,?,?)",
                                  (chat, at or time.time(), role, text, image_path,
                                   json.dumps(meta, ensure_ascii=False) if meta else None))
            return cur.lastrowid

    def briefs(self, msg_id) -> list[str]:
        """The 简介 a message has so far (add_brief)."""
        with self.lock:
            row = self.db.execute("select json_extract(meta, '$.briefs') from messages where id = ?", (msg_id,)).fetchone()
        return json.loads(row[0]) if row and row[0] else []

    # ---- events: every message as it came, with what the bot made of it --------
    @staticmethod
    def event_key(ev: dict) -> str | None:
        """What tells a message from every other one; None when the transport gave it no ID."""
        ident = [ev.get(k) for k in ("local_id", "server_id", "message_id")]
        return json.dumps([ev["chat"], *ident], ensure_ascii=False) if any(ident) else None

    def event_add(self, ev: dict) -> int:
        """Keep a message as the transport gave it (its keys starting with _ are the pipeline's); the one there when
        it comes again."""
        key = self.event_key(ev)
        with self.lock:
            cur = self.db.execute("insert into events (key, chat, event) values (?, ?, ?) on conflict(key) do nothing",
                                  (key, ev["chat"], json.dumps({k: v for k, v in ev.items() if not k.startswith("_")},
                                                               ensure_ascii=False)))
            if cur.rowcount == 1:
                return cur.lastrowid
            return self.db.execute("select id from events where key = ?", (key,)).fetchone()[0]

    def event_recorded(self, eid: int, msg_id: int) -> None:
        with self.lock:
            self.db.execute("update events set msg_id = ? where id = ?", (msg_id, eid))

    def event_heard(self, eid: int, stt: dict) -> None:
        """How a voice was transcribed: text, error, steps, optional candidates / meta (wxbot/media/stt.py)."""
        with self.lock:
            self.db.execute("update events set stt = ? where id = ?", (json.dumps(stt, ensure_ascii=False), eid))

    def event_decided(self, eid: int, decision: dict) -> None:
        """The judge's verdict on the burst that ends with this message."""
        with self.transaction():
            row = self.db.execute("select decision from events where id = ?", (eid,)).fetchone()
            if row and (d := _decided(json.loads(row[0]) if row[0] else None, decision)):
                self.db.execute("update events set decision = ? where id = ?", (json.dumps(d, ensure_ascii=False), eid))

    def last_self_sender(self) -> str:
        """The account the newest message sent by hand came from, '' when there is none."""
        with self.lock:
            row = self.db.execute("select json_extract(event, '$.sender') from events where json_extract(event, '$.is_self') "
                                  "and coalesce(json_extract(event, '$.sender'), '') != '' order by id desc limit 1").fetchone()
        return str(row[0]) if row else ""

    # ---- inbox: messages whose turn is not over ------------------------------
    # queued: to be answered (or only recorded) · held: its reply waits until the transport can send · sending: its
    # reply is on its way, or went out
    def inbox_add(self, key: str, chat: str, event: dict) -> int | None:
        """Keep a message until its turn is over (inbox_done). None when it is there already: the transport gave it
        twice."""
        with self.lock:
            cur = self.db.execute("insert into inbox (key, chat, event, at) values (?, ?, ?, ?) on conflict(key) do nothing",
                                  (key, chat, json.dumps(event, ensure_ascii=False), time.time()))
            return cur.lastrowid if cur.rowcount == 1 else None

    def inbox_update(self, iid: int, event: dict) -> None:
        with self.lock:
            self.db.execute("update inbox set event = ? where id = ?", (json.dumps(event, ensure_ascii=False), iid))

    def inbox_mark(self, ids, state: str) -> None:
        with self.lock:
            self.db.execute(f"update inbox set state = ? where id in ({', '.join('?' * len(ids))})", (state, *ids))

    def inbox_done(self, ids, held: bool = False) -> None:
        """These messages' turn is over. One whose reply is held stays until that is sent or dropped (held=True)."""
        with self.lock:
            self.db.execute(f"delete from inbox where id in ({', '.join('?' * len(ids))})"
                            + ("" if held else " and state != 'held'"), tuple(ids))

    def inbox_take(self) -> list[dict]:
        """What a stop left in the inbox, oldest first: {id, chat, event (None: unreadable), state, resumed: how often
        a restart has picked it up before}. Counts this time, and what was held waits for its turn like the rest."""
        with self.transaction():
            rows = self.db.execute("select id, chat, event, state, resumed from inbox order by id").fetchall()
            self.db.execute("update inbox set resumed = resumed + 1, "
                            "state = case state when 'held' then 'queued' else state end")
        out = []
        for iid, chat, event, state, resumed in rows:
            try:
                ev = json.loads(event)
            except ValueError:
                ev = None
            out.append(dict(id=iid, chat=chat, event=ev if isinstance(ev, dict) else None, state=state, resumed=resumed))
        return out

    def redact_by_meta(self, chat: str, key: str, value: str, text: str, *, prefix: str = "") -> list[str]:
        """Replace the text of `chat`'s messages whose meta `key` is `value` (or starts with `prefix`, when given),
        there and in memory_raw_docs, and drop their image. Returns the image paths, for the caller to delete."""
        with self.transaction():
            rows = [(mid, path) for mid, path, got in self.db.execute(
                "select id, image_path, json_extract(meta, ?) from messages where chat = ? and meta is not null "
                "and json_extract(meta, ?) is not null", (f"$.{key}", chat, f"$.{key}")).fetchall()
                if got == value or (prefix and str(got).startswith(prefix))]
            for mid, _ in rows:
                self.db.execute("update messages set text = ?, image_path = null where id = ?", (text, mid))
                self.db.execute("update memory_raw_docs set text = ? where msg_id = ?", (text, mid))
        return [path for _, path in rows if path]

    def scrub_memory(self, chat: str, redact: Callable[[str], str], drop_fact: Callable[[dict], bool]) -> int:
        """Take something out of `chat`'s long-term memory: delete the facts `drop_fact` picks, and run the episodes and
        the raw index through `redact` (the messages themselves stay). Returns how many entries changed."""
        n = 0
        with self.transaction():
            for f in self.list_facts(chat, status=None):
                if drop_fact(f):
                    n += self.delete_fact(f["id"])
            for table, key, cols in (("memory_episodes", "id", ("title", "summary", "entities")),
                                     ("memory_raw_docs", "msg_id", ("text",))):
                for rid, *old in self.db.execute(f"select {key}, {', '.join(cols)} from {table} where chat = ?",
                                                 (chat,)).fetchall():
                    new = [redact(t) for t in old]
                    if new != old:
                        self.db.execute(f"update {table} set {', '.join(f'{c} = ?' for c in cols)} where {key} = ?",
                                        (*new, rid))
                        n += 1
        return n

    def append_text(self, msg_id, suffix, **meta):
        """Add to a message after the fact (a shared link's or video's 简介), in the history and its
        memory_raw_docs row. Optional `meta` keys (e.g. video_path) are merged into messages.meta."""
        with self.transaction():
            self.db.execute("update messages set text = text || ? where id = ?", (suffix, msg_id))
            self.db.execute("update memory_raw_docs set text = text || ? where msg_id = ?", (suffix, msg_id))
            extra = {k: v for k, v in meta.items() if v is not None}
            if extra:
                row = self.db.execute("select meta from messages where id = ?", (msg_id,)).fetchone()
                if row is not None:
                    cur = json.loads(row[0] or "{}")
                    cur.update(extra)
                    self.db.execute("update messages set meta = ? where id = ?",
                                    (json.dumps(cur, ensure_ascii=False), msg_id))

    def replace_text(self, msg_id, new_text, **meta):
        """Replace a message's text after async enrichment (e.g. '[表情]' -> '[表情包] ...') in both
        `messages` and `memory_raw_docs`, and merge any optional `meta` keys into messages.meta."""
        with self.transaction():
            self.db.execute("update messages set text = ? where id = ?", (new_text, msg_id))
            self.db.execute("update memory_raw_docs set text = ? where msg_id = ?", (new_text, msg_id))
            extra = {k: v for k, v in meta.items() if v is not None}
            if extra:
                row = self.db.execute("select meta from messages where id = ?", (msg_id,)).fetchone()
                if row is not None:
                    cur = json.loads(row[0] or "{}")
                    cur.update(extra)
                    self.db.execute("update messages set meta = ? where id = ?",
                                    (json.dumps(cur, ensure_ascii=False), msg_id))

    def add_brief(self, msg_id, brief: str, about: str = "", **meta):
        """The 简介 of what a message shares: a line of its text, for the model, and one of its meta `briefs`, for the
        chat view. about: which of several links it is of."""
        with self.transaction():
            self.append_text(msg_id, f"\n简介{f'（{about}）' if about else ''}：{brief}",
                             briefs=[*self.briefs(msg_id), brief], **meta)

    def has_messages(self) -> bool:
        with self.lock:
            return self.db.execute("select 1 from messages limit 1").fetchone() is not None

    def has_chat(self, chat: str) -> bool:
        with self.lock:
            return self.db.execute("select 1 from messages where chat = ? limit 1", (chat,)).fetchone() is not None

    def history(self, chat, since):
        with self.lock:
            rows = self.db.execute("select id, time, role, text, image_path, meta from messages "
                                   "where chat = ? and time >= ? order by id", (chat, since)).fetchall()
        return [row for row in map(_history_row, rows) if row is not None]

    def quoted_rows(self, chat, server_ids, before) -> list[dict]:
        """History rows (as history() gives them) of the messages with these WeChat server IDs that were said before
        `before` (outside a reply's window) but not before the history floor: what was said while 关闭 stays out."""
        ids = [str(s) for s in server_ids if s]
        if not ids:
            return []
        with self.lock:
            rows = self.db.execute(
                "select id, time, role, text, image_path, meta from messages where chat = ? and time >= ? and time < ? "
                "and (" + " or ".join("meta like ?" for _ in ids) + ") order by id",
                (chat, self.history_floor(chat), before, *(f"%{s}%" for s in ids))).fetchall()
        out = []
        for row in map(_history_row, rows):
            if row is not None and row.get("server_id") in ids:
                out.append(row)
        return out

    def said(self, chat, server_id: str) -> str:
        """What the message with WeChat's `server_id` says, on one line, without its sender; '' when unknown, or said
        before the history floor: what was said while 关闭 must not reach the LLM through a later quote."""
        with self.lock:
            rows = self.db.execute("select role, text, meta from messages where chat = ? and time >= ? and meta like ? "
                                   "order by id desc limit 5",
                                   (chat, self.history_floor(chat), f"%{server_id}%")).fetchall()
        for role, text, meta in rows:
            m = json.loads(meta)
            if server_id in (str(m.get("server_id")), str(m.get("new_msg_id"))):  # a bot's picture has the latter
                if role == "user" and is_group_chat(chat):
                    text = text.partition("：")[2] or text  # _ingest puts the name first
                text = " ".join(text.split())
                return text if len(text) <= 200 else text[:200] + "…"
        return ""

    def previous(self, chat, row_id):
        """The message just before row `row_id` in `chat`: dict(time, role, meta), or None."""
        with self.lock:
            row = self.db.execute("select time, role, meta from messages where chat = ? and id < ? "
                                  "order by id desc limit 1", (chat, row_id)).fetchone()
        if row is None:
            return None
        try:
            meta = json.loads(row[2]) if row[2] else {}
        except ValueError:
            meta = {}
        return dict(time=row[0], role=row[1], meta=meta if isinstance(meta, dict) else {})

    def enabled(self, chat):
        """True / False once the chat was switched with 开启 / 关闭; None before (config decides)."""
        with self.lock:
            row = self.db.execute("select on_ from switches where chat = ?", (chat,)).fetchone()
        return None if row is None else bool(row[0])

    def is_on(self, chat, mode):
        """开启 / 关闭 if the chat was switched, else its configured reply mode decides."""
        s = self.enabled(chat)
        return mode in ("always", "mention") if s is None else s

    def set_enabled(self, chat, on, at=None):
        with self.lock:
            self.db.execute("insert into switches values (?, ?, ?) on conflict(chat) do update set "
                            "on_ = excluded.on_, at = excluded.at", (chat, int(on), at or time.time()))

    def history_floor(self, chat):
        """The LLM sees nothing older than this (set by 开启)."""
        with self.lock:
            row = self.db.execute("select since from history_floor where chat = ?", (chat,)).fetchone()
        return row[0] if row else 0.0

    def set_history_floor(self, chat, since):
        with self.lock:
            self.db.execute("insert into history_floor values (?, ?) on conflict(chat) do update set "
                            "since = excluded.since", (chat, since))

    def bot_spoke_after(self, chat, at) -> bool:
        with self.lock:
            return self.db.execute("select 1 from messages where chat = ? and role = 'assistant' and time > ? limit 1",
                                   (chat, at)).fetchone() is not None

    def replies_since(self, chat, since):
        with self.lock:
            return self.db.execute("select count(*) from messages where chat = ? and role = 'assistant' "
                                   "and time >= ? and json_extract(meta, '$.type') is not 'emoji' "
                                   "and json_extract(meta, '$.paired') is null",
                                   (chat, since)).fetchone()[0]

    def reply_wait(self, chat, per_minute: int, now: float) -> float:
        """Seconds until replies_since() of the last minute is below `per_minute` again; 0 when it is."""
        with self.lock:
            row = self.db.execute("select time from messages where chat = ? and role = 'assistant' and time >= ? "
                                  "and json_extract(meta, '$.type') is not 'emoji' "
                                  "and json_extract(meta, '$.paired') is null order by time desc limit 1 offset ?",
                                  (chat, now - 60, max(per_minute, 1) - 1)).fetchone()
        return row[0] + 60.1 - now if row else 0.0

    def voices(self, chat, since):
        """Transcribed voices ("[语音] …") received after `since`: (count, time of the newest or 0)."""
        with self.lock:
            n, newest = self.db.execute("select count(*), max(time) from messages where chat = ? and role = 'user' "
                                        "and time > ? and json_extract(meta, '$.type') = 'voice' "
                                        "and instr(text, '[语音] ') > 0", (chat, since)).fetchone()
        return n, newest or 0.0

    def last_summary(self, chat):
        """Where the bot's last chat summary ended (meta.upto, just after the newest line it covered), 0 if none."""
        with self.lock:
            row = self.db.execute("select max(coalesce(json_extract(meta, '$.upto'), time)) from messages "
                                  "where chat = ? and role = 'assistant' and json_extract(meta, '$.summary') "
                                  "is not null", (chat,)).fetchone()
        return row[0] or 0.0

    def auto_replies(self, chat, since):
        """Unprompted group replies (meta.auto = the judge's rule) since `since`: [(time, rule)], oldest first."""
        with self.lock:
            rows = self.db.execute("select time, json_extract(meta, '$.auto') from messages where chat = ? "
                                   "and role = 'assistant' and time >= ? and json_extract(meta, '$.auto') "
                                   "is not null order by time", (chat, since)).fetchall()
        return [(t, k) for t, k in rows]

    # ---- memory raw docs & extraction cursors ------------------------------
    def add_memory_raw(self, msg_id: int, chat: str, at: float, role: str, text: str):
        """Index one 开启 message of an allowlisted chat into memory_raw_docs (once per message)."""
        with self.lock:
            self.db.execute(
                "insert into memory_raw_docs (msg_id, chat, time, role, text) values (?, ?, ?, ?, ?) "
                "on conflict(msg_id) do nothing",
                (msg_id, chat, at, role, text),
            )

    def drop_memory_raw(self, msg_ids) -> None:
        """Take messages out of memory_raw_docs again: they are nothing to remember."""
        with self.lock, self.transaction():
            self.db.executemany("delete from memory_raw_docs where msg_id = ?", [(i,) for i in msg_ids])

    def unextracted_raw(self, chat: str, after_msg_id: int = 0, limit: int = 200) -> list[dict]:
        """What memory has not read yet, up to the first message whose turn is not over (still in the inbox): the turn
        may take it out again (drop_memory_raw). A held reply's turn has decided that."""
        with self.lock:
            rows = self.db.execute(
                "select msg_id, time, role, text from memory_raw_docs "
                "where chat = ? and msg_id > ? and msg_id < coalesce((select min(json_extract(event, '$._row_id')) "
                "from inbox where chat = ? and state != 'held' and json_valid(event)), 9e18) order by msg_id limit ?",
                (chat, after_msg_id, chat, limit),
            ).fetchall()
        return [dict(id=r[0], time=r[1], role=r[2], text=r[3]) for r in rows]

    def memory_cursor(self, chat: str) -> dict:
        with self.lock:
            row = self.db.execute(
                "select last_msg_id, last_extract_at, last_compact_day from memory_cursors where chat = ?",
                (chat,),
            ).fetchone()
        if not row:
            return {"last_msg_id": 0, "last_extract_at": 0.0, "last_compact_day": ""}
        return {"last_msg_id": row[0], "last_extract_at": row[1], "last_compact_day": row[2]}

    def set_memory_cursor(self, chat: str, last_msg_id: int | None = None, last_extract_at: float | None = None,
                          last_compact_day: str | None = None):
        with self.lock:
            cur = self.memory_cursor(chat)
            mid = cur["last_msg_id"] if last_msg_id is None else max(cur["last_msg_id"], int(last_msg_id))
            eat = cur["last_extract_at"] if last_extract_at is None else float(last_extract_at)
            cday = cur["last_compact_day"] if last_compact_day is None else str(last_compact_day)
            self.db.execute(
                "insert into memory_cursors (chat, last_msg_id, last_extract_at, last_compact_day) "
                "values (?, ?, ?, ?) on conflict(chat) do update set "
                "last_msg_id = excluded.last_msg_id, last_extract_at = excluded.last_extract_at, "
                "last_compact_day = excluded.last_compact_day",
                (chat, mid, eat, cday),
            )

    # ---- core memory facts -------------------------------------------------
    @staticmethod
    def _fact_row(r) -> dict:
        return dict(zip(Store.FACT_COLS.split(", "), r))

    def list_facts(self, chat: str, status: str | None = "active") -> list[dict]:
        """`status` None: active and archived."""
        sql = f"select {self.FACT_COLS} from memory_facts where chat = ?"
        params: list = [chat]
        if status:
            sql += " and status = ?"
            params.append(status)
        sql += " order by status, category, updated_at desc, id desc"
        with self.lock:
            rows = self.db.execute(sql, params).fetchall()
        return [self._fact_row(r) for r in rows]

    def add_fact(self, chat: str, category: str, content: str, subject: str = "",
                 valid_until: float | None = None, source_msg_id: int | None = None, at: float | None = None) -> int:
        now = time.time() if at is None else at
        cat = category if category in ("member", "fact", "ongoing", "preference") else "fact"
        with self.lock:
            cur = self.db.execute(
                "insert into memory_facts (chat, category, subject, content, valid_until, status, "
                "source_msg_id, created_at, updated_at) values (?, ?, ?, ?, ?, 'active', ?, ?, ?)",
                (chat, cat, subject.strip(), content.strip(), valid_until, source_msg_id, now, now),
            )
            return cur.lastrowid

    def update_fact(self, fact_id: int, **fields) -> bool:
        allowed = {"category", "subject", "content", "valid_until", "status"}
        clean = {k: v for k, v in fields.items() if k in allowed}
        if not clean:
            return False
        if "category" in clean and clean["category"] not in ("member", "fact", "ongoing", "preference"):
            clean["category"] = "fact"
        clean["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in clean)
        with self.lock:
            cur = self.db.execute(f"update memory_facts set {cols} where id = ?", (*clean.values(), fact_id))
            return cur.rowcount > 0

    def delete_fact(self, fact_id: int) -> bool:
        with self.lock:
            cur = self.db.execute("delete from memory_facts where id = ?", (fact_id,))
            return cur.rowcount > 0

    def archive_expired_facts(self, chat: str, now: float | None = None) -> int:
        now = time.time() if now is None else now
        with self.lock:
            cur = self.db.execute(
                "update memory_facts set status = 'archived', updated_at = ? "
                "where chat = ? and status = 'active' and valid_until is not null and valid_until < ?",
                (now, chat, now),
            )
            return cur.rowcount

    # ---- episodic memory ---------------------------------------------------
    @staticmethod
    def _episode_row(r) -> dict:
        return dict(zip(Store.EPISODE_COLS.split(", "), r))

    def add_episode(self, chat: str, period_start: float, period_end: float, day: str, title: str,
                    summary: str, entities: str = "", source_type: str = "auto", at: float | None = None) -> int:
        now = time.time() if at is None else at
        with self.lock:
            cur = self.db.execute(
                "insert into memory_episodes (chat, period_start, period_end, day, title, summary, entities, "
                "source_type, created_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (chat, period_start, period_end, day, title.strip(), summary.strip(), entities.strip(),
                 source_type, now),
            )
            return cur.lastrowid

    def list_episodes(self, chat: str, limit: int = 50, since: float = 0.0) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                f"select {self.EPISODE_COLS} from memory_episodes where chat = ? and period_end >= ? "
                "order by period_end desc, id desc limit ?", (chat, since, limit)).fetchall()
        return [self._episode_row(r) for r in rows]

    def episode_counts(self, chat: str) -> dict[str, int]:
        with self.lock:
            return dict(self.db.execute(
                "select day, count(*) from memory_episodes where chat = ? group by day", (chat,)))

    def episode_messages(self, chat: str, ep_id: int, offset: int, limit: int) -> list[dict]:
        """Indexed messages in this episode's time window, not necessarily the exact quotes it summarized."""
        with self.lock:
            rows = self.db.execute(
                "select m.msg_id, m.time, m.role, m.text from memory_episodes e "
                "join memory_raw_docs m on m.chat = e.chat and m.time between e.period_start and e.period_end "
                "where e.chat = ? and e.id = ? order by m.time, m.msg_id limit ? offset ?",
                (chat, ep_id, limit, offset)).fetchall()
        return [dict(id=r[0], time=r[1], role=r[2], text=r[3]) for r in rows]

    def episode_days_to_roll(self, chat: str, before_day: str, limit: int = 7) -> list[str]:
        """Finished days (before `before_day`, chat-local YYYY-MM-DD) that still have several episodes, newest first."""
        with self.lock:
            rows = self.db.execute(
                "select day from memory_episodes where chat = ? and day < ? group by day having count(*) >= 2 "
                "order by day desc limit ?", (chat, before_day, limit)).fetchall()
        return [r[0] for r in rows]

    def episodes_on_day(self, chat: str, day: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                f"select {self.EPISODE_COLS} from memory_episodes where chat = ? and day = ? order by period_start, id",
                (chat, day)).fetchall()
        return [self._episode_row(r) for r in rows]

    def delete_episode(self, ep_id: int) -> bool:
        with self.lock:
            cur = self.db.execute("delete from memory_episodes where id = ?", (ep_id,))
            return cur.rowcount > 0

    # ---- memory search ------------------------------------------------------
    def search_memory(self, chat: str, query: str = "", speaker: str = "", days_back: int | None = None,
                      limit: int = 8, now: float | None = None) -> dict:
        """Search a single chat's episodes and raw 开启 messages.

        Each query term is a case-insensitive substring (so 1-2 character Chinese words like '医院', '妈'
        match too). Hits rank by how many terms they contain, then by recency; without terms, the newest
        within `days_back` (and from `speaker`) come back."""
        now = time.time() if now is None else now
        since = (now - float(days_back) * 86400.0) if days_back else 0.0
        terms = _query_terms(query)
        spk = (speaker or "").strip()

        def search(table, cols, fields, time_col, row):
            sql = f"select {cols} from {table} where chat = ? and {time_col} >= ?"
            params: list = [chat, since]
            if spk:
                sql += " and (" + " or ".join(f"instr({f}, ?) > 0" for f in fields) + ")"
                params += [spk] * len(fields)
            if terms:
                hay = " || char(10) || ".join(f"lower({f})" for f in fields)
                sql += " and (" + " or ".join(f"instr({hay}, ?) > 0" for _ in terms) + ")"
                params += terms
            sql += f" order by {time_col} desc limit ?"
            params.append(200 if terms else limit)
            with self.lock:
                hits = [row(r) for r in self.db.execute(sql, params).fetchall()]

            def rank(h):
                hay = "\n".join(h[f] or "" for f in fields).lower()
                age_days = max(0.0, (now - h[time_col]) / 86400.0)
                return sum(t in hay for t in terms) + 1.0 / (1.0 + age_days / 30.0)
            return sorted(hits, key=rank, reverse=True)[:limit]

        return {
            "episodes": search("memory_episodes", self.EPISODE_COLS, ("title", "summary", "entities"),
                               "period_end", self._episode_row),
            "messages": search("memory_raw_docs", "msg_id, time, role, text", ("text",), "time",
                               lambda r: dict(id=r[0], time=r[1], role=r[2], text=r[3])),
        }

    # ---- reminders & anniversaries -----------------------------------------
    @staticmethod
    def _reminder_row(r) -> dict:
        d = dict(zip(Store.REMINDER_COLS.split(", "), r))
        d.update(repeat_rule=json.loads(d["repeat_rule"]) if d["repeat_rule"] else None,
                 payload=json.loads(d["payload"]) if d["payload"] else {},
                 pre_check=bool(d["pre_check"]), allow_quiet_hours=bool(d["allow_quiet_hours"]))
        return d

    def add_reminder(self, chat: str, kind: str, title: str, trigger_at: float | None, target_who: str = "",
                     calendar_type: str = "solar", repeat_rule=None, pre_check: bool = True,
                     allow_quiet_hours: bool = False, source_msg_id: int | None = None,
                     context_note: str = "", payload: dict | None = None, at: float | None = None) -> int:
        """payload {"look_up": true}: when it is due, the web is searched for `title` and the answer is the message."""
        now = time.time() if at is None else at
        rule_s = json.dumps(repeat_rule, ensure_ascii=False) if repeat_rule else None
        with self.lock:
            cur = self.db.execute(
                "insert into reminders (chat, kind, title, target_who, trigger_at, calendar_type, repeat_rule, "
                "pre_check, allow_quiet_hours, status, source_msg_id, context_note, created_at, updated_at, payload) "
                "values (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)",
                (chat, kind, title.strip(), target_who.strip(), trigger_at, calendar_type, rule_s,
                 int(pre_check), int(allow_quiet_hours), source_msg_id, context_note.strip(), now, now,
                 json.dumps(payload, ensure_ascii=False) if payload else ""),
            )
            return cur.lastrowid

    def get_reminder(self, rid: int) -> dict | None:
        with self.lock:
            r = self.db.execute(
                f"select {self.REMINDER_COLS} from reminders where id = ?",
                (rid,),
            ).fetchone()
        return self._reminder_row(r) if r else None

    def list_reminders(self, chat: str | None = None, status: str | None = None, limit: int = 200) -> list[dict]:
        sql = f"select {self.REMINDER_COLS} from reminders where 1=1"
        params: list = []
        if chat:
            sql += " and chat = ?"
            params.append(chat)
        if status:
            sql += " and status = ?"
            params.append(status)
        sql += " order by case when status = 'pending' then 0 else 1 end, coalesce(trigger_at, 9e18), id desc limit ?"
        params.append(limit)
        with self.lock:
            rows = self.db.execute(sql, params).fetchall()
        return [self._reminder_row(r) for r in rows]

    def due_reminders(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        with self.lock:
            rows = self.db.execute(
                f"select {self.REMINDER_COLS} from reminders "
                "where status = 'pending' and trigger_at is not null and trigger_at <= ? order by trigger_at, id",
                (now,),
            ).fetchall()
        return [self._reminder_row(r) for r in rows]

    def get_source_reminder(self, chat: str, source_key: str) -> dict | None:
        with self.lock:
            r = self.db.execute(f"select {self.REMINDER_COLS} from reminders where chat = ? and source_key = ?",
                                (chat, source_key)).fetchone()
        return self._reminder_row(r) if r else None

    def upsert_source_reminder(self, chat: str, kind: str, source_key: str, title: str, trigger_at: float,
                               payload: dict, allow_quiet_hours: bool = False, context_note: str = "",
                               at: float | None = None) -> tuple[int, bool]:
        """One row per (chat, source_key), ever: a watcher event becomes a pending reminder the first time it
        is seen; later polls refresh its title and payload while it is pending, but never its time (planned
        once, or moved by hand in the panel) and never revive it once sent, cancelled or disabled.
        Returns (id, created)."""
        now = time.time() if at is None else at
        payload_s = json.dumps(payload, ensure_ascii=False)
        with self.transaction():
            cur = self.get_source_reminder(chat, source_key)
            if cur:
                if cur["status"] == "pending":
                    self.db.execute("update reminders set title = ?, payload = ?, updated_at = ? where id = ?",
                                    (title.strip(), payload_s, now, cur["id"]))
                return cur["id"], False
            c = self.db.execute(
                "insert into reminders (chat, kind, title, trigger_at, pre_check, allow_quiet_hours, status, "
                "context_note, created_at, updated_at, source_key, payload) "
                "values (?, ?, ?, ?, 0, ?, 'pending', ?, ?, ?, ?, ?)",
                (chat, kind, title.strip(), trigger_at, int(allow_quiet_hours), context_note.strip(), now, now,
                 source_key, payload_s),
            )
            return c.lastrowid, True

    def source_keys(self, chat: str, kind: str) -> set[str]:
        """Every source_key ever scheduled for `chat` and `kind` (any status)."""
        with self.lock:
            rows = self.db.execute("select source_key from reminders where chat = ? and kind = ? "
                                   "and source_key is not null", (chat, kind)).fetchall()
        return {r[0] for r in rows}

    def cancel_source_reminders(self, chat: str, kind: str, prefixes: tuple[str, ...], keep: set[str],
                                status: str = "cancelled_by_source", at: float | None = None) -> list[dict]:
        """Pending `kind` rows of `chat` whose source_key starts with one of `prefixes` but is not in `keep`
        (the event is gone: alert lifted, forecast changed) -> `status`. Returns the rows cancelled."""
        now = time.time() if at is None else at
        gone = [r for r in self.list_reminders(chat, status="pending", limit=500)
                if r["kind"] == kind and r["source_key"] and r["source_key"].startswith(prefixes)
                and r["source_key"] not in keep]
        for r in gone:
            self.update_reminder(r["id"], status=status, at=now)
        return gone

    def delete_source_reminders(self, chat: str, kind: str) -> list[dict]:
        """Drop `chat`'s pending `kind` rows as if they had never been scheduled, so the same source_key can be again
        (upsert_source_reminder never revives a cancelled one). Returns them."""
        with self.transaction():
            gone = [r for r in self.list_reminders(chat, status="pending", limit=500) if r["kind"] == kind and r["source_key"]]
            for r in gone:
                self.delete_reminder(r["id"])
        return gone

    def update_reminder(self, rid: int, at: float | None = None, **fields) -> bool:
        allowed = {"kind", "title", "target_who", "trigger_at", "calendar_type", "repeat_rule",
                   "pre_check", "allow_quiet_hours", "status", "context_note", "last_fired_at", "payload"}
        clean = {k: v for k, v in fields.items() if k in allowed}
        if not clean:
            return False
        if "repeat_rule" in clean:
            clean["repeat_rule"] = json.dumps(clean["repeat_rule"], ensure_ascii=False) if clean["repeat_rule"] else None
        if "payload" in clean:
            clean["payload"] = json.dumps(clean["payload"], ensure_ascii=False) if clean["payload"] else ""
        for bk in ("pre_check", "allow_quiet_hours"):
            if bk in clean:
                clean[bk] = int(bool(clean[bk]))
        clean["updated_at"] = time.time() if at is None else at
        cols = ", ".join(f"{k} = ?" for k in clean)
        with self.lock:
            cur = self.db.execute(f"update reminders set {cols} where id = ?", (*clean.values(), rid))
            return cur.rowcount > 0

    def delete_reminder(self, rid: int) -> bool:
        with self.lock:
            cur = self.db.execute("delete from reminders where id = ?", (rid,))
            return cur.rowcount > 0

    def restore_reminder(self, row: dict) -> bool:
        """Put a deleted row (as get_reminder gave it) back, under a new id when a newer reminder got its own."""
        vals = {**row, "repeat_rule": json.dumps(row["repeat_rule"], ensure_ascii=False) if row["repeat_rule"] else None,
                "payload": json.dumps(row["payload"], ensure_ascii=False) if row["payload"] else "",
                "pre_check": int(row["pre_check"]), "allow_quiet_hours": int(row["allow_quiet_hours"])}
        cols = self.REMINDER_COLS.split(", ")
        sql = f"insert or ignore into reminders ({self.REMINDER_COLS}) values ({', '.join('?' * len(cols))})"
        with self.lock:
            return any(self.db.execute(sql, [{**vals, "id": rid}[c] for c in cols]).rowcount > 0 for rid in (row["id"], None))

    # ---- watch_items (market / news per chat) ------------------------------
    @staticmethod
    def _watch_row(r) -> dict:
        return dict(id=r[0], chat=r[1], watcher=r[2], item_key=r[3], label=r[4],
                    params=json.loads(r[5] or "{}"), enabled=bool(r[6]), created_at=r[7])

    def list_watch_items(self, chat: str, watcher: str | None = None, enabled_only: bool = False) -> list[dict]:
        sql = "select id, chat, watcher, item_key, label, params, enabled, created_at from watch_items where chat = ?"
        params: list = [chat]
        if watcher:
            sql += " and watcher = ?"
            params.append(watcher)
        if enabled_only:
            sql += " and enabled = 1"
        sql += " order by watcher, id"
        with self.lock:
            rows = self.db.execute(sql, params).fetchall()
        return [self._watch_row(r) for r in rows]

    def upsert_watch_item(self, chat: str, watcher: str, item_key: str, label: str = "",
                          params: dict | None = None, enabled: bool = True, at: float | None = None) -> int:
        pjson = json.dumps(params or {}, ensure_ascii=False)
        now = time.time() if at is None else at
        with self.lock:
            self.db.execute(
                "insert into watch_items (chat, watcher, item_key, label, params, enabled, created_at) "
                "values (?, ?, ?, ?, ?, ?, ?) on conflict(chat, watcher, item_key) do update set "
                "label = excluded.label, params = excluded.params, enabled = excluded.enabled",
                (chat, watcher, item_key.strip(), label.strip(), pjson, int(enabled), now),
            )
            row = self.db.execute(
                "select id from watch_items where chat = ? and watcher = ? and item_key = ?",
                (chat, watcher, item_key.strip()),
            ).fetchone()
            return row[0]

    def update_watch_item(self, wid: int, **fields) -> bool:
        allowed = {"item_key", "label", "params", "enabled"}
        clean = {k: v for k, v in fields.items() if k in allowed}
        if not clean:
            return False
        if "params" in clean and isinstance(clean["params"], dict):
            clean["params"] = json.dumps(clean["params"], ensure_ascii=False)
        if "enabled" in clean:
            clean["enabled"] = int(bool(clean["enabled"]))
        cols = ", ".join(f"{k} = ?" for k in clean)
        with self.lock:
            try:
                cur = self.db.execute(f"update watch_items set {cols} where id = ?", (*clean.values(), wid))
            except sqlite3.IntegrityError:
                raise ValueError("该成员或姓名的记录已存在，请更换名称或先删除原记录") from None
            return cur.rowcount > 0

    def get_watch_item(self, wid: int) -> dict | None:
        with self.lock:
            row = self.db.execute("select id, chat, watcher, item_key, label, params, enabled, created_at "
                                  "from watch_items where id = ?", (wid,)).fetchone()
        return self._watch_row(row) if row else None

    def delete_watch_item(self, wid: int) -> bool:
        with self.lock:
            cur = self.db.execute("delete from watch_items where id = ?", (wid,))
            return cur.rowcount > 0

    # ---- proactive log & dedup ---------------------------------------------
    def log_proactive(self, chat: str, source: str, dedup_key: str, status: str,
                      summary: str = "", reason: str = "", at: float | None = None) -> int:
        now = time.time() if at is None else at
        with self.lock:
            cur = self.db.execute(
                "insert into proactive_log (chat, source, dedup_key, status, summary, reason, created_at) "
                "values (?, ?, ?, ?, ?, ?, ?)",
                (chat, source, dedup_key, status, summary, reason, now),
            )
            return cur.lastrowid

    # Status sets (the scheduler adds 'dry_run' to both in [proactive] dry_run mode; `--dry-run` keeps its
    # entries in memory, see scheduler._DryRunStore):
    #   dedup: a send attempt was made -> never again, also when it was dropped for lack of a send seed or
    #          failed (a failed RPC may still have gone out, and a duplicate is worse than a gap)
    #   caps / min gap: only messages that actually went out
    DEDUP_STATUSES = ("sent", "uncertain", "skipped_no_seed", "error")
    SENT_STATUSES = ("sent", "uncertain")

    def has_proactive_dedup(self, chat: str, source: str, dedup_key: str, since: float = 0.0,
                            statuses: tuple[str, ...] = DEDUP_STATUSES) -> bool:
        placeholders = ",".join("?" for _ in statuses)
        with self.lock:
            row = self.db.execute(
                f"select 1 from proactive_log where chat = ? and source = ? and dedup_key = ? "
                f"and created_at >= ? and status in ({placeholders}) limit 1",
                (chat, source, dedup_key, since, *statuses),
            ).fetchone()
        return row is not None

    def proactive_count_since(self, chat: str, source: str, since: float,
                              statuses: tuple[str, ...] = SENT_STATUSES) -> int:
        placeholders = ",".join("?" for _ in statuses)
        with self.lock:
            return self.db.execute(
                f"select count(*) from proactive_log where chat = ? and source = ? "
                f"and created_at >= ? and status in ({placeholders})",
                (chat, source, since, *statuses),
            ).fetchone()[0]

    def last_proactive_time(self, chat: str, sources: tuple[str, ...] | None = None,
                            statuses: tuple[str, ...] = SENT_STATUSES) -> float:
        sp = ",".join("?" for _ in statuses)
        sql = f"select max(created_at) from proactive_log where chat = ? and status in ({sp})"
        params: list = [chat, *statuses]
        if sources:
            srcp = ",".join("?" for _ in sources)
            sql += f" and source in ({srcp})"
            params.extend(sources)
        with self.lock:
            row = self.db.execute(sql, params).fetchone()
        return float(row[0] or 0.0)

    def list_proactive_log(self, chat: str | None = None, limit: int = 100) -> list[dict]:
        sql = ("select id, chat, source, dedup_key, status, summary, reason, created_at "
               "from proactive_log")
        params: list = []
        if chat:
            sql += " where chat = ?"
            params.append(chat)
        sql += " order by created_at desc, id desc limit ?"
        params.append(limit)
        with self.lock:
            rows = self.db.execute(sql, params).fetchall()
        return [dict(id=r[0], chat=r[1], source=r[2], dedup_key=r[3], status=r[4],
                     summary=r[5], reason=r[6], created_at=r[7]) for r in rows]

    # ---- watcher key-value state -------------------------------------------
    def get_state(self, key: str, default=None):
        with self.lock:
            row = self.db.execute("select value from watcher_state where key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except json.JSONDecodeError:
            return default

    def set_state(self, key: str, value, at: float | None = None):
        now = time.time() if at is None else at
        with self.lock:
            self.db.execute(
                "insert into watcher_state (key, value, updated_at) values (?, ?, ?) "
                "on conflict(key) do update set value = excluded.value, updated_at = excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), now),
            )

    def update_state(self, key: str, fn, default=None, at: float | None = None):
        """Atomically read `key` from `watcher_state`, call `fn(cur)`, and upsert the result inside
        `self.lock` and a single transaction. Returning `Store.NO_CHANGE` (or raising) skips the write."""
        with self.lock, self.transaction():
            row = self.db.execute("select value from watcher_state where key = ?", (key,)).fetchone()
            if row:
                try:
                    cur = json.loads(row[0])
                except json.JSONDecodeError:
                    cur = copy.deepcopy(default)
            else:
                cur = copy.deepcopy(default)
            new_val = fn(cur)
            if new_val is Store.NO_CHANGE:
                return cur
            now = time.time() if at is None else at
            self.db.execute(
                "insert into watcher_state (key, value, updated_at) values (?, ?, ?) "
                "on conflict(key) do update set value = excluded.value, updated_at = excluded.updated_at",
                (key, json.dumps(new_val, ensure_ascii=False), now),
            )
            return new_val

    def state_keys(self, prefix: str) -> list[str]:
        """The `watcher_state` keys that start with `prefix`."""
        with self.lock:
            return [k for (k,) in self.db.execute("select key from watcher_state where substr(key, 1, ?) = ?",
                                                  (len(prefix), prefix)).fetchall()]

    def delete_state_prefix(
        self,
        prefix: str,
        *,
        keep: set[str] | frozenset[str] = (),
        before_key: str | None = None,
    ) -> int:
        """Delete `watcher_state` rows whose key starts with `prefix` (escaped LIKE), is not in `keep`,
        and (when `before_key` is given) compares strictly less than `before_key`."""
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"{escaped}%"
        keep_keys = list(keep)
        sql = "delete from watcher_state where key like ? escape '\\' and substr(key, 1, ?) = ?"
        params: list = [pattern, len(prefix), prefix]
        if before_key is not None:
            sql += " and key < ?"
            params.append(before_key)
        if keep_keys:
            placeholders = ",".join("?" for _ in keep_keys)
            sql += f" and key not in ({placeholders})"
            params.extend(keep_keys)
        with self.lock:
            cur = self.db.execute(sql, params)
            return cur.rowcount

    def claim(self, key: str, ttl: float) -> bool:
        """Take a lease every process on this DB sees (the bot and the panel). False while someone
        else holds it; a holder that died without release() loses it after `ttl` seconds."""
        now = time.time()
        with self.lock:
            cur = self.db.execute(
                "insert into watcher_state (key, value, updated_at) values (?, ?, ?) "
                "on conflict(key) do update set value = excluded.value, updated_at = excluded.updated_at "
                "where cast(watcher_state.value as real) < ?",
                (key, str(now + ttl), now, now),
            )
            return cur.rowcount > 0

    def release(self, key: str):
        with self.lock:
            self.db.execute("delete from watcher_state where key = ?", (key,))

    # ---- sticker catalog & send cooldown tracking --------------------------
    @staticmethod
    def _sticker_row(r) -> dict:
        d = dict(zip(Store.STICKER_COLS.split(", "), r))
        d["sendable"] = bool(d["sendable"])
        return d

    def get_sticker(self, md5: str) -> dict | None:
        with self.lock:
            r = self.db.execute(f"select {self.STICKER_COLS} from stickers where md5 = ?", (md5.lower(),)).fetchone()
        return self._sticker_row(r) if r else None

    def upsert_sticker(self, md5: str, *, source: str = "received", default_sendable: bool = True,
                       bump_seen: bool = False, at: float | None = None, **fields) -> dict:
        """Insert or merge one sticker (keyed by MD5; `fields` are `stickers` columns). Empty / zero values
        never overwrite stored ones. `source` only moves up (received < wechat_store < wechat_fav); `sendable`
        is set from `default_sendable` on insert and when the source moves up (the user favorited it), and
        is otherwise left as the user set it."""
        key = md5.lower()
        now = time.time() if at is None else at
        fields = {k: v for k, v in fields.items() if v}
        with self.transaction():
            cur = self.get_sticker(key)
            if cur is None:
                row = {"md5": key, "source": source, "sendable": int(default_sendable), "seen_count": int(bump_seen),
                       "last_seen_at": now if bump_seen else 0.0, "created_at": now, "updated_at": now, **fields}
                self.db.execute(f"insert into stickers ({', '.join(row)}) values ({', '.join('?' * len(row))})",
                                tuple(row.values()))
            else:
                upd = {**fields, "updated_at": now}
                if STICKER_SOURCE_RANK[source] > STICKER_SOURCE_RANK[cur["source"]]:
                    upd.update(source=source, sendable=int(default_sendable))
                if bump_seen:
                    upd.update(seen_count=cur["seen_count"] + 1, last_seen_at=now)
                self.db.execute(f"update stickers set {', '.join(f'{k} = ?' for k in upd)} where md5 = ?",
                                (*upd.values(), key))
            return self.get_sticker(key)

    def update_sticker_meta(self, md5: str, *, summary: str | None = None, tags: str | None = None,
                            sendable: bool | None = None) -> bool:
        """The panel's edits; False when nothing changed or no such sticker. Text is kept on one line: the reply
        prompt lists one sticker per line."""
        upd = {}
        if summary is not None:
            upd["summary"] = " ".join(str(summary).split())[:120]
        if tags is not None:
            upd["tags"] = " ".join(str(tags).split())[:120]
        if sendable is not None:
            upd["sendable"] = int(bool(sendable))
        if not upd:
            return False
        upd["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in upd)
        with self.lock:
            cur = self.db.execute(f"update stickers set {cols} where md5 = ?", (*upd.values(), md5.lower()))
            return cur.rowcount > 0

    def delete_sticker(self, md5: str) -> bool:
        with self.lock:
            cur = self.db.execute("delete from stickers where md5 = ?", (md5.lower(),))
            return cur.rowcount > 0

    def record_sticker_sent(self, md5: str, at: float) -> None:
        with self.lock:
            self.db.execute("update stickers set sent_count = sent_count + 1, last_sent_at = ?, updated_at = ? "
                            "where md5 = ?", (at, at, md5.lower()))

    def list_stickers(self, *, sendable_only: bool = False, ready_only: bool = False,
                      limit: int = 200) -> list[dict]:
        sql = f"select {self.STICKER_COLS} from stickers where 1=1"
        if sendable_only:
            sql += " and sendable = 1"
        if ready_only:
            sql += " and file_len > 0 and (summary != '' or official_desc != '')"
        sql += (
            " order by case source when 'wechat_fav' then 0 when 'wechat_store' then 1 else 2 end, "
            "seen_count desc, updated_at desc limit ?"
        )
        with self.lock:
            rows = self.db.execute(sql, (int(limit),)).fetchall()
        return [self._sticker_row(r) for r in rows]

    def search_stickers(self, query: str = "", limit: int = 12) -> list[dict]:
        """Sendable, ready stickers whose summary / tags / descriptions contain a query term, best first."""
        terms = _query_terms(query)
        ready = self.list_stickers(sendable_only=True, ready_only=True, limit=500)
        if not terms:
            return ready[:limit]

        def score(st):
            hay = " ".join((st["summary"], st["tags"], st["official_desc"], st["attached_text"])).lower()
            hits = sum(t in hay for t in terms)
            return hits and hits + (0.4 if st["source"] != "received" else 0.0) + min(0.3, st["seen_count"] * 0.02)

        scored = sorted(((score(st), st) for st in ready), key=lambda p: p[0], reverse=True)
        return [st for sc, st in scored if sc][:limit]

    def sticker_sends(self, chat: str, since: float) -> tuple[int, float]:
        """Stickers the bot sent in `chat`: how many since `since`, and when the last went out (0: never)."""
        with self.lock:
            n, last = self.db.execute(
                "select sum(time >= ?), max(time) from messages where chat = ? and role = 'assistant' "
                "and json_extract(meta, '$.type') = 'emoji' and json_extract(meta, '$.manual') is null",
                (since, chat),
            ).fetchone()
        return int(n or 0), float(last or 0.0)

    # ---- model calls & tokens (ai.usage) ---------------------------------
    USAGE_COLS = ("at, provider, api, model, kind, feature, action, chat, "
                  "input_tokens, output_tokens, cached_tokens, reasoning_tokens, latency_ms, ok, error")

    def record_usage(self, ev: dict):
        """One ai.usage.record event (the sink of the bot and of the local pages)."""
        params = ", ".join(":" + c for c in self.USAGE_COLS.split(", "))
        with self.lock:
            self.db.execute(f"insert into model_usage ({self.USAGE_COLS}) values ({params})", {"error": "", **ev})

    def list_usage(self, since: float = 0) -> list[dict]:
        """`model_usage` rows from `since` on, oldest first."""
        with self.lock:
            rows = self.db.execute(f"select {self.USAGE_COLS} from model_usage where at >= ? order by at, id",
                                   (since,)).fetchall()
        return [dict(zip(self.USAGE_COLS.split(", "), r)) for r in rows]

    def checkpoint(self):
        """Fold the WAL back into the main DB file (at shutdown). The connection stays open: worker
        threads may still record a reply that was just sent, and those writes must not fail."""
        with self.lock:
            try:
                self.db.execute("pragma wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
