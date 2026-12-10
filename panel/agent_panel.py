"""Backend API for the local /agent management panel (served by panel/server.py).

Reads/writes `data/bot.db` via `wxbot.store.Store` (WAL + busy_timeout=5000) and materializes
config edits atomically to `config.local.toml`, so changes made in the browser take effect
immediately in the running `monitor.py` process (hot-reloaded) without a restart.
"""
import base64
import copy
import datetime
import json
import os
import time
import tomllib
from urllib.parse import quote

import tomlkit

import ai
from ai import decisions as ai_decisions, keys as ai_keys, registry as ai_registry, usage
from panel import chat_view, usage_stats
from wxbot import llm, plugins, skills, sources, stt  # the panel's env has no frida: never wxbot.transport.local.sender
from wxbot.transport import base as transport_base
from wxbot.config import (CONFIG_LOCK, _merge, chat_attached_plugins, chat_emoji_cfg, chat_group_cfg, chat_llm_cfg,
                          chat_memory_enabled, chat_models_cfg, chat_plugin_cfg, chat_proactive_enabled, chat_profile,
                          chat_quiet_hours, chat_timezone, is_group_chat, load_config, local_config_path,
                          merge_profiles, plugin_global_cfg, write_local_config)
from wxbot.cron import CronError, build_rule as build_cron_rule
from wxbot.lunar import next_trigger_at, parse_local_iso, parse_lunar_iso, repeat_rule
from wxbot.memory import MemoryManager
from wxbot.paths import DATA, ROOT
from wxbot.store import CONFIG_APPLIED_KEY, PROFILE_IDS_KEY, SENDER_STATUS_KEY, Store

_STORE: Store | None = None
_STORE_PATH: str | None = None


def get_store(db_path: str | None = None) -> Store:
    global _STORE, _STORE_PATH
    p = db_path or os.path.join(DATA, "bot.db")
    if _STORE is None or _STORE_PATH != p:
        _STORE = Store(p)
        _STORE_PATH = p
    return _STORE


def _chat_name_map() -> dict[str, dict]:
    try:
        return {c["chat"]: c for c in chat_view.chats()}
    except Exception:  # no WeChat data on this machine (yet): the panel still shows what bot.db has
        return {}


def _resolve_profiles_for_ui(cfg: dict, known_chats: dict[str, dict], bot_names: dict[str, str],
                             st: Store) -> dict[str, dict]:
    """Match [chat_profiles] keys to chat IDs the way the running bot did (it saves its map at startup:
    remarks / nicknames / aliases resolve through WeChat's contacts, which this process can't read);
    for keys the bot hasn't seen, fall back to known chat IDs and display names."""
    bot_ids = st.get_state(PROFILE_IDS_KEY, {}) or {}
    by_name = {**{n: c for c, n in bot_names.items() if n},
               **{v["name"]: k for k, v in known_chats.items() if v.get("name")}}
    return merge_profiles(cfg.get("chat_profiles"),
                          lambda k: bot_ids[k] if k in bot_ids else [k if k in known_chats else by_name.get(k, k)])


def _ctx(cfg: dict | None, db_path: str | None):
    """(config, store, resolved profiles, known chats, chat names the bot saved) for one request."""
    cfg = cfg or load_config()
    st = get_store(db_path)
    known = _chat_name_map()
    bot_names = st.get_state("chat_names", {}) or {}
    return cfg, st, _resolve_profiles_for_ui(cfg, known, bot_names, st), known, bot_names


def _strip_per_chat(data: dict) -> dict:
    """Keep only shared/system settings (drop [chat_profiles])."""
    return {k: copy.deepcopy(v) for k, v in (data or {}).items() if k != "chat_profiles"}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # alive, but someone else's (the bot's pid reused)
        pass
    return True


def _wait_for_bot_sync(st: Store, target_mtime: float, timeout: float = 1.5) -> dict:
    """If a live hot-reload-capable bot process is running, wait briefly for it to report the new mtime."""
    applied = st.get_state(CONFIG_APPLIED_KEY)
    if not applied or not _pid_alive(applied["pid"]):
        return {"bot_running": False, "applied_live": False, "reload_error": "", "sync_pending": False}
    deadline = time.monotonic() + timeout
    cur = applied
    while True:
        lm = cur.get("local_mtime") or 0.0
        if lm + 1e-3 >= target_mtime:
            ok = bool(cur.get("ok"))
            return {"bot_running": True, "applied_live": ok,
                    "reload_error": "" if ok else str(cur.get("error") or ""), "sync_pending": False}
        if time.monotonic() >= deadline:
            return {"bot_running": True, "applied_live": False, "reload_error": "", "sync_pending": True}
        time.sleep(0.08)
        cur = st.get_state(CONFIG_APPLIED_KEY)


def list_plugins() -> list[dict]:
    """Registered proactive plugin catalog for the /agent UI."""
    return [p.descriptor() for p in plugins.list_plugins()]


def _plugin_defaults(cfg: dict, pid: str) -> dict:
    """What a chat's `plugins.<pid>` table falls back to: global plugin settings plus per-chat-only defaults."""
    plug = plugins.get_plugin(pid)
    return {**plugin_global_cfg(cfg, pid), **(plug.chat_extra_defaults if plug else {})}


def _chat_plugins(cfg: dict, chat: str, prof: dict, profiles: dict[str, dict], st: Store | None = None) -> dict:
    """The chat's attached plugins for the /agent panel: metadata, every parameter tagged as chat-specific ('chat')
    or inherited ('system'), the chat's overrides, and the latest snapshot."""
    out = {}
    for pid in chat_attached_plugins(cfg, chat, resolved=profiles):
        plug = plugins.get_plugin(pid)
        raw = prof["plugins"][pid]
        own = {k: v for k, v in raw.items() if k != "enabled"} if isinstance(raw, dict) else {}
        eff = chat_plugin_cfg(cfg, chat, pid, resolved=profiles)
        base = _plugin_defaults(cfg, pid)
        params = {k: {"value": own[k] if k in own else eff.get(k, base.get(k)),
                      "source": "chat" if k in own else "system", "default": base.get(k)}
                  for k in dict.fromkeys([*base, *own])}
        out[pid] = {
            **(plug.descriptor() if plug else {"id": pid, "name": pid, "description": "未注册的插件配置",
                                                "param_meta": {}}),
            "enabled": eff["enabled"],
            "raw_enabled": raw.get("enabled", True) if isinstance(raw, dict) else raw,
            "overrides": {k: params[k] for k in own},
            "params": params,
            "snapshot": plug.snapshot(st, chat, cfg, profiles) if plug and st else None,
        }
    return out


def config_view(root: str = ROOT, db_path: str | None = None) -> dict:
    """config.local.toml for the 系统设定 & 配置 views: parsed settings, config.toml defaults,
    shared (global-only) merged/local/default views, the 系统插件 (content sources) with their login status,
    and live bot hot-reload sync status."""
    local_p, base_p = os.path.join(root, "config.local.toml"), os.path.join(root, "config.toml")
    out: dict = {"path": local_p, "exists": os.path.exists(local_p), "local": {}, "defaults": {},
                 "error": "", "mtime": None, "config_applied": None, "bot_running": False,
                 "bot_synced": False, "bot_reload_error": "",
                 "chat_names": {k: v.get("name") or k for k, v in _chat_name_map().items()}}
    if os.path.exists(base_p):
        with open(base_p, "rb") as f:
            out["defaults"] = tomllib.load(f)
    if out["exists"]:
        out["mtime"] = os.path.getmtime(local_p)
        with open(local_p, encoding="utf-8") as f:
            raw = f.read()
        try:
            out["local"] = tomllib.loads(raw)
        except tomllib.TOMLDecodeError as e:  # show the error rather than nothing
            out["error"] = str(e)
    shared_defaults = _strip_per_chat(out["defaults"])
    # every registered plugin's settings show under [plugins.<id>], also the ones config.toml leaves out
    shared_defaults["plugins"] = {**(shared_defaults.get("plugins") or {}),
                                  **{p.id: plugin_global_cfg(shared_defaults, p.id) for p in plugins.list_plugins()}}
    shared_local = _strip_per_chat(out["local"])
    out["shared_defaults"] = shared_defaults
    out["shared_local"] = shared_local
    out["shared"] = _merge(copy.deepcopy(shared_defaults), copy.deepcopy(shared_local))
    out["available_plugins"] = list_plugins()
    out["skills"] = [skills.summary(sk) for sk in skills.all_skills().values()]
    out["skill_limits"] = skills.LIMITS
    out["profile_count"] = len(out["local"].get("chat_profiles") or {}) if isinstance(out["local"], dict) else 0
    st = get_store(db_path)
    out["chat_names"] = {**(st.get_state("chat_names", {}) or {}), **out["chat_names"]}
    out["sources"] = [sources.descriptor(src, out["shared"], st) for src in sources.SOURCES.values()]
    profiles = out["local"].get("chat_profiles") if isinstance(out["local"], dict) else None
    out["models"] = models_view(out["shared"], shared_local, shared_defaults,
                                in_use=roles_in_use({**out["shared"], "chat_profiles": profiles or {}}),
                                tests=st.get_state(MODEL_TESTS_KEY, {}))
    out["plugin_secrets"] = {pl.id: [sources.secret_status(c) for c in pl.secrets] for pl in plugins.list_plugins() if pl.secrets}
    out["sender"] = st.get_state(SENDER_STATUS_KEY)
    out["transport"] = ((out["shared"].get("wechat") or {}).get("transport")
                        if isinstance(out["shared"], dict) else None) or transport_base.DEFAULT_KIND
    applied = st.get_state(CONFIG_APPLIED_KEY)
    if applied:
        out["config_applied"] = applied
        alive = out["bot_running"] = _pid_alive(applied["pid"])
        if alive:
            lm = applied.get("local_mtime") or 0.0
            mtime_ok = (not out["mtime"]) or (lm + 1e-3 >= out["mtime"])
            out["bot_synced"] = bool(applied.get("ok")) and mtime_ok
            out["bot_reload_error"] = "" if applied.get("ok") else str(applied.get("error") or "")
    return out


def list_chats(cfg: dict | None = None, db_path: str | None = None) -> list[dict]:
    cfg, st, profiles, known, bot_names = _ctx(cfg, db_path)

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
        out.append({
            "chat": cid,
            "name": name,
            "is_group": is_group,
            "on": on,
            "memory": bool(prof.get("memory", False)),
            "proactive": bool(prof.get("proactive", False)),
            "timezone": tz.key,
            "quiet_hours": list(qh),
            "location": prof.get("location") or {},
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
    if fetch is None:
        from wxbot.transport import chat_directory as fetch
    try:
        rows = fetch(cfg)
    except SystemExit as e:  # the transports' setup errors (no account, daemon unreachable)
        return {"chats": [], "error": str(e)}
    except Exception as e:
        return {"chats": [], "error": f"读取微信通讯录失败：{e}"}
    wanted = {str(w).strip() for k in ("chats", "mention", "listen") for w in (cfg.get(k) or [])}
    return {"chats": [{**r, "watched": r["chat"] in wanted or r["name"] in wanted} for r in rows], "error": None}


def _profile_key_for(chat: str, local_profiles: dict, st: Store, known: dict, bot_names: dict) -> tuple[str, bool]:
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


def get_chat_detail(chat: str, cfg: dict | None = None, db_path: str | None = None) -> dict:
    cfg, st, profiles, known, bot_names = _ctx(cfg, db_path)
    info = known.get(chat) or {}
    name = info.get("name") or bot_names.get(chat) or chat
    is_group = bool(info["is_group"]) if "is_group" in info else is_group_chat(chat)
    tz = chat_timezone(cfg, chat, resolved=profiles)
    prof = chat_profile(cfg, chat, resolved=profiles)
    mem = MemoryManager(cfg, st, profiles=profiles)
    on_row = st.enabled(chat)
    on = (bool(on_row) if on_row is not None
          else (bool(info["on"]) if "on" in info else chat_view._default_on(cfg, chat, name)))

    def _fmt_ts(ts, zone=None):
        if not ts:
            return ""
        return datetime.datetime.fromtimestamp(ts, zone).strftime("%Y-%m-%d %H:%M")

    # Panel audit timestamps follow the host clock; chat-scoped schedules/expiry dates stay in the chat's timezone.
    facts = [{**f, "updated_local": _fmt_ts(f["updated_at"]), "valid_until_local": _fmt_ts(f["valid_until"], tz)}
             for f in st.list_facts(chat, status=None)]
    episodes = st.list_episodes(chat, limit=80)
    reminders = [{**r, "trigger_local": _fmt_ts(r["trigger_at"], tz), "last_fired_local": _fmt_ts(r["last_fired_at"])}
                 for r in st.list_reminders(chat, status=None, limit=120)]
    watch_items = st.list_watch_items(chat)
    logs = [{**l, "time_local": _fmt_ts(l["created_at"])} for l in st.list_proactive_log(chat, limit=120)]
    eff_grp = chat_group_cfg(cfg, chat, resolved=profiles) if is_group else (cfg.get("group") or {})
    return {
        "chat": chat,
        "name": name,
        "is_group": is_group,
        "on": on,
        "timezone": tz.key,
        "quiet_hours": list(chat_quiet_hours(cfg, chat, resolved=profiles)),
        "profile": prof,
        "bot_names": list(eff_grp.get("names") or []),
        "reply_role": _with_test(_role_view(chat_llm_cfg(cfg, chat, resolved=profiles), "reply",
                                            (prof.get("models") or {}).get("reply") if isinstance(prof.get("models"), dict) else None,
                                            (cfg.get("models") or {}).get("reply")),
                                 (st.get_state(MODEL_TESTS_KEY, {}) or {}).get(_test_key("reply", chat))),
        "memory_enabled": chat_memory_enabled(cfg, chat, resolved=profiles),
        "proactive_enabled": chat_proactive_enabled(cfg, chat, resolved=profiles),
        "available_plugins": list_plugins(),
        "plugins": _chat_plugins(cfg, chat, prof, profiles, st=st),
        "facts": facts,
        "episodes": episodes,
        "reminders": reminders,
        "watch_items": watch_items,
        "proactive_log": logs,
        "cursor": st.memory_cursor(chat),
        "prompt_preview": mem.prompt_context(chat, allow_write_reminders=True),
    }


def search_chat_memory(chat: str, query: str = "", speaker: str = "", days_back: int | None = None,
                       cfg: dict | None = None, db_path: str | None = None) -> dict:
    _, st, _, _, _ = _ctx(cfg, db_path)
    res = st.search_memory(chat, query=query, speaker=speaker, days_back=days_back, limit=15)
    for m in res["messages"]:
        m["time_local"] = datetime.datetime.fromtimestamp(m["time"]).strftime("%Y-%m-%d %H:%M")
    return res


def mutate_fact(body: dict, cfg: dict | None = None, db_path: str | None = None) -> dict:
    cfg, st, profiles, _, _ = _ctx(cfg, db_path)
    action = body.get("action")
    chat = (body.get("chat") or "").strip()
    tz = chat_timezone(cfg, chat, resolved=profiles)

    if action == "add":
        content = (body.get("content") or "").strip()
        if not chat or not content:
            raise ValueError("chat and content required")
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
    st = get_store(db_path)
    if body.get("action") == "delete":
        return {"ok": st.delete_episode(int(body["id"]))}
    raise ValueError("unknown action")


def _build_repeat_rule(body: dict) -> dict | None:
    adv = body.get("advance_days", [0])
    if isinstance(adv, str):  # "7,1,0" typed in the form
        adv = [int(x) for x in adv.split(",") if x.strip().isdigit()]
    return repeat_rule((body.get("repeat_type") or "").strip(), int(body.get("hour", 8)), int(body.get("minute", 0)),
                       weekday=int(body.get("weekday", 0)), month=int(body.get("month", 1)),
                       day=int(body.get("day", 1)), is_leap=bool(body.get("is_leap", False)), advance_days=adv)


def mutate_reminder(body: dict, cfg: dict | None = None, db_path: str | None = None) -> dict:
    cfg, st, profiles, _, _ = _ctx(cfg, db_path)
    action = body.get("action")
    chat = (body.get("chat") or "").strip()
    tz = chat_timezone(cfg, chat, resolved=profiles)

    if action == "delete":
        rem = st.get_reminder(int(body["id"]))
        if rem and rem.get("source_key"):  # a watcher row: deleting it would let the next poll re-add it
            return {"ok": st.update_reminder(rem["id"], status="disabled")}
        return {"ok": st.delete_reminder(int(body["id"]))}
    if action == "toggle":
        rem = st.get_reminder(int(body["id"]))
        if not rem:
            raise ValueError("reminder not found")
        new_status = "disabled" if rem["status"] == "pending" else "pending"
        upd = {"status": new_status}
        if new_status == "pending" and (not rem["trigger_at"] or rem["trigger_at"] <= time.time()):
            if not rem["repeat_rule"]:  # re-enabling would fire (or expire) at once
                raise ValueError("这个一次性提醒的时间已经过了，请新建一个")
            nxt = next_trigger_at(rem["repeat_rule"], rem["calendar_type"], tz, time.time())
            if not nxt:
                raise ValueError("无法计算下一次触发时间")
            upd["trigger_at"] = nxt
        return {"ok": st.update_reminder(rem["id"], **upd), "status": new_status}

    if action == "add":
        title = (body.get("title") or "").strip()
        if not chat or not title:
            raise ValueError("chat and title required")
        kind = body.get("kind") or "explicit"
        cal = body.get("calendar_type") or "solar"
        cal = cal if cal in ("solar", "lunar") else "solar"
        if (body.get("repeat_type") or "").strip() == "cron":
            gap = float((cfg.get("proactive") or {}).get("cron_min_gap_minutes", 30))
            try:
                rule, trig = build_cron_rule(body.get("cron_expr") or "", tz, time.time(), gap)
            except CronError as e:
                raise ValueError(f"cron 表达式无效：{e}") from None
            cal = "solar"
        else:
            rule = _build_repeat_rule(body)
            if rule is not None:
                trig = next_trigger_at(rule, cal, tz, time.time())
            elif cal == "lunar":
                trig = parse_lunar_iso(body.get("trigger_local") or "", tz, default_hour=8,
                                       is_leap=bool(body.get("is_leap", False)))
            else:
                trig = parse_local_iso(body.get("trigger_local") or "", tz, default_hour=8)
        if trig is None:
            raise ValueError("请填写有效的触发时间或周期规则")
        if rule is None and trig < time.time() - 60:
            raise ValueError("触发时间已经过了（按该群时区），请填一个将来的时间")
        rid = st.add_reminder(
            chat=chat,
            kind=kind if kind in ("explicit", "implicit", "anniversary") else "explicit",
            title=title,
            trigger_at=trig,
            target_who=(body.get("target_who") or "").strip(),
            calendar_type=cal,
            repeat_rule=rule,
            pre_check=bool(body.get("pre_check", kind != "anniversary")),
            allow_quiet_hours=bool(body.get("allow_quiet_hours", False)),
            context_note=(body.get("context_note") or "").strip(),
        )
        return {"ok": True, "id": rid, "trigger_at": trig}
    raise ValueError(f"unknown action: {action}")


def mutate_watch(body: dict, db_path: str | None = None) -> dict:
    st = get_store(db_path)
    action = body.get("action")
    if action == "delete":
        return {"ok": st.delete_watch_item(int(body["id"]))}
    if action == "toggle":
        wid = int(body["id"])
        return {"ok": st.update_watch_item(wid, enabled=bool(body.get("enabled", True)))}
    if action == "upsert":
        chat = (body.get("chat") or "").strip()
        watcher = (body.get("watcher") or "").strip()
        key = (body.get("item_key") or "").strip()
        plug = plugins.get_plugin(watcher)
        if not chat or not plug or not plug.supports_watch_items or not key:
            allowed = ", ".join(p.id for p in plugins.list_plugins() if p.supports_watch_items)
            raise ValueError(f"chat, watcher ({allowed}), and item_key required")
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        key, label, params = plug.normalize_watch_item(key, label=(body.get("label") or "").strip(), params=params)
        wid = st.upsert_watch_item(chat, watcher, key, label=label, params=params,
                                   enabled=bool(body.get("enabled", True)))
        return {"ok": True, "id": wid, "item_key": key}
    raise ValueError(f"unknown action: {action}")


def trigger_extract(chat: str, cfg: dict | None = None, db_path: str | None = None) -> dict:
    cfg, st, profiles, _, _ = _ctx(cfg, db_path)
    mem = MemoryManager(cfg, st, profiles=profiles)
    return {"ok": True, "result": mem.extract_chat(chat, force=True)}


def test_plugin(chat: str, plugin_id: str, cfg: dict | None = None, db_path: str | None = None) -> dict:
    """Dry-run fetch & rule evaluation for one plugin on one chat (never sends to WeChat)."""
    cfg, st, profiles, _, _ = _ctx(cfg, db_path)
    plug = plugins.get_plugin((plugin_id or "").strip())
    if not plug:
        raise ValueError(f"未知插件：{plugin_id!r}")
    if not plug.supports_test:
        raise ValueError(f"插件 {plug.name} ({plug.id}) 不支持在线测试")
    with usage.scope(kind="plugin", feature=plug.id, action="test", chat=chat):
        return plug.test_chat(cfg, st, chat, profiles)


def get_usage_stats(db_path: str | None = None, **filters) -> dict:
    """/agent 统计 over bot.db (usage_stats.summarize), chats named as in the chat list."""
    st = get_store(db_path)
    names = {**(st.get_state("chat_names", {}) or {}),
             **{c: v["name"] for c, v in _chat_name_map().items() if v.get("name")}}
    return usage_stats.summarize(st, chat_names=names, **filters)


# ---- Editable configuration (materialize to config.local.toml + live bot sync) ----

_GROUP_ONLY_KEYS = {"group_prompt", "members", "judge_prompt", "mention_prompt",
                    "auto_prompt", "summary_prompt", "group", "summary"}
_FLAT_SHADOWS = {
    "system_prompt": ("llm", "system_prompt"),
    "group_prompt": ("llm", "group_prompt"),
    "search_location": ("llm", "location"),
    "judge_prompt": ("group", "judge_prompt"),
    "mention_prompt": ("group", "mention_prompt"),
    "auto_prompt": ("group", "auto_prompt"),
    "summary_prompt": ("summary", "prompt"),
}


def _same(a, b) -> bool:
    """Equal as TOML values: 1, 1.0 and true differ."""
    return json.dumps(a, sort_keys=True, default=repr) == json.dumps(b, sort_keys=True, default=repr)  # dates too


def _toml_item(key: str, val, path: tuple[str, ...], comments: dict):
    """A tomlkit value for `val`: multi-line strings as triple-quoted strings, small tables (locations, thresholds,
    a chat's plugin overrides) inline, other tables as [sections] (with their `comments`, by path)."""
    if isinstance(val, str) and "\n" in val:
        return tomlkit.string(val, multiline=True)
    if isinstance(val, dict):
        can_inline = not any(isinstance(v, dict) or (isinstance(v, str) and "\n" in v) for v in val.values())
        inline = can_inline and (
            key in ("location", "search_location", "fact_thresholds")
            or (len(path) == 3 and path[0] == "chat_profiles" and path[2] == "plugins")
            or (not val and path)
        )
        # tables of tables: no bare [chat_profiles] / [plugins] / [models] / [providers] header above sub-tables
        super_tbl = (key == "chat_profiles"
                     or (key in ("plugins", "models", "providers") and not path)
                     or (key == "models" and len(path) == 2 and path[0] == "chat_profiles"))
        tbl = tomlkit.inline_table() if inline else tomlkit.table(is_super_table=super_tbl)
        for k, v in val.items():
            tbl[k] = v if inline else _toml_item(k, v, path + (key,), comments)
        if path + (key,) in comments:
            tbl.comment(comments[path + (key,)])
        if not inline and not tbl.is_super_table():
            tbl.add(tomlkit.nl())  # a blank line before whatever table follows
        return tbl
    return val


def _sync(container, new: dict, path: tuple[str, ...], comments: dict):
    """Make the tomlkit `container` hold `new`, leaving equal values (and their comments) untouched."""
    for k in [k for k in container if k not in new]:
        del container[k]
    for k, v in new.items():
        cur = container.get(k)
        if cur is not None and _same(cur.unwrap() if hasattr(cur, "unwrap") else cur, v):
            continue
        if isinstance(v, dict) and isinstance(cur, (tomlkit.items.Table, tomlkit.items.InlineTable,
                                                    tomlkit.container.OutOfOrderTableProxy)):  # [a.x] [b] [a.y]
            _sync(cur, v, path + (k,), comments)
            continue
        container[k] = _toml_item(k, v, path, comments)


def patch_toml_text(raw: str, new_data: dict, header_comments: dict[tuple[str, ...], str] | None = None) -> str:
    """`raw` TOML edited to hold `new_data`; comments and formatting of unchanged keys survive.
    header_comments: {table path: comment} for tables this edit creates (a chat profile's display name)."""
    doc = tomlkit.parse(raw)
    _sync(doc, new_data, (), header_comments or {})
    return tomlkit.dumps(doc)


def _read_local_and_base(root: str) -> tuple[str, str, dict, dict]:
    base_p = os.path.join(root, "config.toml")
    local_p = local_config_path(base_p)
    defaults = {}
    if os.path.exists(base_p):
        with open(base_p, "rb") as f:
            defaults = tomllib.load(f)
    raw, old_local = "", {}
    if os.path.exists(local_p):
        with open(local_p, encoding="utf-8") as f:
            raw = f.read()
        try:
            old_local = tomllib.loads(raw)
        except tomllib.TOMLDecodeError as e:
            raise ValueError(f"config.local.toml 当前存在 TOML 语法错误（{e}），请先用编辑器修复 {local_p} 后再保存") from None
    return base_p, raw, old_local, defaults


def _split_dotted(path: str) -> list[str]:
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f"无效的配置路径：{path!r}")
    segs = [s.strip() for s in path.split(".")]
    if any(not s for s in segs):
        raise ValueError(f"无效的配置路径：{path!r}")
    return segs


def _coerce_value(val, default_val=None):
    if val is None:
        raise ValueError("配置值不能为 null（如需恢复继承默认，请点「恢复默认」）")
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.replace("\r\n", "\n").replace("\r", "\n")
    if isinstance(val, int):
        return float(val) if isinstance(default_val, float) else val
    if isinstance(val, float):
        return val
    if isinstance(val, list):
        if isinstance(default_val, list) and default_val and all(isinstance(x, int) and not isinstance(x, bool) for x in default_val):
            try:
                if any(isinstance(x, bool) for x in val):
                    raise TypeError  # int(True) == 1: [true] is not a list of numbers
                return [int(x) for x in val]
            except (TypeError, ValueError):
                raise ValueError("数组元素必须是整数") from None
        return [_coerce_value(x) for x in val]
    if isinstance(val, dict):
        dmap = default_val if isinstance(default_val, dict) else {}
        return {str(k): _coerce_value(v, dmap.get(k)) for k, v in val.items()}
    raise ValueError(f"不支持的配置值类型：{type(val).__name__}")


def _nested_get(d: dict, segs: list[str], default=None):
    cur = d
    for s in segs:
        if not isinstance(cur, dict) or s not in cur:
            return default
        cur = cur[s]
    return cur


def _nested_set(d: dict, segs: list[str], val):
    cur = d
    for s in segs[:-1]:
        nxt = cur.get(s)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[s] = nxt
        cur = nxt
    cur[segs[-1]] = val


def _nested_del(d: dict, segs: list[str]):
    if not segs or not isinstance(d, dict):
        return
    if len(segs) == 1:
        d.pop(segs[0], None)
        return
    sub = d.get(segs[0])
    if isinstance(sub, dict):
        _nested_del(sub, segs[1:])
        if not sub:
            d.pop(segs[0], None)


def _plugin_table(cur) -> dict:
    """A chat's `plugins.<id>` value as a table: `true` / missing -> enabled, `false` -> paused."""
    return dict(cur) if isinstance(cur, dict) else {"enabled": cur is not False}


def save_system_config(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Apply structured edits (`updates`, `resets`) to shared/system keys in `config.local.toml`."""
    updates = body.get("updates") if body.get("updates") is not None else {}
    resets = body.get("resets") if body.get("resets") is not None else []
    if not isinstance(updates, dict) or not isinstance(resets, list):
        raise ValueError("updates 必须是对象，resets 必须是数组")
    if not updates and not resets:
        raise ValueError("没有需要保存的更改")

    with CONFIG_LOCK:
        base_p, raw, old_local, defaults = _read_local_and_base(root)
        new_local = copy.deepcopy(old_local)

        for path in resets:
            segs = _split_dotted(path)
            if segs[0] == "chat_profiles":
                raise ValueError("系统设定接口不能修改 chat_profiles")
            _nested_del(new_local, segs)

        for path, val in updates.items():
            segs = _split_dotted(path)
            if segs[0] == "chat_profiles":
                raise ValueError("系统设定接口不能修改 chat_profiles")
            def_val = _nested_get(defaults, segs)
            if def_val is None and len(segs) == 3 and segs[0] == "plugins":
                def_val = _plugin_defaults(defaults, segs[1]).get(segs[2])
            coerced = _coerce_value(val, def_val)
            _nested_set(new_local, segs, coerced)

        new_raw = patch_toml_text(raw, new_local)
        mtime = write_local_config(new_raw, base_path=base_p)

    st = get_store(db_path)
    sync = _wait_for_bot_sync(st, mtime)
    return {"ok": True, "config": config_view(root=root, db_path=db_path), **sync}


def _simplify_feature_val(val):
    """Collapse `{enabled: b}` with no extra overrides to plain bool `b`."""
    if isinstance(val, dict):
        keys = set(val.keys())
        if keys <= {"enabled"}:
            return bool(val.get("enabled", True))
    return val


def save_chat_config(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Apply structured edits (`watch_list`, `updates`, `resets`) to one chat's profile in `config.local.toml`."""
    chat = (body.get("chat") or "").strip()
    if not chat:
        raise ValueError("chat 不能为空")
    updates = body.get("updates") if body.get("updates") is not None else {}
    resets = body.get("resets") if body.get("resets") is not None else []
    has_watch = "watch_list" in body and body["watch_list"] is not None
    if not isinstance(updates, dict) or not isinstance(resets, list):
        raise ValueError("updates 必须是对象，resets 必须是数组")
    if not updates and not resets and not has_watch:
        raise ValueError("没有需要保存的更改")

    st = get_store(db_path)
    known = _chat_name_map()
    bot_names = st.get_state("chat_names", {}) or {}
    info = known.get(chat) or {}
    name = info.get("name") or bot_names.get(chat) or chat
    is_group = bool(info["is_group"]) if "is_group" in info else is_group_chat(chat)

    def _check_scope(segs: list[str]):
        if not is_group and segs[0] in _GROUP_ONLY_KEYS:
            raise ValueError(f"单聊会话不支持群聊专属配置项：{'.'.join(segs)}")

    with CONFIG_LOCK:
        base_p, raw, old_local, defaults = _read_local_and_base(root)
        new_local = copy.deepcopy(old_local)
        prof_table = new_local.get("chat_profiles")
        if not isinstance(prof_table, dict):
            prof_table = {}
        prof_key, _ = _profile_key_for(chat, prof_table, st, known, bot_names)
        prof = copy.deepcopy(prof_table.get(prof_key)) if isinstance(prof_table.get(prof_key), dict) else {}

        # Optional top-level watch_list update (chats / mention / listen / "")
        if has_watch:
            wl = str(body["watch_list"]).strip()
            if wl not in ("", "chats", "mention", "listen"):
                raise ValueError(f"无效的监听列表：{wl!r}")
            drop_tokens = {chat}
            if name and name != chat:
                drop_tokens.add(name)
            for list_name in ("chats", "mention", "listen"):
                if list_name in new_local and isinstance(new_local[list_name], list):
                    cleaned = [x for x in new_local[list_name] if x not in drop_tokens]
                    if cleaned:
                        new_local[list_name] = cleaned
                    else:
                        new_local.pop(list_name, None)
            if wl:
                cur_list = list(new_local.get(wl) or [])
                if chat not in cur_list:
                    cur_list.append(chat)
                new_local[wl] = cur_list

        # Resets within this chat's profile
        for path in resets:
            segs = _split_dotted(path)
            _check_scope(segs)
            if len(segs) == 1 and segs[0] in _FLAT_SHADOWS:
                prof.pop(segs[0], None)
                sub_t, sub_k = _FLAT_SHADOWS[segs[0]]
                _nested_del(prof, [sub_t, sub_k])
            elif segs[0] == "plugins" and len(segs) in (2, 3):
                ptbl = prof.get("plugins") or {}
                if len(segs) == 2:
                    ptbl.pop(segs[1], None)
                elif isinstance(ptbl.get(segs[1]), dict):
                    ptbl[segs[1]].pop(segs[2], None)
                    ptbl[segs[1]] = _simplify_feature_val(ptbl[segs[1]])
                if not ptbl:
                    prof.pop("plugins", None)
            elif segs == ["emoji", "send_enabled"] and isinstance(prof.get("emoji"), bool):
                prof.pop("emoji", None)
            else:
                _nested_del(prof, segs)

        # Updates within this chat's profile
        for path, val in updates.items():
            segs = _split_dotted(path)
            _check_scope(segs)
            k0 = segs[0]
            if len(segs) == 1 and k0 in _FLAT_SHADOWS:
                if k0 == "search_location":
                    if not isinstance(val, dict):
                        raise ValueError("search_location 必须是表")
                    clean_loc = {str(k): _coerce_value(v) for k, v in val.items()
                                 if v is not None and str(v).strip() != ""}
                    prof["search_location"] = clean_loc
                else:
                    prof[k0] = _coerce_value(val, "")
                sub_t, sub_k = _FLAT_SHADOWS[k0]
                _nested_del(prof, [sub_t, sub_k])
            elif len(segs) == 1 and k0 in ("members", "places"):  # "" leaves the key out
                s = _coerce_value(val, "").strip()
                if s:
                    prof[k0] = s
                else:
                    prof.pop(k0, None)
            elif len(segs) == 1 and k0 == "stt_terms":
                if not isinstance(val, list):
                    raise ValueError("stt_terms 必须是字符串数组")
                terms = [str(x).strip() for x in val if str(x).strip()]
                if terms:
                    prof["stt_terms"] = terms
                else:
                    prof.pop("stt_terms", None)
            elif len(segs) == 1 and k0 == "location":
                if not isinstance(val, dict):
                    raise ValueError("location 必须是表")
                clean_geo = {}
                for gk, gv in val.items():
                    if gv is None or (isinstance(gv, str) and not gv.strip()):
                        continue
                    if gk in ("lat", "lon"):
                        try:
                            clean_geo[gk] = float(gv)
                        except (TypeError, ValueError):
                            raise ValueError(f"location.{gk} 必须是数字") from None
                    else:
                        clean_geo[str(gk)] = _coerce_value(gv)
                if clean_geo:
                    prof["location"] = clean_geo
                else:
                    prof.pop("location", None)
            elif k0 == "plugins" and len(segs) in (2, 3):
                pid = segs[1]
                ptbl = prof.setdefault("plugins", {})
                if len(segs) == 3:
                    nxt = {**_plugin_table(ptbl.get(pid)),
                           segs[2]: _coerce_value(val, _plugin_defaults(defaults, pid).get(segs[2]))}
                elif isinstance(val, bool):
                    nxt = {**_plugin_table(ptbl.get(pid)), "enabled": val}
                elif isinstance(val, dict):
                    nxt = _coerce_value(val, _plugin_defaults(defaults, pid))
                else:
                    raise ValueError(f"plugins.{pid} 必须是布尔值或表")
                ptbl[pid] = _simplify_feature_val(nxt)
            elif len(segs) >= 2 and k0 in ("llm", "group", "summary", "emoji", "models"):
                if isinstance(prof.get(k0), bool):  # `emoji = true/false` is short for its send_enabled
                    prof[k0] = {"send_enabled": prof[k0]}
                def_v = _nested_get(defaults, segs)
                coerced = _coerce_value(val, def_v)
                _nested_set(prof, segs, coerced)
            else:
                def_v = None
                if len(segs) == 1 and k0 in ("timezone", "quiet_hours"):
                    def_v = _nested_get(defaults, ["proactive", k0])
                coerced = _coerce_value(val, def_v)
                _nested_set(prof, segs, coerced)

        if prof:
            prof_table[prof_key] = prof
            new_local["chat_profiles"] = prof_table
        else:
            prof_table.pop(prof_key, None)
            if prof_table:
                new_local["chat_profiles"] = prof_table
            else:
                new_local.pop("chat_profiles", None)

        comments = {("chat_profiles", prof_key): name} if (name and name != prof_key) else {}
        new_raw = patch_toml_text(raw, new_local, header_comments=comments)
        mtime = write_local_config(new_raw, base_path=base_p)

    sync = _wait_for_bot_sync(st, mtime)
    fresh_cfg = load_config(base_p) if os.path.exists(base_p) else new_local
    return {
        "ok": True,
        "detail": get_chat_detail(chat, cfg=fresh_cfg, db_path=db_path),
        "config": config_view(root=root, db_path=db_path),
        **sync,
    }


def mutate_chat_plugin(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Add, remove, or pause / resume (`toggle`) a plugin on one chat: shorthand for `save_chat_config`."""
    action, chat, pid = (str(body.get(k) or "").strip() for k in ("action", "chat", "plugin"))
    if not chat or not pid:
        raise ValueError("chat 和 plugin 不能为空")
    if action == "add":
        if not plugins.get_plugin(pid):
            raise ValueError(f"未知插件：{pid!r}")
        init = body.get("config")
        updates = {f"plugins.{pid}": {**init, "enabled": True} if isinstance(init, dict) and init else True}
        if body.get("enable_proactive"):
            updates["proactive"] = True
        edit = {"updates": updates}
    elif action == "remove":
        edit = {"resets": [f"plugins.{pid}"]}
    elif action == "toggle":
        edit = {"updates": {f"plugins.{pid}": bool(body.get("enabled", True))}}
    else:
        raise ValueError(f"不支持的插件操作：{action!r}")
    return save_chat_config({"chat": chat, **edit}, root=root, db_path=db_path)


def get_skill(name: str) -> dict:
    """One skill for its page in 系统设定 → 提醒与插件: its text and files. Under `skill`: its own `error` (what makes
    it unusable) is no failed request."""
    return {"skill": skills.detail(skills.get(name))}


def get_skill_file(name: str, path: str) -> dict:
    return {"text": skills.read_text(skills.get(name), path)}


def _detach_everywhere(pid: str, root: str) -> float | None:
    """Take plugin `pid` off every chat in config.local.toml: the new file's mtime, None when no chat had it."""
    with CONFIG_LOCK:
        base_p, raw, old_local, _ = _read_local_and_base(root)
        new_local = copy.deepcopy(old_local)
        had = [p for p in (new_local.get("chat_profiles") or {}).values() if pid in (p.get("plugins") or {})]
        for prof in had:
            del prof["plugins"][pid]
            if not prof["plugins"]:
                del prof["plugins"]
        return write_local_config(patch_toml_text(raw, new_local), base_path=base_p) if had else None


def mutate_skill(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Create / save / import / delete a skill, or write / delete one of its files (data/skills)."""
    action, name = body.get("action"), body.get("name") or ""
    fields = [body.get(k) or "" for k in ("title", "description", "body")]
    out: dict = {"ok": True}
    sk = None
    if action == "create":
        sk = skills.create(name, *fields)
    elif action == "save":
        sk = skills.save(name, *fields)
    elif action == "import":  # a zip (base64), or a folder's / a pasted SKILL.md's files
        sk, out["skipped"] = (skills.import_zip(base64.b64decode(body["zip"])) if body.get("zip")
                              else skills.import_files(body.get("files") or {}))
    elif action == "write_file":
        sk = skills.write_file(name, body.get("path") or "", body.get("text") or "")
    elif action == "delete_file":
        sk = skills.delete_file(name, body.get("path") or "")
    elif action == "delete":
        mtime = _detach_everywhere(skills.PREFIX + name, root)
        skills.remove(name)
        if mtime is not None:
            out.update(_wait_for_bot_sync(get_store(db_path), mtime))
    else:
        raise ValueError(f"不支持的技能操作：{action!r}")
    if sk is not None:
        out["skill"] = skills.detail(sk)
    out["config"] = config_view(root=root, db_path=db_path)
    return out


def test_skill(body: dict, cfg: dict | None = None, db_path: str | None = None) -> dict:
    """One dry-run reply to `text` in `chat` with only this skill on (loaded as the chat has it set): which skill
    tools the model called and what it would answer. Never sends to WeChat."""
    chat, text = body["chat"], body["text"]
    cfg, st, profiles, _, _ = _ctx(cfg, db_path)
    sk = skills.get(body["name"])
    if sk.error:
        raise ValueError(sk.error)
    prof = copy.deepcopy(chat_profile(cfg, chat, resolved=profiles))
    own = (prof.get("plugins") or {}).get(sk.id)
    prof["plugins"] = {sk.id: {**own, "enabled": True} if isinstance(own, dict) else True}
    resolved = {**profiles, chat: prof}
    specs, handlers, guide = skills.tools(cfg, chat, resolved=resolved)
    calls = []

    def traced(tool, fn):
        def run(**kw):
            calls.append(call := {"tool": tool, "args": kw})
            try:
                res = fn(**kw)
            except Exception as e:  # ai.generate hands it to the model; the trace shows it too
                call["error"] = str(e)
                raise
            call["chars"] = len(res.get("instructions") or res.get("content") or "")
            return res
        return run

    t = time.monotonic()
    with usage.scope(kind="plugin", feature=sk.id, action="test", chat=chat):
        reply = llm.reply(chat_llm_cfg(cfg, chat, resolved=resolved), [{"role": "user", "text": text, "time": time.time()}],
                          group=is_group_chat(chat), extra=guide, tools=specs,
                          tool_handlers={k: traced(k, f) for k, f in handlers.items()},
                          max_tool_rounds=skills.TOOL_ROUNDS, tz=chat_timezone(cfg, chat, resolved=resolved))
    return {"ok": True, "reply": reply, "calls": calls, "seconds": round(time.monotonic() - t, 1)}


# 系统设定 → 模型: the roles by what they serve (ai.ROLES order within each)
ROLE_GROUPS = (("聊天", "回复、群聊判断、总结、记忆与主动消息", ("reply", "judge", "decide", "summary", "memory", "proactive")),
               ("内容理解", "表情包、分享链接、文件与视频", ("vision", "link_summary", "video")),
               ("语音", "开启的聊天里的语音转写", ("stt",)))


ROLE_PARAMS = ("effort", "thinking")  # the params the panel edits per role; each can be reset to what it inherits


def _role_view(cfg: dict, rid: str, own: dict | None = None, base: dict | None = None) -> dict:
    """One role as the panel shows it: its metadata, resolved model, effective params and key status.
    `inherited`: each ROLE_PARAMS value the role would have once its own setting (`own`, the [models.<rid>] table
    being edited) is reset, falling back to `base` (what is under it: config.toml's, or the global role for a chat)."""
    r = ai.ROLES.get(rid) or ai_registry.Role(rid, "", "generate", {})
    row = {"id": rid, "label": r.label, "description": r.description, "needs": r.needs, "follows": r.follows, "defaults": r.default,
           "params": {}, "inherited": {}, "test_what": TEST_WHAT[test_kind(rid)]}
    try:
        m = ai.resolve(cfg, rid)
        supported = ai_registry.supports(m, r.needs)
        err = "" if supported else f"「{r.label}」要用{ai_registry.NEEDS_LABEL[r.needs]}，{m.brand} 没有"
        row.update(model=m.label, use=f"{m.provider}/{m.name}", provider=m.provider, provider_label=m.brand, key=m.key,
                   key_set=bool(ai_keys.get(m.key)), supported=supported,
                   emulated=r.needs.startswith("decisions:")
                   and ai_registry.decisions_mode({**m.options, "api": m.api}, r.needs.partition(":")[2]) == "chat",
                   thinking=bool(m.options.get("thinking")), params=dict(m.params), error=err,
                   effort_dropped=ai_registry.effort_dropped(m))
    except ValueError as e:
        row.update(error=str(e), key_set=False, supported=False, thinking=False)
    own = own if isinstance(own, dict) else {}
    base = base if isinstance(base, dict) else {}
    for k in ROLE_PARAMS:
        if k not in own:
            if k in row["params"]:
                row["inherited"][k] = row["params"][k]
            continue
        after = copy.deepcopy(cfg)
        entry = (after.get("models") or {}).get(rid)
        if isinstance(entry, dict):
            if k in base:
                entry[k] = copy.deepcopy(base[k])
            else:
                entry.pop(k, None)
        try:
            p = ai.resolve(after, rid).params
        except ValueError:
            continue
        if k in p:
            row["inherited"][k] = p[k]
    return row


def _with_test(row: dict, t) -> dict:
    """`row` with its last test_model answer, if that tested the model it uses now (another one's says nothing)."""
    if isinstance(t, dict) and t.get("use") == row.get("use"):
        row["test"] = t
    return row


def _follows(models: dict, rid: str) -> list[str]:
    """The roles `rid` takes its model from (`use = "<role>"`, through each), as ai.registry.resolve walks them."""
    seen, use = [], rid
    while "/" not in use and use not in seen:
        seen.append(use)
        try:
            use = str(ai_registry._entry(models, use).get("use") or "").strip()
        except ValueError:
            break
    return seen[1:]


def roles_in_use(cfg: dict) -> set[str] | None:
    """The roles the bot calls with `cfg` (config.toml with config.local.toml over it, [chat_profiles] included),
    asked of the same helpers the bot uses, any chat counting; plus the roles those follow (`use = "<role>"`).
    A role of the user's own (not in ai.ROLES) always counts. None: the config can't be read that far (all count)."""
    try:
        table = {f"#{i}": p for i, p in enumerate((cfg.get("chat_profiles") or {}).values()) if isinstance(p, dict)}
        every = ["", *table]  # "": the global settings, as a chat without a profile has them
        groups = [chat_group_cfg(cfg, c, resolved=table) for c in every]
        judged = lambda api: any(g.get("auto") and g.get("judge_api", "decisions") == api for g in groups)  # noqa: E731
        s = stt.settings(cfg)
        runs = {
            "reply": True,
            "summary": True,  # 总结 on demand, in any 开启 group
            "judge": judged("responses"),
            "decide": judged("decisions") or any(chat_plugin_cfg(cfg, c, "news", resolved=table)["enabled"]
                                                 for c in table),  # news scores its candidates with it
            "memory": any(chat_memory_enabled(cfg, c, resolved=table) for c in table),
            "proactive": any(chat_proactive_enabled(cfg, c, resolved=table) for c in table),
            "vision": any(chat_emoji_cfg(cfg, c, resolved=table)["enabled"] for c in every),
            "link_summary": sources.get("web").enabled(cfg) or sources.get("files").enabled(cfg),  # [links] or [files] enabled
            "video": sources.get("video").enabled(cfg),  # [channels] enabled: every video summary
            "stt": "openai" in (s["provider"], s["fallback"]),  # 直接转写, or the HTTP service's fallback
        }
        used = {r for r in dict.fromkeys([*ai.ROLES, *(cfg.get("models") or {})]) if runs.get(r, True)}
        for c in every:  # a chat's own [models] may follow other roles
            models = chat_models_cfg(cfg, c, resolved=table).get("models") or {}
            for r in list(used):
                used.update(_follows(models, r))
        return used
    except (AttributeError, KeyError, TypeError, ValueError):  # a hand-edited config.local.toml of the wrong shape
        return None


def models_view(cfg: dict, local: dict | None = None, defaults: dict | None = None,
                in_use: set[str] | None = None, tests: dict | None = None) -> dict:
    """系统设定 → 模型: each role ([models], ai.ROLES) with the model it resolves to and whether its provider's key
    is set, in ROLE_GROUPS; each provider with what it can serve, its key status (never the value) and endpoint,
    the ones in use first. `local` / `defaults`: config.local.toml / config.toml, for what a reset goes back to.
    `in_use`: roles_in_use() (None: all); the others are marked in_use False and serve no provider's used_by."""
    roles, used = {}, {}
    own_models = (local or {}).get("models") or {}
    def_models = (defaults or {}).get("models") or {}
    for rid in dict.fromkeys([*ai.ROLES, *(cfg.get("models") or {})]):
        row = _role_view(cfg, rid, own_models.get(rid), def_models.get(rid))
        row["in_use"] = in_use is None or rid in in_use
        _with_test(row, (tests or {}).get(rid))
        if row.get("provider") and row["in_use"]:
            used.setdefault(row["provider"], []).append(row["label"])
        roles[rid] = row
    groups = [{"title": t, "description": d, "roles": [roles.pop(r) for r in ids if r in roles]}
              for t, d, ids in ROLE_GROUPS]
    if roles:
        groups.append({"title": "其他", "description": "config.local.toml 里自己加的用途", "roles": list(roles.values())})
    provs, own = [], ((local or {}).get("providers") or {})
    needs = sorted({r.needs for r in ai.ROLES.values()})
    rank = {pid: i for i, pid in enumerate(ai_registry.PROVIDERS)}  # built-ins in PROVIDERS order, own ones after
    for pid, p in sorted(ai.providers(cfg).items(), key=lambda kv: (kv[0] not in used, rank.get(kv[0], len(rank)), kv[0])):
        row = {"id": pid, "label": p.get("label") or pid, "api": p.get("api", ""), "help": p.get("help", ""),
               "can": [n for n in needs if ai_registry.can(p, n)],
               "native": [n for n in needs if not n.startswith("decisions:") or ai_registry.decisions_mode(p, n[10:]) == "native"],
               "suggest": p.get("suggest") or {}, "thinking": bool(p.get("thinking")),
               "base_url": p["base_url"], "base_url_default": ai_registry.PROVIDERS.get(pid, {}).get("base_url"),
               "base_url_local": "base_url" in (own.get(pid) or {}),
               "used_by": used.get(pid, []), **sources.secret_status({"key": p["key"]})}
        if p.get("decisions"):  # its Decisions API: decisions_url, else next to base_url (ai.decisions.default_url)
            derived = ai_decisions.default_url(p["decisions"], p["base_url"])
            row.update(decisions_url=str(p.get("decisions_url") or "").rstrip("/") or derived,
                       decisions_url_default=derived, decisions_url_local="decisions_url" in (own.get(pid) or {}))
        provs.append(row)
    return {"groups": groups, "roles": [r for g in groups for r in g["roles"]], "providers": provs}


MODEL_TESTS_KEY = "model_tests"  # bot.db state: {role, or "<chat>|<role>": the last test_model answer}
SAMPLES = os.path.join(os.path.dirname(__file__), "samples")  # a spoken clip, a video with it as sound, an image
SAMPLE_SPEECH = "大家好，今天天气不错，我们下午去公园散步吧。"
TEST_DECISION = {"greeting": {"type": "predicate", "instructions": "这条消息是在跟大家打招呼吗？"},
                 "kind": {"type": "choice", "instructions": "这条消息主要是什么？",
                          "choices": {"invite": "约大家做点什么", "question": "提问", "other": "别的"}}}
TEST_TOOL = {"type": "function", "name": "get_time", "description": "查询现在的时间",
             "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
             "strict": True}
TEST_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["answer"],
               "properties": {"answer": {"type": "integer"}}}
# what a role's test exercises: the API the role itself uses (Role.needs), and for a chat model what the bot asks
# of it in that role: tools (回复 calls read_link, the weather …), images (表情包), a JSON schema (判断, 记忆)
ROLE_TESTS = {"reply": "tools", "vision": "image", "judge": "schema", "memory": "schema"}
TEST_WHAT = {"text": "问一句简单的话（对话接口）", "tools": "让它调用一个工具再回答（回复要用工具和联网）",
             "image": "看一张样例图片（表情包识别要看图）", "schema": "按 JSON 格式回答（判断和记忆提取要结构化输出）",
             "video": "总结一段 5 秒的样例视频，走和真实视频一样的上传方式（视频接口）",
             "decisions:text": "对一条样例消息打分：一个是非题、一个选择题（Decisions API 或模拟打分）",
             "decisions:audio": "对一段样例语音打分（听音频的 Decisions API）",
             "transcribe": "转写一段 5 秒的样例语音（语音转写接口）"}


def test_kind(role: str) -> str:
    """What test_model runs for `role`: its API (video, decisions, transcription), else what it asks of a chat model."""
    needs = (ai.ROLES.get(role) or ai_registry.Role(role, "", "generate", {})).needs
    return ROLE_TESTS.get(role, "text") if needs == "generate" else needs


def _test_key(role: str, chat: str = "") -> str:
    return f"{chat}|{role}" if chat else role


def test_model(role: str, chat: str = "", cfg: dict | None = None, db_path: str | None = None) -> dict:
    """One real call of `role` with the model it uses now (globally, or in `chat`) on a built-in sample (试一下 on a
    model page), through the API the role needs (test_kind): the video through the bot's own video path
    (channels.summarize_video: inline or upload, as a real one goes), the Decisions questions above (native or
    模拟打分), the sample clip transcribed; a chat model calls a tool, reads an image or answers in a JSON schema.
    {ok, use, label, kind, mode, seconds, text, error, at}; kept per role (and chat) in bot.db, so the page shows
    whether the model set now has worked."""
    from wxbot import channels

    cfg, st, profiles, _, _ = _ctx(cfg, db_path)
    rcfg = chat_llm_cfg(cfg, chat, resolved=profiles) if chat else cfg
    kind = test_kind(role)
    m = ai.resolve(rcfg, role)
    out = {"use": f"{m.provider}/{m.name}", "label": m.label, "kind": kind, "mode": "", "text": "", "error": ""}
    t0 = time.monotonic()
    user = lambda *parts: [{"role": "user", "content": list(parts)}]  # noqa: E731
    try:
        with usage.scope(kind="builtin", feature="model_test", action=role, chat=chat or None):
            if kind.startswith("decisions:"):
                if ai_registry.decisions_mode({**m.options, "api": m.api}, kind[10:]) == "chat":
                    out["mode"] = "模拟打分"
                if kind == "decisions:audio":
                    with open(os.path.join(SAMPLES, "voice.wav"), "rb") as f:
                        content = [{"type": "input_audio", "data": base64.b64encode(f.read()).decode(), "format": "wav"}]
                    qs = {"greeting": {"type": "predicate", "instructions": "说话人是在跟大家打招呼吗？"}}
                else:
                    content, qs = [{"type": "input_text", "text": SAMPLE_SPEECH}], TEST_DECISION
                a = ai.decide(rcfg, role, "下面是一条微信群消息。", content, qs, timeout=30)
                out["text"] = f"打招呼的概率 {a['greeting']['p']:.2f}" + (
                    f"；类型 {a['kind']['choice']}" + (f"（{a['kind']['confidence']:.2f}）" if a["kind"].get("confidence") is not None else "")
                    if "kind" in a else "")
            elif kind == "transcribe":
                with open(os.path.join(SAMPLES, "voice.wav"), "rb") as f:
                    out["text"] = ai.transcribe(rcfg, role, f.read(), stt.settings(cfg)["prompt"], ["zh"], timeout=60).strip()
                if not out["text"]:
                    raise RuntimeError("转写结果是空的")
            elif kind == "video":
                tmp = os.path.join(DATA, "media", f"model_test_{os.getpid()}.mp4")
                os.makedirs(os.path.dirname(tmp), exist_ok=True)
                with open(os.path.join(SAMPLES, "video.mp4"), "rb") as src, open(tmp, "wb") as dst:
                    dst.write(src.read())
                try:
                    out["text"] = channels.summarize_video(tmp, "用一两句话说这个视频的画面和里面说的话。",
                                                           {**cfg, "models": rcfg.get("models") or cfg.get("models")}, duration=5)
                finally:
                    os.remove(tmp)
                if not out["text"]:
                    raise RuntimeError("没有总结出内容")
            elif kind == "tools":
                calls = []

                def get_time():
                    calls.append(1)
                    return {"time": "15:30"}
                res = ai.generate(rcfg, role, "", user({"type": "input_text", "text": "现在几点？先调用 get_time 查一下再用一句话回答。"}),
                                  tools=[TEST_TOOL], handlers={"get_time": get_time}, timeout=60)
                if not calls:
                    raise RuntimeError(f"没有调用工具（回答：{res.text.strip()[:80]}）")
                out["text"] = f"调用了 get_time → {res.text.strip()}"
            elif kind == "image":
                with open(os.path.join(SAMPLES, "image.png"), "rb") as f:
                    img = "data:image/png;base64," + base64.b64encode(f.read()).decode()
                out["text"] = ai.generate(rcfg, role, "", user({"type": "input_image", "image_url": img},
                                                               {"type": "input_text", "text": "用一句话说这张图里有什么。"}),
                                          timeout=60).text.strip()
            elif kind == "schema":
                raw = ai.generate(rcfg, role, "", user({"type": "input_text", "text": "1 加 1 等于几？"}),
                                  schema=TEST_SCHEMA, schema_name="answer", timeout=60).text
                try:
                    answer = json.loads(raw)["answer"]
                except (ValueError, KeyError, TypeError):
                    raise RuntimeError(f"没按 JSON 格式回答：{' '.join(raw.split())[:120]}") from None
                out["text"] = f"按 JSON 格式回答：{json.dumps({'answer': answer})}"
            else:
                out["text"] = ai.generate(rcfg, role, "", user({"type": "input_text", "text": "用一句话回答：1 加 1 等于几？"}),
                                          timeout=60).text.strip()
            if not out["text"]:
                raise RuntimeError("回答是空的")
        out["ok"] = True
    except Exception as e:
        out.update(ok=False, error=" ".join(f"{e}".split())[:400] or type(e).__name__)
    out.update(seconds=round(time.monotonic() - t0, 1), at=time.time())
    st.set_state(MODEL_TESTS_KEY, {**(st.get_state(MODEL_TESTS_KEY, {}) or {}), _test_key(role, chat): out})
    return out


def _secret_owner(name: str, cfg: dict):
    """What a paste-managed secret belongs to: ("source", id), ("provider", id), or ("plugin", id);
    None for QR-only site keys or unknown keys."""
    for src in sources.SOURCES.values():
        if src.auth_paste and src.auth_paste["key"] == name:
            return "source", src.id
    for pid, p in ai.providers(cfg).items():
        if p["key"] == name:
            return "provider", pid
    for pl in plugins.list_plugins():
        if name in {c["key"] for c in pl.secrets}:
            return "plugin", pl.id
    return None


def save_secret(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Store (or with `remove` delete) one credential in secrets/keys.toml: a model provider's API key,
    a plugin's credential, or a source's pasted credential (Zhihu's fallback cookie, 高德's key; QR-only sites reject paste)."""
    name = str(body.get("key") or "")
    with CONFIG_LOCK:
        cfg = load_config(os.path.join(root, "config.toml"))
    owner = _secret_owner(name, cfg)
    if not owner:
        if sources.is_auth_key(name):
            raise ValueError("该平台不支持手动保存 Cookie，请使用扫码登录或退出登录")
        raise ValueError("未知的密钥")
    if ai_keys.in_env(name):
        raise ValueError(f"{name} 由环境变量提供（优先于文件），请改环境变量")
    kind, oid = owner
    raw = "" if body.get("remove") else str(body.get("value") or "").strip()
    if kind == "source" and raw:
        src = sources.SOURCES[oid]
        value = src.clean_paste(raw) if src.clean_paste else raw
    else:
        value = raw
    if not value and not body.get("remove"):
        raise ValueError("没有可保存的内容")
    ai_keys.set_value(name, value)
    st = get_store(db_path)
    if kind == "source":
        src = sources.SOURCES[oid]
        if src.qr_cancel:
            src.qr_cancel("")
        sources.forget_error(src, st)
        st.set_state(sources.CHECK_KEY + src.id, None)  # previous check was for the old cookie
    elif kind == "provider":
        sources.forget_error(sources.SOURCES["video"], st)  # a key error there was likely this one
    return {"ok": True, "config": config_view(root=root, db_path=db_path)}


def check_source(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Check a 系统插件's stored login (or anonymous access): does reading work?"""
    src = sources.get(body.get("source"))
    if not src or not src.check_login:
        raise ValueError("这个系统插件没有登录检测")
    res = sources.check(src, get_store(db_path))
    return {"ok": True, "check": res, "config": config_view(root=root, db_path=db_path)}


def _qr_svg(url: str) -> str:
    """Render `url` as a self-contained SVG QR code (crisp in light and dark modes)."""
    import io
    import segno

    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="svg", xmldecl=False, omitsize=True, scale=5, border=2,
                                    light="#ffffff", dark="#111111")
    return buf.getvalue().decode("utf-8")


def _check_auth_writable(src: sources.Source) -> None:
    for name in src.auth_keys:
        if ai_keys.in_env(name):
            raise ValueError(f"{name} 由环境变量提供（优先于文件），请改环境变量")


def _qr_source(body: dict | None, *, writable: bool = True) -> sources.Source:
    sid = str((body or {}).get("source") or "").strip()
    src = sources.get(sid)
    if not src:
        raise ValueError(f"未知的系统插件：{sid!r}")
    if not src.has_qr:
        raise ValueError(f"「{src.name}」不支持扫码登录")
    if writable:
        _check_auth_writable(src)
    return src


def source_qr_start(body: dict | None = None) -> dict:
    """Start QR login for a content source: returns `{ok, source, token, image}` (SVG data URI)
    or `{ok, source, token, mode: "window", image: "", detail}` for a local native login window."""
    src = _qr_source(body)
    res = src.qr_start()
    token = str(res.get("token") or "").strip()
    if not token:
        raise RuntimeError(f"申请{src.name}登录二维码失败（缺少 token）")
    if res.get("mode") == "window":
        return {
            "ok": True,
            "source": src.id,
            "token": token,
            "mode": "window",
            "image": "",
            "detail": str(res.get("detail") or ""),
        }
    if url := str(res.get("url") or "").strip():
        return {"ok": True, "source": src.id, "token": token,
                "image": "data:image/svg+xml;charset=utf-8," + quote(_qr_svg(url))}
    raise RuntimeError(f"申请{src.name}登录二维码失败（无效的二维码内容）")


def source_qr_cancel(body: dict | None = None) -> dict:
    """Cancel an active QR/window login session (e.g. close a native login window)."""
    src = _qr_source(body, writable=False)
    if src.qr_cancel:
        src.qr_cancel(str((body or {}).get("token") or "").strip())
    return {"ok": True}


def source_qr_poll(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Poll QR login state for a source; the site module saves its own session on `ok`, then we run `check_login`."""
    src = _qr_source(body)
    token = str((body or {}).get("token") or "").strip()
    res = src.qr_poll(token)
    state = res.get("state")
    if state != "ok":
        return {"ok": True, "state": state, "detail": str(res.get("detail") or "")}
    st = get_store(db_path)
    if src.on_login:
        src.on_login(st)
    sources.forget_error(src, st)
    chk = sources.check(src, st) if src.check_login else {"ok": True, "detail": str(res.get("detail") or "登录成功")}
    return {"ok": True, "state": "ok", "detail": chk["detail"], "check": chk,
            "config": config_view(root=root, db_path=db_path)}


def logout_source(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Remove stored login keys for a content source (refused when provided via environment variables)."""
    sid = str((body or {}).get("source") or "").strip()
    src = sources.get(sid)
    if not src or not src.auth_keys:
        raise ValueError("这个系统插件没有账号登录")
    _check_auth_writable(src)
    ai_keys.set_values({k: "" for k in src.auth_keys})
    st = get_store(db_path)
    if src.on_logout:
        src.on_logout(st)
    sources.forget_error(src, st)
    st.set_state(sources.CHECK_KEY + src.id, None)
    return {"ok": True, "config": config_view(root=root, db_path=db_path)}


def set_chat_switch(body: dict, db_path: str | None = None) -> dict:
    """Toggle a chat's live 开启 / 关闭 state in bot.db (takes effect immediately)."""
    chat = (body.get("chat") or "").strip()
    if not chat:
        raise ValueError("chat 不能为空")
    on = bool(body.get("on"))
    now = time.time()
    st = get_store(db_path)
    st.set_enabled(chat, on, now)
    if on:
        st.set_history_floor(chat, now)
    return {"ok": True, "chat": chat, "on": on}


def list_stickers(db_path: str | None = None, limit: int = 1000) -> list[dict]:
    """Sticker catalog from bot.db for the /agent panel."""
    st = get_store(db_path)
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
    st = get_store(db_path)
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
