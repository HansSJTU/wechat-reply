"""/agent's chat list, the WeChat directory to add one from, a chat's detail page, and its 开启 switch."""
import datetime
import time

from panel import chat_view
from panel.api import models as models_api
from panel.api import plugins as plugins_api
from panel.api import shared
from wxbot import features, transport
from wxbot.core.config import (chat_group_cfg, chat_llm_cfg, chat_memory_enabled, chat_proactive_enabled, chat_profile,
                               chat_quiet_hours, chat_timezone, is_group_chat, load_config)
from wxbot.core.log import log
from wxbot.core.lunar import upcoming
from wxbot.core.store import PROFILE_IDS_KEY, Store
from wxbot.features import chat_attached_plugins, chat_plugin_cfg, red_packet, weather
from wxbot.features.memory import MemoryManager
from wxbot.transport.base import split_member_label


def list_chats(cfg: dict | None = None, db_path: str | None = None) -> list[dict]:
    cfg, st, profiles, known, bot_names = shared.request_context(cfg, db_path)

    # Include chats from profiles, top-level watch lists, and any chat with facts/reminders/watch_items in DB
    by_name = {**{n: c for c, n in bot_names.items() if n},
               **{v["name"]: k for k, v in known.items() if v.get("name")}}
    extra_ids = set(profiles)
    for lk in ("chats", "mention", "listen"):
        for item in (cfg.get(lk) or []):
            s = str(item or "").strip()
            if s:
                extra_ids.add(s if s in known or s in bot_names else by_name.get(s, s))
    with st.lock:
        for tbl in ("memory_facts", "memory_episodes", "reminders", "watch_items", "proactive_log"):
            for (c,) in st.db.execute(f"select distinct chat from {tbl}").fetchall():
                extra_ids.add(c)

    out = []
    tkind = (cfg.get("wechat") or {}).get("transport") or transport.DEFAULT_KIND
    for cid in sorted(extra_ids):
        info = known.get(cid) or {}
        name = info.get("name") or bot_names.get(cid) or cid
        is_group = bool(info["is_group"]) if "is_group" in info else is_group_chat(cid)
        prof = profiles.get(cid) or {}
        tz = chat_timezone(cfg, cid, resolved=profiles)
        qh = chat_quiet_hours(cfg, cid, resolved=profiles)
        on_row = st.enabled(cid)
        on = (bool(on_row) if on_row is not None
              else (bool(info["on"]) if "on" in info else chat_view._default_on(cfg, cid, name)))
        facts_n = len(st.list_facts(cid, status="active"))
        rems_n = len(st.list_reminders(cid, status="pending"))
        attached_p = chat_attached_plugins(cfg, cid, resolved=profiles)
        rp_on = red_packet.chat_active(cfg, cid, is_chat_on=on, transport_kind=tkind, resolved=profiles)
        out.append({
            "chat": cid,
            "name": name,
            "is_group": is_group,
            "on": on,
            "memory": bool(prof.get("memory", False)),
            "proactive": bool(prof.get("proactive", False)),
            "red_packet": rp_on,
            "timezone": tz.key,
            "quiet_hours": list(qh),
            "location": weather.place(cfg, st, cid, profiles),
            "facts_count": facts_n,
            "reminders_count": rems_n,
            "plugins": attached_p,
            "plugins_count": len(attached_p),
            # the attached ones that actually run: not paused, and the chat has 主动消息 on (a reply tool needs none)
            "plugins_active": [p for p in attached_p if chat_plugin_cfg(cfg, cid, p, resolved=profiles)["enabled"]],
        })
    return sorted(out, key=lambda x: (not (x["memory"] or x["proactive"]), x["name"]))


def chat_directory(cfg: dict | None = None, fetch=None) -> dict:
    """The bot account's chats for the 「+」 picker: `{"chats": [{chat, name, is_group, at, watched}], "error"}`.
    Read live from the transport (`wxbot.transport.chat_directory`); `watched`: already in chats / mention / listen."""
    cfg = cfg or load_config()
    fetch = fetch or transport.chat_directory
    try:
        rows = fetch(cfg)
    except SystemExit as e:  # the transports' setup errors (no account, daemon unreachable)
        return {"chats": [], "error": str(e)}
    except Exception as e:
        return {"chats": [], "error": f"读取微信通讯录失败：{e}"}
    wanted = {str(w).strip() for k in ("chats", "mention", "listen") for w in (cfg.get(k) or [])}
    return {"chats": [{**r, "watched": r["chat"] in wanted or r["name"] in wanted} for r in rows], "error": None}


def profile_key_for(chat: str, local_profiles: dict, st: Store, known: dict, bot_names: dict) -> tuple[str, bool]:
    """Find the existing key in `config.local.toml`'s `[chat_profiles]` that represents `chat`, else `(chat, False)`."""
    if not isinstance(local_profiles, dict):
        return chat, False
    if chat in local_profiles:
        return chat, True
    bot_ids = st.get_state(PROFILE_IDS_KEY, {}) or {}
    by_name = {**{n: c for c, n in bot_names.items() if n},
               **{v["name"]: k for k, v in known.items() if v.get("name")}}
    for k in local_profiles:
        targets = bot_ids[k] if k in bot_ids else [k if k in known else by_name.get(k, k)]
        if targets == [chat]:
            return k, True
    return chat, False


def _group_members(chat: str) -> list[dict]:
    """Everyone else who spoke in a group chat, sorted by display name; `aka`: every name each has had there, also
    the halves of 原名（群昵称）, which a memory may call them by."""
    try:
        members = chat_view.group_members(chat)
    except Exception:
        return []
    return sorted(
        [{"id": sid, "name": names[-1], "aka": sorted({p for n in names for p in (n, *split_member_label(n))})}
         for sid, names in members.items() if sid and not is_group_chat(sid)],
        key=lambda x: (x["name"].lower(), x["id"]),
    )


def _prompt_preview(cfg: dict, st: Store, profiles: dict, chat: str, is_group: bool, bot_names: list) -> dict:
    """What a reply to somebody who speaks to the bot here carries besides its persona and the chat log, put together as
    Pipeline._run_turn does: `guide`, what it can do and how to use its tools; `context`, what it remembers and the
    lists the tools work on; `tools`, the tools' definitions as the model is sent them (they cost tokens too), by the
    plugins that bring them ("" for the built-in ones). A link or a file in the chat adds how to read those. A feature
    that fails here says so in the preview only: the chat's page is where its settings are put right."""
    ctx = features.TurnContext(
        cfg=cfg, lcfg=chat_llm_cfg(cfg, chat, resolved=profiles), chat=chat, profiles=profiles, history=[], is_group=is_group,
        now=time.time(), tz=chat_timezone(cfg, chat, resolved=profiles), store=st, bot_names=tuple(bot_names),
        can_send_images=transport.kind(cfg) == "agent-wechat", can_send_stickers=True)
    try:
        turns = [(f.id, f.prepare_turn(ctx)) for f in (MemoryManager(cfg, st, profiles=profiles), *features.reply_features())]
        turn = features.assemble_turn([t for _, t in turns])
        tools: dict[str, list] = {}
        for fid, t in turns:
            if t.specs:
                name = ("技能：" if fid == "skills" else "") + "、".join(features.brought_by(ctx, fid))
                tools.setdefault(name, []).extend(t.specs)
    except Exception as e:
        log(f"panel: prompt preview of {chat}: {type(e).__name__}: {e}")
        return {"guide": f"（没能生成：{type(e).__name__}: {e}）", "context": "", "tools": []}
    return {"guide": turn.guide, "context": turn.context, "tools": [{"plugin": name, "specs": specs} for name, specs in tools.items()]}


def get_chat_detail(chat: str, cfg: dict | None = None, db_path: str | None = None) -> dict:
    cfg, st, profiles, known, bot_names = shared.request_context(cfg, db_path)
    info = known.get(chat) or {}
    name = info.get("name") or bot_names.get(chat) or chat
    is_group = bool(info["is_group"]) if "is_group" in info else is_group_chat(chat)
    tz = chat_timezone(cfg, chat, resolved=profiles)
    prof = chat_profile(cfg, chat, resolved=profiles)
    on_row = st.enabled(chat)
    on = (bool(on_row) if on_row is not None
          else (bool(info["on"]) if "on" in info else chat_view._default_on(cfg, chat, name)))

    def _fmt_ts(ts, zone=None):
        if not ts:
            return ""
        return datetime.datetime.fromtimestamp(ts, zone).strftime("%Y-%m-%d %H:%M")

    # Facts, schedules and expiry dates are in the chat's timezone; the push log and last_fired follow the host clock.
    facts = [{**f, "updated_local": _fmt_ts(f["updated_at"], tz), "valid_until_local": _fmt_ts(f["valid_until"], tz)}
             for f in st.list_facts(chat, status=None)]
    episodes = st.list_episodes(chat, limit=80)
    now = time.time()
    reminders = [{**r, **upcoming(r["repeat_rule"], r["calendar_type"], tz, r["trigger_at"], now), "trigger_local": _fmt_ts(r["trigger_at"], tz), "last_fired_local": _fmt_ts(r["last_fired_at"])}
                 for r in st.list_reminders(chat, status=None, limit=120)]
    watch_items = st.list_watch_items(chat)
    logs = [{**l, "time_local": _fmt_ts(l["created_at"])} for l in st.list_proactive_log(chat, limit=120)]
    eff_grp = chat_group_cfg(cfg, chat, resolved=profiles) if is_group else (cfg.get("group") or {})
    return {
        "chat": chat,
        "name": name,
        "is_group": is_group,
        "members": _group_members(chat) if is_group else [],
        "on": on,
        "timezone": tz.key,
        "today": datetime.datetime.fromtimestamp(now, tz).date().isoformat(),
        "quiet_hours": list(chat_quiet_hours(cfg, chat, resolved=profiles)),
        "profile": prof,
        "weather_place": weather.place(cfg, st, chat, profiles),  # profile.location, or what the chat asked for since
        "bot_names": list(eff_grp.get("names") or []),
        "reply_role": models_api.with_test(
            models_api.role_view(
                chat_llm_cfg(cfg, chat, resolved=profiles), "reply",
                (prof.get("models") or {}).get("reply") if isinstance(prof.get("models"), dict) else None,
                (cfg.get("models") or {}).get("reply")),
            (st.get_state(models_api.MODEL_TESTS_KEY, {}) or {}).get(models_api.test_key("reply", chat))),
        "memory_enabled": chat_memory_enabled(cfg, chat, resolved=profiles),
        "proactive_enabled": chat_proactive_enabled(cfg, chat, resolved=profiles),
        "red_packet_enabled": red_packet.chat_active(
            cfg, chat, is_chat_on=on,
            transport_kind=(cfg.get("wechat") or {}).get("transport") or transport.DEFAULT_KIND,
            resolved=profiles,
        ),
        "available_plugins": plugins_api.list_plugins(),
        "plugins": plugins_api.chat_plugins(cfg, chat, prof, profiles, st=st),
        "facts": facts,
        "episodes": episodes,
        "episode_days": st.episode_counts(chat) if len(episodes) == 80 else None,
        "reminders": reminders,
        "watch_items": watch_items,
        "proactive_log": logs,
        "cursor": st.memory_cursor(chat),
        "prompt_preview": _prompt_preview(cfg, st, profiles, chat, is_group, eff_grp.get("names") or []),
    }


def set_chat_switch(body: dict, db_path: str | None = None) -> dict:
    """Toggle a chat's live 开启 / 关闭 state in bot.db (takes effect immediately)."""
    chat = (body.get("chat") or "").strip()
    if not chat:
        raise ValueError("chat 不能为空")
    on = bool(body.get("on"))
    now = time.time()
    st = shared.get_store(db_path)
    st.set_enabled(chat, on, now)
    if on:
        st.set_history_floor(chat, now)
    return {"ok": True, "chat": chat, "on": on}


# ---- routes (panel/server.py): GET handlers take the query, POST handlers the JSON body
GET = {
    "/api/agent/chats": lambda q: {"chats": list_chats()},
    "/api/agent/directory": lambda q: chat_directory(),
    "/api/agent/chat": lambda q: get_chat_detail(q.get("c", "")),
}
POST = {
    "/api/agent/chat_switch": set_chat_switch,
}
