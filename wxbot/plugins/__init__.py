"""Per-chat plugins: every module in `wxbot/plugins/` that defines `PLUGIN = SomePlugin()` is picked up here and
wired into config validation (`wxbot/core/config.py`), the scheduler (`wxbot/scheduler.py`: polling, quiet hours,
daily caps, min gap, drafting, scheduled reminders) and the /agent panel (per-chat add / remove / configure /
dry-run test). Global settings live in `[plugins.<id>]`, per-chat ones in `[chat_profiles.<chat>.plugins.<id>]`.

Most push messages and need the chat's 主动消息 on. A `reply_tool` plugin (the maps: `_maps.py`) never pushes: it
gives the reply model tools while it is attached, needs no 主动消息, and the scheduler leaves it alone. The skills
in data/skills are reply-tool plugins too (`_skills.py`): one per skill, listed after the built-in ones.
"""
import copy
import importlib
import pkgutil

from ..core import schema
from ..core.config import _merge, chat_profile


# ---- a plugin's settings: global [plugins.<id>], a chat's own [chat_profiles.<chat>.plugins.<id>] ----
def plugin_global_cfg(cfg: dict, plugin_id: str) -> dict:
    """Global settings of `plugin_id`: the plugin's built-in defaults with `[plugins.<id>]` on top."""
    p = get_plugin(plugin_id)
    return _merge(copy.deepcopy(p.defaults) if p else {}, (cfg.get("plugins") or {}).get(plugin_id) or {})


def chat_attached_plugins(cfg: dict, chat: str, resolved=None) -> list[str]:
    """IDs in the chat's `[chat_profiles.<chat>.plugins]` table (a paused `false` still counts as attached):
    registered plugins in registry order, then unknown ones."""
    ptbl = chat_profile(cfg, chat, resolved=resolved).get("plugins") or {}
    known = plugin_ids()
    return [p for p in known if p in ptbl] + sorted(p for p in ptbl if p not in known)


def chat_plugin_cfg(cfg, chat: str, plugin_id: str, resolved=None) -> dict:
    """Global plugin settings with the chat's `plugins.<id>` on top: `true`/`false` sets `enabled`, a table
    overrides keys (enabled unless it says otherwise). Not enabled when the plugin is not attached, or when it
    pushes and the chat is not proactive (a reply tool needs no 主动消息)."""
    base = plugin_global_cfg(cfg, plugin_id)
    prof = chat_profile(cfg, chat, resolved=resolved)
    p = get_plugin(plugin_id)
    on = prof.get("proactive", False) or (p is not None and p.reply_tool)
    val = (prof.get("plugins") or {}).get(plugin_id, False) if on else False
    if isinstance(val, dict):
        return {"enabled": True, **_merge(base, val)}
    return {**base, "enabled": bool(val)}


class ProactivePlugin:
    id: str = ""
    name: str = ""
    description: str = ""
    category: str = ""
    defaults: dict = {}             # global settings; `[plugins.<id>]` overrides them
    chat_extra_defaults: dict = {}  # per-chat-only settings (static watch lists) shown in /agent
    param_meta: dict[str, dict] = {}
    secrets: tuple = ()             # ({key, label, help[, advanced]}): its credentials in secrets/keys.toml
    min_gap: bool = True            # False: urgent pushes neither wait for [proactive] min_gap_minutes nor hold others back
    reply_tool: bool = False        # True: tools for the reply model, not pushes (no 主动消息 needed, not polled)
    settings_page: str = ""         # where its global settings are when not under 提醒与插件 (a 系统设定 sub-page)
    supports_test: bool = False
    supports_watch_items: bool = False

    def validate_config(self, cfg: dict, pfx: str) -> None:
        """Validate a `[plugins.<id>]` or per-chat plugin table; raise ValueError on error."""

    def daily_cap(self, cfg: dict, chat: str, profiles: dict[str, dict] | None = None) -> int | None:
        """Per-chat daily send limit: the `max_per_day` setting, None (unlimited) without one."""
        cap = chat_plugin_cfg(cfg, chat, self.id, resolved=profiles).get("max_per_day")
        return None if cap is None else int(cap)

    def check(self, cfg: dict, store, profiles: dict[str, dict], is_chat_on, now: float | None = None,
              force: bool = False, sent_statuses: tuple[str, ...] = ("sent",)) -> list[dict]:
        """Poll and return events to say right away (`{chat, source, dedup_key, payload, ...}`). A plugin
        that schedules pushes instead writes reminder rows of `kind = <id>` and implements `draft_reminders`."""
        return []

    def draft_event(self, scheduler, ev: dict, now: float) -> str:
        """The WeChat message for an event from `check()`; "" = skip."""
        return ""

    def draft_reminders(self, scheduler, chat: str, batch: list[dict], tz, now: float) -> str:
        """One WeChat message for due reminder rows of `kind = <id>` (merged within `merge_minutes`); "" = skip."""
        raise NotImplementedError(f"plugin {self.id!r} does not schedule reminders")

    def snapshot(self, store, chat: str, cfg: dict, profiles: dict[str, dict]) -> dict | None:
        """Latest status for the /agent panel."""
        return store.get_state(f"{self.id}:snapshot:{chat}")

    def test_chat(self, cfg: dict, store, chat: str, profiles: dict[str, dict]) -> dict:
        """Dry-run fetch & evaluation for one chat from the /agent panel (never sends to WeChat)."""
        raise ValueError(f"插件 {self.id!r} 不支持在线测试")

    def normalize_watch_item(self, item_key: str, label: str, params: dict) -> tuple[str, str, dict]:
        """`(item_key, label, params)` as stored in `watch_items`."""
        return item_key, label, params

    def secrets_ready(self) -> bool:
        """Whether this plugin's required credentials in secrets/keys.toml are present."""
        return True

    def descriptor(self) -> dict:
        """Metadata for the /agent frontend."""
        return {**{k: getattr(self, k) for k in ("id", "name", "description", "category", "defaults",
                                                 "chat_extra_defaults", "param_meta", "secrets", "supports_test",
                                                 "supports_watch_items", "reply_tool", "settings_page")},
                "secrets_ready": self.secrets_ready()}


_ORDER = ("weather", "market", "news", "path")  # built-ins first, in this order; others alphabetically after
PLUGINS: dict[str, ProactivePlugin] = {}
for _m in sorted((m.name for m in pkgutil.iter_modules(__path__) if not m.name.startswith("_")),
                 key=lambda n: (_ORDER.index(n) if n in _ORDER else len(_ORDER), n)):
    _p = importlib.import_module(f"{__name__}.{_m}").PLUGIN
    PLUGINS[_p.id] = _p


from . import _skills  # noqa: E402  (needs ProactivePlugin)


def get_plugin(plugin_id: str) -> ProactivePlugin | None:
    return PLUGINS.get(plugin_id) or _skills.plugins().get(plugin_id)


def list_plugins() -> list[ProactivePlugin]:
    return [*PLUGINS.values(), *_skills.plugins().values()]


def plugin_ids() -> tuple[str, ...]:
    return (*PLUGINS, *_skills.plugins())


def check_config(cfg: dict) -> None:
    """[plugins.<id>] and each chat's plugins table, as the plugins read them (a chat's merged with the
    global one, so a clash across the two shows); settings left where they used to be say where they went."""
    reg = {p.id: p for p in list_plugins()}
    pro = cfg.get("proactive") or {}
    for k in ("max_market_per_day", "max_news_per_day", "news_threshold", *reg):
        if k in pro:  # moved to [plugins.<id>]: say so rather than silently ignore it
            raise ValueError(f"proactive.{k} 已移到 [plugins.*]（见 config.toml）")
    plugs = cfg.get("plugins")
    if plugs is not None:
        if not isinstance(plugs, dict):
            raise ValueError("[plugins] 必须是表")
        for pid, pval in plugs.items():
            if not isinstance(pval, dict):
                raise ValueError(f"[plugins.{pid}] 必须是表")
            if pid in reg:
                reg[pid].validate_config(pval, f"plugins.{pid}")
    for cid, prof in (cfg.get("chat_profiles") or {}).items():
        pfx = f"chat_profiles.{cid}"
        if "plugins" in prof:
            ptbl = prof["plugins"]
            if not isinstance(ptbl, dict):
                raise ValueError(f"{pfx}.plugins 必须是表")
            for pid, fv in ptbl.items():
                if isinstance(fv, dict):
                    if "enabled" in fv and not isinstance(fv["enabled"], bool):
                        raise ValueError(f"{pfx}.plugins.{pid}.enabled 必须是布尔值")
                    if pid in reg:
                        reg[pid].validate_config(_merge(plugin_global_cfg(cfg, pid), fv), f"{pfx}.plugins.{pid}")
                elif not isinstance(fv, bool):
                    raise ValueError(f"{pfx}.plugins.{pid} 必须是布尔值或表")
        for pid in reg:
            if pid in prof:
                raise ValueError(f"{pfx}.{pid} 已移到 {pfx}.plugins.{pid}")


schema.register_check(check_config)
