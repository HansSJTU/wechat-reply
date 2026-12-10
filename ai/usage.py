"""Model-call telemetry for the /agent 统计 panel: who made a call (scope tags) and what it cost (tokens).

Tagging rule: the entry point of a feature sets kind ("builtin" | "plugin"), feature and chat with `scope`
(pipeline, scheduler, links.describe, stt.transcribe ...); a leaf call names only its `action`.
Standard library only. With no sink set (tests, offline scripts) and no `capture`, nothing is recorded.
"""
import contextlib
import contextvars
import sys
import time
from typing import Callable

_SCOPE: contextvars.ContextVar[dict] = contextvars.ContextVar("model_usage_scope", default={})
_CAPTURE: contextvars.ContextVar[list | None] = contextvars.ContextVar("model_usage_capture", default=None)
_SINK: Callable[[dict], None] | None = None
TOKENS = ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens")
ERROR_MAX = 300  # characters of a failed call's error kept with it


def set_sink(fn: Callable[[dict], None] | None) -> Callable[[dict], None] | None:
    """Where recorded calls go (the bot and the panel: `store.record_usage`); returns the old one."""
    global _SINK
    prev, _SINK = _SINK, fn
    return prev


@contextlib.contextmanager
def use_sink(fn: Callable[[dict], None] | None):
    prev = set_sink(fn)
    try:
        yield
    finally:
        set_sink(prev)


@contextlib.contextmanager
def scope(*, kind: str | None = None, feature: str | None = None, action: str | None = None,
          chat: str | None = None):
    """Tag the model calls made in this block; an inner scope overrides only the tags it sets."""
    tags = {"kind": kind, "feature": feature, "action": action, "chat": chat}
    tok = _SCOPE.set({**_SCOPE.get(), **{k: v for k, v in tags.items() if v is not None}})
    try:
        yield
    finally:
        _SCOPE.reset(tok)


@contextlib.contextmanager
def capture():
    """Also collect the calls recorded in this block (this thread / context only) into the yielded list: an
    STT service returns them with its answer, and the bot counts them with `forward`."""
    events: list[dict] = []
    tok = _CAPTURE.set(events)
    try:
        yield events
    finally:
        _CAPTURE.reset(tok)


def forward(events) -> None:
    """Record calls another process made for us (`capture` there, or any STT service's `usage`), tagged with
    the current scope here. Only provider and model are needed; an entry without them is skipped, since
    telemetry must not fail the transcript it came with."""
    def num(v) -> int:
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and v >= 0 else 0
    for ev in events if isinstance(events, (list, tuple)) else ():
        if isinstance(ev, dict) and ev.get("provider") and ev.get("model"):
            record(provider=str(ev["provider"]), api=str(ev.get("api") or "http"), model=str(ev["model"]),
                   ok=bool(ev.get("ok", True)), latency_ms=num(ev.get("latency_ms")),
                   action=str(ev["action"]) if ev.get("action") else None,
                   error=str(ev.get("error") or ""), **{k: num(ev.get(k)) for k in TOKENS})


def extract_usage(data: dict) -> dict[str, int]:
    """Token counts of one response body: `usage` (OpenAI Responses / Decisions / Audio, Chat Completions,
    DeepSeek, Volcengine Ark) or `usageMetadata` (Gemini, whose thoughts are billed as output)."""
    if u := data.get("usage"):
        cached = (u.get("input_tokens_details") or u.get("prompt_tokens_details") or {}).get("cached_tokens")
        reasoning = (u.get("output_tokens_details") or u.get("completion_tokens_details") or {}).get("reasoning_tokens")
        return {"input_tokens": u.get("input_tokens", u.get("prompt_tokens")) or 0,
                "output_tokens": u.get("output_tokens", u.get("completion_tokens")) or 0,
                "cached_tokens": cached or u.get("prompt_cache_hit_tokens") or 0,
                "reasoning_tokens": reasoning or 0}
    um = data.get("usageMetadata") or {}
    thoughts = um.get("thoughtsTokenCount", 0)
    return {"input_tokens": um.get("promptTokenCount", 0),
            "output_tokens": um.get("candidatesTokenCount", 0) + thoughts,
            "cached_tokens": um.get("cachedContentTokenCount", 0),
            "reasoning_tokens": thoughts}


def record(*, provider: str, api: str, model: str, ok: bool = True, latency_ms: int = 0,
           action: str | None = None, error: str = "", **tokens) -> None:
    """Hand one model call, tagged with the current scope, to the sink. `error`: why a failed call failed, one
    line (the panel's tooltip on its red dot). A failing sink is logged, never raised: telemetry must not
    break a reply."""
    cap = _CAPTURE.get()
    if _SINK is None and cap is None:
        return
    sc = _SCOPE.get()
    ev = {"at": time.time(), "provider": provider, "api": api, "model": model,
          "kind": sc.get("kind", "builtin"), "feature": sc.get("feature", "other"),
          "action": action if action is not None else sc.get("action", ""), "chat": sc.get("chat", ""),
          **dict.fromkeys(TOKENS, 0), **tokens, "latency_ms": latency_ms, "ok": ok,
          "error": "" if ok else " ".join(str(error).split())[:ERROR_MAX]}
    if cap is not None:
        cap.append(ev)
    if _SINK is None:
        return
    try:
        _SINK(ev)
    except Exception as e:
        print(f"usage: recording a {model} call failed: {type(e).__name__}: {e}", file=sys.stderr)


def body_error(data) -> bool:
    """A 200 whose body is an error: {"error": {...}} at the top (OpenRouter), or on a choice when the upstream
    model failed mid-way. A null "error" (OpenAI Responses always has one) is not one."""
    if not isinstance(data, dict):
        return False
    choices = data.get("choices")
    return bool(data.get("error")) or (isinstance(choices, list) and any(
        isinstance(c, dict) and (c.get("error") or c.get("finish_reason") == "error") for c in choices))


def error_text(err) -> str:
    """A provider's "error" in one line: a string as it is; an object as its string code (Ark:
    "InvalidParameter …") and message, without Ark's " Request id: …" tail."""
    if isinstance(err, dict):
        code = err.get("code") if isinstance(err.get("code"), str) else ""
        message = str(err.get("message") or "").split(" Request id")[0]
        return f"{code} {message}".strip()
    return str(err or "")


def answer_error(r, data=None) -> str:
    """Why an answer is not ok, in one line: the HTTP status (unless 200) and the provider's message, from the
    body's "error" (a string, or an object's code and message) or a choice's error, else the body's start."""
    if data is None:
        try:
            data = r.json()
        except Exception:
            data = None
    err = data.get("error") if isinstance(data, dict) else None
    if not err and isinstance(data, dict) and isinstance(data.get("choices"), list):
        err = next((c.get("error") or "finish_reason=error" for c in data["choices"]
                    if isinstance(c, dict) and (c.get("error") or c.get("finish_reason") == "error")), None)
    detail = error_text(err) or getattr(r, "text", "")
    head = "" if r.status_code == 200 else f"HTTP {r.status_code}"
    return f"{head}: {detail}" if head and detail else head or detail


def post(provider: str, api: str, model: str, url: str, *, action: str | None = None, send=None, **kw):
    """`httpx.post(url, **kw)` (or `send(url, **kw)`), recorded as one call: not ok when it raises, answers
    non-200 or answers a 200 that carries an error, with the token counts of an ok body. Returns the response."""
    import httpx  # looked up per call, so tests patching httpx.post reach it

    t0 = time.monotonic()
    ms = lambda: int((time.monotonic() - t0) * 1000)  # noqa: E731
    try:
        r = (send or httpx.post)(url, **kw)
    except Exception as e:
        record(provider=provider, api=api, model=model, ok=False, latency_ms=ms(), action=action,
               error=f"{type(e).__name__}: {e}")
        raise
    ok, data, error = r.status_code == 200, None, ""
    try:
        data = r.json() if ok else None
        ok = ok and not body_error(data)
        tokens = extract_usage(data) if ok else {}
    except Exception:  # an odd body is the caller's to handle: count the call without tokens
        tokens = {}
    if not ok:
        try:
            error = answer_error(r, data)
        except Exception:
            error = f"HTTP {r.status_code}"
    record(provider=provider, api=api, model=model, ok=ok, latency_ms=ms(), action=action, error=error, **tokens)
    return r
