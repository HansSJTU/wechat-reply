"""Gemini's native API (generateContent and the Files API), for what its OpenAI-compatible endpoint can't take:
a video. ai.generate sends a request here when it carries an input_video part and the provider's `video` is
"gemini"; everything else on Gemini goes through the `chat` adapter.

  POST {root}/models/{model}:generateContent   x-goog-api-key; contents[].parts: text, inline_data
                                                {mime_type, data}, file_data {mime_type, file_uri}, video_metadata
  POST {upload root}/files                     resumable upload (start, then upload + finalize), then
  GET  {root}/{files/…}                         until its state is ACTIVE; DELETE it afterwards

{root} is the provider's base_url without its "/openai" ("…/v1beta"); the upload root puts "/upload" before
the version ("…/upload/v1beta").
"""
import os
import time

from . import http

API = "generate_content"


def root(m) -> str:
    return m.base_url.removesuffix("/openai")


def upload_root(m) -> str:
    base = root(m)
    scheme, _, rest = base.partition("://")
    host, _, path = rest.partition("/")
    return f"{scheme}://{host}/upload/{path}"


def _headers(key: str) -> dict:
    return {"x-goog-api-key": key, "Content-Type": "application/json"}


def _data_uri(url: str) -> tuple[str, str]:
    head, _, data = url.partition(",")
    return head[5:].split(";")[0], data


def _part(p: dict) -> dict:
    t = p.get("type")
    if t in ("input_text", "output_text", "text"):
        return {"text": p.get("text", "")}
    if t == "input_image":
        url = p["image_url"]
        if not url.startswith("data:"):
            raise ValueError("gemini: an image must be a data: URL here")
        mime, data = _data_uri(url)
        return {"inline_data": {"mime_type": mime or "image/jpeg", "data": data}}
    if t == "input_video":
        if p.get("file_uri"):
            part = {"file_data": {"mime_type": "video/mp4", "file_uri": p["file_uri"]}}
        elif str(p.get("video_url", "")).startswith("data:"):
            mime, data = _data_uri(p["video_url"])
            part = {"inline_data": {"mime_type": mime or "video/mp4", "data": data}}
        else:
            raise ValueError("gemini: a video goes inline (data: URL) or through the Files API")
        if p.get("fps"):
            part["video_metadata"] = {"fps": float(p["fps"])}
        return part
    if t == "input_audio":
        return {"inline_data": {"mime_type": f"audio/{p.get('format', 'wav')}", "data": p["data"]}}
    raise ValueError(f"gemini: unsupported content part {t!r}")


def _contents(items: list) -> list[dict]:
    out = []
    for it in items:
        if it.get("type") not in (None, "message") or it.get("role") not in ("user", "assistant"):
            continue
        content = it["content"]
        parts = [{"text": content}] if isinstance(content, str) else [_part(p) for p in content]
        out.append({"role": "model" if it["role"] == "assistant" else "user", "parts": parts})
    return out


def call(m, key: str, req, timeout: float, tool_choice: str | None = None, action=None) -> tuple[str, list]:
    """(text, Responses-shaped output items) of one generateContent. No tools or web search here: a video
    summary needs neither. effort becomes the thinking level; thinking off asks for the lowest one ("low": the
    newer models can't switch thinking off)."""
    if req.tools:
        raise ValueError("gemini generateContent: function tools are not wired here")
    body = {"contents": _contents(req.input)}
    if req.instructions:
        body["system_instruction"] = {"parts": [{"text": req.instructions}]}
    gen = {}
    level = m.params.get("effort") or ("low" if m.params.get("thinking") is False else None)
    if level:
        gen["thinking_config"] = {"thinking_level": level}
    if "temperature" in m.params:
        gen["temperature"] = m.params["temperature"]
    if req.schema:
        gen.update(response_mime_type="application/json", response_json_schema=req.schema)
    if gen:
        body["generation_config"] = gen
    r = http.post(m, API, f"{root(m)}/models/{m.name}:generateContent", headers=_headers(key), json=body,
                  timeout=timeout, action=action)
    if r.status_code != 200:
        raise http.error(m, r)
    data = r.json()
    cands = data.get("candidates") or []
    if not cands:
        why = (data.get("promptFeedback") or {}).get("blockReason") or " ".join(r.text.split())[:300]
        raise RuntimeError(f"{m.brand}: no answer ({why})")
    parts = (cands[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text") or "" for p in parts if not p.get("thought"))
    out = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}] if text else []
    return text, out


def upload_video(m, key: str, path: str, fps: float, timeout: float) -> dict:
    """The Files API: a resumable upload of an MP4, then wait until Gemini has processed it (ACTIVE). Returns
    the input_video part naming it; delete_file it afterwards."""
    size = os.path.getsize(path)
    start = http.send(f"{upload_root(m)}/files", timeout=30.0, json={"file": {"display_name": os.path.basename(path)}},
                      headers={**_headers(key), "X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
                               "X-Goog-Upload-Header-Content-Length": str(size),
                               "X-Goog-Upload-Header-Content-Type": "video/mp4"})
    url = start.headers.get("x-goog-upload-url") if start.status_code == 200 else None
    if not url:
        raise http.error(m, start, " /files")
    with open(path, "rb") as f:
        up = http.send(url, timeout=timeout, rewind=f, content=f.read(),
                       headers={"Content-Length": str(size), "X-Goog-Upload-Offset": "0",
                                "X-Goog-Upload-Command": "upload, finalize"})
    if up.status_code != 200:
        raise http.error(m, up, " /files upload")
    file = up.json().get("file") or {}
    part = {"type": "input_video", "file_uri": file.get("uri"), "file_name": file.get("name"), "fps": fps}
    try:
        state = (file.get("state") or "")
        deadline = time.monotonic() + min(timeout, 120.0)
        while state != "ACTIVE":
            if state == "FAILED":
                raise RuntimeError(f"{m.brand} file processing failed")
            if time.monotonic() > deadline:
                raise TimeoutError(f"{m.brand} file {part['file_name']} still processing")
            time.sleep(1.0)
            st = http.send(f"{root(m)}/{part['file_name']}", method="get", timeout=15.0, headers=_headers(key))
            if st.status_code != 200:
                raise http.error(m, st, f" /{part['file_name']}")
            state = st.json().get("state") or ""
        return part
    except BaseException:
        delete_file(m, key, part)
        raise


def delete_file(m, key: str, part: dict) -> None:
    try:
        http.send(f"{root(m)}/{part['file_name']}", method="delete", timeout=15.0, headers=_headers(key))
    except Exception:
        pass
