"""Turn one source event into what the LLM sees: a line of text plus an optional image."""
import json
import os
import re
import threading
import time

from ai import usage

from ..core.log import log
from ..core.paths import DATA
from ..features import red_packet
from ..infra import net, runtime, textutil
from ..media import emoticons, stt

# Every transcribed voice: final text, steps, optional candidates / meta (shown in the /agent chat view)
VOICE_STT = os.path.join(DATA, "voice_stt.jsonl")
_VOICE_STT_LOCK = threading.Lock()
# Voices on their way to that file, for the chat view's live chain: {key: {chat, local_id, since, at, steps}}.
# since: queued (voice_waiting), at: the last change, steps: stt.transcribe's progress (none yet: waiting).
# A voice leaves once understand() is done with it; one left behind by a crash goes after VOICE_LIVE_KEEP.
VOICE_LIVE = os.path.join(DATA, "voice_stt_live.json")
VOICE_LIVE_KEEP = 3600

VIEWABLE = {"jpg", "jpeg", "png", "gif", "webp"}
PLACEHOLDER = {"emoji": "[表情]", "video": "[视频]", "location": "[位置]", "card": "[名片]", "call": "[通话]"}


def format_file(info: dict, *, summary: str = "") -> str:
    """Render a WeChat file attachment for the LLM: `[文件] name.pdf（12 页，340 KB）` plus optional 简介."""
    name = " ".join((info.get("name") or "").split()) or "未命名文件"
    meta = []
    if (pages := int(info.get("pages") or 0)) > 0:
        meta.append(f"{pages} 页")
    elif (slides := int(info.get("slides") or 0)) > 0:
        meta.append(f"{slides} 页")
    elif (sheets := int(info.get("sheets") or 0)) > 0:
        meta.append(f"{sheets} 个工作表")
    if (sz := textutil.format_size(int(info.get("size") or 0))):
        meta.append(sz)
    head = f"[文件] {name}（{'，'.join(meta)}）" if meta else f"[文件] {name}"
    brief = " ".join((summary or info.get("summary") or "").split())
    return f"{head}\n简介：{brief}" if brief else head


MENTION = re.compile(r"@[^\s\u2005]+[\s\u2005]*")
FILLER = " \u2005。.!！~～，,、？?：:"  # around a spoken 开启 / 关闭


def command(ev, voice_text: str | None, on_words, off_words, names=(), summary_words=()) -> str | None:
    """'on' / 'off' / 'summary' when `ev` is a control command, else None: the whole text of a 1:1 message,
    "@<me> 开启" in a group, or the same said in a voice (`voice_text`, what it was heard as: in a group it must
    name the bot, one of `names`). 总结 only counts in a group (1:1 chats just ask the LLM)."""
    if ev.get("is_self"):
        return None
    if ev.get("type") == "text":
        text = ev.get("text") or ""
        if ev.get("is_group"):
            if not ev.get("mentions_me"):
                return None
            text = MENTION.sub("", text)
        word = text.strip(" 。.!！~～")
    elif ev.get("type") == "voice" and voice_text:
        text = voice_text
        if ev.get("is_group") and not any(n in text for n in names):
            return None
        for n in names:
            text = text.replace(n, " ")
        word = text.strip(FILLER)
    else:
        return None
    if word in off_words:
        return "off"
    if word in on_words:
        return "on"
    if word in summary_words and ev.get("is_group"):
        return "summary"
    return None


def card_url(ev) -> str:
    """Canonical http(s) URL of a link share card (app_type 4/5 or resolved Mini Program 33/36), else ''."""
    if ev.get("type") != "app" or ev.get("quote") or ev.get("finder"):
        return ""
    url = (ev.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return ""
    at = ev.get("app_type")
    if at in (4, 5) or (at in (33, 36) and net.readable(url)):  # a Mini Program may point at a placeholder page
        return url
    return ""


VOICE_META = ("chat", "chat_name", "sender", "sender_name", "time", "voice_ms", "local_id")  # sent with the clip


def _live(key: str, entry: dict | None) -> None:
    """Set (entry) or drop (None) one voice in VOICE_LIVE. Bookkeeping: never raises."""
    try:
        runtime.update_live(VOICE_LIVE, key, None if entry is None else {**entry, "at": time.time()}, VOICE_LIVE_KEEP)
    except Exception as e:
        log(f"voice progress {key} not kept: {type(e).__name__}: {e}")


def voice_waiting(ev: dict) -> None:
    """A voice of a 开启 chat queued behind the chat's other work: the chat view shows it waiting for its turn."""
    if ev.get("type") == "voice" and ev.get("voice_path"):
        _live(os.path.basename(ev["voice_path"]),
              {"chat": ev["chat"], "local_id": ev.get("local_id"), "since": time.time(), "steps": []})


def spot_offline(ev: dict, cfg: dict) -> str | None:
    """关闭 with [stt] offline: the local STT service listens for a spoken 开启 (the audio stays on this machine)."""
    if not stt.settings(cfg)["offline"]:
        return None
    with usage.scope(chat=ev["chat"]):
        r = stt.transcribe(ev["voice_path"], cfg, meta={k: ev.get(k) for k in VOICE_META}, offline=True)
    if r.error:
        log(f"[{ev['chat']}] offline command spotting {ev['local_id']} failed: {r.error}")
    return f"[语音] {r.text}" if r.text else None


def quote_note(ev: dict) -> str:
    """The line that says what a message replies to, after its own text; '' when it quotes nothing."""
    if not (q := ev.get("quote")):
        return ""
    who = q.get("sender") or ""
    return f"\n（引用 {who + '：' if who and who != q.get('sender_id') else ''}{q.get('text') or ''}）"


def media_quote_note(ev: dict) -> str:
    """quote_note of a photo, voice, video or sticker: kept apart from understand()'s text, which the pipeline
    matches on ("[语音] …") and later replaces (a sticker's description)."""
    return "" if ev.get("type") == "app" else quote_note(ev)


def understand(ev, cfg=None, terms=()):
    """Returns (text, image_path) or None for events the bot should ignore. cfg: the whole config, for the
    voice's [stt] (None: no STT). terms: names said in this chat, spelling hints for the speech step."""
    kind = ev["type"]
    if kind == "system":
        return None
    if kind == "text":
        return ev.get("text") or "", None
    if kind == "voice":
        if not ev.get("voice_path"):
            return "[语音，未能提取]", None
        try:
            return _voice(ev, cfg, terms), None
        finally:  # written to VOICE_STT, or not transcribed after all (关闭 by now, an error)
            _live(os.path.basename(ev["voice_path"]), None)
    if kind == "image":
        path, fmt = ev.get("image_path"), ev.get("image_format")
        if path and fmt in VIEWABLE:
            return "[图片]", path
        return "[图片，无法查看]", None
    if kind == "video":
        dur = int((ev.get("video") or {}).get("duration") or 0)
        return (f"[视频（{dur}秒）]" if dur else "[视频]"), None
    if kind == "emoji":
        return emoticons.display_text(ev.get("emoji")), None
    if kind == "app":
        if ev.get("quote"):
            return (ev.get("text") or "") + quote_note(ev), None
        if ev.get("finder"):  # 视频号 shared card (wxbot/readers/channels.py downloads & appends 简介 for 开启 chats)
            f = ev["finder"]
            who = f.get("biz_nickname") or f.get("nickname") or ""
            dur = int(f.get("duration") or 0)
            meta = "，".join(p for p in (who, f"{dur}秒" if dur else "") if p)
            head = f"[视频号（{meta}）]" if meta else "[视频号]"
            desc = " ".join((f.get("desc") or "").split())
            return f"{head} {desc}" if desc else head, None
        if ev.get("file") or ev.get("app_type") == 6:
            f = ev.get("file") if isinstance(ev.get("file"), dict) else {"name": ev.get("title") or ""}
            return format_file(f), None
        if ev.get("red_packet") or ev.get("app_type") == 2001:
            return red_packet.format_red_packet_text(ev), None
        if (url := card_url(ev)):
            src = f"（{ev['source_name']}）" if ev.get("source_name") else ""
            title = " ".join((ev.get("title") or "").split())
            desc = " ".join((ev.get("description") or "").split())
            parts = [p for p in (title, desc) if p]
            return f"[链接] {' — '.join(parts)}{src} {url}".replace("[链接]  ", "[链接] "), None
        parts = [p for p in (ev.get("title"), ev.get("description"), ev.get("url")) if p]
        src = f"（{ev['source_name']}）" if ev.get("source_name") and ev["source_name"] != ev.get("title") else ""
        return "[链接/文件] " + " — ".join(parts) + src if parts else "[应用消息]", None
    head = PLACEHOLDER.get(kind, f"[{kind}]")
    text = " ".join((ev.get("text") or "").split())  # agent-wechat's readable summary of a location / card / call
    return (f"{head} {text}" if text else head), None


def _voice(ev, cfg, terms) -> str:
    """A voice's text for the LLM; transcribed (with its steps live in VOICE_LIVE) and recorded in VOICE_STT
    when cfg is given."""
    if cfg is None:
        return "[语音]"
    key = os.path.basename(ev["voice_path"])
    since = time.time()

    def moved(steps):
        _live(key, {"chat": ev["chat"], "local_id": ev["local_id"], "since": since, "steps": steps})

    with usage.scope(chat=ev["chat"]):
        r = stt.transcribe(ev["voice_path"], cfg, terms=terms, meta={k: ev.get(k) for k in VOICE_META},
                           progress=moved)
    how = (r.extra.get("meta") or {}).get("summary")
    log(f"stt {ev['local_id']}: {r.text or r.error} ({r.latency}s)" + (f" [{how}]" if how else ""))
    rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "chat": ev["chat"], "local_id": ev["local_id"],
           "key": key, "provider": r.provider, "text": r.text,
           "error": r.error, "latency": r.latency, **r.extra}
    with _VOICE_STT_LOCK:
        with open(VOICE_STT, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return f"[语音] {r.text}" if r.text else "[语音，无法识别]"
