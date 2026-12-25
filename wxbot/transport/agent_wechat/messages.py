"""Map agent-wechat daemon message payloads to the shared bot event dict."""
import hashlib
import re

from ...core.config import is_group_chat
from ...infra import textutil
from ..base import QUOTED, TYPES, format_quoted_finder
from .client import epoch

# Daemon MessageSummary.kind -> ((event_key, summary_key), ...). When title is missing, source_name fills it.
_SUMMARY_MAP = {
    "mini_program": (("title", "title"), ("description", "description"), ("source_name", "appName")),
    "note": (("title", "title"), ("description", "excerpt")),
    "channels_live": (("title", "title"), ("source_name", "hostName")),
    "group_announcement": (("title", "text"),),
    "location_sharing": (("title", "title"),),
    "file_upload": (("title", "filename"),),
    "red_packet": (("title", "title"), ("title", "greeting"), ("title", "wishing"), ("description", "description")),
    "split_bill": (("title", "title"),),
}


def safe_id(s: str) -> str:
    """A message ID as it may appear in a file name (media paths are named after local_id)."""
    safe = re.sub(r"[^\w.-]", "_", str(s))
    return safe if len(safe) <= 80 else safe[:60] + "_" + hashlib.md5(str(s).encode()).hexdigest()[:16]


def summary_fields(summary) -> dict:
    """Map an agent-wechat MessageSummary on a type-49 message to title / description / source_name."""
    if not isinstance(summary, dict):
        return {}
    spec = _SUMMARY_MAP.get(summary.get("kind") or "")
    if not spec:
        return {}
    out = {dst: v for dst, src in spec if (v := summary.get(src))}
    if "title" not in out and out.get("source_name"):
        out["title"] = out["source_name"]
    return out


def quote_text(q: dict, *, is_group: bool = False) -> str:
    """Render an agent-wechat NativeQuoteReference to match local Source.quoted()."""
    if not isinstance(q, dict):
        return "[消息]"
    if q.get("state") == "recalled":
        return "[原消息已撤回]"
    qtype = int(q.get("type") or 0)
    qapp = int(q.get("appMessageType") or 0)
    if isinstance(link := q.get("embeddedLink"), dict) and link:
        if qapp == 51:
            return format_quoted_finder(link.get("sourceName") or "", link.get("description") or link.get("title") or "")
        if title := " ".join((link.get("title") or "").split()):
            return title
    if isinstance(summary := q.get("embeddedSummary"), dict):
        if title := " ".join((summary_fields(summary).get("title") or "").split()):
            return title
    if raw := (q.get("embeddedText") or ""):
        sid = (q.get("senderId") or "").strip()
        txt = raw[len(sid) + 2:] if (is_group and sid and raw.startswith(f"{sid}:\n")) else raw
        if txt.strip():
            return txt
    if q.get("embeddedSticker") or qtype == 47:
        return "[表情]"
    if q.get("embeddedImage") or qtype == 3:
        return "[图片]"
    return QUOTED.get(qtype, "[消息]")


def quote_ref(ev: dict, q: dict, member_name, me: str, said=None) -> dict:
    """{sender, text, sender_id?, from_bot?, server_id?, ref?} of the message `q` refers to; sender is '' when only a
    bare id is known. said: (chat, server ID) -> what our own history has of it, for a quote that carries no content (a
    photo's, a sticker's). server_id: not in the history (yet: it may still wait in the chat's queue), so the pipeline
    looks again. ref: the quoted message's server ID, so a reply can reach a quoted message older than its window."""
    # the quoted sender named like a message's sender (原名（群昵称）); the daemon's senderName is the 群昵称.
    # A lookup that only got back the bare id (left the group, not a contact) loses to senderName.
    sid = q.get("senderId") or ""
    who = member_name(ev["chat"], sid) if member_name and sid else ""
    if not who or who == sid:
        who = q.get("senderName") or ""
    text, missing = quote_text(q, is_group=ev["is_group"]), ""
    if said and q.get("state") != "recalled" and q.get("serverId"):
        if found := said(ev["chat"], str(q["serverId"])):
            text = found
        else:
            missing = str(q["serverId"])
    ref = str(q["serverId"]) if q.get("serverId") and q.get("state") != "recalled" else ""
    return {"sender": who, "text": text, **({"sender_id": sid} if sid else {}),
            **({"from_bot": True} if q.get("direction") == "outgoing" or (me and sid == me) else {}),
            **({"server_id": missing} if missing else {}), **({"ref": ref} if ref else {})}


def article(a: dict) -> dict | None:
    """The daemon's MessageArticle as wxbot/features/links.py reads a page; None without any text."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", a.get("markdown") or "")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return None
    return {"title": a.get("title") or "", "source": f"公众号：{a['accountName']}" if a.get("accountName") else "",
            "date": textutil.format_ts(epoch(a["publishedAt"])) if a.get("publishedAt") else "",
            "description": "", "text": text}


def parse_mentions(msg: dict, text: str, *, me: str, my_names: set[str]) -> tuple[bool, bool]:
    """(@ this account, @ someone else), combining WeChat's mention list with typed `@<my name>` in `text`."""
    m = msg.get("mentions") or {}
    by_name = any(re.search(rf"@{re.escape(n)}(?!\w)", text) for n in my_names)  # not @<name>长
    if m.get("state") == "known":
        users = set(m.get("userIds") or [])
        return bool(m.get("self")) or me in users or by_name, bool(users - {me}) or bool(m.get("all"))
    return by_name, "@所有人" in text


def mentioned_user_ids(msg: dict, *, me: str) -> list[str]:
    """Other group members' user IDs explicitly @-mentioned in `msg` (order preserved, excluding `me` and @all)."""
    m = msg.get("mentions") or {}
    if m.get("state") != "known":
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in m.get("userIds") or ():
        uid = str(raw or "").strip()
        if not uid or uid == me or uid == "notify@all" or uid in seen:
            continue
        seen.add(uid)
        out.append(uid)
    return out


def record_images(history: dict) -> list[str]:
    """The item IDs of the pictures in a forwarded chat record, in order, those of records inside it included."""
    out = []
    for it in history.get("items") or ():
        if it.get("kind") == "image" and it.get("id"):
            out.append(str(it["id"]))
        nested = it.get("chatHistory") if isinstance(it.get("chatHistory"), dict) else it
        if nested.get("items"):
            out += record_images(nested)
    return out


def build_appmsg(ev: dict, msg: dict, body: str, *, me: str, my_names: set[str], fetch_file_info,
                 member_name=None) -> dict:
    sub = int(msg.get("appMessageType") or 0)
    res = {"app_type": sub}
    link = msg.get("link") or {}
    if link:
        res.update(title=link.get("title"), description=link.get("description"), url=link.get("url"))
        if link.get("sourceName"):
            res["source_name"] = link["sourceName"]
    if sub == 51:  # 视频号: daemon marks downloadable single-video posts "[Channels video]...", others "[Channels]..."
        has_video = body.startswith("[Channels video]") or (not body and bool(link.get("durationSeconds")))
        res["finder"] = {"message_id": ev["message_id"], "nickname": link.get("sourceName") or "",
                         "desc": link.get("description") or link.get("title") or "",
                         "duration": int(link.get("durationSeconds") or 0),
                         "media_type": 4 if has_video else (2 if link else 0)}
    if sub == 6:
        res["file"] = fetch_file_info(ev["message_id"], body)
    summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
    if sub == 2001 or summary.get("kind") == "red_packet":
        wishing = summary.get("wishing") or summary.get("greeting") or summary.get("title") or body
        res["red_packet"] = {
            "message_id": ev["message_id"],
            "scene": summary.get("scene") or "ordinary",
            "status": summary.get("status") or "",
            "wishing": wishing or "",
        }
    if ids := record_images(msg.get("chatHistory") or {}):
        res["record"] = {"message_id": ev["message_id"], "images": ids}
    if (q := msg.get("quote")):
        res["quote"] = quote_ref(ev, q, member_name, me)
        res["text"] = body
        res.pop("title", None)
        if ev["is_group"]:
            res["quotes_me"] = (q.get("direction") == "outgoing" or q.get("senderId") == me
                                or (not q.get("senderId") and q.get("senderName") in my_names))
            res["mentions_me"], res["at_others"] = parse_mentions(msg, body, me=me, my_names=my_names)
            if mids := mentioned_user_ids(msg, me=me):
                res["mentioned_ids"] = mids
    elif not link and sub != 6:
        if fields := summary_fields(msg.get("summary")):
            res.update(fields)
        else:
            res["title"] = body  # forwarded chat, transfer, etc.: the daemon's readable summary
    return res


def build_message(msg: dict, *, contacts, me: str, mode: dict[str, str], my_names,
                  fetch_image, fetch_voice, fetch_sticker, fetch_file_info, said=None) -> dict:
    base = int(msg.get("type") or 0)
    chat, mid = msg["threadId"], str(msg["id"])
    is_group = is_group_chat(chat)
    is_self = msg.get("direction") == "outgoing" or (msg.get("senderId") or None) == me
    sender = msg.get("senderId") or (me if is_self else "")
    body = msg.get("body") or ""
    ev = dict(chat=chat, chat_name=contacts.name(chat), is_group=is_group, sender=sender,
              sender_name=contacts.member_name(chat, sender) if is_group else contacts.name(sender),
              is_self=is_self, time=epoch(msg.get("createdAt")), type=TYPES.get(base, str(base)),
              local_id=safe_id(mid), server_id=msg.get("serverId"), message_id=mid,
              reply=mode.get(chat, "never"))
    if base == 1 or base >= 10000:
        ev["text"] = body
        if is_group and base == 1:
            ev["mentions_me"], ev["at_others"] = parse_mentions(msg, body, me=me, my_names=my_names())
            if mids := mentioned_user_ids(msg, me=me):
                ev["mentioned_ids"] = mids
    elif base == 3:
        ev.update(fetch_image(ev))
    elif base == 34:
        ev.update(fetch_voice(ev))
    elif base == 43:
        ev["video"] = {"message_id": mid}
    elif base == 47:
        ev["emoji"] = fetch_sticker(ev)
    elif base == 49:
        ev.update(build_appmsg(ev, msg, body, me=me, my_names=my_names(), fetch_file_info=fetch_file_info,
                               member_name=contacts.member_name))
    else:
        ev["text"] = body  # location, contact card, call: the daemon's readable summary
    if base in (3, 34, 43, 47) and isinstance(q := msg.get("quote"), dict):
        # a photo, voice, video or sticker sent as a reply. What it answers is context only: unlike a text reply, it
        # is no call for the bot (no quotes_me), but one to somebody else isn't for the bot either.
        ev["quote"] = quote_ref(ev, q, contacts.member_name, me, said)
        if is_group and q.get("senderId") and not ev["quote"].get("from_bot"):
            ev["at_others"] = True
    return ev
