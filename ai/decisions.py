"""Decisions APIs: instead of generating text, the model answers fixed questions about the input with
probabilities. Two dialects behind one call (ai.decide), and a stand-in for providers that have neither:

  openai  https://api.openai.com/v1/decisions: developer instructions + user content (text, images);
          questions "predicate" (P yes) and "choice" (one of several values, with a confidence)
  gemini  https://aistudio.google.com/docs/decisions-api: text, images and audio; yes/no ("noul") questions with
          what counts as yes and as no, and "choice" ({value: description} criteria). No instructions field:
          they go ahead of the content, or (audio only) lead every question's own
  emulate any chat model ([providers] api): it is asked to write each answer's probability as JSON (模拟打分 in
          the panel). Text and images only; the same answer shapes, so the thresholds stay as they are

Questions: {name: {"type": "predicate", "instructions": str, "yes": str, "no": str}
                 | {"type": "choice", "instructions": str, "choices": {value: description}}}
Answers:   {name: {"p": float}} for a predicate, {name: {"choice": value, "confidence": float | None}}
"""
import json
import re

from . import http


def default_url(dialect: str, base_url: str) -> str:
    """Where a dialect's Decisions API is when [providers.<id>] sets no decisions_url: next to the OpenAI API
    (openai), or beside Gemini's OpenAI-compatible /openai path (gemini). A gateway that serves it elsewhere
    sets decisions_url (系统设定 → 模型与密钥 → the provider → 高级设置)."""
    return f"{base_url.removesuffix('/openai')}/decisions" if dialect == "gemini" else f"{base_url}/decisions"


def _openai(m, key, instructions, content, questions, timeout, action):
    qs = []
    for k, q in questions.items():
        text = q["instructions"]
        if q.get("yes") or q.get("no"):
            text += f"（算是：{q.get('yes') or '是'}；不算：{q.get('no') or '不是'}）"
        if q["type"] == "choice":
            qs.append({"type": "choice", "name": k, "instructions": text,
                       "choices": [{"value": v, "description": d} for v, d in q["choices"].items()]})
        else:
            qs.append({"type": "predicate", "name": k, "instructions": text})
    body = {"model": m.name, "input": [{"role": "developer", "content": instructions},
                                       {"role": "user", "content": content}], "questions": qs}
    url = m.options.get("decisions_url") or default_url("openai", m.base_url)
    r = http.post(m, "decisions", url, headers=http.bearer(key), json=body,
                  timeout=timeout, action=action)
    if r.status_code != 200:
        raise http.error(m, r, " decisions")
    a = {x.get("name"): x for x in r.json().get("answers", [])}
    if any(a.get(k, {}).get("type") in (None, "refusal") for k in questions):
        raise RuntimeError(f"decisions: missing or refused answer: {a}")
    return {k: ({"choice": a[k]["choice"], "confidence": a[k].get("confidence", 0)} if q["type"] == "choice"
                else {"p": float(a[k]["probability"])}) for k, q in questions.items()}


def _gemini_part(p: dict) -> dict:
    """A Responses content part as a Gemini Decisions input block."""
    t = p.get("type")
    if t == "input_text":
        return {"type": "text", "text": p.get("text", "")}
    if t == "input_audio":
        return {"type": "audio", "data": p["data"], "mime_type": f"audio/{p.get('format', 'wav')}"}
    if t == "input_image":
        url = p["image_url"]
        if url.startswith("data:"):
            head, _, data = url.partition(",")
            block = {"type": "image", "data": data, "mime_type": head[5:].split(";")[0] or "image/jpeg"}
        else:
            block = {"type": "image", "uri": url, "mime_type": "image/jpeg"}
        if p.get("detail") in ("low", "high"):
            block["resolution"] = p["detail"]
        return block
    raise ValueError(f"gemini decisions: unsupported content part {t!r}")


def _gemini(m, key, instructions, content, questions, timeout, action):
    inp = [_gemini_part(p) for p in content]
    # audio alone: the instructions lead every question (how the language router was tuned); otherwise they
    # are said once, ahead of the content (adjacent text blocks are joined with no separator)
    lead = bool(instructions) and all(b["type"] == "audio" for b in inp)
    if instructions and not lead:
        inp.insert(0, {"type": "text", "text": instructions.rstrip() + "\n\n"})
    qs = {}
    for k, q in questions.items():
        text = (instructions if lead else "") + q["instructions"]
        if q["type"] == "choice":
            qs[k] = {"type": "choice", "instructions": text, "criteria": dict(q["choices"])}
        else:
            qs[k] = {"type": "noul", "instructions": text,
                     "criteria": {"true_description": q.get("yes", "是"), "false_description": q.get("no", "不是")}}
    url = m.options.get("decisions_url") or default_url("gemini", m.base_url)
    r = http.post(m, "decisions", url, timeout=timeout, action=action,
                  headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                  json={"model": m.name, "input": inp, "questions": qs})
    if r.status_code != 200:
        raise http.error(m, r, " decisions")
    a = r.json().get("answers") or {}
    out = {}
    for k, q in qs.items():
        x = a.get(k) or {}
        if q["type"] == "choice" and x.get("type") == "choice" and x.get("choice") in q["criteria"]:
            conf = (x.get("probabilities") or {}).get(x["choice"], x.get("confidence"))
            out[k] = {"choice": x["choice"], "confidence": round(float(conf), 3) if conf is not None else None}
        elif q["type"] == "noul" and x.get("type") == "noul" and isinstance(x.get("noul"), (int, float)):
            out[k] = {"p": round(float(x["noul"]), 3)}
        else:
            raise RuntimeError(f"missing answer: {' '.join(r.text.split())[:300]}")
    return out


def _clamp(v) -> float:
    return min(1.0, max(0.0, float(v)))


def emulate(generate, instructions: str, content: list, questions: dict) -> dict:
    """The answers a chat model writes when asked for them as JSON (`generate(instructions, input) -> text`):
    each yes/no question's probability of yes, each choice's value and how sure it is. No JSON schema is sent
    (DeepSeek and others take none); the first JSON object in the answer is read."""
    lines = []
    for k, q in questions.items():
        if q["type"] == "choice":
            opts = "；".join(f"{v}（{d}）" if d else v for v, d in q["choices"].items())
            lines.append(f'- "{k}"：{q["instructions"]} 只能从这些值里选一个：{opts}。'
                         f'写成 {{"choice": "选中的值", "confidence": 0 到 1 之间你有多确定}}')
        else:
            crit = f"（算是：{q.get('yes') or '是'}；不算：{q.get('no') or '不是'}）" if q.get("yes") or q.get("no") else ""
            lines.append(f'- "{k}"：{q["instructions"]}{crit} 写成 0 到 1 之间的数：这件事成立的概率')
    ask = ("\n\n下面每个问题都只针对上面的内容回答，不要写理由。只输出一个 JSON 对象，键就是问题名，不要别的文字：\n"
           + "\n".join(lines))
    text = generate(instructions, [{"role": "user", "content": [*content, {"type": "input_text", "text": ask}]}])
    match = re.search(r"\{.*\}", text or "", re.S)
    try:
        a = json.loads(match.group(0)) if match else None
    except ValueError:
        a = None
    if not isinstance(a, dict):
        raise RuntimeError(f"模拟打分：回答不是 JSON：{' '.join(str(text).split())[:200]}")
    out = {}
    for k, q in questions.items():
        x = a.get(k)
        try:
            if q["type"] == "choice":
                x = x if isinstance(x, dict) else {"choice": x}
                if x.get("choice") not in q["choices"]:
                    raise ValueError(x.get("choice"))
                conf = x.get("confidence")
                out[k] = {"choice": x["choice"], "confidence": _clamp(conf) if conf is not None else None}
            else:
                out[k] = {"p": round(_clamp(x["p"] if isinstance(x, dict) else x), 3)}
        except (KeyError, TypeError, ValueError):
            raise RuntimeError(f"模拟打分：{k} 的回答不对：{x!r}") from None
    return out


DIALECTS = {"openai": _openai, "gemini": _gemini}
