"""Speech to text for voice messages ([stt] in config.toml).

  provider = "openai"  [models.stt] (gpt-transcribe) hears the clip; the chat's stt_terms go in its prompt
  provider = "http"    POST the clip to `url`, an STT service of your own (below); fallback = "openai" sends
                       it to [models.stt] when the service fails or hears nothing
  offline = true       with provider = "http": `url` (on this machine: config validation checks) also hears the
                       voices of 关闭 chats, mode "offline", to catch a spoken 开启. Never a fallback: the audio
                       stays here. With provider = "openai" it is off (the panel hides it there too).

The service's side: a multipart POST of `file` (the WAV as saved, data/media/<key>) and `meta`, a JSON object
{mode: "full" | "offline", terms, key, chat, chat_name, sender, sender_name, time, voice_ms, local_id}. It
answers JSON {text, error?, provider?, steps?, candidates?, meta?, usage?}:
  steps       [{name, state: ok | bad | skip, seconds, note}]: the chain the /agent chat view draws
  candidates  {name: text}: what each recognizer heard
  meta        {summary, ok, title, error, scores: [{label, value, threshold?, ok?}]}: the verdict card
  usage       its model calls (ai.usage.capture events), counted in /agent 统计
Only `text` is required.

Live steps (optional): the request says `Accept: application/x-ndjson, application/json` (mode "full"). The
service may then answer application/x-ndjson, one JSON object per line: {"progress": [steps so far]} each time
the chain moves, the step being worked on with state "run" and `seconds` spent on it so far, and last the
answer above. The chat view draws the chain as it goes; a plain JSON answer shows one running 外部语音服务 step.
"""
import json
import os
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import ai
from ai import usage

from ..core import schema
from ..core.log import log

DEFAULTS = {"provider": "openai", "prompt": "微信语音。请用简体中文转写，加标点。", "languages": [], "url": "",
            "offline": False, "timeout_seconds": 60, "fallback": "openai"}  # as in config.toml
STATES = ("ok", "bad", "skip")
STREAM = "application/x-ndjson"


@dataclass
class Result:
    provider: str
    text: str = ""
    error: str = ""
    latency: float = 0.0
    extra: dict = field(default_factory=dict)  # steps, candidates, meta (kept with the message, for the chat view)


def settings(cfg) -> dict:
    """[stt] over DEFAULTS; `offline` as it acts: only the HTTP service hears 关闭 chats."""
    s = {**DEFAULTS, **((cfg or {}).get("stt") or {})}
    s["offline"] = s["offline"] is True and s["provider"] == "http"
    return s


def _step(name: str, secs: float, err: str = "", note: str = "") -> dict:
    return {"name": name, "state": "bad" if err else "ok", "seconds": round(secs, 2), "note": err or note}


def _running(name: str) -> dict:
    return {"name": name, "state": "run", "seconds": 0, "note": ""}


def _steps(raw, states=STATES) -> list[dict]:
    """A service's steps in the shape above. It owes only `text`, and the chat view reads every record of a
    chat, so a malformed step is mended here, where it enters, rather than breaking that page later."""
    return [{"name": str(s.get("name") or "转写"), "state": s.get("state") if s.get("state") in states else "ok",
             "seconds": round(s["seconds"], 2) if isinstance(s.get("seconds"), (int, float)) else 0,
             "note": str(s.get("note") or "")}
            for s in (raw if isinstance(raw, list) else ()) if isinstance(s, dict)]


def _num(v) -> float:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def _meta(raw) -> dict:
    """The verdict card, mended like _steps: a dict, with `scores` a list of {label, value, threshold?, ok?}."""
    if not isinstance(raw, dict):
        return {}
    m = {k: str(raw[k]) for k in ("summary", "title", "error") if raw.get(k)}
    if "ok" in raw:
        m["ok"] = bool(raw["ok"])
    scores = [{"label": str(sc.get("label") or ""), "value": _num(sc.get("value")),
               **({"threshold": _num(sc["threshold"])} if sc.get("threshold") is not None else {}),
               **({"ok": bool(sc["ok"])} if sc.get("ok") is not None else {})}
              for sc in (raw.get("scores") if isinstance(raw.get("scores"), list) else ()) if isinstance(sc, dict)]
    return {**m, **({"scores": scores} if scores else {})}


def _candidates(raw) -> dict:
    return {str(k): str(v) for k, v in raw.items() if v} if isinstance(raw, dict) else {}


def _clocked(progress):
    """`progress` as transcribe() calls it: each running step gets its `start` (epoch seconds: when it was first
    seen, less what the service says it spent on it already), and a failing callback never fails the voice."""
    if progress is None:
        return None
    started = {}

    def tell(steps):
        now = time.time()
        for st in steps:
            if st["state"] == "run":
                st["start"] = started.setdefault(st["name"], round(now - st["seconds"], 2))
        try:
            progress(steps)
        except Exception as e:
            log(f"stt: progress not kept: {type(e).__name__}: {e}")
    return tell


def _openai(wav: bytes, cfg: dict, s: dict, terms, tell=None) -> Result:
    if tell:
        tell([_running("语音转写")])
    t = time.monotonic()
    try:
        text = ai.transcribe(cfg, "stt", wav, ai.audio.with_terms(s["prompt"], terms), s["languages"],
                             timeout=s["timeout_seconds"], action="transcribe").strip()
        err = "" if text else "empty transcript"
    except Exception as e:
        text, err = "", f"{type(e).__name__}: {e}"
    secs = time.monotonic() - t
    note = "" if err else ai.resolve(cfg, "stt").label
    return Result("openai", text, err, round(secs, 2), {"steps": [_step("语音转写", secs, err, note)]})


def _ask(s: dict, wav: bytes, terms, meta: dict, mode: str, tell=None) -> dict:
    """The service's answer to one clip. tell: asks for live steps and gets each {"progress": …} line's."""
    import httpx  # looked up per call, so tests patching httpx.stream reach it

    timeout = float(s["timeout_seconds"])
    t = time.monotonic()
    with httpx.stream("POST", s["url"], timeout=httpx.Timeout(timeout, connect=min(10.0, timeout), pool=10.0),
                      headers={"Accept": f"{STREAM}, application/json"} if tell else None,
                      data={"meta": json.dumps({**meta, "mode": mode, "terms": list(terms)}, ensure_ascii=False)},
                      files={"file": (meta["key"], wav, "audio/wav")}) as r:
        if r.status_code != 200:
            r.read()
            raise RuntimeError(f"HTTP {r.status_code}: {' '.join(r.text.split())[:200]}")
        if not r.headers.get("content-type", "").startswith(STREAM):
            r.read()
            return r.json()
        answer = None
        for line in r.iter_lines():  # httpx's read timeout bounds each line; this, the whole answer
            if time.monotonic() - t > timeout:
                raise TimeoutError(f"no answer within {timeout:g}s")
            if not line.strip():
                continue
            d = json.loads(line)
            if isinstance(d, dict) and "progress" in d:
                if tell:
                    tell(_steps(d["progress"], STATES + ("run",)))
            else:
                answer = d
        if answer is None:
            raise ValueError("the stream ended without an answer")
        return answer


def _http(wav: bytes, s: dict, terms, meta: dict, mode: str, tell=None) -> Result:
    if tell:
        tell([_running("外部语音服务")])
    t = time.monotonic()
    try:
        d = _ask(s, wav, terms, meta, mode, tell)
        if not isinstance(d, dict):
            raise ValueError(f"expected a JSON object, got {type(d).__name__}")
        usage.forward(d.get("usage") or ())
        text = str(d.get("text") or "").strip()
        if text or mode == "offline":
            extra = {"steps": _steps(d.get("steps")), "candidates": _candidates(d.get("candidates")),
                     "meta": _meta(d.get("meta"))}
            return Result(str(d.get("provider") or "http"), text, str(d.get("error") or ""),
                          round(time.monotonic() - t, 2), {k: v for k, v in extra.items() if v})
        err = str(d.get("error") or "empty transcript")
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    secs = time.monotonic() - t
    return Result("http", "", err, round(secs, 2), {"steps": [_step("外部语音服务", secs, err)]})


def transcribe(path: str, cfg: dict, *, terms=(), meta: dict | None = None, offline: bool = False,
               progress=None) -> Result:
    """One voice with [stt] (cfg: the whole config). offline: a 关闭 chat's voice, to the local service only.
    progress: called with the steps so far (as Result.extra["steps"], plus state "run" and `start` for the one
    being worked on) each time the chain moves; not in offline mode. Never raises; see Result.error."""
    s = settings(cfg)
    meta = {**(meta or {}), "key": os.path.basename(path)}
    try:
        with open(path, "rb") as f:
            wav = f.read()
    except OSError as e:
        return Result(s["provider"], error=f"{type(e).__name__}: {e}")
    with usage.scope(kind="builtin", feature="stt"):
        if offline:
            return _http(wav, s, (), meta, "offline")
        tell = _clocked(progress)
        if s["provider"] == "openai":
            return _openai(wav, cfg, s, terms, tell)
        r = _http(wav, s, terms, meta, "full", tell)
        if r.text or s["fallback"] != "openai":
            return r
        log(f"stt: {s['url']} failed ({r.error}); falling back to [models.stt]")
        failed = r.extra.get("steps", [])
        fb = _openai(wav, cfg, s, terms, tell and (lambda steps: tell(failed + steps)))
        fb.extra = {"steps": failed + fb.extra["steps"], "http_error": r.error}
        fb.latency = round(r.latency + fb.latency, 2)
        return fb


def _check_stt(tbl: dict, label: str):
    if tbl.get("provider", "openai") not in ("openai", "http"):
        raise ValueError(f"{label}.provider 只能是 openai 或 http")
    if tbl.get("fallback", "") not in ("", "openai"):
        raise ValueError(f"{label}.fallback 只能是 openai 或空")
    url = urlparse(tbl.get("url", "") if isinstance(tbl.get("url", ""), str) else "")
    if tbl.get("provider") == "http" and not (url.scheme in ("http", "https") and url.hostname):
        raise ValueError(f"{label}.provider = http 时，{label}.url 要是 http(s) 地址")
    if not isinstance(tbl.get("offline", False), bool):
        raise ValueError(f"{label}.offline 必须是 true 或 false")
    if (tbl.get("offline") and tbl.get("provider") == "http"  # it acts only with the HTTP service
        and url.hostname not in ("127.0.0.1", "localhost", "::1")):  # 关闭 chats' audio stays here
        raise ValueError(f"{label}.offline 要求 {label}.url 是本机地址（127.0.0.1 / localhost）")


schema.register(schema.Section("stt", (
    schema.Field("prompt", "str"), schema.Field("url", "str"), schema.Field("languages", "strlist"),
    schema.Field("timeout_seconds", "num", lo=1)), defaults=DEFAULTS, check=_check_stt))
