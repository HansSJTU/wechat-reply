"""Speech to text, one function per provider dialect ([providers] transcribe), all (m, key, wav, prompt,
languages, timeout, action) -> text:

  openai    POST {base_url}/audio/transcriptions, multipart: model, prompt, language(s) (OpenAI, 智谱, 硅基流动)
  deepseek  POST {base_url}/v1/tools/asr, multipart `file` only: no model, prompt or language (it detects the
            language); 16-bit WAV, at most 120 s and 8 MiB
  volc      火山豆包语音 flash recognition (录音文件识别极速版): POST {base_url}/api/v3/auc/bigmodel/recognize/flash,
            JSON with the audio in base64, the new console's single X-Api-Key; the model is its model_name
            ("bigmodel"). The answer's X-Api-Status-Code says how it went (20000000 ok, 20000003 silence)
  gemini    Gemini native generateContent: POST {root}/models/{model}:generateContent with inline base64 WAV.
            Dedicated transcribe models (gemini-3.5-transcribe) take audio only and detect the language
            automatically; general multimodal Gemini models also get the prompt text
"""
import base64
import uuid

from . import gemini as _gemini, http


def with_terms(prompt: str, terms=()) -> str:
    """`prompt` plus the names said in a chat ("词" or "词：说明", the note dropped) as spelling hints."""
    names = [n for n in dict.fromkeys(t.replace(":", "：").split("：")[0].strip() for t in terms) if n]
    return f"{prompt}可能提到的名字：{'、'.join(names)}。" if names else prompt


def openai(m, key: str, wav: bytes, prompt: str | None, languages: list[str], timeout: float,
           action=None) -> str:
    data: dict = {"model": m.name}
    if prompt:
        data["prompt"] = prompt
    if languages:
        if m.name == "gpt-transcribe":  # it takes a list of languages
            data["languages[]"] = languages
        else:
            data["language"] = languages[0]
    r = http.post(m, "audio_transcriptions", f"{m.base_url}/audio/transcriptions", headers=http.bearer(key),
                  data=data, files={"file": ("audio.wav", wav, "audio/wav")}, timeout=timeout, action=action)
    if r.status_code != 200:
        raise http.error(m, r)
    return r.json()["text"]


def deepseek(m, key: str, wav: bytes, prompt: str | None, languages: list[str], timeout: float,
             action=None) -> str:
    r = http.post(m, "asr", f"{m.base_url}/v1/tools/asr", headers=http.bearer(key),
                  files={"file": ("audio.wav", wav, "audio/wav")}, timeout=timeout, action=action)
    if r.status_code != 200:
        raise http.error(m, r)
    return r.json().get("text") or ""


VOLC_OK, VOLC_SILENT = "20000000", "20000003"


def volc(m, key: str, wav: bytes, prompt: str | None, languages: list[str], timeout: float,
         action=None) -> str:
    body = {"user": {"uid": "wechat-reply"},
            "audio": {"data": base64.b64encode(wav).decode(), "format": "wav"},
            "request": {"model_name": m.name, "enable_itn": True, "enable_punc": True}}
    r = http.post(m, "asr", f"{m.base_url}/api/v3/auc/bigmodel/recognize/flash", json=body, timeout=timeout,
                  action=action, headers={"X-Api-Key": key, "X-Api-Resource-Id": "volc.bigasr.auc_turbo",
                                          "X-Api-Request-Id": str(uuid.uuid4()), "X-Api-Sequence": "-1"})
    status = r.headers.get("X-Api-Status-Code", "")
    if status == VOLC_SILENT:
        return ""
    if r.status_code != 200 or status != VOLC_OK:
        raise http.error(m, r, err=f"{status} {r.headers.get('X-Api-Message', '')}".strip() or None)
    return ((r.json().get("result") or {}).get("text")) or ""


def gemini(m, key: str, wav: bytes, prompt: str | None, languages: list[str], timeout: float,
           action=None) -> str:
    parts: list[dict] = [{"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(wav).decode()}}]
    if "transcribe" not in m.name.lower():
        parts.append({"text": prompt or "请准确转写这段语音，只输出转写文字，不要解释。"})
    body = {"contents": [{"role": "user", "parts": parts}]}
    r = http.post(m, _gemini.API, f"{_gemini.root(m)}/models/{m.name}:generateContent",
                  headers=_gemini._headers(key), json=body, timeout=timeout, action=action)
    if r.status_code != 200:
        raise http.error(m, r)
    data = r.json()
    cands = data.get("candidates") or []
    if not cands:
        block = (data.get("promptFeedback") or {}).get("blockReason")
        if block:
            raise RuntimeError(f"{m.brand}: no answer ({block})")
        return ""
    res_parts = (cands[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text") or "" for p in res_parts if not p.get("thought"))


DIALECTS = {"openai": openai, "deepseek": deepseek, "volc": volc, "gemini": gemini}
