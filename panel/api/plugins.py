"""The per-chat plugins in /agent (wxbot/features ChatAttachable): the list, a chat's attached ones with
their settings, adding / pausing / removing one, and a plugin's dry-run test."""
from ai import usage
from panel.api import config as config_api
from panel.api import shared
from wxbot import features
from wxbot.core.paths import ROOT
from wxbot.core.store import Store
from wxbot.features import chat_attached_plugins, chat_plugin_cfg, plugin_global_cfg


def list_plugins() -> list[dict]:
    """Registered proactive plugin catalog for the /agent UI."""
    return [p.descriptor() for p in features.attachables().values()]


def plugin_defaults(cfg: dict, pid: str) -> dict:
    """What a chat's `plugins.<pid>` table falls back to: global plugin settings plus per-chat-only defaults."""
    plug = features.attachable(pid)
    return {**plugin_global_cfg(cfg, pid), **(plug.chat_extra_defaults if plug else {})}


def chat_plugins(cfg: dict, chat: str, prof: dict, profiles: dict[str, dict], st: Store | None = None) -> dict:
    """The chat's attached plugins for the /agent panel: metadata, every parameter tagged as chat-specific ('chat')
    or inherited ('system'), the chat's overrides, and the latest snapshot."""
    out = {}
    for pid in chat_attached_plugins(cfg, chat, resolved=profiles):
        plug = features.attachable(pid)
        raw = prof["plugins"][pid]
        own = {k: v for k, v in raw.items() if k != "enabled"} if isinstance(raw, dict) else {}
        eff = chat_plugin_cfg(cfg, chat, pid, resolved=profiles)
        base = plugin_defaults(cfg, pid)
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


def test_plugin(chat: str, plugin_id: str, cfg: dict | None = None, db_path: str | None = None) -> dict:
    """Dry-run fetch & rule evaluation for one plugin on one chat (never sends to WeChat)."""
    cfg, st, profiles, _, _ = shared.request_context(cfg, db_path)
    plug = features.attachable((plugin_id or "").strip())
    if not plug:
        raise ValueError(f"未知插件：{plugin_id!r}")
    if not plug.supports_test:
        raise ValueError(f"插件 {plug.name} ({plug.id}) 不支持在线测试")
    with usage.scope(kind="plugin", feature=plug.id, action="test", chat=chat):
        return plug.test_chat(cfg, st, chat, profiles)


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
    return config_api.save_chat_config({"chat": chat, **edit}, root=root, db_path=db_path)


# ---- routes (panel/server.py): GET handlers take the query, POST handlers the JSON body
GET = {
    "/api/agent/plugins": lambda q: {"plugins": list_plugins()},
}
POST = {
    "/api/agent/plugin/test": lambda r: test_plugin(r.get("chat", ""), r.get("plugin", "")),
    "/api/agent/config/chat/plugin": mutate_chat_plugin,
}
