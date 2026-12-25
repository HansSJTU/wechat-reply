"""/agent 系统设定 and a chat's 设置: what the panel shows (`config_view`) and saving edits to
config.local.toml (`save_system_config`, `save_chat_config`, `mutate_chat_plugin`). The running bot hot-reloads the file."""
import copy
import os
import sys
import tomllib

from panel import toml_edit
from panel.api import chats as chats_api
from panel.api import models as models_api
from panel.api import plugins as plugins_api
from panel.api import shared, sources
from wxbot import features
from wxbot.core import schema
from wxbot.core.config import (
    CONFIG_LOCK,
    FLAT_KEYS,
    _merge,
    is_group_chat,
    load_config,
    local_config_path,
    write_local_config,
)
from wxbot.core.paths import ROOT, SETUP_CMD, SETUP_HINT
from wxbot.core.store import CONFIG_APPLIED_KEY, SENDER_STATUS_KEY
from wxbot.features import plugin_global_cfg, skills, weather
from wxbot.transport import base as transport_base


def config_view(root: str = ROOT, db_path: str | None = None) -> dict:
    """config.local.toml for the 系统设定 & 配置 views: parsed settings, config.toml defaults,
    shared (global-only) merged/local/default views, the 系统插件 (content sources) with their login status,
    and live bot hot-reload sync status."""
    base_p = os.path.join(root, "config.toml")
    local_p = local_config_path(base_p)
    out: dict = {"path": local_p, "exists": os.path.exists(local_p), "local": {}, "defaults": {},
                 "error": "", "mtime": None, "config_applied": None, "bot_running": False,
                 "bot_synced": False, "bot_reload_error": "", "platform": sys.platform,
                 "setup_cmd": SETUP_CMD, "setup_hint": SETUP_HINT,  # what to run when a service is down
                 "chat_names": {k: v.get("name") or k for k, v in shared.chat_name_map().items()}}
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
    shared_defaults = shared.strip_per_chat(out["defaults"])
    # every registered plugin's settings show under [plugins.<id>], also the ones config.toml leaves out
    shared_defaults["plugins"] = {**(shared_defaults.get("plugins") or {}),
                                  **{p.id: plugin_global_cfg(shared_defaults, p.id) for p in features.attachables().values()}}
    shared_local = shared.strip_per_chat(out["local"])
    out["shared_defaults"] = shared_defaults
    out["shared_local"] = shared_local
    out["shared"] = _merge(copy.deepcopy(shared_defaults), copy.deepcopy(shared_local))
    out["available_plugins"] = plugins_api.list_plugins()
    out["skills"] = [skills.summary(sk) for sk in skills.all_skills().values()]
    out["skill_examples"] = [skills.summary(sk) for sk in skills.examples()]
    out["skill_limits"] = skills.LIMITS
    out["flat_keys"] = {k: ".".join(v) for k, v in FLAT_KEYS.items()}  # a chat's flat key -> the setting it is
    out["bounds"] = schema.bounds()  # each number's range, as wxbot/core/schema.py checks it
    out["profile_count"] = len(out["local"].get("chat_profiles") or {})
    st = shared.get_store(db_path)
    out["chat_names"] = {**(st.get_state("chat_names", {}) or {}), **out["chat_names"]}
    out["sources"] = [sources.descriptor(src, out["shared"], st) for src in sources.all_sources().values()]
    profiles = out["local"].get("chat_profiles")
    whole = {**out["shared"], "chat_profiles": profiles or {}}
    out["models"] = models_api.models_view(out["shared"], shared_local, shared_defaults,
                                in_use=models_api.roles_in_use(whole), plugins=models_api.plugin_models(whole),
                                tests=st.get_state(models_api.MODEL_TESTS_KEY, {}))
    out["plugin_secrets"] = {pl.id: [sources.secret_status(c) for c in pl.secrets] for pl in features.attachables().values() if pl.secrets}
    out["sender"] = st.get_state(SENDER_STATUS_KEY)
    out["bound_account"] = str(st.get_state("bot_account") or "").strip()
    out["transport"] = (out["shared"].get("wechat") or {}).get("transport") or transport_base.DEFAULT_KIND
    applied = st.get_state(CONFIG_APPLIED_KEY)
    if applied:
        out["config_applied"] = applied
        alive = out["bot_running"] = shared.bot_alive(st, applied)
        if alive:
            lm = applied.get("local_mtime") or 0.0
            mtime_ok = (not out["mtime"]) or (lm + 1e-3 >= out["mtime"])
            out["bot_synced"] = bool(applied.get("ok")) and mtime_ok
            out["bot_reload_error"] = "" if applied.get("ok") else str(applied.get("error") or "")
    return out


# ---- Editable configuration (materialize to config.local.toml + live bot sync) ----

_GROUP_ONLY_KEYS = {"group_prompt", "members", "judge_prompt", "mention_prompt",
                    "auto_prompt", "summary_prompt", "group", "summary"}


_FLAT_SHADOWS = FLAT_KEYS  # a chat profile's flat keys -> (table, key): reset both together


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
        base_p, raw, old_local, defaults = toml_edit.read_local_and_base(root)
        new_local = copy.deepcopy(old_local)

        for path in resets:
            segs = toml_edit.split_dotted(path)
            if segs[0] == "chat_profiles":
                raise ValueError("系统设定接口不能修改 chat_profiles")
            toml_edit.nested_del(new_local, segs)

        for path, val in updates.items():
            segs = toml_edit.split_dotted(path)
            if segs[0] == "chat_profiles":
                raise ValueError("系统设定接口不能修改 chat_profiles")
            def_val = toml_edit.nested_get(defaults, segs)
            if def_val is None and len(segs) == 3 and segs[0] == "plugins":
                def_val = plugin_global_cfg(defaults, segs[1]).get(segs[2])
            coerced = toml_edit.coerce_value(val, def_val)
            if sys.platform != "darwin":
                new_transport = None
                if segs == ["wechat", "transport"]:
                    new_transport = coerced
                elif segs == ["wechat"] and isinstance(coerced, dict) and "transport" in coerced:
                    new_transport = coerced.get("transport")
                if isinstance(new_transport, str) and new_transport.strip().lower() == "local":
                    raise ValueError("local 原生客户端通道仅支持 macOS")
            toml_edit.nested_set(new_local, segs, coerced)

        new_raw = toml_edit.patch_toml_text(raw, new_local)
        mtime = write_local_config(new_raw, base_path=base_p)

    st = shared.get_store(db_path)
    sync = shared.wait_for_bot_sync(st, mtime)
    return {"ok": True, "config": config_view(root=root, db_path=db_path), **sync}


def _simplify_feature_val(val):
    """Collapse `{enabled: b}` with no extra overrides to plain bool `b`."""
    if isinstance(val, dict):
        keys = set(val.keys())
        if keys <= {"enabled"}:
            return bool(val.get("enabled", True))
    return val


def _collapse_per_chat_bool(prof: dict, key: str, sec: schema.Section) -> None:
    """Collapse a `per_chat_bool` table holding only its boolean switch key back to a plain bool."""
    val = prof.get(key)
    if (sec.per_chat_bool and isinstance(val, dict) and set(val) == {sec.per_chat_switch}
            and isinstance(val[sec.per_chat_switch], bool)):
        prof[key] = val[sec.per_chat_switch]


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

    st = shared.get_store(db_path)
    known = shared.chat_name_map()
    bot_names = st.get_state("chat_names", {}) or {}
    info = known.get(chat) or {}
    name = info.get("name") or bot_names.get(chat) or chat
    is_group = bool(info["is_group"]) if "is_group" in info else is_group_chat(chat)

    def _check_scope(segs: list[str]):
        if not is_group and segs[0] in _GROUP_ONLY_KEYS:
            raise ValueError(f"单聊会话不支持群聊专属配置项：{'.'.join(segs)}")

    with CONFIG_LOCK:
        base_p, raw, old_local, defaults = toml_edit.read_local_and_base(root)
        new_local = copy.deepcopy(old_local)
        prof_table = new_local.get("chat_profiles")
        if not isinstance(prof_table, dict):
            prof_table = {}
        prof_key, _ = chats_api.profile_key_for(chat, prof_table, st, known, bot_names)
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

        per_chat = schema.per_chat_sections()

        # Resets within this chat's profile
        for path in resets:
            segs = toml_edit.split_dotted(path)
            _check_scope(segs)
            sec = per_chat.get(segs[0])
            if len(segs) == 1 and segs[0] in _FLAT_SHADOWS:
                prof.pop(segs[0], None)
                sub_t, sub_k = _FLAT_SHADOWS[segs[0]]
                toml_edit.nested_del(prof, [sub_t, sub_k])
            elif segs[0] == "plugins" and len(segs) in (2, 3):
                ptbl = prof.get("plugins") or {}
                if len(segs) == 2:
                    ptbl.pop(segs[1], None)
                elif isinstance(ptbl.get(segs[1]), dict):
                    ptbl[segs[1]].pop(segs[2], None)
                    ptbl[segs[1]] = _simplify_feature_val(ptbl[segs[1]])
                if not ptbl:
                    prof.pop("plugins", None)
            elif sec and sec.per_chat_bool and segs == [segs[0], sec.per_chat_switch] and isinstance(prof.get(segs[0]), bool):
                prof.pop(segs[0], None)
            else:
                toml_edit.nested_del(prof, segs)
                if sec:
                    _collapse_per_chat_bool(prof, segs[0], sec)

        # Updates within this chat's profile
        for path, val in updates.items():
            segs = toml_edit.split_dotted(path)
            _check_scope(segs)
            k0 = segs[0]
            if len(segs) == 1 and k0 in _FLAT_SHADOWS:
                if k0 == "search_location":
                    if not isinstance(val, dict):
                        raise ValueError("search_location 必须是表")
                    clean_loc = {str(k): toml_edit.coerce_value(v) for k, v in val.items()
                                 if v is not None and str(v).strip() != ""}
                    prof["search_location"] = clean_loc
                else:
                    prof[k0] = toml_edit.coerce_value(val, "")
                sub_t, sub_k = _FLAT_SHADOWS[k0]
                toml_edit.nested_del(prof, [sub_t, sub_k])
            elif len(segs) == 1 and k0 in ("members", "places"):  # "" leaves the key out
                s = toml_edit.coerce_value(val, "").strip()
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
                        clean_geo[str(gk)] = toml_edit.coerce_value(gv)
                if clean_geo:
                    prof["location"] = clean_geo
                else:
                    prof.pop("location", None)
            elif k0 == "plugins" and len(segs) in (2, 3):
                pid = segs[1]
                ptbl = prof.setdefault("plugins", {})
                if len(segs) == 3:
                    default = plugins_api.plugin_defaults(defaults, pid).get(segs[2])
                    nxt = {**_plugin_table(ptbl.get(pid)), segs[2]: toml_edit.coerce_value(val, default)}
                elif isinstance(val, bool):
                    nxt = {**_plugin_table(ptbl.get(pid)), "enabled": val}
                elif isinstance(val, dict):
                    nxt = toml_edit.coerce_value(val, plugins_api.plugin_defaults(defaults, pid))
                else:
                    raise ValueError(f"plugins.{pid} 必须是布尔值或表")
                ptbl[pid] = _simplify_feature_val(nxt)
            elif len(segs) >= 2 and (k0 in per_chat or k0 == "models"):
                sec = per_chat.get(k0)
                if sec and sec.per_chat_bool and isinstance(prof.get(k0), bool):
                    prof[k0] = {sec.per_chat_switch: prof[k0]}
                def_v = (toml_edit.nested_get(defaults, [*sec.path.split("."), *segs[1:]]) if sec
                         else toml_edit.nested_get(defaults, segs))
                if def_v is None and sec:
                    def_v = toml_edit.nested_get(sec.defaults, segs[1:])
                coerced = toml_edit.coerce_value(val, def_v)
                toml_edit.nested_set(prof, segs, coerced)
                if sec:
                    _collapse_per_chat_bool(prof, k0, sec)
            else:
                sec = per_chat.get(k0) if len(segs) == 1 else None
                def_v = None
                if len(segs) == 1 and k0 in ("timezone", "quiet_hours"):
                    def_v = toml_edit.nested_get(defaults, ["proactive", k0])
                elif sec and isinstance(val, dict):
                    base_tbl = toml_edit.nested_get(defaults, sec.path.split("."))
                    def_v = {**sec.defaults, **(base_tbl if isinstance(base_tbl, dict) else {})}
                coerced = toml_edit.coerce_value(val, def_v)
                toml_edit.nested_set(prof, segs, coerced)
                if sec:
                    _collapse_per_chat_bool(prof, k0, sec)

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
        new_raw = toml_edit.patch_toml_text(raw, new_local, header_comments=comments)
        mtime = write_local_config(new_raw, base_path=base_p)

    if "location" in updates or "location" in resets:  # set here: a place asked for in the chat gives way, even to the same one
        weather.set_place(new_local, st, chat, {chat: prof}, None)
    sync = shared.wait_for_bot_sync(st, mtime)
    fresh_cfg = load_config(base_p) if os.path.exists(base_p) else new_local
    return {
        "ok": True,
        "detail": chats_api.get_chat_detail(chat, cfg=fresh_cfg, db_path=db_path),
        "config": config_view(root=root, db_path=db_path),
        **sync,
    }


def mutate_chat_plugin(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Add, remove, or pause / resume (`toggle`) a plugin on one chat: shorthand for `save_chat_config`."""
    action, chat, pid = (str(body.get(k) or "").strip() for k in ("action", "chat", "plugin"))
    if not chat or not pid:
        raise ValueError("chat 和 plugin 不能为空")
    if action == "add":
        if not features.attachable(pid):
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


# ---- routes (panel/server.py): GET handlers take the query, POST handlers the JSON body
GET = {
    "/api/agent/config": lambda q: config_view(),
}
POST = {
    "/api/agent/config/system": save_system_config,
    "/api/agent/config/chat": save_chat_config,
    "/api/agent/config/chat/plugin": mutate_chat_plugin,
}
