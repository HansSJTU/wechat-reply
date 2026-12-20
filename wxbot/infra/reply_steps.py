"""The steps of one reply, shown as a chain in the /agent chat view: each reply tool the model called (maps,
skills, read_link / read_file, and any tool added later) with its time, the web searches, then 写回复.

Every tool the pipeline offers is shown unless it is offered as internal (memory, reminders, stickers:
pipeline.offer(..., shown=False)). How a call reads is up to the tool: label(fn, step, result) marks a handler with
step(args) -> {name, tag?, kind?, note?} (the chip, e.g. 高德 · 搜地点 灵隐寺) and result(res) -> a few words of what
came back (on hover). A tool without them still shows, as its name and first argument.

While the reply is being written its chain is in REPLY_LIVE ({chat: {since, at, steps}}), so the chat view shows a
正在回复 bubble before anything is sent; once sent, progress() goes into the sent row's meta as `progress` (only when
a tool ran or the model searched: a plain reply gets no chain) and the live entry goes. Steps have the shape of
runtime.Steps (name, start, end, state run|ok|bad, note) plus an optional tag and kind (its colour in the panel:
map, skill, web, or any other word). Bookkeeping only: nothing here raises into the reply."""
import inspect
import json
import os
import time
from urllib.parse import urlparse

import ai

from ..core.log import log
from ..core.paths import DATA
from . import runtime

REPLY_LIVE = os.path.join(DATA, "reply_live.json")
LIVE_KEEP = 900  # an entry the bot left behind goes after this long (the bot also clears the file when it starts)
WRITE = "写回复"
MODEL = "model"  # the kind of the 写回复 step: a tool step may be named anything (a skill titled 写回复)


def label(fn, step=None, result=None):
    """Mark reply-tool handler `fn` with how its calls read in the chain (see the module doc). Returns `fn`."""
    fn.step_label, fn.step_result = step, result
    return fn


def private(fn):
    """Mark reply-tool handler `fn` as taking personal data: ai.generate logs that it ran, not with what."""
    fn.private = True
    return fn


def short(s, n=24) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def clear() -> None:
    """No reply is being written: the bot is starting, so an entry left by the one before it (killed mid-reply)
    would show a 正在回复 bubble that never ends."""
    try:
        os.remove(REPLY_LIVE)
    except FileNotFoundError:
        pass
    except OSError as e:
        log(f"reply steps not cleared: {type(e).__name__}: {e}")


def _live(chat: str, entry: dict | None) -> None:
    """Set (entry) or drop (None) `chat`'s reply in REPLY_LIVE."""
    try:
        runtime.update_live(REPLY_LIVE, chat, entry, LIVE_KEEP)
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

    def _save(self):  # `at` on the real clock: REPLY_LIVE drops entries by it
        _live(self.chat, {"since": self.since, "at": round(time.time(), 1), "steps": [dict(s) for s in self.steps]})

    def close(self):
        _live(self.chat, None)

    # ---- model rounds (ai.generate) ------------------------------------------
    def _writing(self) -> bool:
        return bool(self.steps) and self.steps[-1].get("kind") == MODEL and self.steps[-1]["state"] == "run"

    def model_start(self):
        self._round_at = now = self._time()
        if not self._writing():  # still spinning from a round that only called hidden tools: left as it is
            self.steps.append({"name": WRITE, "kind": MODEL, "start": now, "state": "run"})
            self._save()

    def model_done(self, items, final: bool):
        """A round came back: its web searches become steps (a failed one red), then the pages it opened, then
        the pages the answer cites; the last round ends as 写回复, with its own time. The running 写回复 stays
        until a round shows something (a search here, a shown tool in _wrapped): an earlier round's time is not
        shown, it only decided which tools to call."""
        now = self._time()
        self.rounds += 1
        searches, opened, pages = ai.web_evidence(items)
        if not (searches or opened or pages or final):
            return
        if self._writing():
            self.steps.pop()
        for s in searches:
            q = s["query"]
            note = "搜索失败" + (f"：{q}" if q else "") if s["failed"] else q
            self.steps.append({"name": f"搜索 {short(q)}" if q else "搜索", "tag": "联网", "kind": "web",
                               "start": now, "end": now, "state": "bad" if s["failed"] else "ok",
                               **({"note": note[:200]} if note else {})})
        if opened:
            bad = sum(p["failed"] for p in opened)
            self.steps.append({"name": f"打开 {len(opened)} 个网页", "tag": "联网", "kind": "web",
                               "start": now, "end": now, "state": "bad" if bad == len(opened) else "ok",
                               "note": ((f"{bad} 个没打开\n" if bad else "")
                                        + "\n".join(dict.fromkeys(urlparse(p["url"]).netloc or p["url"] for p in opened)))[:200]})
        if pages:
            self.steps.append({"name": f"引用 {len(pages)} 个网页", "tag": "联网", "kind": "web",
                               "start": now, "end": now, "state": "ok",
                               "note": "\n".join(p["title"] or p["url"] for p in pages)[:200]})
        if final:
            self.steps.append({"name": WRITE, "kind": MODEL, "start": self._round_at, "end": now, "state": "ok",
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
            if step.get("note"):
                step["note"] = str(step["note"])[:200]
            if self._writing():
                self.steps.pop()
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
        call.private = getattr(fn, "private", False)
        return call

    def progress(self) -> dict | None:
        """The finished chain for the sent row's meta, or None when only the model wrote (no tool, no search)."""
        if all(s.get("kind") == MODEL for s in self.steps):
            return None
        return {"state": "done", "at": self._time(), "steps": [dict(s) for s in self.steps]}
