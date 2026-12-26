"""A chat's memory in /agent: searching it, editing facts and episodes, 立即整理."""
import datetime

from panel.api import shared
from wxbot.core.config import chat_timezone
from wxbot.core.lunar import parse_local_iso
from wxbot.features.memory import MemoryManager


def search_chat_memory(chat: str, query: str = "", speaker: str = "", days_back: int | None = None,
                       cfg: dict | None = None, db_path: str | None = None) -> dict:
    _, st, _, _, _ = shared.request_context(cfg, db_path)
    res = st.search_memory(chat, query=query, speaker=speaker, days_back=days_back, limit=15)
    for m in res["messages"]:
        m["time_local"] = datetime.datetime.fromtimestamp(m["time"]).strftime("%Y-%m-%d %H:%M")
    return res


def episode_messages(chat: str, ep_id: int, offset: int = 0, db_path: str | None = None) -> dict:
    size = 40
    messages = shared.get_store(db_path).episode_messages(chat, ep_id, max(0, offset), size + 1)
    return {"messages": messages[:size], "more": len(messages) > size}


def mutate_fact(body: dict, cfg: dict | None = None, db_path: str | None = None) -> dict:
    cfg, st, profiles, _, _ = shared.request_context(cfg, db_path)
    action = body.get("action")
    chat = (body.get("chat") or "").strip()
    tz = chat_timezone(cfg, chat, resolved=profiles)

    if action == "add":
        content = (body.get("content") or "").strip()
        if not chat or not content:
            raise ValueError("请填写要记住的内容")
        vu = parse_local_iso(body.get("valid_until") or "", tz, default_hour=23)
        fid = st.add_fact(chat, body.get("category") or "fact", content,
                          subject=(body.get("subject") or "").strip(), valid_until=vu)
        return {"ok": True, "id": fid}
    fid = int(body["id"])
    if action == "update":
        upd = {}
        for k in ("category", "subject", "content", "status"):
            if k in body and body[k] is not None:
                upd[k] = str(body[k]).strip()
        if "valid_until" in body:
            upd["valid_until"] = parse_local_iso(body.get("valid_until") or "", tz, default_hour=23)
        return {"ok": st.update_fact(fid, **upd)}
    if action == "archive":
        return {"ok": st.update_fact(fid, status="archived")}
    if action == "restore":
        return {"ok": st.update_fact(fid, status="active")}
    if action == "delete":
        return {"ok": st.delete_fact(fid)}
    raise ValueError(f"unknown action: {action}")


def mutate_episode(body: dict, db_path: str | None = None) -> dict:
    st = shared.get_store(db_path)
    if body.get("action") == "delete":
        return {"ok": st.delete_episode(int(body["id"]))}
    raise ValueError("unknown action")


def trigger_extract(chat: str, cfg: dict | None = None, db_path: str | None = None) -> dict:
    cfg, st, profiles, _, _ = shared.request_context(cfg, db_path)
    mem = MemoryManager(cfg, st, profiles=profiles)
    return {"ok": True, "result": mem.extract_chat(chat, force=True)}


# ---- routes (panel/server.py): GET handlers take the query, POST handlers the JSON body
GET = {
    "/api/agent/episode/messages": lambda q: episode_messages(
        q.get("c", ""), int(q.get("id", "0")), int(q.get("offset", "0"))),
    "/api/agent/episodes": lambda q: {"episodes": shared.get_store().episodes_on_day(
        q.get("c", ""), q.get("day", ""))},
    "/api/agent/search": lambda q: search_chat_memory(
        q.get("c", ""), query=q.get("q", ""), speaker=q.get("speaker", ""),
        days_back=int(q["days"].strip()) if q.get("days", "").strip().isdigit() else None),
}
POST = {
    "/api/agent/fact": mutate_fact,
    "/api/agent/episode": mutate_episode,
    "/api/agent/extract": lambda r: trigger_extract(r.get("chat", "")),
}
