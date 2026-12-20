"""Every model call: a role picks the model ([models] in config.toml, ai/registry.py), one adapter per API
shape speaks to the provider.

    ai.generate(lcfg, "memory", instructions, input, schema=SCHEMA).text   # text / images / video
    ai.decide(cfg, "decide", instructions, content, questions)            # Decisions APIs: probabilities
    ai.transcribe(cfg, "stt", wav, prompt, ["zh"])                        # speech to text

`cfg`: the [llm] dict from wxbot.core.config.chat_llm_cfg (its `models`, `providers`, `timeout_seconds`), the whole
config, or None (whatever `registry.load_config` returns: an outside script or service that calls with None
sets it to its own loader). A role may also be a "provider/model" spec. This package imports nothing of wxbot, so another project can
put it on sys.path and reuse it (keys, usage, log included).
`input` is Responses API input (user / assistant messages with input_text / input_image / input_video /
input_audio parts); the `chat` adapter translates it for Chat Completions providers. Function tools run
here, in one loop for all providers: `tools` in Responses shape, `handlers` {name: fn(**args) -> JSON-able}.
"""
import contextlib
import dataclasses
import json
from dataclasses import dataclass, field

from . import audio, chat, decisions, gemini, http, keys, registry, responses, usage
from .log import log, log_throttled
from .registry import ROLES, Model, _cfg, providers, resolve

__all__ = ["ROLES", "Model", "Result", "audio", "decide", "generate", "http", "key_for", "keys", "providers", "ready",
           "resolve", "transcribe", "uploaded_video", "usage", "web_evidence"]
ADAPTERS = {"responses": responses, "chat": chat}


@dataclass
class Request:
    instructions: str
    input: list
    tools: list = field(default_factory=list)
    web_search: dict | None = None
    schema: dict | None = None
    schema_name: str = "result"


@dataclass
class Result:
    text: str
    items: list   # the output items of every round
    model: Model


def web_evidence(items: list) -> tuple[list[dict], list[dict], list[dict]]:
    """What output items show of a web search: (searches [{query, failed}] and opened pages [{url, failed}]
    from web_search_call items, by their action's type (one without an action is a search; find_in_page is
    neither), cited pages [{url, title}] from the url_citation annotations on the answer's text). The chat
    adapter keeps a provider's searches and citations in these same shapes; a provider that searched and
    says nothing of it shows none."""
    searches, opened, pages = [], [], []
    for it in items or ():
        if not isinstance(it, dict):
            continue
        if it.get("type") == "web_search_call":
            action, failed = it.get("action") or {}, it.get("status") == "failed"
            kind = action.get("type") or "search"
            if kind == "search":
                searches.append({"query": (action.get("query") or "").strip(), "failed": failed})
            elif kind == "open_page" and action.get("url") and action["url"] not in (p["url"] for p in opened):
                opened.append({"url": action["url"], "failed": failed})
        for part in it.get("content") or () if it.get("type") == "message" else ():
            for a in (part.get("annotations") or ()) if isinstance(part, dict) else ():
                if isinstance(a, dict) and a.get("type") == "url_citation" and a.get("url") \
                        and a["url"] not in (p["url"] for p in pages):
                    pages.append({"url": a["url"], "title": (a.get("title") or "").strip()})
    return searches, opened, pages


def key_for(m: Model) -> str:
    key = keys.get(m.key)
    if not key:
        raise RuntimeError(f"{m.brand}：没有配置 API Key（secrets/keys.toml 的 {m.key}）")
    return key


def ready(cfg, role: str) -> bool:
    """`role` resolves and its provider's key is set."""
    try:
        return bool(keys.get(resolve(cfg, role).key))
    except ValueError:
        return False


def _timeout(cfg, m: Model, timeout) -> float:
    """The caller's timeout, else the role's timeout_seconds, else [llm] timeout_seconds (cfg an [llm] dict
    or the whole config), else 60 s."""
    if timeout is None:
        c = _cfg(cfg)
        timeout = (m.params.get("timeout_seconds") or c.get("timeout_seconds")
                   or (c.get("llm") or {}).get("timeout_seconds") or 60)
    return float(timeout)


def _has_video(input: list) -> bool:
    return any(isinstance(it, dict) and isinstance(it.get("content"), list)
               and any(isinstance(p, dict) and p.get("type") == "input_video" for p in it["content"]) for it in input)


def generate(cfg, role: str, instructions: str, input: list, *, tools=(), handlers=None, web_search=None,
             schema=None, schema_name="result", max_tool_rounds=3, timeout=None, action=None, params=None,
             trace=None) -> Result:
    """One answer from `role`'s model. web_search: a Responses web_search tool, or None (a provider without
    web search answers without it); schema: a strict JSON schema for the answer; params: the role's settings
    overridden for this call (e.g. {"temperature": 0}). After max_tool_rounds rounds of tool calls, the
    last round is told not to call any. trace: told of each model round, model_start() before it and
    model_done(output items, final) after (e.g. to show a reply's progress)."""
    m = resolve(cfg, role)
    if params:
        m = dataclasses.replace(m, params={**m.params, **params})
    key = key_for(m)
    if web_search and not m.options.get("web_search"):
        log_throttled(f"ai:no_search:{m.provider}", f"ai: {m.brand} 不支持联网搜索，[models.{role}] 这次不搜")
        web_search = None
    timeout = _timeout(cfg, m, timeout)
    req = Request(instructions, list(input), list(tools), web_search, schema, schema_name)
    adapter = gemini if m.options.get("video") == "gemini" and _has_video(input) else ADAPTERS.get(m.api)
    if adapter is None:
        raise RuntimeError(f"{m.brand} 没有对话模型（[models.{role}]）")
    items, text = [], ""
    for step in range(max_tool_rounds + 1):
        last = step == max_tool_rounds
        if trace:
            trace.model_start()
        text, out = adapter.call(m, key, req, timeout, action=action,
                                 tool_choice="none" if last and step and (req.tools or req.web_search) else None)
        items += out
        calls = [i for i in out if i.get("type") == "function_call"]
        final = not calls or last or handlers is None
        if trace:
            trace.model_done(out, final)
        if final:
            break
        # Stateless roundtrip: echo back EVERY output item of this turn (reasoning items, web_search_call,
        # function_call) before the outputs. Reasoning models reject a function_call that arrives without
        # the reasoning item it was produced with.
        nxt = req.input + out
        for c in calls:
            name, raw = c["name"], c.get("arguments") or "{}"
            try:
                res = handlers[name](**json.loads(raw))
            except Exception as e:  # the model sees the error and can retry or explain
                log(f"ai tool {name} failed: {type(e).__name__}: {e}")
                res = {"error": f"{type(e).__name__}: {e}"}
            res_str = json.dumps(res, ensure_ascii=False)
            if getattr(handlers.get(name), "private", False):  # its arguments and answer are personal data
                log(f"ai tool {name}(…) -> {len(res_str)} chars")
            else:
                log(f"ai tool {name}({raw[:80]}) -> {res_str[:100]}")
            nxt.append({"type": "function_call_output", "call_id": c["call_id"], "output": res_str})
        req.input = nxt
    return Result(text, items, m)


def decide(cfg, role: str, instructions: str, content: list, questions: dict, *, timeout=20, action=None) -> dict:
    """Answers of `role`'s Decisions API to `questions` about `content` (ai/decisions.py has the shapes). A
    provider without one for this content answers through its chat model (decisions.emulate: 模拟打分)."""
    m = resolve(cfg, role)
    heard = "audio" if any(p.get("type") == "input_audio" for p in content) else "text"
    mode = registry.decisions_mode({**m.options, "api": m.api}, heard)
    if mode == "native":
        return decisions.DIALECTS[m.options["decisions"]](m, key_for(m), instructions, content, questions,
                                                         float(timeout), action)
    if mode == "chat":
        def ask(instr, inp):
            return generate(cfg, role, instr, inp, timeout=timeout, action=action).text
        return decisions.emulate(ask, instructions, content, questions)
    raise RuntimeError(f"{m.brand} 没有{'听音频' if heard == 'audio' else ''}的 Decisions API（[models.{role}]）")


def transcribe(cfg, role: str, wav: bytes, prompt: str | None = None, languages=(), *, timeout=120,
               action=None) -> str:
    """Speech to text with `role`'s model, in its provider's dialect (ai/audio.py). languages: codes such as
    ["zh"]; empty = the model detects it. A dialect that takes no prompt or language ignores them."""
    m = resolve(cfg, role)
    fn = audio.DIALECTS.get(m.options.get("transcribe"))
    if not fn:
        raise RuntimeError(f"{m.brand} 没有语音转写接口（[models.{role}]）")
    return fn(m, key_for(m), wav, prompt, list(languages), float(timeout), action)


@contextlib.contextmanager
def uploaded_video(cfg, role: str, path: str, fps: float, timeout: float):
    """An MP4 uploaded to `role`'s provider's Files API (Ark's /files, Gemini's resumable upload), as an
    input_video part; deleted afterwards."""
    m = resolve(cfg, role)
    if not m.options.get("files"):
        raise RuntimeError(f"{m.brand} 没有文件上传接口（[models.{role}]）")
    key = key_for(m)
    mod = gemini if m.options.get("video") == "gemini" else responses
    part = mod.upload_video(m, key, path, fps, timeout)
    try:
        yield part
    finally:
        mod.delete_file(m, key, part)
