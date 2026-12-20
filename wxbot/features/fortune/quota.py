"""Per-day fortune quota tracking with two-phase atomic commit on watcher_state.

A bazi record never holds birth data or the chart: both are computed again from the profile, so the record is only
the count, whose chart it was, and whether its card went out."""
import copy
import datetime
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

KEY_PREFIX = "fortune:day:"
DRAW_KINDS = frozenset({"bazi", "tarot", "iching"})
_DEFAULT_TZ = ZoneInfo("Asia/Shanghai")
_FALLBACK_NO_CHANGE = object()


def day_prefix(chat: str) -> str:
    """Prefix covering all per-day fortune state keys of `chat`."""
    return f"{KEY_PREFIX}{chat}:"


def day_key(chat: str, local_date: str) -> str:
    """watcher_state key for `chat` on `local_date` (YYYY-MM-DD)."""
    return f"{KEY_PREFIX}{chat}:{local_date}"


def local_date_str(now: float, tz: ZoneInfo | None) -> str:
    """Format epoch seconds `now` as local YYYY-MM-DD in `tz`."""
    return datetime.datetime.fromtimestamp(now, tz or _DEFAULT_TZ).strftime("%Y-%m-%d")


def _empty_day_state(local_date: str) -> dict[str, Any]:
    return {"date": local_date, "actors": {}}


def _normalize_day_state(raw: Any, local_date: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _empty_day_state(local_date)
    actors = raw.get("actors")
    return {
        "date": str(raw.get("date") or local_date),
        "actors": copy.deepcopy(actors) if isinstance(actors, dict) else {},
    }


def _is_about(entry: Any, subject_key: str, actor_id: str) -> bool:
    """Whether a bazi record of `actor_id` is about `subject_key`, or a one-off reading by the subject themselves
    (they may have typed their own birth date without saving it). `actor_id` is "" for anyone else's record."""
    if not isinstance(entry, dict) or entry.get("forgotten"):
        return False
    key = str(entry.get("subject_key") or "")
    return bool(key) and (key == subject_key or (bool(actor_id) and key.startswith("temp:")))


def _forgotten(entry: dict[str, Any]) -> dict[str, Any]:
    """What is left of a forgotten record: it still counts as used, and its card is never sent again."""
    return {"id": entry.get("id"), "created_at": entry.get("created_at"), "card_sent": True, "forgotten": True}


def forget_subject(store: Any, chat: str, subject_key: str, owner_id: str = "") -> None:
    """Blank every bazi record about `subject_key` on every stored day of `chat`, whoever asked for it, plus
    `owner_id`'s own one-off readings. The counts stay."""
    for key in store.state_keys(day_prefix(chat)):
        def _apply(cur: Any) -> Any:
            if not isinstance(cur, dict) or not isinstance(cur.get("actors"), dict):
                return store.NO_CHANGE
            changed = False
            for actor_id, bucket in cur["actors"].items():
                entries = bucket.get("bazi") if isinstance(bucket, dict) else None
                for i, entry in enumerate(entries if isinstance(entries, list) else ()):
                    if _is_about(entry, subject_key, actor_id if actor_id == owner_id else ""):
                        entries[i] = _forgotten(entry)
                        changed = True
            return cur if changed else store.NO_CHANGE
        store.update_state(key, _apply)


@dataclass
class PendingDraw:
    """A tentative fortune draw staged during a reply turn before delivery commits it."""
    record_id: str
    actor_id: str
    kind: str
    entry: dict[str, Any]
    is_cache_hit: bool = False


class TurnQuotaTracker:
    """Per-turn quota coordinator supporting two-phase delivery commits.

    Reads combine persisted `watcher_state` with tentative entries staged earlier in the same
    turn so multiple tool calls within one turn cannot bypass `daily_limit`. Writes occur only
    on explicit `commit_drawn()` (text delivered) and `mark_card_sent()` (card image delivered),
    both atomic under `store.update_state` and strictly no-op when `dry_run=True`.
    """

    def __init__(self, store: Any, chat: str, local_date: str, dry_run: bool = False) -> None:
        self.store = store
        self.chat = chat
        self.local_date = local_date
        self.dry_run = bool(dry_run)
        self.key = day_key(chat, local_date)
        self.pending_draws: list[PendingDraw] = []
        self.committed_ids: set[str] = set()
        self._pruned: bool = False
        self._lock = threading.RLock()

    def _read_persisted(self) -> dict[str, Any]:
        if self.store is None:
            return _empty_day_state(self.local_date)
        raw = self.store.get_state(self.key, default=None)
        return _normalize_day_state(raw, self.local_date)

    def existing_draws(self, actor_id: str, kind: str) -> list[dict[str, Any]]:
        """Return persisted draws plus uncommitted non-cache-hit draws staged in this turn."""
        state = self._read_persisted()
        actor_bucket = state["actors"].get(actor_id)
        persisted = actor_bucket.get(kind) if isinstance(actor_bucket, dict) else None
        out: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        if isinstance(persisted, list):
            for item in persisted:
                if isinstance(item, dict):
                    out.append(copy.deepcopy(item))
                    rid = item.get("id")
                    if isinstance(rid, str) and rid:
                        seen_ids.add(rid)
        with self._lock:
            pending_snapshot = list(self.pending_draws)
        for p in pending_snapshot:
            if p.actor_id == actor_id and p.kind == kind and not p.is_cache_hit and p.record_id not in seen_ids:
                out.append(copy.deepcopy(p.entry))
                seen_ids.add(p.record_id)
        return out

    def count_used(self, actor_id: str, kind: str) -> int:
        """Persisted draw count plus uncommitted non-cache-hit draws staged in this turn."""
        return len(self.existing_draws(actor_id, kind))

    def find_bazi(
        self,
        actor_id: str,
        fingerprint: str,
        subject_key: str | None = None,
    ) -> dict[str, Any] | None:
        """Today's bazi record matching `fingerprint` (and `subject_key` if given), so asking again is free."""
        match: dict[str, Any] | None = None
        for entry in self.existing_draws(actor_id, "bazi"):
            if entry.get("fingerprint") != fingerprint:
                continue
            if subject_key is not None and entry.get("subject_key") != subject_key:
                continue
            match = entry
        return match

    def stage_draw(
        self,
        actor_id: str,
        kind: str,
        entry: dict[str, Any],
        *,
        is_cache_hit: bool = False,
    ) -> str:
        """Stage a tentative draw in memory (card_sent=False) and return its unique record_id."""
        if kind not in DRAW_KINDS:
            raise ValueError(f"unsupported draw kind: {kind!r}")
        rec = copy.deepcopy(entry)
        raw_id = rec.get("id")
        record_id = raw_id if (isinstance(raw_id, str) and raw_id.strip()) else f"{kind[0]}_{uuid.uuid4().hex[:12]}"
        rec["id"] = record_id
        rec["card_sent"] = False
        rec.setdefault("created_at", time.time())
        with self._lock:
            self.pending_draws.append(
                PendingDraw(
                    record_id=record_id,
                    actor_id=actor_id,
                    kind=kind,
                    entry=rec,
                    is_cache_hit=bool(is_cache_hit),
                )
            )
        return record_id

    def has_pending(self) -> bool:
        """Whether this turn has any uncommitted draws."""
        with self._lock:
            return any(
                not p.is_cache_hit and p.record_id not in self.committed_ids
                for p in self.pending_draws
            )

    def commit_drawn(self) -> None:
        """Atomically commit staged draws (card_sent=False), then prune older days."""
        if self.dry_run or self.store is None:
            return
        with self._lock:
            draws_to_commit = [
                p for p in self.pending_draws
                if not p.is_cache_hit and p.record_id not in self.committed_ids
            ]
        if not draws_to_commit:
            return

        no_change = getattr(self.store, "NO_CHANGE", _FALLBACK_NO_CHANGE)

        def _apply(cur: Any) -> Any:
            state = _normalize_day_state(cur, self.local_date)
            changed = False
            for p in draws_to_commit:
                actor_bucket = state["actors"].get(p.actor_id)
                if not isinstance(actor_bucket, dict):
                    actor_bucket = {}
                    state["actors"][p.actor_id] = actor_bucket
                kind_list = actor_bucket.get(p.kind)
                if not isinstance(kind_list, list):
                    kind_list = []
                    actor_bucket[p.kind] = kind_list
                if not any(isinstance(item, dict) and item.get("id") == p.record_id for item in kind_list):
                    item = copy.deepcopy(p.entry)
                    item["id"] = p.record_id
                    item["card_sent"] = bool(item.get("card_sent", False))
                    kind_list.append(item)
                    changed = True
            if not changed:
                return no_change if no_change is not _FALLBACK_NO_CHANGE else state
            return state

        self.store.update_state(self.key, _apply, default=_empty_day_state(self.local_date))
        with self._lock:
            for p in draws_to_commit:
                self.committed_ids.add(p.record_id)
            should_prune = not self._pruned
            self._pruned = True
        if should_prune:
            self.store.delete_state_prefix(day_prefix(self.chat), before_key=self.key)

    def forget_staged(self, subject_key: str, owner_id: str) -> None:
        """`forget_subject` for what this turn has staged."""
        with self._lock:
            for p in self.pending_draws:
                if p.kind == "bazi" and _is_about(p.entry, subject_key, p.actor_id if p.actor_id == owner_id else ""):
                    p.entry = _forgotten(p.entry)

    def mark_card_sent(self, actor_id: str, kind: str, record_id: str) -> None:
        """Ensure drawn records are committed, then atomically mark `record_id` as card_sent=True."""
        if self.dry_run or self.store is None or not record_id:
            return
        self.commit_drawn()

        no_change = getattr(self.store, "NO_CHANGE", _FALLBACK_NO_CHANGE)

        def _apply(cur: Any) -> Any:
            if not isinstance(cur, dict):
                return no_change if no_change is not _FALLBACK_NO_CHANGE else cur
            state = _normalize_day_state(cur, self.local_date)
            actor_bucket = state["actors"].get(actor_id)
            if not isinstance(actor_bucket, dict):
                return no_change if no_change is not _FALLBACK_NO_CHANGE else cur
            kind_list = actor_bucket.get(kind)
            if not isinstance(kind_list, list):
                return no_change if no_change is not _FALLBACK_NO_CHANGE else cur
            for item in kind_list:
                if isinstance(item, dict) and item.get("id") == record_id:
                    if item.get("card_sent") is True:
                        return no_change if no_change is not _FALLBACK_NO_CHANGE else state
                    item["card_sent"] = True
                    return state
            return no_change if no_change is not _FALLBACK_NO_CHANGE else state

        self.store.update_state(self.key, _apply, default=None)
        with self._lock:
            for p in self.pending_draws:
                if p.record_id == record_id:
                    p.entry["card_sent"] = True
