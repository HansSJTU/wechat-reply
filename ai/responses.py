"""OpenAI Responses API (OpenAI, Volcengine Ark): the request ai.generate builds is already this shape.
Ark extras: input_video parts ({video_url | file_id, fps}), {"thinking": {"type": ...}}, and its Files API."""
import os
import time

from . import http
from .registry import effort_dropped


def call(m, key: str, req, timeout: float, tool_choice: str | None = None, action=None) -> tuple[str, list]:
    """(text, output items) of one POST {base_url}/responses."""
    body = {"model": m.name, "input": req.input}
    if req.instructions:
        body["instructions"] = req.instructions
    if m.params.get("effort") and not effort_dropped(m):
        body["reasoning"] = {"effort": m.params["effort"]}
    if "thinking" in m.params and m.options.get("thinking") == "type":
        body["thinking"] = {"type": "enabled" if m.params["thinking"] else "disabled"}
    if "temperature" in m.params:
        body["temperature"] = m.params["temperature"]
    tools = ([req.web_search] if req.web_search else []) + list(req.tools)
    if tools:
        body["tools"] = tools
    if tool_choice:
        body["tool_choice"] = tool_choice
    if req.schema:
        body["text"] = {"format": {"type": "json_schema", "name": req.schema_name, "strict": True,
                                   "schema": req.schema}}
    r = http.post(m, "responses", f"{m.base_url}/responses", headers=http.bearer(key), json=body,
                  timeout=timeout, action=action)
    if r.status_code != 200:
        raise http.error(m, r)
    out = r.json().get("output", [])
    text = "".join(c.get("text", "") for item in out if item.get("type") == "message"
                   for c in item.get("content", []) if c.get("type") == "output_text")
    return text, out


def upload_video(m, key: str, path: str, fps: float, timeout: float) -> dict:
    """Ark Files API: upload an MP4 (preprocessed at `fps` by the model itself, so its audio track is understood
    too) and wait until it is active. Returns the input_video part naming it; delete_file it afterwards."""
    with open(path, "rb") as f:
        up = http.send(f"{m.base_url}/files", timeout=timeout, rewind=f, headers=http.bearer(key),
                       data={"purpose": "user_data", "preprocess_configs[video][fps]": str(fps),
                             "preprocess_configs[video][model]": m.name},
                       files={"file": (os.path.basename(path), f, "video/mp4")})
    if up.status_code != 200:
        raise http.error(m, up, " /files")
    fid = up.json()["id"]
    deadline = time.monotonic() + min(timeout, 60.0)
    try:
        while time.monotonic() < deadline:
            st = http.send(f"{m.base_url}/files/{fid}", method="get", timeout=15.0, headers=http.bearer(key))
            if st.status_code != 200:
                raise http.error(m, st, f" /files/{fid}")
            status = st.json().get("status")
            if status == "active":
                return {"type": "input_video", "file_id": fid}
            if status in ("failed", "error", "deleted"):
                raise RuntimeError(f"{m.brand} file processing failed: {status}")
            time.sleep(0.5)
        raise TimeoutError(f"{m.brand} file {fid} still processing")
    except BaseException:
        delete_file(m, key, {"file_id": fid})
        raise


def delete_file(m, key: str, part: dict) -> None:
    try:
        http.send(f"{m.base_url}/files/{part['file_id']}", method="delete", timeout=15.0, headers=http.bearer(key))
    except Exception:
        pass
