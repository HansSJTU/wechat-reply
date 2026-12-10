"""The steps of one reply, shown as a chain in the /agent chat view: each reply tool the model called (maps,
skills, read_link / read_file, and any tool added later) with its time, the web searches, then 写回复.

Every tool the pipeline offers is shown unless it is offered as internal (memory, reminders, stickers:
pipeline.offer(..., shown=False)). How a call reads is up to the tool: label(fn, step, result) marks a handler with
step(args) -> {name, tag?, kind?, note?} (the chip, e.g. 高德 · 搜地点 灵隐寺) and result(res) -> a few words of what
came back (on hover). A tool without them still shows, as its name and first argument.

While the reply is being written its chain is in REPLY_LIVE ({chat: {since, at, steps}}), so the chat view shows a
正在回复 bubble before anything is sent; once sent, progress() goes into the sent row's meta as `progress` (only when
a tool ran or the model searched: a plain reply gets no chain) and the live entry goes. Steps have the shape of
sites.Steps (name, start, end, state run|ok|bad, note) plus an optional tag and kind (its colour in the panel:
map, skill, web, or any other word). Bookkeeping only: nothing here raises into the reply."""
import inspect
import json
import os
import threading
import time

from .log import log
from .paths import DATA

REPLY_LIVE = os.path.join(DATA, "reply_live.json")
LIVE_KEEP = 900  # an entry the bot left behind (killed mid-reply) goes after this long; the chat view's PROG_STALE_S
WRITE = "写回复"
_LOCK = threading.Lock()


def label(fn, step=None, result=None):
    """Mark reply-tool handler `fn` with how its calls read in the chain (see the module doc). Returns `fn`."""
    fn.step_label, fn.step_result = step, result
    return fn


def short(s, n=24) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def _live(chat: str, entry: dict | None) -> None:
    """Set (entry) or drop (None) `chat`'s reply in REPLY_LIVE."""
    try:
        with _LOCK:
            try:
                with open(REPLY_LIVE, encoding="utf-8") as f:
                    live = json.load(f)
            except (OSError, ValueError):
                live = {}
            if entry is None and chat not in live:
                return
            now = time.time()
            live = {k: v for k, v in (live.items() if isinstance(live, dict) else ())
                    if isinstance(v, dict) and now - (v.get("at") or 0) < LIVE_KEEP and k != chat}
            if entry is not None:
                live[chat] = entry
            tmp = REPLY_LIVE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(live, f, ensure_ascii=False)
            os.replace(tmp, REPLY_LIVE)  # the panel reads it while the bot writes
    except Exception as e:
        log(f"[{chat}] reply steps not kept: {type(e).__name__}: {e}")


def _default_step(name: str, args: dict) -> dict:
    """A tool that says nothing about itself: its name and its first text argument."""
    first = next((v for v in args.values() if isinstance(v, str) and v.strip()), "")
    return {"name": f"{name} {short(first)}" if first else name,
            "note": short(json.dumps(args, ensure_ascii=False), 200)}


class ReplySteps:
    """One reply's chain. wrap() the handlers of the tools to show; pass it to ai.generate as `trace`
    (model_start / model_done around each model round); close() when the reply is over."""

    def __init__(self, chat: str, clock=time.time):
        self.chat, self._clock = chat, clock
        self.steps, self.rounds = [], 0
        self.since = self._round_at = self._time()  # nothing is live until the first model round

    def _time(self):
        return round(self._clock(), 1)

    def _save(self):
        _live(self.chat, {"since": self.since, "at": self._time(), "steps": [dict(s) for s in self.steps]})

    def close(self):
        _live(self.chat, None)

    # ---- model rounds (ai.generate) ------------------------------------------
    def model_start(self):
        self._round_at = now = self._time()
        self.steps.append({"name": WRITE, "start": now, "state": "run"})
        self._save()

    def model_done(self, items, final: bool):
        """A round came back: its web searches become steps; the last round ends as 写回复, with its own time.
        An earlier round's time is not shown (it only decided which tools to call)."""
        now = self._time()
        self.rounds += 1
        if self.steps and self.steps[-1]["name"] == WRITE and self.steps[-1]["state"] == "run":
            self.steps.pop()
        for it in items or ():
            if isinstance(it, dict) and it.get("type") == "web_search_call":
                q = ((it.get("action") or {}).get("query") or "").strip()
                self.steps.append({"name": f"搜索 {short(q)}" if q else "搜索", "tag": "联网", "kind": "web",
                                   "start": now, "end": now, "state": "ok", **({"note": q[:200]} if q else {})})
        if final:
            self.steps.append({"name": WRITE, "start": self._round_at, "end": now, "state": "ok",
                               "note": f"共 {self.rounds} 轮模型调用，{now - self.since:.1f}s"})
        self._save()

    # ---- tools -----------------------------------------------------------------
    def wrap(self, handlers: dict) -> dict:
        """The handlers, each recording a step every time it runs."""
        return {n: self._wrapped(n, fn) for n, fn in handlers.items()}

    def _wrapped(self, name, fn):
        step_of, result_of = getattr(fn, "step_label", None), getattr(fn, "step_result", None)

        def call(*a, **kw):
            try:
                args = dict(inspect.signature(fn).bind_partial(*a, **kw).arguments) if a else kw
                step = dict(step_of(args) if step_of else _default_step(name, args))
            except Exception as e:  # a label is never worth a failed tool call
                log(f"[{self.chat}] reply step label {name}: {type(e).__name__}: {e}")
                step = {"name": name}
            step = {k: v for k, v in step.items() if v} | {"start": self._time(), "state": "run"}
            step.setdefault("name", name)
            self.steps.append(step)
            self._save()
            try:
                res = fn(*a, **kw)
            except Exception as e:
                step.update(state="bad", end=self._time(), note=f"{type(e).__name__}: {e}"[:200])
                self._save()
                raise
            err = isinstance(res, dict) and res.get("error")
            try:
                got = str(err) if err else (result_of(res) if result_of else "") or ""
            except Exception as e:
                log(f"[{self.chat}] reply step result {name}: {type(e).__name__}: {e}")
                got = ""
            step.update(state="bad" if err else "ok", end=self._time())
            if got:
                step["note"] = (f"{step['note']} → {got}" if step.get("note") and not err else got)[:200]
            self._save()
            return res
        return call

    def progress(self) -> dict | None:
        """The finished chain for the sent row's meta, or None when only the model wrote (no tool, no search)."""
        if not any(s.get("name") != WRITE for s in self.steps):
            return None
        return {"state": "done", "at": self._time(), "steps": [dict(s) for s in self.steps]}
