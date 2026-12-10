"""/agent 表情包库: the sticker catalog in bot.db and editing an entry."""
import os

from panel.api import shared


def list_stickers(db_path: str | None = None, limit: int = 1000) -> list[dict]:
    """Sticker catalog from bot.db for the /agent panel."""
    st = shared.get_store(db_path)
    rows = st.list_stickers(limit=limit)
    out = []
    for r in rows:
        mp = r.get("media_path") or ""
        out.append({
            "md5": r["md5"],
            "id": r["md5"][:8],
            "source": r["source"],
            "file_len": r["file_len"],
            "emoji_type": r["emoji_type"],
            "official_desc": r["official_desc"],
            "attached_text": r["attached_text"],
            "summary": r["summary"],
            "tags": r["tags"],
            "image": os.path.basename(mp) if (mp and os.path.isfile(mp)) else "",
            "sendable": r["sendable"],
            "seen_count": r["seen_count"],
            "sent_count": r["sent_count"],
            "last_seen_at": r["last_seen_at"],
            "last_sent_at": r["last_sent_at"],
            "created_at": r["created_at"],
        })
    return out


def mutate_sticker(body: dict, db_path: str | None = None) -> dict:
    """Update (`summary`, `tags`, `sendable`) or delete a sticker in bot.db."""
    action = (body.get("action") or "update").strip()
    md5 = (body.get("md5") or "").strip().lower()
    if not md5:
        raise ValueError("md5 不能为空")
    st = shared.get_store(db_path)
    if action == "delete":
        ok = st.delete_sticker(md5)
        if not ok:
            raise ValueError("未找到该表情包")
        return {"ok": True, "deleted": md5}
    if action != "update":
        raise ValueError(f"不支持的操作：{action}")
    ok = st.update_sticker_meta(
        md5,
        summary=body.get("summary") if "summary" in body else None,
        tags=body.get("tags") if "tags" in body else None,
        sendable=body.get("sendable") if "sendable" in body else None,
    )
    if not ok:
        raise ValueError("未找到该表情包或无变更")
    return {"ok": True, "sticker": st.get_sticker(md5)}


# ---- routes (panel/server.py): GET handlers take the query, POST handlers the JSON body
GET = {
    "/api/agent/stickers": lambda q: {"stickers": list_stickers()},
}
POST = {
    "/api/agent/sticker": mutate_sticker,
}
