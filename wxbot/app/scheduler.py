"""Unified proactive scheduler: reminders, solar/lunar anniversaries, proactive plugins (wxbot/features/:
weather, market, news, PATH, ...), and background memory extraction/compaction.

Three independent daemon threads (started at boot, independent of incoming messages), so a slow LLM
extraction or a hanging news fetch never delays a due reminder:
  reminders  due reminders & anniversaries        (every [proactive] reminder_interval_seconds, 30 s)
  watchers   plugin polling (`plugin.check`)      (every [proactive] check_interval_seconds, 60 s)
  memory     async extraction + daily compaction  (every [proactive] check_interval_seconds, 60 s)

Every proactive message passes the same gate:
  - per-chat allowlist & 开启 / 关闭 switch + data/STOP
  - a plugin's scheduled pushes are reminder rows of `kind = <plugin id>` (weather warnings & forecasts at
    the time a secretary would pick: plugins/weather.py), sent by the reminder thread, merged when due together
  - chat-local quiet hours (default 23:00-06:00; only explicit night reminders & Orange/Red weather that
    starts before they end bypass)
  - per-chat daily caps (a plugin's `max_per_day`) and a min gap between plugin messages (rain, market, news;
    urgent plugins such as PATH skip it)
  - pre-fire LLM verification against recent chat history for reminders
  - no seed, no send: if WeChat-debug has no send seed the message is dropped (`skipped_no_seed`) and
    never re-sent: the attempt counts for dedup, so a still-active alert is not delivered later either

Dry run (`monitor.py run --dry-run`): nothing in the DB changes (reminders stay pending, nothing counts
toward live dedup or caps); what would have been sent is logged as `dry_run` once per process.

Proactive dry run (`[proactive] dry_run = true`, bot otherwise live): replies and memory work as usual and
everything proactive runs for real (reminders fire and advance, watchers dedup and count toward caps), but
each drafted message is only logged (monitor.log, and proactive_log with status `dry_run`), never sent.
"""
import contextlib
import datetime
import hashlib
import json
import os
import threading
import time
import uuid

from ai import usage

from .. import features
from ..core.config import (chat_llm_cfg, chat_members, chat_proactive_enabled, chat_quiet_hours, chat_timezone,
                           resolve_chat_profiles)
from ..core.log import log
from ..core.lunar import (calendar_table, day_start, event_date, in_quiet_hours, next_trigger_at, parse_local_iso,
                          quiet_end_timestamp)
from ..core.paths import HOME
from ..core.store import Store
from ..features import chat_plugin_cfg
from ..infra import llm
from . import prompts

PRE_CHECK_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action", "new_trigger_local_iso", "reason", "message"],
    "properties": {
        "action": {"type": "string", "enum": ["send", "cancel", "reschedule"]},
        "new_trigger_local_iso": {"type": ["string", "null"]},
        "reason": {"type": "string"},
        "message": {"type": "string"},
    },
}

PRE_CHECK_INSTRUCTIONS = """你是一个亲友微信群/私聊的贴心助手。现在有一个之前记下的待办提醒到了触发时间，请结合【最近几小时的群聊记录】核对是否还需要发这条提醒：
- 如果最近的聊天里已经明确提到这件事办完了、带好了、取消了，选 action="cancel"，message 留空。
- 如果最近的聊天里明确把这件事改到了另一个时间，选 action="reschedule"，在 new_trigger_local_iso 填新的群当地时间（YYYY-MM-DD HH:MM），message 留空。
- 否则选 action="send"，在 message 里直接写一句简短自然的微信提醒（1~2 句话，简体中文纯文本不用 Markdown，像家人顺口提醒一下，别像冷冰冰的闹钟）。"""

class _DryRunStore:
    """Read-through / write-in-memory wrapper over Store so `--dry-run` never mutates `bot.db`."""

    def __init__(self, real):
        self._real = real
        self._lock = threading.Lock()
        self._state: dict[str, str] = {}
        self._logs: list[dict] = []
        self._rems: dict[int, dict] = {}

    def __getattr__(self, name):
        return getattr(self._real, name)

    def get_state(self, key: str, default=None):
        with self._lock:
            raw = self._state.get(key)
        return json.loads(raw) if raw is not None else self._real.get_state(key, default)

    def set_state(self, key: str, value, at: float | None = None):
        with self._lock:
            self._state[key] = json.dumps(value, ensure_ascii=False)

    def log_proactive(self, chat: str, source: str, dedup_key: str, status: str,
                      summary: str = "", reason: str = "", at: float | None = None) -> int:
        now = time.time() if at is None else at
        with self._lock:
            rid = -(len(self._logs) + 1)
            self._logs.append({"id": rid, "chat": chat, "source": source, "dedup_key": dedup_key,
                               "status": status, "summary": summary, "reason": reason, "created_at": now})
            return rid

    def has_proactive_dedup(self, chat: str, source: str, dedup_key: str, since: float = 0.0,
                            statuses: tuple[str, ...] = Store.DEDUP_STATUSES) -> bool:
        if self._real.has_proactive_dedup(chat, source, dedup_key, since=since, statuses=statuses):
            return True
        with self._lock:
            return any(r["chat"] == chat and r["source"] == source and r["dedup_key"] == dedup_key
                       and r["created_at"] >= since and r["status"] in statuses for r in self._logs)

    def proactive_count_since(self, chat: str, source: str, since: float,
                              statuses: tuple[str, ...] = ("sent",)) -> int:
        base = self._real.proactive_count_since(chat, source, since, statuses=statuses)
        with self._lock:
            extra = sum(1 for r in self._logs if r["chat"] == chat and r["source"] == source
                        and r["created_at"] >= since and r["status"] in statuses)
        return base + extra

    def last_proactive_time(self, chat: str, sources: tuple[str, ...] | None = None,
                            statuses: tuple[str, ...] = ("sent",)) -> float:
        base = self._real.last_proactive_time(chat, sources=sources, statuses=statuses)
        with self._lock:
            extra = max((r["created_at"] for r in self._logs
                         if r["chat"] == chat and r["status"] in statuses
                         and (not sources or r["source"] in sources)), default=0.0)
        return max(base, extra)

    def list_proactive_log(self, chat: str | None = None, limit: int = 100) -> list[dict]:
        base = self._real.list_proactive_log(chat, limit=limit)
        with self._lock:
            extra = [dict(r) for r in self._logs if not chat or r["chat"] == chat]
        return sorted(base + extra, key=lambda r: (r["created_at"], r["id"]), reverse=True)[:limit]

    # watcher-scheduled reminders (weather): new rows live in memory (negative ids); real rows are read only
    def upsert_source_reminder(self, chat, kind, source_key, title, trigger_at, payload,
                               allow_quiet_hours=False, context_note="", at=None):
        real = self._real.get_source_reminder(chat, source_key)
        if real:
            return real["id"], False
        with self._lock:
            for r in self._rems.values():
                if r["chat"] == chat and r["source_key"] == source_key:
                    return r["id"], False
            rid = -(len(self._rems) + 1)
            now = time.time() if at is None else at
            self._rems[rid] = dict(id=rid, chat=chat, kind=kind, title=title, target_who="", trigger_at=trigger_at,
                                   calendar_type="solar", repeat_rule=None, pre_check=False,
                                   allow_quiet_hours=bool(allow_quiet_hours), status="pending", source_msg_id=None,
                                   context_note=context_note, created_at=now, updated_at=now, last_fired_at=None,
                                   source_key=source_key, payload=payload)
            return rid, True

    def get_source_reminder(self, chat, source_key):
        with self._lock:
            mem = next((dict(r) for r in self._rems.values() if r["chat"] == chat and r["source_key"] == source_key), None)
        return mem or self._real.get_source_reminder(chat, source_key)

    def source_keys(self, chat, kind):
        with self._lock:
            mem = {r["source_key"] for r in self._rems.values() if r["chat"] == chat and r["kind"] == kind}
        return self._real.source_keys(chat, kind) | mem

    def cancel_source_reminders(self, chat, kind, prefixes, keep, status="cancelled_by_source", at=None):
        with self._lock:
            gone = [r for r in self._rems.values() if r["chat"] == chat and r["kind"] == kind
                    and r["status"] == "pending" and r["source_key"].startswith(prefixes)
                    and r["source_key"] not in keep]
            for r in gone:
                r["status"] = status
            return [dict(r) for r in gone]

    def delete_source_reminders(self, chat, kind):
        with self._lock:
            gone = [r for r in self._rems.values() if r["chat"] == chat and r["kind"] == kind and r["status"] == "pending"]
            out = [dict(r) for r in gone]
            for r in gone:
                r.update(status="deleted", source_key=f"deleted:{r['id']}")  # ids count the rows: none may go
            return out

    # a dry run leaves the panel's rows and what plugins keep about them as they are
    def update_watch_item(self, wid, **fields):
        return True

    def delete_watch_item(self, wid):
        return True

    def delete_state_prefix(self, prefix, **kw):
        return 0

    def _mem_rems(self, chat=None, status=None):
        with self._lock:
            return [dict(r) for r in self._rems.values()
                    if (not chat or r["chat"] == chat) and (not status or r["status"] == status)]

    def list_reminders(self, chat=None, status=None, limit=200):
        return (self._mem_rems(chat, status) + self._real.list_reminders(chat, status=status, limit=limit))[:limit]

    def due_reminders(self, now=None):
        now = time.time() if now is None else now
        mem = [r for r in self._mem_rems(status="pending") if r["trigger_at"] and r["trigger_at"] <= now]
        return mem + self._real.due_reminders(now=now)

    def get_reminder(self, rid):
        if rid < 0:
            with self._lock:
                r = self._rems.get(rid)
                return dict(r) if r else None
        return self._real.get_reminder(rid)

    def update_reminder(self, rid, at=None, **fields):
        if rid >= 0:
            return True  # a dry run never changes a real reminder
        with self._lock:
            if rid in self._rems:
                self._rems[rid].update(fields)
                return True
        return False


class ProactiveScheduler:
    def __init__(self, cfg, store, memory, deliver_proactive, profiles: dict[str, dict] | None = None,
                 is_chat_on=None, dry_run: bool = False, shadow: bool = False):
        """deliver_proactive(chat, text, source=..., **meta) -> 'sent' | 'uncertain' | 'dry_run' | 'skipped_no_seed' | 'error'.
        shadow ([proactive] dry_run with a live bot): everything runs for real (DB state, dedup, caps, memory),
        except that drafted messages are logged as `dry_run` instead of sent."""
        self.cfg = cfg
        self.store = _DryRunStore(store) if dry_run else store
        self.memory = memory
        self.deliver = deliver_proactive
        self.profiles = profiles if profiles is not None else resolve_chat_profiles(cfg)
        self.is_chat_on = is_chat_on or (lambda chat: True)
        self.dry_run = dry_run
        self._apply_shadow(shadow)
        self._dry_seen: set[tuple] = set()
        self._dry_lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    @property
    def pcfg(self) -> dict:
        return self.cfg.get("proactive") or {}

    @property
    def rcfg(self) -> dict:
        return self.cfg.get("reply") or {}

    def _apply_shadow(self, shadow: bool):
        self.shadow = bool(shadow) and not self.dry_run
        # caps & min gap count what went out; in a dry run, what would have gone out (in memory only);
        # in shadow mode, what would have gone out (in bot.db, so a restart doesn't draft it again)
        self.cap_statuses = ("sent", "uncertain", "dry_run") if (self.dry_run or self.shadow) else ("sent", "uncertain")
        self.dedup_statuses = Store.DEDUP_STATUSES + (("dry_run",) if self.shadow else ())

    def reload_config(self, cfg, profiles: dict[str, dict]):
        self.cfg = cfg
        self.profiles = profiles
        self._apply_shadow(bool((cfg.get("proactive") or {}).get("dry_run", False)))

    # ---- threads -----------------------------------------------------------
    def start(self):
        if any(t.is_alive() for t in self._threads):
            return
        watch_iv = lambda: max(10.0, float(self.pcfg.get("check_interval_seconds", 60)))
        rem_iv = lambda: max(5.0, float(self.pcfg.get("reminder_interval_seconds", 30)))
        for name, fn, iv in (("proactive-reminders", self.tick_reminders, rem_iv),
                             ("proactive-watchers", self.tick_watchers, watch_iv),
                             ("memory-maintenance", self.tick_memory, watch_iv)):
            t = threading.Thread(target=self._loop, args=(name, fn, iv), name=name, daemon=True)
            t.start()
            self._threads.append(t)
        log(f"scheduler started ({len(self.profiles)} chat profile(s)"
            + (", dry run: nothing in the DB changes" if self.dry_run else "")
            + (", [proactive] dry_run: proactive messages are logged, not sent" if self.shadow else "") + ")")

    def stop(self):
        self._stop.set()

    def _loop(self, name, fn, interval):
        self._stop.wait(5.0)  # let the transport finish its initial scan first
        while not self._stop.is_set():
            try:
                fn()
            except Exception as e:
                log(f"{name} tick failed: {type(e).__name__}: {e}")
            self._stop.wait(interval())

    def tick(self, now: float | None = None):
        """All three phases once, in order (tests and one-off runs)."""
        self.tick_memory(now)
        self.tick_reminders(now)
        self.tick_watchers(now)

    def tick_memory(self, now: float | None = None):
        if self.dry_run:
            return
        if self.memory is not None:
            self.memory.tick(now=time.time() if now is None else now)

    def tick_reminders(self, now: float | None = None):
        now = time.time() if now is None else now
        if self._stopped():
            return
        for rem in self.store.due_reminders(now=now):
            try:
                self._process_reminder(rem, now)
            except Exception as e:
                log(f"[{rem['chat']}] reminder #{rem['id']} failed: {type(e).__name__}: {e}")

    def tick_watchers(self, now: float | None = None):
        now = time.time() if now is None else now
        if self._stopped():
            return
        for plugin in features.pushers().values():
            try:
                with usage.scope(kind="plugin", feature=plugin.id):
                    events = plugin.check(self.cfg, self.store, self.profiles, self.is_chat_on, now=now,
                                          sent_statuses=self.cap_statuses)
            except Exception as e:
                log(f"plugin {plugin.id} failed: {type(e).__name__}: {e}")
                continue
            for ev in events:
                try:
                    self._process_watcher_event(ev, now)
                except Exception as e:
                    log(f"[{ev.get('chat')}] plugin event {plugin.id} failed: {type(e).__name__}: {e}")

    # ---- helpers -----------------------------------------------------------
    def _stopped(self) -> bool:
        return os.path.exists(os.path.join(HOME, self.rcfg.get("stop_file", "data/STOP")))

    def _can_deliver(self, chat: str) -> bool:
        return (not self._stopped()
                and chat_proactive_enabled(self.cfg, chat, resolved=self.profiles)
                and self.is_chat_on(chat))

    def _can_push(self, chat: str, plugin_id: str) -> bool:
        """_can_deliver, and the chat has the plugin on: what it scheduled before it was switched off is not said."""
        return self._can_deliver(chat) and bool(chat_plugin_cfg(self.cfg, chat, plugin_id, resolved=self.profiles)["enabled"])

    def _send(self, chat: str, text: str, source: str, **meta) -> str:
        if self.shadow:
            to = "".join(f"@{p['name']} " for p in meta.get("mentions") or ())
            log(f"[{chat}] (proactive dry run, {source}) would send: {to + text!r}")
            return "dry_run"
        return self.deliver(chat, text, source=source, **meta)

    @staticmethod
    def _inflight_state_key(occ_key: str) -> str:
        return "proactive_inflight:" + hashlib.sha256(occ_key.encode("utf-8")).hexdigest()[:24]

    def _load_inflight(self, occ_key: str, now: float) -> tuple[str, str] | None:
        """(idempotency_key, text) of a previous interrupted live send for `occ_key`, if still fresh."""
        if self.dry_run or self.shadow:
            return None
        saved = self.store.get_state(self._inflight_state_key(occ_key))
        if isinstance(saved, dict) and saved.get("key") and saved.get("text"):
            if now - float(saved.get("at") or 0) <= 86400:
                return str(saved["key"]), str(saved["text"])
        return None

    def _save_inflight(self, occ_key: str, text: str, now: float) -> str | None:
        """Persist (idempotency_key, text) before a live POST so a crash-restart replays the exact key+payload."""
        if self.dry_run or self.shadow:
            return None
        existing = self._load_inflight(occ_key, now)
        if existing is not None:
            return existing[0]
        key = uuid.uuid4().hex
        self.store.set_state(self._inflight_state_key(occ_key), {"key": key, "text": text, "at": now}, at=now)
        return key

    def _clear_inflight(self, occ_key: str, now: float):
        if self.dry_run or self.shadow:
            return
        self.store.set_state(self._inflight_state_key(occ_key), None, at=now)

    def _members(self, chat: str) -> str:
        """The group's who-is-who as a prompt section."""
        return llm.members_note(chat_members(self.cfg, chat, resolved=self.profiles))

    def generate(self, chat: str, instructions: str, user_text: str, **kw) -> str:
        """One drafted message with the chat's [llm] settings and the `proactive` model."""
        return prompts.generate(chat_llm_cfg(self.cfg, chat, resolved=self.profiles), instructions, user_text, **kw)

    def _dry_once(self, key: tuple) -> bool:
        """Dry run: True the first time `key` is seen in this process (then act), False afterwards."""
        with self._dry_lock:
            if key in self._dry_seen:
                return False
            self._dry_seen.add(key)
            return True

    def _log_skip(self, chat, source, dedup_key, status, summary, reason, now, window_sec):
        """Log a skip once per dedup window, not on every poll that re-detects the same event."""
        if self.dry_run and not self._dry_once(("skip", chat, source, dedup_key, status)):
            return
        if self.store.has_proactive_dedup(chat, source, dedup_key, since=now - window_sec, statuses=(status,)):
            return
        self.store.log_proactive(chat, source, dedup_key, status, summary, reason, at=now)

    # ---- reminder & anniversary handling -----------------------------------
    def _advance_or_finish(self, rem: dict, final_status: str, tz, now: float):
        if self.dry_run:
            return
        if rem["repeat_rule"]:
            nxt = next_trigger_at(rem["repeat_rule"], rem["calendar_type"], tz,
                                  after_ts=max(now, float(rem["trigger_at"] or now)) + 60.0)
            if nxt:
                self.store.update_reminder(rem["id"], trigger_at=nxt, status="pending", last_fired_at=now)
                return
        self.store.update_reminder(rem["id"], status=final_status, last_fired_at=now)

    @staticmethod
    def _days_until_anniversary(rem: dict, tz, now: float) -> int:
        rule = rem["repeat_rule"]
        if not rule or rule["type"] != "yearly":
            return 0
        today = datetime.datetime.fromtimestamp(now, tz).date()
        days = []
        for y in (today.year - 1, today.year, today.year + 1):
            try:
                days.append((event_date(y, rule, rem["calendar_type"]) - today).days)
            except ValueError:
                continue
        return min((d for d in days if d >= 0), default=0)

    def _process_reminder(self, rem: dict, now: float):
        plugin = features.pusher(rem["kind"])
        if plugin is not None:
            self._process_plugin_reminder(plugin, rem, now)
            return
        chat = rem["chat"]
        source = "anniversary" if rem["kind"] == "anniversary" else "reminder"
        dedup_key = f"rem:{rem['id']}:{int(rem['trigger_at'] or now)}"
        tz = chat_timezone(self.cfg, chat, resolved=self.profiles)

        if not self._can_deliver(chat):
            return  # stays pending while stopped or off; expired below once it is back on
        if self.store.has_proactive_dedup(chat, source, dedup_key, statuses=self.dedup_statuses):
            self._advance_or_finish(rem, "dry_run" if self.shadow else "sent", tz, now)
            return
        if self.dry_run and not self._dry_once(("rem", dedup_key)):
            return

        # Expire stale one-shot reminders (> 24h overdue, e.g. the Mac was off)
        overdue = now - float(rem["trigger_at"] or now)
        if overdue > 86400:
            if rem["repeat_rule"]:
                self._advance_or_finish(rem, "expired", tz, now)
            elif not self.dry_run:
                self.store.update_reminder(rem["id"], status="expired")
                self.store.log_proactive(chat, source, dedup_key, "expired", rem["title"],
                                         f"overdue {overdue / 3600:.1f}h", at=now)
            return

        occ_key = f"rem:{rem['id']}:{int(rem['trigger_at'] or 0)}"
        resumed = self._load_inflight(occ_key, now)

        # Quiet hours (explicit night reminders with allow_quiet_hours=True bypass; resumed in-flight sends
        # reconcile with their original trigger_at & idempotency key rather than deferring and losing the key)
        quiet = chat_quiet_hours(self.cfg, chat, resolved=self.profiles)
        if resumed is None and not rem.get("allow_quiet_hours") and in_quiet_hours(now, tz, quiet):
            wake = quiet_end_timestamp(now, tz, quiet)
            if not self.dry_run:
                self.store.update_reminder(rem["id"], trigger_at=wake)
                self.store.log_proactive(chat, source, dedup_key, "skipped_quiet", rem["title"],
                                         f"deferred to {datetime.datetime.fromtimestamp(wake, tz):%H:%M}", at=now)
            else:
                log(f"[{chat}] (dry run) reminder #{rem['id']} would be deferred to quiet-hours end")
            return

        if resumed is not None:
            ikey, text = resumed
        else:
            ikey = None
            if rem["kind"] == "anniversary":
                text = self._draft_anniversary(rem, tz, now)
            elif rem["payload"].get("look_up"):
                text = self._draft_look_up(rem, tz, now)
            elif rem.get("pre_check"):
                text, verdict = self._pre_check_and_draft(rem, tz, now)
                if verdict == "cancel":
                    self._advance_or_finish(rem, "cancelled_by_check", tz, now)
                    if not self.dry_run:
                        self.store.log_proactive(chat, source, dedup_key, "cancelled_by_llm", rem["title"],
                                                 "already done or cancelled in recent chat", at=now)
                    return
                if verdict == "reschedule":
                    return  # _pre_check_and_draft already moved trigger_at and logged
            else:
                text = self._draft_simple_reminder(rem, tz, now)

            if not text:
                self._advance_or_finish(rem, "cancelled_by_check", tz, now)
                return

        # drafting took seconds: re-check chat switch, STOP file, and reminder state before sending
        if not self._can_deliver(chat):
            return
        cur = self.store.get_reminder(rem["id"])
        if not cur or cur["status"] != "pending" or cur["trigger_at"] != rem["trigger_at"]:
            return
        ikey = ikey or self._save_inflight(occ_key, text, now)
        status = self._send(chat, text, source, reminder_id=rem["id"],
                            **({"idempotency_key": ikey} if ikey else {}))
        # shadow mode: a one-shot ends as `dry_run`, so switching to live later doesn't fire it after all
        final = status if status in ("sent", "uncertain", "dry_run", "skipped_no_seed") else "error"
        tx = self.store.transaction() if hasattr(self.store, "transaction") else contextlib.nullcontext()
        with tx:
            self._advance_or_finish(rem, final, tz, now)
            self.store.log_proactive(chat, source, dedup_key, status, text[:200], rem["title"], at=now)
            self._clear_inflight(occ_key, now)

    # ---- plugin reminders (scheduled by a plugin's check(), e.g. weather) ----------
    def _finish_rows(self, rows: list[dict], status: str, now: float):
        for r in rows:
            self.store.update_reminder(r["id"], status=status, last_fired_at=now, at=now)

    def _process_plugin_reminder(self, plugin, rem: dict, now: float):
        """Send a due plugin reminder, together with every other reminder of that plugin in the chat that is due
        within its `merge_minutes` (a frost warning and tomorrow's temperature drop are one message, not two)."""
        chat, source = rem["chat"], plugin.id
        key = rem.get("source_key") or f"rem:{rem['id']}"
        tz = chat_timezone(self.cfg, chat, resolved=self.profiles)
        if not self._can_push(chat, source):
            return  # stays pending, as in _process_reminder
        if self.dry_run and not self._dry_once(("prem", chat, key)):
            return
        if self.store.has_proactive_dedup(chat, source, key, statuses=self.dedup_statuses):
            self._finish_rows([rem], "dry_run" if self.shadow else "sent", now)
            return
        overdue = now - float(rem["trigger_at"] or now)
        if overdue > plugin.stale_hours * 3600:
            self._finish_rows([rem], "expired", now)
            self.store.log_proactive(chat, source, key, "expired", rem["title"], f"overdue {overdue / 3600:.1f}h",
                                     at=now)
            return
        quiet = chat_quiet_hours(self.cfg, chat, resolved=self.profiles)
        if not rem.get("allow_quiet_hours") and in_quiet_hours(now, tz, quiet):
            if not self.dry_run:
                self.store.update_reminder(rem["id"], trigger_at=quiet_end_timestamp(now, tz, quiet), at=now)
            return

        pcfg = chat_plugin_cfg(self.cfg, chat, source, resolved=self.profiles)
        window = float(pcfg.get("merge_minutes", 0)) * 60.0
        batch = [rem] + [r for r in self.store.list_reminders(chat, status="pending", limit=200)
                         if plugin.merges and r["kind"] == source and r["id"] != rem["id"] and r["trigger_at"]
                         and r["trigger_at"] <= now + window]
        occ_key = f"prem:{chat}:{source}:{key}:{int(rem['trigger_at'] or 0)}"
        resumed = self._load_inflight(occ_key, now)
        if resumed is not None:
            ikey, text = resumed
        else:
            ikey = None
            with usage.scope(kind="plugin", feature=plugin.id, action="draft_reminders", chat=chat):
                text = plugin.draft_reminders(self, chat, batch, tz, now)

        # drafting took seconds: re-check the switches, STOP file, and that the rows are still pending
        if not self._can_push(chat, source):
            return
        batch = [r for r in batch if (cur := self.store.get_reminder(r["id"])) and cur["status"] == "pending"
                 and cur["trigger_at"] == r["trigger_at"]]
        if not any(r["id"] == rem["id"] for r in batch):
            return
        if not text:
            self._finish_rows(batch, "cancelled_by_check", now)
            for r in batch:
                self.store.log_proactive(chat, source, r.get("source_key") or f"rem:{r['id']}", "cancelled_by_llm",
                                         r["title"], "已经说过，没有新内容", at=now)
            return
        ikey = ikey or self._save_inflight(occ_key, text, now)
        people = plugin.mentions(batch)
        status = self._send(chat, text, source, reminder_id=rem["id"], **({"mentions": people} if people else {}),
                            **({"idempotency_key": ikey} if ikey else {}))
        final = status if status in ("sent", "uncertain", "dry_run", "skipped_no_seed") else "error"
        tx = self.store.transaction() if hasattr(self.store, "transaction") else contextlib.nullcontext()
        with tx:
            self._finish_rows(batch, final, now)
            for r in batch:
                self.store.log_proactive(chat, source, r.get("source_key") or f"rem:{r['id']}", status, text[:200],
                                         r["title"], at=now)
            self._clear_inflight(occ_key, now)

    def _pre_check_and_draft(self, rem: dict, tz, now: float) -> tuple[str, str]:
        chat = rem["chat"]
        hours = float(self.pcfg.get("pre_check_hours", 6))
        since = max(now - hours * 3600.0, self.store.history_floor(chat))
        rows = self.store.history(chat, since)[-40:]
        transcript = "\n".join(
            f"[{datetime.datetime.fromtimestamp(h['time'], tz):%H:%M}] "
            + ("机器人：" if h["role"] == "assistant" else "") + h["text"]
            for h in rows
        ) or "（最近几小时无新消息）"

        now_local = datetime.datetime.fromtimestamp(now, tz)
        instructions = PRE_CHECK_INSTRUCTIONS + self._members(chat)
        instructions += f"\n\n当前群当地时间：{now_local:%Y-%m-%d %H:%M}\n未来7天日历：\n{calendar_table(now, tz, days=7)}"
        user_text = (
            f"【待触发提醒】\n事项：{rem['title']}\n对象：{rem['target_who'] or '全群'}\n"
            f"背景：{rem['context_note'] or '（无）'}\n\n【最近几小时的群聊记录】\n{transcript}"
        )
        lcfg = chat_llm_cfg(self.cfg, chat, resolved=self.profiles)
        try:
            with usage.scope(feature="reminder", action="pre_check", chat=chat):
                res = llm.structured(
                    lcfg,
                    "proactive",
                    instructions,
                    user_text,
                    PRE_CHECK_SCHEMA,
                    name="reminder_pre_check",
                    timeout=self.pcfg.get("timeout_seconds", 60),
                )
        except Exception as e:  # don't hold the reminder back (and retry the LLM every tick): send it plain
            log(f"[{chat}] reminder pre-check failed: {type(e).__name__}: {e}")
            return self._fallback_text(rem), "send"
        action = res.get("action") or "send"
        if action == "cancel":
            return "", "cancel"
        if action == "reschedule":
            new_ts = parse_local_iso(res.get("new_trigger_local_iso") or "", tz)
            if new_ts and new_ts > now:
                if not self.dry_run:
                    self.store.update_reminder(rem["id"], trigger_at=new_ts)
                    self.store.log_proactive(chat, "reminder", f"rem:{rem['id']}:reschedule", "rescheduled_by_llm",
                                             rem["title"], f"rescheduled: {res.get('reason', '')}", at=now)
                else:
                    log(f"[{chat}] (dry run) reminder #{rem['id']} would be rescheduled: {res.get('reason', '')}")
                return "", "reschedule"
        return prompts.finish(lcfg, res.get("message") or "") or self._fallback_text(rem), "send"

    @staticmethod
    def _fallback_text(rem: dict) -> str:
        who = f"{rem['target_who']}，" if rem["target_who"] and rem["target_who"] != "全群" else ""
        return f"提醒一下：{who}别忘了「{rem['title']}」哦。"

    def _draft_look_up(self, rem: dict, tz, now: float) -> str:
        """What the web says now about the reminder's title. A failed search is said, not tried again every tick."""
        chat = rem["chat"]
        lcfg = chat_llm_cfg(self.cfg, chat, resolved=self.profiles)
        instructions = ("你是一个亲友微信群/私聊的贴心助手。有人之前要你到这个时间去查一件事。先联网搜索最新情况，再直接说结果："
                        "1~3 句简体中文纯文本，不用 Markdown，关键数字写清是哪天的；查不到就照实说没查到，别编。"
                        + self._members(chat))
        user_text = (f"现在是群当地时间 {datetime.datetime.fromtimestamp(now, tz):%Y-%m-%d %H:%M}\n要查的事：{rem['title']}\n"
                     f"谁要的：{rem['target_who'] or '全群'}\n备注：{rem['context_note'] or '（无）'}")
        try:
            if llm.can_search(lcfg, "proactive"):  # else it would answer from memory
                with usage.scope(feature="reminder", action="look_up", chat=chat):
                    if text := self.generate(chat, instructions, user_text, web_search=True):
                        return text
        except Exception as e:
            log(f"[{chat}] reminder #{rem['id']} look-up failed: {type(e).__name__}: {e}")
        return f"到点该查「{rem['title']}」了，不过这次没查成，要的话再叫我查一次。"

    def _draft_simple_reminder(self, rem: dict, tz, now: float) -> str:
        """A plain reminder without pre-check (e.g. created in the panel with it off)."""
        chat = rem["chat"]
        instructions = ("你是一个亲友微信群/私聊的贴心助手。现在到了之前设好的提醒时间，"
                        "请写一句简短自然的微信提醒（1~2 句话，简体中文纯文本，不用 Markdown，像家人顺口提醒，别像闹钟）。"
                        + self._members(chat))
        now_local = datetime.datetime.fromtimestamp(now, tz)
        user_text = (f"现在是群当地时间 {now_local:%m-%d %H:%M}\n事项：{rem['title']}\n"
                     f"对象：{rem['target_who'] or '全群'}\n备注：{rem['context_note'] or '（无）'}")
        try:
            with usage.scope(feature="reminder", action="draft", chat=chat):
                text = self.generate(chat, instructions, user_text)
            if text:
                return text
        except Exception as e:
            log(f"[{chat}] reminder draft failed: {e}")
        return self._fallback_text(rem)

    def _draft_anniversary(self, rem: dict, tz, now: float) -> str:
        chat = rem["chat"]
        days_left = self._days_until_anniversary(rem, tz, now)
        core_ctx = self.memory.memory_data(chat, now=now) if self.memory else ""
        timing = "就是今天正日" if days_left == 0 else f"还有 {days_left} 天就是正日（提前提醒准备）"
        cal = "农历" if rem["calendar_type"] == "lunar" else "公历"
        instructions = ("你是一个温暖自然的亲友微信群助手。请根据下面信息发一句简短的微信提醒或祝福（1~2 句话，简体中文纯文本，不用 Markdown）。"
                        + self._members(chat))
        user_text = (
            f"事项：{rem['title']}（{cal}，{timing}）\n对象：{rem['target_who'] or '全群'}\n"
            f"备注：{rem['context_note'] or '（无）'}\n\n{core_ctx}"
        )
        try:
            with usage.scope(feature="reminder", action="anniversary", chat=chat):
                text = self.generate(chat, instructions, user_text)
            if text:
                return text
        except Exception as e:
            log(f"[{chat}] anniversary draft failed: {e}")
        return f"提醒一下：{rem['title']}（{timing}）"

    # ---- plugin events (immediate pushes gated uniformly) --------------------
    def _process_watcher_event(self, ev: dict, now: float):
        """Events that go out right away (scheduled plugin pushes go through the reminders table instead)."""
        chat = ev["chat"]
        source = ev["source"]
        dedup_key = ev["dedup_key"]
        window_sec = float(ev.get("dedup_window_hours", 24)) * 3600.0
        brief = json.dumps(ev.get("payload") or {}, ensure_ascii=False)[:160]
        plugin = features.pusher(source)

        if not self._can_deliver(chat):
            return

        # it came in the night and waits for the morning (or was switched off there): the reminder thread says it, and
        # while that one is still drafting nothing is in proactive_log yet
        kept = self.store.get_source_reminder(chat, dedup_key) if ev.get("defer_quiet") else None
        if kept and kept["status"] in ("pending", "disabled"):
            return

        # 1. Dedup: any earlier send attempt (sent, or dropped for lack of a seed) in the window
        if self.store.has_proactive_dedup(chat, source, dedup_key, since=now - window_sec,
                                          statuses=self.dedup_statuses):
            return
        if self.dry_run:
            with self._dry_lock:
                if ("ev", chat, source, dedup_key) in self._dry_seen:
                    return

        # 2. Quiet hours: these are only news while they are fresh, so they are dropped; one somebody asked to be told
        # of (`defer_quiet`: a target price) becomes a reminder for the morning
        tz = chat_timezone(self.cfg, chat, resolved=self.profiles)
        quiet = chat_quiet_hours(self.cfg, chat, resolved=self.profiles)
        if in_quiet_hours(now, tz, quiet):
            if title := ev.get("defer_quiet"):
                if kept and not self.dry_run:  # it was dropped unsaid (expired, backed out of) and has happened again
                    self.store.delete_reminder(kept["id"])
                self.store.upsert_source_reminder(chat, source, dedup_key, title, quiet_end_timestamp(now, tz, quiet),
                                                  ev["payload"], at=now)
                return
            self._log_skip(chat, source, dedup_key, "skipped_quiet", brief, "quiet hours", now, window_sec)
            return

        # 3. Per-plugin daily cap
        cap = plugin.daily_cap(self.cfg, chat, self.profiles)
        if cap is not None and self.store.proactive_count_since(chat, source, day_start(now, tz),
                                                                statuses=self.cap_statuses) >= cap:
            self._log_skip(chat, source, dedup_key, "skipped_cooldown", brief, f"daily cap {cap} reached",
                           now, window_sec)
            return

        # 4. Min gap between plugin pushes (urgent plugins neither wait for it nor hold others back)
        min_gap = float(self.pcfg.get("min_gap_minutes", 30)) * 60.0
        if plugin.min_gap and min_gap > 0:
            gap_sources = tuple(p.id for p in features.pushers().values() if p.min_gap)
            last_t = self.store.last_proactive_time(chat, sources=gap_sources, statuses=self.cap_statuses)
            if last_t and (now - last_t) < min_gap:
                self._log_skip(chat, source, dedup_key, "skipped_cooldown", brief,
                               f"min gap {(now - last_t) / 60:.0f}m < {min_gap / 60:.0f}m", now, window_sec)
                return

        # 5. Draft & deliver (no seed -> dropped, and the attempt still counts for dedup: never re-sent)
        occ_key = f"ev:{chat}:{source}:{dedup_key}"
        resumed = self._load_inflight(occ_key, now)
        if resumed is not None:
            ikey, text = resumed
        else:
            ikey = None
            with usage.scope(kind="plugin", feature=plugin.id, action="draft_event", chat=chat):
                text = plugin.draft_event(self, ev, now)
        if not self._can_deliver(chat):
            return
        if not text:  # not counted for dedup, live or dry run: an update of the event may be asked again
            self._log_skip(chat, source, dedup_key, "cancelled_by_llm", brief, "LLM backed out", now, window_sec)
            return
        if self.dry_run:
            with self._dry_lock:
                self._dry_seen.add(("ev", chat, source, dedup_key))
        ikey = ikey or self._save_inflight(occ_key, text, now)
        status = self._send(chat, text, source, **({"idempotency_key": ikey} if ikey else {}))
        tx = self.store.transaction() if hasattr(self.store, "transaction") else contextlib.nullcontext()
        with tx:
            self.store.log_proactive(chat, source, dedup_key, status, text[:200], ev.get("kind") or source, at=now)
            self._clear_inflight(occ_key, now)
