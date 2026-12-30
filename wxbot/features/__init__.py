"""L4: what the bot does with what it reads and hears, chat by chat, and the slices a feature declares:

  ChatAttachable  a chat adds it in its 插件 page; global settings [plugins.<id>], the chat's own
                  [chat_profiles.<chat>.plugins.<id>]; what the panel shows of it (descriptor)
  Pusher          says things unprompted: the scheduler polls it (`check`) or drafts its reminders; a chat
                  needs 主动消息 on for it
  ToolProvider    simple reply-model tools for a chat (`tools(cfg, chat, resolved=)`); transparently adapted
                  into a ReplyFeature when registered
  ReplyFeature    participates in a reply turn (`prepare_turn(ctx: TurnContext) -> TurnContribution`), owning
                  its tools, instructions, background context, and post-LLM `finish(outcome, declined)` hook
  Session         something under way in a chat (a game) that answers the messages meant for it itself, before the
                  judge and the reply model see them, @-ed or not
  Ability         one line telling the reply model what the bot can do here (features/abilities.py lists them by the
                  chat's switches). Required, so a new feature cannot leave the model guessing: a reply feature or
                  tool provider has `abilities`, a pusher `ability`, anything else calls register_ability(), and
                  check_slices() refuses to start while a chat plugin or a config table is in none of them

A feature registers each slice it has under one id (the weather: attachable and pusher; 高德地图: attachable,
with the maps' tools and its Configurable in core/schema.py). This module defines the slices and their
registries and imports no feature: wxbot/app/bootstrap.py loads them. Who reads a slice reads only that one: the
scheduler the pushers, the reply the reply features / tool providers, the panel's 插件 page the attachables.
"""
import copy
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..core import schema
from ..core.config import _merge, chat_profile


class ChatAttachable:
    """A feature a chat can add (a base with the defaults; override what applies)."""
    id: str = ""
    name: str = ""
    description: str = ""
    category: str = ""
    defaults: dict = {}             # global settings; `[plugins.<id>]` overrides them
    global_only: tuple = ()         # keys of `defaults` that are the same for every chat: a chat cannot set its own
    param_meta: dict[str, dict] = {}
    secrets: tuple = ()             # ({key, label, help[, advanced]}): its credentials in secrets/keys.toml
    settings_page: str = ""         # where its global settings are when not under 插件 (a 系统设定 sub-page)
    brings: str = ""                # the reply feature whose tools come with it, when that is not the one of its id
    supports_test: bool = False
    supports_watch_items: bool = False

    def validate_config(self, cfg: dict, pfx: str) -> None:
        """Validate a `[plugins.<id>]` or per-chat plugin table; raise ValueError on error."""

    def snapshot(self, store, chat: str, cfg: dict, profiles: dict[str, dict]) -> dict | None:
        """Latest status for the /agent panel."""
        return store.get_state(f"{self.id}:snapshot:{chat}")

    def test_chat(self, cfg: dict, store, chat: str, profiles: dict[str, dict]) -> dict:
        """Dry-run fetch & evaluation for one chat from the /agent panel (never sends to WeChat)."""
        raise ValueError(f"插件 {self.id!r} 不支持在线测试")

    def normalize_watch_item(self, item_key: str, label: str, params: dict) -> tuple[str, str, dict]:
        """`(item_key, label, params)` as stored in `watch_items`."""
        return item_key, label, params

    def watch_item_changed(self, old: dict, params: dict) -> dict:
        """The params to store for a row saved again in /agent (normalized; `old`: as it was)."""
        return params

    def watch_item_deleted(self, store, item: dict) -> None:
        """A row of this plugin was deleted in /agent: drop what else it kept about it."""

    def secrets_ready(self) -> bool:
        """Whether this feature's required credentials in secrets/keys.toml are present."""
        return True

    def descriptor(self) -> dict:
        """Metadata for the /agent frontend (`reply_tool`: it never pushes, so a chat needs no 主动消息)."""
        return {**{k: getattr(self, k) for k in ("id", "name", "description", "category", "defaults",
                                                 "param_meta", "secrets", "supports_test", "supports_watch_items",
                                                 "settings_page")},
                "reply_tool": not is_pusher(self.id), "secrets_ready": self.secrets_ready()}


@dataclass(frozen=True)
class Ability:
    """One thing the bot can do, as the reply model is told of it (features/abilities.py)."""
    id: str
    name: str                                 # a few words, for a line that only names it (not set up, needs asking)
    text: "str | Callable[[TurnContext], str]"  # what it does, with the limits people run into
    on: "Callable[[TurnContext], bool]"       # has the chat got it; where it has not, nothing is said of it
    group: str = "do"                         # the heading it is listed under (abilities.GROUPS); `auto` has its own
    lacks: "Callable[[TurnContext], str] | None" = None  # on, but what is still to be set before it works ("": nothing)
    asked: bool = False                       # only in a turn where somebody speaks to the bot (TurnContext.asked)
    auto: bool = False                        # the bot does it by itself, not when asked
    tools: tuple[str, ...] = ()               # the reply tools behind it, there whenever it can be done; named beside it
    covers: tuple[str, ...] = ()              # the config tables / chat plugins it speaks for (its id always is)


class Pusher:
    """A feature that says things unprompted (a base with the defaults)."""
    id: str = ""
    ability: str = ""     # when it speaks up, for its Ability (required)
    min_gap: bool = True  # False: urgent pushes neither wait for [proactive] min_gap_minutes nor hold others back
    merges: bool = True   # its reminder rows due together are one message (`merge_minutes`); False: each its own
    stale_hours: float = 6  # a scheduled message this late (the Mac was off) is dropped: its moment has passed

    def daily_cap(self, cfg: dict, chat: str, profiles: dict[str, dict] | None = None) -> int | None:
        """Per-chat daily send limit: the `max_per_day` setting, None (unlimited) without one."""
        cap = chat_plugin_cfg(cfg, chat, self.id, resolved=profiles).get("max_per_day")
        return None if cap is None else int(cap)

    def lacks(self, cfg: dict, store, chat: str, profiles: dict[str, dict]) -> str:
        """What an enabled chat still has to set before `check` can ever say anything ("还没加自选股"), or ""."""
        return ""

    def check(self, cfg: dict, store, profiles: dict[str, dict], is_chat_on, now: float | None = None,
              force: bool = False, sent_statuses: tuple[str, ...] = ("sent",)) -> list[dict]:
        """Poll and return events to say right away (`{chat, source, dedup_key, payload, ...}`; with `defer_quiet`, a
        title, one that comes in quiet hours goes to `draft_reminders` in the morning). A pusher that
        schedules its messages instead writes reminder rows of `kind = <id>` and implements `draft_reminders`."""
        return []

    def draft_event(self, scheduler, ev: dict, now: float) -> str:
        """The WeChat message for an event from `check()`; "" = skip."""
        return ""

    def draft_reminders(self, scheduler, chat: str, batch: list[dict], tz, now: float) -> str:
        """One WeChat message for due reminder rows of `kind = <id>` (merged within `merge_minutes`); "" = skip."""
        raise NotImplementedError(f"plugin {self.id!r} does not schedule reminders")

    def mentions(self, batch: list[dict]) -> list[dict]:
        """Whom that message is for (features/people.py): they are @-ed, or named where that can't be done."""
        return []


class ToolProvider(Protocol):
    """Reply-model tools for a chat: `tools(cfg, chat, resolved=)` -> (specs, handlers, instructions), or
    ([], {}, "") when the chat has none of them on. `order`: explicit prompt/tool assembly order;
    `tool_rounds`: tool rounds a reply may need with them (0: as usual)."""
    id: str
    order: int
    tool_rounds: int
    abilities: tuple[Ability, ...]

    def tools(self, cfg, chat: str, resolved=None) -> tuple[list, dict, str]: ...


@dataclass(frozen=True)
class DeliveryHooks:
    """Callbacks passed to background turn tasks so L4 features deliver without importing L5 app/delivery."""
    deliver_images: Callable[..., int]
    deliver_text: Callable[..., None]
    is_stopped: Callable[[], bool]
    is_chat_on: Callable[[str], bool]


@dataclass
class TurnContext:
    """Per-turn context passed to reply features when preparing tools, prompts and post-LLM hooks."""
    cfg: dict
    lcfg: dict
    chat: str
    profiles: dict[str, dict]
    history: list[dict]
    live_batch: list[dict] = field(default_factory=list)
    is_group: bool = False
    addressed: bool = True
    unprompted: bool = False
    to_bot: bool = False  # unprompted, but the judge found the message aimed at the bot (not cutting in)
    now: float = 0.0
    tz: Any = None
    dry_run: bool = False
    store: Any = None
    can_send_images: bool = False
    can_send_stickers: bool = False
    can_quote: bool = False  # a reply may quote the message it answers: the transport can, [group] quote_reply is on
    media_downloader: Callable[[str, dict], Any] | None = None
    delivery: DeliveryHooks | None = None
    reply_to: str | None = None
    member_names: Callable[[str], Iterable[str]] | None = None  # what a member (ID) is called here, 原名（群昵称） first
    group_members: Callable[[], Iterable[str]] | None = None    # the IDs of everyone in the group
    bot_names: tuple[str, ...] = ()

    @property
    def asked(self) -> bool:
        """Somebody is speaking to the bot, @-ed or not; False when it cuts in on its own. The one test for tools
        that act on a request (set a reminder, start an analysis) and for whether anyone waits for the answer."""
        return not self.is_group or self.addressed or self.to_bot


@dataclass
class TurnOutcome:
    """Reply payload produced by the LLM and refined by each contribution's `finish(outcome, declined)`."""
    text: str = ""
    images: list[Any] = field(default_factory=list)
    stickers: list[Any] = field(default_factory=list)
    after_send: list[Callable[[], Any]] = field(default_factory=list)
    on_delivered: list[Callable[[], Any]] = field(default_factory=list)


@dataclass
class TurnContribution:
    """One feature's contribution to a reply turn."""
    specs: list[dict] = field(default_factory=list)  # each `description` says when to call it
    handlers: dict[str, Callable] = field(default_factory=dict)
    guide: str = ""    # 【a heading】 and what this chat has set up for its tools (places, skills), not how to use a tool
    context: str = ""
    shown_in_steps: bool = True
    tool_rounds: int = 0
    finish: Callable[[TurnOutcome, bool], None] | None = None
    finish_order: int = 50
    clean_text: Callable[[str], str] | None = None


class ReplyFeature(Protocol):
    """A feature participating in a reply turn via `prepare_turn(ctx) -> TurnContribution`.
    `order` determines deterministic prompt/tool assembly order (independent of module import order)."""
    id: str
    order: int
    abilities: tuple[Ability, ...]

    def prepare_turn(self, ctx: TurnContext) -> TurnContribution: ...


@dataclass
class SessionReply:
    """What a Session says to the messages it takes."""
    text: str
    taken: list[dict]                  # the events it answers: kept out of long-term memory
    step: dict                         # {name, tag, kind, note}: why the bot spoke, for the chat view
    on_sent: Callable[[], None]        # the text has reached the chat
    quote: dict | None = None          # the event the text answers, to be quoted (TurnContext.can_quote)
    remember: str = ""                 # what long-term memory keeps of it (how it ended, not every move)
    error: str = ""                    # why it could not tell of the other events whether they were meant for it


class Session(Protocol):
    """Something under way in a chat, begun because somebody asked for it. New messages it is `on` for go to `take` (as
    the turn's live_batch) after the debounce, without [group] wait_seconds; what it leaves is answered as usual when it
    was said to the bot (an @, or its name and the judge agrees), and else let be: the bot does not cut in meanwhile."""
    id: str

    def on(self, cfg, store, chat: str, profiles) -> Callable[[float, bool], bool] | None:
        """None: nothing is under way. Else whether it takes a message, by when it was said and whether to the bot."""

    def take(self, ctx: TurnContext) -> SessionReply | None: ...


def _require_order(obj: Any) -> int:
    """Validate that a ReplyFeature / ToolProvider explicitly declares an `int` (non-bool) `order`."""
    fid = getattr(obj, "id", type(obj).__name__)
    if not hasattr(obj, "order"):
        raise TypeError(f"{fid!r}: must declare an explicit int 'order'")
    order = obj.order
    if isinstance(order, bool) or not isinstance(order, int):
        raise TypeError(f"{fid!r}: 'order' must be an int, got {type(order).__name__} ({order!r})")
    return order


def _require_abilities(obj: Any) -> tuple[Ability, ...]:
    """What a ReplyFeature / ToolProvider says the bot can do with it; () for one that adds nothing to say."""
    abilities = getattr(obj, "abilities", None)
    if not isinstance(abilities, tuple) or not all(isinstance(a, Ability) for a in abilities):
        raise TypeError(f"{getattr(obj, 'id', type(obj).__name__)!r}: must declare 'abilities', a tuple of Ability")
    return abilities


class _ToolProviderAdapter:
    """Transparent adapter exposing a `ToolProvider` through the `ReplyFeature` turn protocol."""

    def __init__(self, provider: ToolProvider):
        self.provider = provider
        self.id = provider.id
        self.order = _require_order(provider)
        self.abilities = _require_abilities(provider)

    def prepare_turn(self, ctx: TurnContext) -> TurnContribution:
        specs, handlers, guide = self.provider.tools(ctx.cfg, ctx.chat, resolved=ctx.profiles)
        return TurnContribution(
            specs=list(specs),
            handlers=dict(handlers),
            guide=guide,
            shown_in_steps=True,
            tool_rounds=self.provider.tool_rounds if specs else 0,
        )


def _adapt_tool_provider(tp: ToolProvider) -> ReplyFeature:
    return tp if hasattr(tp, "prepare_turn") else _ToolProviderAdapter(tp)


def assemble_turn(
    contributions: list[TurnContribution],
    *,
    base_guide: str | None = None,
    wrap_handlers: Callable[[dict], dict] | None = None,
) -> TurnContribution:
    """Merge per-feature contributions into one combined TurnContribution for the reply model call."""
    guides = [base_guide] if base_guide else []
    contexts: list[str] = []
    specs: list[dict] = []
    handlers: dict[str, Callable] = {}
    tool_rounds = 0
    for c in contributions:
        if c.guide:
            guides.append(c.guide)
        if c.context:
            contexts.append(c.context)
        if c.specs:
            specs.extend(c.specs)
        if c.handlers:
            handlers.update(wrap_handlers(c.handlers) if (wrap_handlers and c.shown_in_steps) else c.handlers)
        if c.tool_rounds:
            tool_rounds = max(tool_rounds, c.tool_rounds)
    return TurnContribution(
        specs=specs,
        handlers=handlers,
        guide="\n\n".join(guides),
        context="\n\n".join(contexts),
        tool_rounds=tool_rounds,
    )


def finish_turn(contributions: list[TurnContribution], outcome: TurnOutcome, declined: bool) -> TurnOutcome:
    """Run each contribution's `finish(outcome, declined)` hook in `finish_order` (stable), then any `clean_text`."""
    ordered = sorted(((c.finish_order, idx, c.finish) for idx, c in enumerate(contributions) if c.finish is not None),
                     key=lambda x: (x[0], x[1]))
    for _, _, fn in ordered:
        fn(outcome, declined)
    for c in contributions:
        if c.clean_text is not None:
            outcome.text = c.clean_text(outcome.text)
    return outcome


_ATTACHABLE: dict[str, ChatAttachable] = {}
_MORE_ATTACHABLE: list[Callable[[], dict[str, ChatAttachable]]] = []  # sets that change (the skills in data/skills)
_PUSHERS: dict[str, Pusher] = {}
_TOOLS: dict[str, ToolProvider] = {}
_REPLY_FEATURES: dict[str, ReplyFeature] = {}
_SESSIONS: dict[str, Session] = {}
_ABILITIES: dict[str, Ability] = {}  # of what is neither a reply feature nor a pusher
NO_ABILITY = {  # config tables that are not something the bot does for a chat
    "wechat": "how WeChat is reached", "media": "fetching media", "reply": "when and how it answers",
    "group": "when it speaks up in a group", "housekeeping": "logs and old files",
}


def register_attachable(a: ChatAttachable) -> ChatAttachable:
    _ATTACHABLE[a.id] = a
    return a


def register_attachables(current: Callable[[], dict[str, ChatAttachable]]) -> None:
    """A set of attachables that changes while the bot runs: `current()` gives them now (listed after the rest)."""
    if current not in _MORE_ATTACHABLE:
        _MORE_ATTACHABLE.append(current)


def register_pusher(p: Pusher) -> Pusher:
    if not p.ability:
        raise TypeError(f"{p.id!r}: a pusher must say in 'ability' when it speaks up")
    _PUSHERS[p.id] = p
    return p


def register_tools(t: ToolProvider) -> ToolProvider:
    if t.id in _REPLY_FEATURES and t.id not in _TOOLS:
        raise ValueError(f"reply feature id {t.id!r} already registered via register_reply_feature")
    adapted = _adapt_tool_provider(t)
    _require_order(adapted)
    _require_abilities(adapted)
    _TOOLS[t.id] = t
    _REPLY_FEATURES[t.id] = adapted
    return t


def register_reply_feature(f: ReplyFeature) -> ReplyFeature:
    if f.id in _TOOLS:
        raise ValueError(f"reply feature id {f.id!r} already registered via register_tools")
    _require_order(f)
    _require_abilities(f)
    _REPLY_FEATURES[f.id] = f
    return f


def register_session(s: Session) -> Session:
    _SESSIONS[s.id] = s
    return s


def session_on(cfg, store, chat: str, profiles, events, to_bot: Callable[[dict], bool]) -> tuple[Session | None, list[dict]]:
    """What is under way in `chat`, and which of these messages it takes. Each is judged by itself, by when it was said:
    somebody else's @ does not let it in, and waiting for its turn does not shut it out."""
    for s in _SESSIONS.values():
        if (takes := s.on(cfg, store, chat, profiles)) and (mine := [ev for ev in events if takes(ev["time"], to_bot(ev))]):
            return s, mine
    return None, []


def register_ability(a: Ability) -> Ability:
    """An ability of something that is neither a reply feature nor a pusher (抢红包, 语音总结, 看图)."""
    _ABILITIES[a.id] = a
    return a


def _pusher_ability(p: Pusher) -> Ability:
    return Ability(p.id, p.name, p.ability, auto=True,
                   on=lambda ctx: chat_plugin_cfg(ctx.cfg, ctx.chat, p.id, resolved=ctx.profiles)["enabled"],
                   lacks=lambda ctx: p.lacks(ctx.cfg, ctx.store, ctx.chat, ctx.profiles)
                   if attachable(p.id).secrets_ready() else "还没填凭据，要机器人主人在面板里填")


def all_abilities() -> list[Ability]:
    """Everything the bot can do: the registered ones, the reply features' in their order, the pushers'."""
    return [*_ABILITIES.values(), *(a for f in reply_features() for a in f.abilities),
            *(_pusher_ability(p) for p in _PUSHERS.values())]


def attachables() -> dict[str, ChatAttachable]:
    """Every attachable by id: the built-in ones in the order they registered, then the changing sets."""
    out = dict(_ATTACHABLE)
    for current in _MORE_ATTACHABLE:
        out.update(current())
    return out


def attachable(aid: str) -> ChatAttachable | None:
    return _ATTACHABLE.get(aid) or next((a for current in _MORE_ATTACHABLE if (a := current().get(aid))), None)


def pushers() -> dict[str, Pusher]:
    return dict(_PUSHERS)


def pusher(pid: str) -> Pusher | None:
    return _PUSHERS.get(pid)


def is_pusher(pid: str) -> bool:
    return pid in _PUSHERS


def tool_providers() -> list[ToolProvider]:
    return list(_TOOLS.values())


def reply_features() -> list[ReplyFeature]:
    """Registered reply features in explicit `order` (ties broken by registration order), including ToolProviders."""
    return [feat for _, feat in sorted(enumerate(_REPLY_FEATURES.values()), key=lambda x: (x[1].order, x[0]))]


def brought_by(ctx: TurnContext, fid: str) -> list[str]:
    """The names of the chat's plugins that reply feature `fid`'s tools come from; [] for a built-in one."""
    return [a.name for aid, a in attachables().items() if (a.brings or aid) == fid and a.secrets_ready()
            and chat_plugin_cfg(ctx.cfg, ctx.chat, aid, resolved=ctx.profiles)["enabled"]]


def reply_feature(fid: str) -> ReplyFeature | None:
    """Look up one registered reply feature (or adapted ToolProvider) by id."""
    return _REPLY_FEATURES.get(fid)


def check_slices() -> None:
    """Slices sharing an id describe one feature: a pusher is also attachable, and an attachable named like a
    Configurable of the same id carries its name (the panel joins them by id). And the reply model is told of
    everything: each built-in attachable and each config table belongs to an ability, or to NO_ABILITY."""
    for pid in _PUSHERS:
        if pid not in _ATTACHABLE:
            raise ValueError(f"pusher {pid!r} has no ChatAttachable")
    for aid, a in _ATTACHABLE.items():
        if (c := schema.configurable(aid)) is not None and c.name != a.name:
            raise ValueError(f"{aid!r}: the 系统插件 calls it {c.name!r}, the chat plugin {a.name!r}")
    told = {x for a in all_abilities() for x in (a.id, *a.covers)}
    tables = {path.split(".")[0] for path in schema.sections()}
    if missing := sorted((set(_ATTACHABLE) | tables) - told - set(NO_ABILITY)):
        raise ValueError(f"no Ability tells the reply model about {', '.join(missing)}: declare one "
                         "(features.Ability), or list a table that is no ability in features.NO_ABILITY")


# ---- a feature's settings: global [plugins.<id>], a chat's own [chat_profiles.<chat>.plugins.<id>] ----
def plugin_global_cfg(cfg: dict, plugin_id: str) -> dict:
    """Global settings of `plugin_id`: its built-in defaults, overlaid by its Configurable's table
    (for keys declared in `defaults`), then `[plugins.<id>]` on top."""
    a = attachable(plugin_id)
    base = copy.deepcopy(a.defaults) if a else {}
    if a and (c := schema.configurable(plugin_id)) is not None:
        sec = {k: copy.deepcopy(v) for k, v in c.table(cfg).items() if k in base}
        base = _merge(base, sec)
    return _merge(base, (cfg.get("plugins") or {}).get(plugin_id) or {})


def chat_attached_plugins(cfg: dict, chat: str, resolved=None) -> list[str]:
    """IDs in the chat's `[chat_profiles.<chat>.plugins]` table (a paused `false` still counts as attached):
    registered ones in registry order, then unknown ones."""
    ptbl = chat_profile(cfg, chat, resolved=resolved).get("plugins") or {}
    known = list(attachables())
    return [p for p in known if p in ptbl] + sorted(p for p in ptbl if p not in known)


def chat_plugin_cfg(cfg, chat: str, plugin_id: str, resolved=None) -> dict:
    """Global settings with the chat's `plugins.<id>` on top: `true`/`false` sets `enabled`, a table overrides
    keys (enabled unless it says otherwise). Not enabled when it is not attached, or when it pushes and the chat
    is not proactive (reply tools need no 主动消息)."""
    base = plugin_global_cfg(cfg, plugin_id)
    prof = chat_profile(cfg, chat, resolved=resolved)
    on = prof.get("proactive", False) or not is_pusher(plugin_id)
    val = (prof.get("plugins") or {}).get(plugin_id, False) if on else False
    if isinstance(val, dict):
        return {"enabled": True, **_merge(base, val)}
    return {**base, "enabled": bool(val)}


# A plugin that has something judged by probabilities has the setting `judge_model`: the "provider/model" for it, "" the
# one of the `decide` role (发言判断（评分）). It takes these three, puts the key in `global_only` and asks `decide` with
# judge_cfg(). kind "model" (panel/ui/config.js modelSettingHtml): picked as in 模型与密钥; `follows`: whose model "" is,
# `needs`: the API it takes (ai.Role.needs). The probability it has to reach goes on the same card (`card`: "model").
JUDGE_META = {"label": "判断模型", "kind": "model", "needs": "decisions:text", "follows": "decide"}


def check_judge_model(pcfg: dict, pfx: str) -> None:
    val = pcfg.get("judge_model", "")
    if not isinstance(val, str) or (val.strip() and not all(x.strip() for x in (val.partition("/")[::2]))):
        raise ValueError(f"{pfx}.judge_model 要写成 \"供应商/模型\" 或留空")


def judge_cfg(lcfg: dict, pcfg: dict) -> dict:
    """`lcfg` (chat_llm_cfg) with the plugin's own model as its `decide` role, which keeps its other settings."""
    if not (use := str(pcfg.get("judge_model") or "").strip()):
        return lcfg
    models = lcfg.get("models") or {}
    return {**lcfg, "models": {**models, "decide": {**(models.get("decide") or {}), "use": use}}}


def check_config(cfg: dict) -> None:
    """[plugins.<id>] and each chat's plugins table, as the features read them (a chat's merged with the
    global one, so a clash across the two shows); settings left where they used to be say where they went."""
    reg = attachables()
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
                        for k in reg[pid].global_only:
                            if k in fv:
                                raise ValueError(f"{pfx}.plugins.{pid}.{k} 不能按会话设，只能在 [plugins.{pid}] 里设")
                        reg[pid].validate_config(_merge(plugin_global_cfg(cfg, pid), fv), f"{pfx}.plugins.{pid}")
                elif not isinstance(fv, bool):
                    raise ValueError(f"{pfx}.plugins.{pid} 必须是布尔值或表")
        for pid in reg:
            if pid in prof:
                raise ValueError(f"{pfx}.{pid} 已移到 {pfx}.plugins.{pid}")


schema.register_check(check_config)
