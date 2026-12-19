"""Data for the chat viewer (the 聊天 tab of the /agent panel, panel/server.py): what the WeChat bot saw, said and heard.

Merges, per watched chat:
  data/messages.jsonl         every recorded message (the source logs all watched chats)
  data/bot.db                 the bot's replies (native sends never reach WeChat's DB) and the 开启/关闭 state
  data/voice_stt.jsonl        the bot's transcription of each voice while the chat was 开启 (text, steps, optional candidates/meta)
  data/voice_stt_live.json    voices still waiting for or going through that (wxbot/app/understand.py VOICE_LIVE)
  data/reply_live.json        a reply being written: its tool steps so far (wxbot/reply_steps.py REPLY_LIVE)
  data/group_decisions.jsonl  the judge's verdict on each burst nobody @-ed the bot in (Decisions API probabilities)
  data/red_packet_live        touched when a red packet's steps (kept in bot.db) move (wxbot/features/red_packet.py LIVE)
开启 / 关闭 markers are read back from the command messages, parsed as wxbot/app/pipeline.py does.
Stdlib only (config via wxbot/core/config.py); everything stays on this machine.
"""
import atexit
import json
import os
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from wxbot.app.understand import card_url, command, format_file
from wxbot.core.config import (
    chat_group_cfg,
    is_group_chat,
    load_config,
    local_config_path,
    merge_profiles,
    switch_words,
)
from wxbot.core.paths import DATA, ROOT
from wxbot.core.store import PROFILE_IDS_KEY
from wxbot.features.red_packet import LIVE as RED_PACKET_LIVE
from wxbot.features.red_packet import clean_wishing, format_red_packet_text
from wxbot.features.deep_analysis import LIVE_FILE as DEEP_ANALYSIS_LIVE
from wxbot.features.deep_analysis import LIVE_KEEP as DEEP_ANALYSIS_KEEP
from wxbot.infra.reply_steps import LIVE_KEEP, REPLY_LIVE
from wxbot.infra.runtime import media_name, read_live

VOICE_STT = os.path.join(DATA, "voice_stt.jsonl")
VOICE_LIVE = os.path.join(DATA, "voice_stt_live.json")


def _jsonl(path: str) -> list[dict]:
    """Read a JSONL file, skipping blank or half-written lines (e.g. while monitor.py appends)."""
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out



_JSONL_CACHE: dict[str, tuple[tuple[str, int, int, int], list[dict]]] = {}
_JSONL_LOCK = threading.Lock()


def _cached_jsonl(path: str) -> list[dict]:
    """Read a JSONL file, reparsing only once its (path, inode, mtime_ns, size) changes.
    Returns a shallow list copy; the row dicts are shared — read them, never mutate them."""
    try:
        st = os.stat(path)
        sig = (path, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        with _JSONL_LOCK:
            _JSONL_CACHE.pop(path, None)
        return []
    with _JSONL_LOCK:
        cached = _JSONL_CACHE.get(path)
        if cached is None or cached[0] != sig:
            cached = (sig, _jsonl(path))
            _JSONL_CACHE[path] = cached
        return list(cached[1])


def _messages() -> list[dict]:
    """data/messages.jsonl, parsed again only once the file changed (every panel request names chats by it).
    The dicts are shared: read them, never change them."""
    return _cached_jsonl(os.path.join(DATA, "messages.jsonl"))


BRIEF = re.compile(r"\n简介(?:（[^）]*）)?：([^\n]+)")  # appended by wxbot/features/links.py

def _db():
    p = os.path.join(DATA, "bot.db")
    return sqlite3.connect(f"{Path(os.path.abspath(p)).as_uri()}?mode=ro", uri=True) if os.path.exists(p) else None


def _default_on(cfg, chat, name):
    """State before the first 开启/关闭, as wxbot/app/pipeline.py: `chats`/`mention` on, `listen` off."""
    for key, on in (("chats", True), ("mention", True), ("listen", False)):
        if chat in (cfg.get(key) or []) or name in (cfg.get(key) or []):
            return on
    return False


def _switch_row(con, chat):
    return con.execute("select on_, at from switches where chat = ?", (chat,)).fetchone()


def _state(con, key: str, default=None):
    """A value the bot saved in bot.db's watcher_state (wxbot/core/store.py Store.get_state)."""
    row = con.execute("select value from watcher_state where key = ?", (key,)).fetchone() if con else None
    try:
        return json.loads(row[0]) if row else default
    except json.JSONDecodeError:
        return default


def resolve_profiles(cfg: dict, known_chats: dict[str, dict], bot_names: dict[str, str],
                     bot_ids: dict[str, list]) -> dict[str, dict]:
    """[chat_profiles] keyed by chat id, matched the way the running bot did: it saves its key -> ids map at
    startup (`bot_ids`, remarks / nicknames / aliases resolve through WeChat's contacts, which the panel can't
    read); keys the bot hasn't seen fall back to known chat ids and display names."""
    by_name = {**{n: c for c, n in bot_names.items() if n},
               **{v["name"]: k for k, v in known_chats.items() if v.get("name")}}
    return merge_profiles(cfg.get("chat_profiles"),
                          lambda k: bot_ids[k] if k in bot_ids else [k if k in known_chats else by_name.get(k, k)])


def chats(cfg: dict | None = None) -> list[dict]:
    cfg = cfg or load_config()
    msgs = _messages()
    by_chat = {}
    for m in msgs:
        c = by_chat.setdefault(m["chat"], {"chat": m["chat"], "name": m.get("chat_name") or m["chat"],
                                           "is_group": m.get("is_group", False), "last": None, "count": 0})
        c["count"] += 1
        c["last"] = m
    out = []
    con = _db()
    try:
        for c in by_chat.values():
            row = con and _switch_row(con, c["chat"])
            on = bool(row[0]) if row else _default_on(cfg, c["chat"], c["name"])
            last = c.pop("last")
            out.append({**c, "on": on, "switched_at": row[1] if row else None, "last_time": last["time"],
                        "last_preview": _preview(last)})
    finally:
        if con is not None:
            con.close()
    return sorted(out, key=lambda c: -c["last_time"])


def _finder_info(m: dict) -> dict | None:
    """Normalized Channels card metadata for `m` (if app_type == 51 / <finderFeed>)."""
    f = m.get("finder")
    if isinstance(f, dict) and (f.get("object_id") or f.get("message_id")):  # local / agent-wechat
        return {
            "object_id": str(f.get("object_id") or f["message_id"]),
            "author": (f.get("biz_nickname") or f.get("nickname") or "").strip(),
            "desc": " ".join((f.get("desc") or "").split()),
            "duration": int(f.get("duration") or 0),
        }
    return None


def _video_duration(m: dict) -> int:
    v = m.get("video")
    if isinstance(v, dict) and v.get("duration"):
        return int(v["duration"])
    xml = m.get("xml") or ""
    if "<videomsg" in xml:
        try:
            vm = ET.fromstring(xml).find("videomsg")
            if vm is not None and (pl := (vm.attrib.get("playlength") or "").strip()).isdigit():
                return int(pl)
        except ET.ParseError:
            pass
    return 0


def _find_video_file(chat_id: str, m: dict, meta_path: str | None = None) -> str | None:
    """Basename of a downloaded MP4 in data/media/ for this message, if it still exists."""
    media_dir = os.path.join(DATA, "media")
    if meta_path:
        name = os.path.basename(meta_path)
        if name.lower().endswith(".mp4") and os.path.isfile(os.path.join(media_dir, name)):
            return name
    lid = m.get("local_id")
    if lid is None:
        return None
    candidates = []
    if (f := _finder_info(m)):
        candidates.append(media_name(chat_id, lid, "ch", f["object_id"]))
    if m.get("type") == "video":
        v = m.get("video") or {}
        candidates += [media_name(chat_id, lid, "vid", k)
                       for k in dict.fromkeys(k for k in (v.get("md5"), v.get("new_md5"), v.get("file_id"),
                                                          v.get("message_id")) if k)]
    for name in candidates:
        if os.path.isfile(os.path.join(media_dir, name)):
            return name
    return None


def _preview(m):
    t = m.get("type")
    if t == "text":
        return m.get("text") or ""
    if t == "app":
        if (f := _finder_info(m)):
            body = f"{f['author']}：{f['desc']}" if (f["author"] and f["desc"]) else (f["desc"] or f["author"])
            return f"[视频号] {body}" if body else "[视频号]"
        if m.get("app_type") == 51:
            return "[视频号]"
        if m.get("quote"):
            return m.get("text") or "[引用]"
        if (f := m.get("file")) or m.get("app_type") == 6:
            name = (f.get("name") if isinstance(f, dict) else None) or m.get("title") or ""
            return f"[文件] {name}" if name else "[文件]"
        if m.get("red_packet") or m.get("app_type") == 2001:
            return format_red_packet_text(m)
        if (m.get("app_type") in (4, 5) or card_url(m)) and m.get("title"):
            return f"[链接] {m['title']}"
    return {"voice": "[语音]", "image": "[图片]", "video": "[视频]", "emoji": "[表情]"}.get(t, f"[{t}]")


def _step(name, secs, state="ok", note=""):
    """One step of a chain as chatlog.js's chainHtml draws it (start / end only give its duration)."""
    return {"name": name, "state": state, "start": 0, "end": round(secs or 0, 2), "note": note}


def stt_chain(r) -> dict | None:
    """How the bot transcribed a voice, from its voice_stt.jsonl record: the steps it went through with their times,
    in the same shape as a link's `progress` (the chat view draws both the same way): the record's `steps`
    (wxbot/media/stt.py), or one 转写 step for a record without them."""
    if not r:
        return None
    steps = ([_step(s["name"], s["seconds"], s["state"], s.get("note", "")) for s in r["steps"]] if r.get("steps")
             else [_step(f"转写（{r['provider']}）" if r.get("provider") else "转写", r.get("latency"),
                         "bad" if r.get("error") else "ok", r.get("error") or "")])
    return {"state": "failed" if r.get("error") else "done", "steps": steps}


def live_chain(e) -> dict:
    """A voice still on its way (a VOICE_LIVE entry) as a running chain: the steps so far, or one 排队等转写 step
    while it waits for its turn. `at` (its last change) tells the chat view a chain the bot left behind. The steps
    are wxbot/media/stt.py's progress, mended there."""
    steps = [{"name": s["name"], "state": "run", "start": s.get("start", 0), "note": s["note"]} if s["state"] == "run"
             else _step(s["name"], s["seconds"], s["state"], s["note"]) for s in e.get("steps") or ()]
    return {"state": "running", "at": e.get("at") or 0,
            "steps": steps or [{"name": "排队等转写", "state": "run", "start": e.get("since") or 0, "note": ""}]}


def reply_pending(chat_id: str, bot_sender: str) -> dict | None:
    """The reply the bot is writing in this chat now, as a 正在回复 item with its steps so far (a running chain);
    None when there is none, or the bot left one behind (stopped mid-reply) more than LIVE_KEEP ago."""
    e = read_live(REPLY_LIVE).get(chat_id)
    if not e or time.time() - (e.get("at") or 0) > LIVE_KEEP:
        return None
    return {"kind": "msg", "time": e.get("since") or e["at"], "type": "text", "sender": bot_sender, "bot": True,
            "pending": True, "text": "", "progress": {"state": "running", "at": e["at"], "steps": e.get("steps") or []}}


def deep_analysis_pending(chat_id: str, bot_sender: str) -> dict | None:
    """A background deep-analysis report currently running for `chat_id`, shown as a live 深度分析 bubble."""
    e = read_live(DEEP_ANALYSIS_LIVE).get(chat_id)
    if not e or time.time() - (e.get("at") or 0) > DEEP_ANALYSIS_KEEP:
        return None
    steps = [dict(s) for s in (e.get("steps") or ())]
    if steps and not steps[0].get("tag"):
        steps[0]["tag"] = "深度分析"
        steps[0]["kind"] = "skill"
    return {"kind": "msg", "time": e.get("since") or e["at"], "type": "text", "sender": bot_sender, "bot": True,
            "pending": True, "pending_kind": "deep_analysis",
            "text": e.get("label") or "正在深度分析…",
            "progress": {"state": "running", "at": e["at"], "steps": steps}}


_STAMP_LOCK = threading.Lock()
_STAMP_DB: sqlite3.Connection | None = None
_STAMP_KEY: tuple[str, int, int] | None = None
_STAMP_GEN = 0


def _close_stamp_db_locked() -> None:
    global _STAMP_DB, _STAMP_KEY
    con, _STAMP_DB, _STAMP_KEY = _STAMP_DB, None, None
    if con is not None:
        try:
            con.close()
        except sqlite3.Error:
            pass


def close_stamp_db() -> None:
    """Close the persistent read-only SQLite connection used by `stamp()` (for tests or shutdown)."""
    with _STAMP_LOCK:
        _close_stamp_db_locked()


atexit.register(close_stamp_db)


def _open_stamp_db_locked(path: str, key: tuple[str, int, int]) -> sqlite3.Connection:
    global _STAMP_DB, _STAMP_KEY, _STAMP_GEN
    _close_stamp_db_locked()
    uri = f"{Path(path).as_uri()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None, timeout=1.0)
    _STAMP_GEN += 1
    _STAMP_DB = con
    _STAMP_KEY = key
    return con


def _query_data_version(con: sqlite3.Connection) -> int:
    cur = con.execute("PRAGMA data_version")
    try:
        row = cur.fetchone()
    finally:
        cur.close()
    if row is None:
        raise sqlite3.DatabaseError("PRAGMA data_version returned no row")
    return int(row[0])


def _db_stamp() -> str:
    """Change token for data/bot.db via a persistent read-only connection's PRAGMA data_version.
    Reopens only when the file disappears, is replaced ((path, st_dev, st_ino) changes), or errors."""
    p = os.path.abspath(os.path.join(DATA, "bot.db"))
    with _STAMP_LOCK:
        try:
            st = os.stat(p)
        except OSError:
            _close_stamp_db_locked()
            return "-"
        key = (p, st.st_dev, st.st_ino)
        reused = _STAMP_DB is not None and _STAMP_KEY == key
        try:
            con = _STAMP_DB if reused else _open_stamp_db_locked(p, key)
            dv = _query_data_version(con)
        except sqlite3.Error:
            _close_stamp_db_locked()
            if not reused:
                return "-"
            try:
                st = os.stat(p)
            except OSError:
                return "-"
            key = (p, st.st_dev, st.st_ino)
            try:
                con = _open_stamp_db_locked(p, key)
                dv = _query_data_version(con)
            except sqlite3.Error:
                _close_stamp_db_locked()
                return "-"
        return f"{_STAMP_GEN}:{st.st_ino}:{dv}"


def stamp() -> str:
    """Moves whenever a file, bot.db commit, or config the chat view reads from does: the panel asks for it
    every second and reloads the open chat only when it moved."""
    base_cfg = os.path.join(ROOT, "config.toml")
    out = []
    for p in (os.path.join(DATA, "messages.jsonl"), VOICE_STT, VOICE_LIVE, REPLY_LIVE, DEEP_ANALYSIS_LIVE,
              os.path.join(DATA, "group_decisions.jsonl"), RED_PACKET_LIVE, os.path.join(DATA, "media"),
              base_cfg, local_config_path(base_cfg)):
        try:
            st = os.stat(p)
            out.append(f"{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            out.append("-")
    out.append(_db_stamp())
    return "|".join(out)


def _decisions(chat_id, msgs):
    """The judge's verdicts for this chat, keyed by the local_id of the burst's last message. The `responses`
    judge gives no facts, need or conf (wxbot/app/prompts.py judge); a failed judge gives only `error`."""
    out = {}
    for r in _cached_jsonl(os.path.join(DATA, "group_decisions.jsonl")):
        if r.get("chat") != chat_id or not r.get("ids"):
            continue
        ids = r["ids"]
        key, v = ids[-1], r.get("verdict")
        if r.get("error"):  # the judge failed on this burst: no verdict, only why
            out[key] = {"error": r["error"], "n": len(ids), "at": r["at"]}
            continue
        if v is None:  # "reply model backed out": a note on the verdict already shown
            if key in out:
                out[key]["skipped"] = r.get("skipped")
            continue
        out[key] = {"to": v["to"], "kind": v["kind"], "conf": v.get("conf") or {}, "facts": v.get("facts") or {},
                    "need": v.get("need") or [], "rule": v.get("rule"), "p": v.get("p"), "th": v.get("th"),
                    "voice": v.get("voice", False), "reply": v.get("reply"), "reason": v.get("reason"),
                    "skipped": r.get("skipped"), "n": len(ids), "at": r["at"]}
    return out


def report_title(text: str) -> str:
    """The title of a deep-analysis image row ("[图片] 【深度分析】标题（第 2/4 张）" → "标题（第 2/4 张）")."""
    first_line = (text or "").splitlines()[0].strip() if text else ""
    return re.sub(r"^(?:\[图片\]\s*)?【深度分析】\s*", "", first_line)


def chat(chat_id: str) -> dict:
    cfg = load_config()
    on_words, off_words = switch_words(cfg)
    msgs = [m for m in _messages() if m["chat"] == chat_id]
    stt = {r["key"]: r for r in _cached_jsonl(VOICE_STT) if r.get("chat") == chat_id}
    live = read_live(VOICE_LIVE)
    bot_msgs, switch_row, briefs, video_paths, emoji_meta, file_meta, stickers, progress = [], None, {}, {}, {}, {}, {}, {}
    quoted = {}  # local_id -> what a photo or sticker answers, found after messages.jsonl was written
    rp_results = {}  # local_id -> how the bot's grab of that red packet ended (wxbot/features/red_packet.py)
    con = _db()
    if con:
        try:
            # 简介 and downloaded video_path of links / 视频号 / user videos / files (appended in bot.db)
            for text, meta in con.execute(
                "select text, meta from messages where chat = ? and (text like '%简介%' or meta like '%video_path%' or meta like '%progress%' or meta like '%emoji_%' or meta like '%\"file\"%' or meta like '%red_packet%' or meta like '%\"quoted\"%')",
                (chat_id,),
            ):
                mm = json.loads(meta or "{}")
                lid = mm.get("local_id")
                if lid is None:
                    continue
                if (b := BRIEF.findall(text)):
                    briefs[lid] = [s.strip() for s in b]
                if mm.get("video_path"):
                    video_paths[lid] = mm["video_path"]
                if mm.get("progress"):
                    progress[lid] = mm["progress"]
                if mm.get("emoji_md5") or mm.get("emoji_path"):
                    emoji_meta[lid] = mm
                if isinstance(mm.get("file"), dict):
                    file_meta[lid] = mm["file"]
                if mm.get("quoted"):
                    quoted[lid] = mm["quoted"]
                if isinstance(mm.get("red_packet"), dict):
                    rp_results[lid] = mm["red_packet"]
            for md5, summary, odesc, mpath in con.execute("select md5, summary, official_desc, media_path from stickers"):
                stickers[md5] = {"summary": summary or "", "official_desc": odesc or "", "media_path": mpath or ""}
            # manual sends from the bot account (meta.manual) are in messages.jsonl already, as is_self
            bot_msgs = con.execute("select time, role, text, image_path, meta from messages where chat = ? "
                                   "and role = 'assistant' and json_extract(meta, '$.manual') is null",
                                   (chat_id,)).fetchall()
            switch_row = _switch_row(con, chat_id)
            bot_names = _state(con, "chat_names", {}) or {}
            bot_ids = _state(con, PROFILE_IDS_KEY, {}) or {}
        finally:
            con.close()
    else:
        bot_names, bot_ids = {}, {}
    name = msgs[0].get("chat_name") if msgs else chat_id
    g = chat_group_cfg(cfg, chat_id, resolved=resolve_profiles(cfg, {chat_id: {"name": name}}, bot_names, bot_ids))
    names = g.get("names") or []
    bot_name = names[0] if names else "机器人"
    bot_sender = f"{bot_name}（机器人）" if bot_name != "机器人" else "机器人"
    decisions = _decisions(chat_id, msgs)
    is_group = is_group_chat(chat_id)
    sender_names = {m["sender"]: m["sender_name"] for m in msgs
                    if m.get("sender") and m.get("sender_name") and m["sender_name"] != m["sender"]}
    items, switches = [], []
    # on or off before any switch: the chat's reply mode when its first message was recorded (the transport)
    first_on = bool(msgs) and msgs[0]["reply"] in ("always", "mention")
    live_on = first_on  # the bot reads a spoken 开启 / 关闭 from the transcribed text while on
    for m in msgs:
        if switch_row and m["time"] > switch_row[1]:  # the latest switch (also one set outside the chat)
            live_on = bool(switch_row[0])
        it = {"kind": "msg", "time": m["time"], "type": m["type"], "sender": m.get("sender_name") or m.get("sender"),
              "self": m.get("is_self", False), "text": m.get("text"), "mentions_me": m.get("mentions_me", False)}
        if isinstance(q := m.get("quote"), dict) and q:
            # the quoted sender labelled as the log labels them: the bot by its name, a member by the sender name
            # their own messages here carry (原名（群昵称）), else the transport's name, never a bare id
            who = (q.get("sender") or "").strip()
            sid = (q.get("sender_id") or "").strip()
            if m.get("quotes_me") or q.get("from_bot"):
                who = bot_name
            elif sid and not is_group_chat(sid):
                who = sender_names.get(sid) or ("" if who == sid else who)
            it["quote"] = {"sender": who, "text": quoted.get(m.get("local_id")) or (q.get("text") or "").strip() or "[消息]"}
        heard = None
        if m["type"] == "voice" and m.get("voice_path"):
            key = os.path.basename(m["voice_path"])
            r = stt.get(key) or {}
            mandarin = r.get("text") or None
            it.update(key=key, seconds=round((m.get("voice_ms") or 0) / 1000, 1), mandarin=mandarin,
                      stt_error=r.get("error"), stt_meta=r.get("meta"), candidates=r.get("candidates") or {},
                      stt_chain=stt_chain(r) or (live_chain(live[key]) if key in live else None))
            heard = mandarin if live_on else None
            # a group voice that says the bot's name counts as an @ (wxbot/app/pipeline.py): answered directly, no judge
            if is_group and live_on and mandarin and any(n in mandarin for n in names):
                it["named"] = True
        if m["type"] == "image" and m.get("image_path") and os.path.exists(m["image_path"]):  # may have expired
            it["image"] = os.path.basename(m["image_path"])
        if m["type"] == "emoji":
            em_info = m.get("emoji") or {}
            em_m = emoji_meta.get(m.get("local_id")) or {}
            md5 = (em_info.get("md5") or em_m.get("emoji_md5") or "").lower()
            if not md5 and m.get("emoji_url"):
                mm = re.search(r"[?&]m=([0-9a-f]{32})", m["emoji_url"], re.I)
                if mm:
                    md5 = mm.group(1).lower()
            st_row = stickers.get(md5) or {}
            epath = em_m.get("emoji_path") or st_row.get("media_path") or ""
            if epath and os.path.isfile(epath):
                it["emoji_img"] = os.path.basename(epath)
            desc = st_row.get("summary") or st_row.get("official_desc") or em_info.get("official_desc") or ""
            if desc:
                it["emoji_desc"] = desc
            it["text"] = f"[表情包] {desc}" if desc else "[表情]"
        if m["type"] == "video":
            dur = _video_duration(m)
            if dur:
                it["duration"] = dur
            it["text"] = f"[视频（{dur}秒）]" if dur else "[视频]"
            if (vf := _find_video_file(chat_id, m, video_paths.get(m.get("local_id")))):
                it["video"] = vf
        if m.get("local_id") in decisions:
            it["decision"] = decisions[m["local_id"]]
        if m["type"] == "app":
            if (f := _finder_info(m)):
                it["finder"] = {"author": f["author"], "desc": f["desc"], "duration": f["duration"]}
                it["text"] = f["desc"] or (f"[视频号] {f['author']}" if f["author"] else "[视频号]")
                if (vf := _find_video_file(chat_id, m, video_paths.get(m.get("local_id")))):
                    it["video"] = vf
            elif m.get("app_type") == 51:
                it["finder"] = {"author": "", "desc": "", "duration": 0}
                it["text"] = "[视频号]"
                if (vf := _find_video_file(chat_id, m, video_paths.get(m.get("local_id")))):
                    it["video"] = vf
            elif m.get("file") or m.get("app_type") == 6:
                finfo = file_meta.get(m.get("local_id")) or (m.get("file") if isinstance(m.get("file"), dict) else {"name": m.get("title") or ""})
                it["text"] = format_file(finfo)
            elif m.get("red_packet") or m.get("app_type") == 2001:
                it["text"] = format_red_packet_text(m)
                rp = m.get("red_packet") if isinstance(m.get("red_packet"), dict) else {}
                # the card: its cover's wishing, and how the bot's grab ended ({} = not tried / still waiting)
                it["red_packet"] = {"wishing": clean_wishing(rp.get("wishing") or m.get("title") or m.get("text")),
                                    **rp_results.get(m.get("local_id"), {})}
            elif "quote" in it:
                it["text"] = m.get("text") or "[引用]"
            else:
                if card_url(m):
                    it["text"] = m.get("text") or m.get("title") or "[链接/文件]"
                    it["link"] = {"url": m["url"], "title": m.get("title") or m["url"],
                                  "description": m.get("description") or "", "source": m.get("source_name") or ""}
                elif m.get("text"):
                    it["text"] = m["text"]
                else:
                    title, desc, src = m.get("title") or "", m.get("description") or "", m.get("source_name") or ""
                    body = " — ".join(p for p in (title, desc) if p)
                    if src and src not in (title, desc):
                        body = f"{body}（{src}）" if body else src
                    it["text"] = body or "[链接/文件]"
        if not it.get("video") and m.get("local_id") in video_paths:
            if (vf := _find_video_file(chat_id, m, video_paths.get(m.get("local_id")))):
                it["video"] = vf
        if m.get("local_id") in briefs:
            it["briefs"] = briefs[m["local_id"]]
        if m.get("local_id") in progress:
            it["progress"] = progress[m["local_id"]]
        items.append(it)
        cmd = command(m, heard, on_words, off_words, names)
        if cmd:
            it.pop("named", None)  # a spoken 开启 / 关闭 is a command, not a message the bot answers
            live_on = cmd == "on"
            switches.append({"kind": "switch", "time": m["time"], "on": live_on,
                             "by": m.get("sender_name") or m.get("sender")})
    for t, role, text, img_path, meta in bot_msgs:
        mm = json.loads(meta or "{}") if meta else {}
        uncertain = bool(mm.get("uncertain"))
        mtype = mm.get("type") if mm.get("type") in ("emoji", "image") else "text"
        bi = {"kind": "msg", "time": t, "type": mtype, "sender": bot_sender,
              "bot": True, "text": f"[发送状态未确认] {text}" if uncertain else text}
        if uncertain:
            bi["uncertain"] = True
        if isinstance(mm.get("quote"), dict):
            bi["quote"] = mm["quote"]
        if mm.get("progress"):  # the reply's tool steps (wxbot/reply_steps.py)
            prog = mm["progress"]
            if mm.get("deep_analysis") and isinstance(prog, dict) and prog.get("steps"):
                st0 = dict(prog["steps"][0])
                if not st0.get("tag"):
                    st0["tag"] = "深度分析"
                    st0["kind"] = "skill"
                prog = {**prog, "steps": [st0, *prog["steps"][1:]]}
            bi["progress"] = prog
        if mtype == "image" and img_path and os.path.isfile(img_path):
            bi["image"] = os.path.basename(img_path)
            if mm.get("deep_analysis"):
                bi["deep_analysis"] = True
                bi["report_title"] = report_title(text)
        if mtype == "emoji":
            st_row = stickers.get((mm.get("emoji_md5") or "").lower()) or {}
            epath = mm.get("emoji_path") or st_row.get("media_path") or ""
            desc = st_row.get("summary") or st_row.get("official_desc") or re.sub(r"^\[表情包\]\s*", "", text or "")
            if epath and os.path.isfile(epath):
                bi["emoji_img"] = os.path.basename(epath)
            if desc or uncertain:
                bi["emoji_desc"] = ("[发送状态未确认] " if uncertain else "") + desc if desc else "[发送状态未确认]"
        items.append(bi)
    if switch_row and not any(abs(s["time"] - switch_row[1]) < 5 for s in switches):  # set outside a chat command
        # no member sent it: the panel's 启用机器人 switch (panel/api/chats.py set_chat_switch); the UI words it
        switches.append({"kind": "switch", "time": switch_row[1], "on": bool(switch_row[0]), "by": ""})
    switches.sort(key=lambda s: s["time"])
    last_t = max([i["time"] for i in items] + [s["time"] for s in switches], default=0)
    if (pend := reply_pending(chat_id, bot_sender)):
        pend["time"] = max(pend["time"], last_t + 0.001)
        last_t = pend["time"]
        items.append(pend)
    if (da_pend := deep_analysis_pending(chat_id, bot_sender)):
        da_pend["time"] = max(da_pend["time"], last_t + 0.001)
        items.append(da_pend)
    # state periods for the strip: from the first message, initial state, then each switch
    start = min([i["time"] for i in items] + [s["time"] for s in switches], default=0)
    state = first_on
    periods, t0 = [], start
    for s in switches:
        if s["on"] != state:
            periods.append({"from": t0, "to": s["time"], "on": state})
            t0, state = s["time"], s["on"]
    current = bool(switch_row[0]) if switch_row else state
    periods.append({"from": t0, "to": None, "on": state})
    timeline = sorted(items + switches, key=lambda x: (x["time"], x["kind"] != "switch"))
    return {"chat": chat_id, "name": name, "is_group": is_group, "on": current, "periods": periods,
            "bot_name": bot_name, "group_auto": bool(g.get("auto", False)),
            "threshold": float(g.get("reply_threshold", 0.75)), "fact_thresholds": g.get("fact_thresholds") or {},
            "voice_threshold": float(g.get("voice_reply_threshold", 0.94)),
            "items": timeline}
