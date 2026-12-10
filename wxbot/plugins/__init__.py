"""Per-chat plugins: every module in `wxbot/plugins/` that defines `PLUGIN = SomePlugin()` is picked up here and
wired into config validation (`wxbot/core/config.py`), the scheduler (`wxbot/scheduler.py`: polling, quiet hours,
daily caps, min gap, drafting, scheduled reminders) and the /agent panel (per-chat add / remove / configure /
dry-run test). Global settings live in `[plugins.<id>]`, per-chat ones in `[chat_profiles.<chat>.plugins.<id>]`.

Most push messages and need the chat's 主动消息 on. A `reply_tool` plugin (the maps: `_maps.py`) never pushes: it
gives the reply model tools while it is attached, needs no 主动消息, and the scheduler leaves it alone. The skills
in data/skills are reply-tool plugins too (`_skills.py`): one per skill, listed after the built-in ones.
"""
import importlib
import pkgutil

from ..core.config import chat_plugin_cfg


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
