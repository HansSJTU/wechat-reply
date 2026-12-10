"""OpenAI-compatible Chat Completions (OpenRouter, DeepSeek, Gemini, SiliconFlow, DashScope, …): turns the
Responses-shaped request into `messages` and the answer back into Responses output items, so ai.generate's
tool loop works the same on every provider."""
import json

from . import http, usage
from .registry import effort_dropped

# An assistant turn's reasoning that must travel back with its tool calls (DeepSeek's reasoning_content,
# OpenRouter's reasoning_details): kept on its first output item under CHAT_EXTRA.
REASONING = ("reasoning_content", "reasoning_details")
CHAT_EXTRA = "chat_extra"


def _part(p: dict) -> dict:
    t = p.get("type")
    if t in ("input_text", "output_text", "text"):
        return {"type": "text", "text": p.get("text", "")}
    if t == "input_image":
        image = {"url": p["image_url"]}
        if p.get("detail"):
            image["detail"] = p["detail"]
        return {"type": "image_url", "image_url": image}
    if t == "input_video" and p.get("video_url"):  # the provider samples frames itself: fps has no field here
        return {"type": "video_url", "video_url": {"url": p["video_url"]}}
    if t == "input_audio":  # {data: base64, format: "wav"}
        return {"type": "input_audio", "input_audio": {"data": p["data"], "format": p.get("format", "wav")}}
    raise ValueError(f"chat completions: unsupported content part {t!r}" + (" (file_id)" if p.get("file_id") else ""))


def _content(content) -> str | list:
    """Text-only content as one string (some providers, DeepSeek among them, take nothing else)."""
    if isinstance(content, str):
        return content
    parts = [_part(p) for p in content]
    return "".join(p["text"] for p in parts) if all(p["type"] == "text" for p in parts) else parts


def messages(instructions: str, items: list) -> list[dict]:
    """Responses `instructions` + `input` items as Chat Completions messages. Reasoning and web search
    items are the Responses API's own and are dropped."""
    msgs = [{"role": "system", "content": instructions}] if instructions else []
    for it in items:
        t = it.get("type")
        if t == "function_call":
            call = {"id": it["call_id"], "type": "function",
                    "function": {"name": it["name"], "arguments": it.get("arguments") or "{}"}}
            if "extra_content" in it:
                call["extra_content"] = it["extra_content"]
            if msgs and msgs[-1]["role"] == "assistant":  # one assistant turn: its text and its calls
                msgs[-1].setdefault("tool_calls", []).append(call)
            else:
                msgs.append({"role": "assistant", "content": None, "tool_calls": [call]})
        elif t == "function_call_output":
            msgs.append({"role": "tool", "tool_call_id": it["call_id"], "content": it["output"]})
            continue
        elif t in (None, "message") and it.get("role"):
            msgs.append({"role": "system" if it["role"] == "developer" else it["role"], "content": _content(it["content"])})
        else:
            continue
        msgs[-1].update(it.get(CHAT_EXTRA) or {})
    return msgs


def _reasoning(m, body: dict):
    """effort, thinking and temperature in the provider's own fields; no effort with thinking off
    (registry.effort_dropped)."""
    if (effort := m.params.get("effort")) and not effort_dropped(m):
        if m.options.get("effort") == "reasoning":
            body.setdefault("reasoning", {})["effort"] = effort
        else:
            body["reasoning_effort"] = effort
    if "thinking" in m.params:
        on = bool(m.params["thinking"])
        t = m.options.get("thinking")
        if t == "type":
            body["thinking"] = {"type": "enabled" if on else "disabled"}
        elif t == "reasoning":
            body.setdefault("reasoning", {})["enabled"] = on
        elif t == "enable_thinking":
            body["enable_thinking"] = on
    if "temperature" in m.params:
        body["temperature"] = m.params["temperature"]


def call(m, key: str, req, timeout: float, tool_choice: str | None = None, action=None) -> tuple[str, list]:
    """(text, Responses-shaped output items) of one POST {base_url}/chat/completions."""
    body = {**m.options.get("body", {}), "model": m.name, "messages": messages(req.instructions, req.input)}
    if req.tools:
        body["tools"] = [{"type": "function", "function": {k: t[k] for k in ("name", "description", "parameters")
                                                           if k in t}} for t in req.tools]
        if tool_choice:
            body["tool_choice"] = tool_choice
    if req.schema:
        body["response_format"] = {"type": "json_schema", "json_schema": {
            "name": req.schema_name, "strict": True, "schema": req.schema}}
    _reasoning(m, body)
    if req.web_search and tool_choice != "none":  # ai.generate only asks a provider that has web_search
        ws = m.options.get("web_search")
        if ws == "deepseek":
            body.setdefault("tools", []).append({"type": "deepseek_web_search", "name": "deepseek_web_search"})
        elif ws == "plugin":
            body["plugins"] = [{"id": "web"}]
    r = http.post(m, "chat_completions", f"{m.base_url}/chat/completions", headers=http.bearer(key), json=body,
                  timeout=timeout, action=action)
    if r.status_code != 200:
        raise http.error(m, r)
    data = r.json()
    # an error can also come back as a 200: {"error": ...} at the top, or on the choice (OpenRouter, when the
    # upstream model failed mid-way: {"error": ..., "finish_reason": "error"})
    if usage.body_error(data) or not data.get("choices"):
        choice = (data.get("choices") or [{}])[0]
        raise http.error(m, r, err=data.get("error") or choice.get("error"))
    msg = data["choices"][0].get("message") or {}
    text = msg.get("content") or ""
    if isinstance(text, list):  # content parts: [{"type": "text", "text": ...}, ...]
        text = "".join(p.get("text") or "" for p in text if isinstance(p, dict))
    out = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}] if text else []
    # the pages a web search answer cites (OpenRouter's web plugin): as the Responses API's url_citation annotations
    cites = [{"type": "url_citation", "url": c["url"], "title": c.get("title") or ""}
             for a in msg.get("annotations") or () if isinstance(a, dict) and a.get("type") == "url_citation"
             for c in [a.get("url_citation") or a] if isinstance(c, dict) and c.get("url")]
    if out and cites:
        out[0]["content"][0]["annotations"] = cites
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        args = fn.get("arguments")
        out.append({"type": "function_call", "call_id": tc.get("id") or fn.get("name", ""), "name": fn.get("name", ""),
                    "arguments": args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)})
        # Gemini attaches the thought signature to the individual tool call.
        if "extra_content" in tc:
            out[-1]["extra_content"] = tc["extra_content"]
    if out and (extra := {k: msg[k] for k in REASONING if msg.get(k)}):
        out[0][CHAT_EXTRA] = extra
    out += _server_searches(msg)  # after CHAT_EXTRA's item: messages() drops these
    return text, out


def _server_searches(msg: dict) -> list[dict]:
    """DeepSeek's server-side search rounds (message.server_tool_calls: [{calls: [{id, status, action}]}], an
    action {type: "search", queries} or {type: "open_page", url}) as the Responses API's web_search_call items.
    A call that did not complete is shown failed."""
    items = []
    for group in msg.get("server_tool_calls") or ():
        for c in (group.get("calls") or ()) if isinstance(group, dict) else ():
            a = c.get("action") if isinstance(c, dict) else None
            if not isinstance(a, dict):
                continue
            if a.get("type") == "search":
                queries = [q for q in a.get("queries") or () if isinstance(q, str) and q.strip()]
                action = {"type": "search", "query": a.get("query") or " / ".join(queries), "queries": queries}
            elif a.get("type") == "open_page" and a.get("url"):
                action = {"type": "open_page", "url": a["url"]}
            else:
                continue
            items.append({"type": "web_search_call", "id": c.get("id") or "",
                          "status": "completed" if c.get("status") == "completed" else "failed", "action": action})
    return items
