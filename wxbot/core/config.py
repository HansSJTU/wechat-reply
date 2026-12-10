"""config.toml, with config.local.toml (gitignored: chats, location, prompts) merged on top key by key."""
import copy
import math
import os
import re
import threading
import tomllib
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ai import registry as ai_registry

from .log import log
from .paths import ROOT

_REPLACE_DICTS = {"location", "search_location"}
CONFIG_LOCK = threading.RLock()
_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")


def local_config_path(base_path: str = os.path.join(ROOT, "config.toml")) -> str:
    """Sibling `config.local.toml` next to `base_path`."""
    return os.path.join(os.path.dirname(os.path.abspath(base_path)), "config.local.toml")


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict) and k not in _REPLACE_DICTS and v:
            base[k] = _merge(base[k], v)
        else:
            base[k] = copy.deepcopy(v) if isinstance(v, dict) else v
    return base


def load_config(path=os.path.join(ROOT, "config.toml")):
    """`path`, then `config.local.toml` next to it on top."""
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    local = os.path.join(os.path.dirname(os.path.abspath(path)), "config.local.toml")
    if os.path.exists(local):
        with open(local, "rb") as f:
            cfg = _merge(cfg, tomllib.load(f))
    return cfg


def switch_words(cfg) -> tuple[list[str], list[str]]:
    """(on_words, off_words) of [reply]."""
    r = cfg.get("reply", {})
    return r.get("on_words", ["开启", "打开"]), r.get("off_words", ["关闭"])


def merge_profiles(raw: dict, targets) -> dict[str, dict]:
    """[chat_profiles] tables keyed by chat id: `targets(key)` gives the chats a key stands for (several keys
    naming the same chat merge, later keys on top)."""
    out: dict[str, dict] = {}
    for key, prof in (raw or {}).items():
        if isinstance(prof, dict):
            for chat in targets(key):
                out[chat] = _merge(copy.deepcopy(out.get(chat) or {}), copy.deepcopy(prof))
    return out


def resolve_chat_profiles(cfg, contacts=None, key_map: dict[str, list[str]] | None = None) -> dict[str, dict]:
    """Resolve [chat_profiles."<id_or_name>"] keys to canonical chat usernames.

    When `contacts` is given (Source.contacts), exact usernames win; a remark/nickname/alias that
    matches multiple contacts is skipped with a warning so memory/proactive allowlists never expand
    silently. Without `contacts` (e.g. offline tools or the local web panel), keys stay as written.
    """
    def targets(key):
        if contacts is None or key in contacts.by_user:
            hits = [key]
        else:
            hits = sorted(u for u, c in contacts.by_user.items()
                          if key and key in (c.get("remark"), c.get("nick"), c.get("alias")))
            if len(hits) > 1:
                log(f"warning: [chat_profiles] key {key!r} matches multiple chats ({', '.join(hits)}); "
                    f"skipping — use the exact username instead")
                hits = []
            elif not hits:
                hits = [key]
        if key_map is not None:
            key_map[key] = list(hits)
        return hits
    return merge_profiles(cfg.get("chat_profiles"), targets)


def is_group_chat(chat: str) -> bool:
    """WeChat / WeCom group chats end with '@chatroom' or '@im.chatroom'."""
    return bool(chat) and str(chat).endswith(("@chatroom", "@im.chatroom"))


def chat_profile(cfg, chat: str, resolved: dict[str, dict] | None = None) -> dict:
    """Return a chat's merged profile from [chat_profiles], or {} if not in the allowlist."""
    table = resolved if resolved is not None else (cfg.get("chat_profiles") or {})
    prof = table.get(chat)
    return prof if isinstance(prof, dict) else {}


def chat_timezone(cfg, chat: str, resolved=None) -> ZoneInfo:
    """ZoneInfo for this chat (profile.timezone, else [proactive].timezone, else Asia/Shanghai)."""
    prof = chat_profile(cfg, chat, resolved=resolved)
    return ZoneInfo(prof.get("timezone") or (cfg.get("proactive") or {}).get("timezone") or "Asia/Shanghai")


def chat_memory_enabled(cfg, chat: str, resolved=None) -> bool:
    """Allowlist check: memory is active only for chats listed in [chat_profiles] with memory = true."""
    return bool(chat_profile(cfg, chat, resolved=resolved).get("memory", False))


def chat_proactive_enabled(cfg, chat: str, resolved=None) -> bool:
    """Allowlist check: proactive reminders/watchers are active only with proactive = true."""
    return bool(chat_profile(cfg, chat, resolved=resolved).get("proactive", False))


def plugin_global_cfg(cfg: dict, plugin_id: str) -> dict:
    """Global settings of `plugin_id`: the plugin's built-in defaults with `[plugins.<id>]` on top."""
    from .. import plugins
    p = plugins.get_plugin(plugin_id)
    return _merge(copy.deepcopy(p.defaults) if p else {}, (cfg.get("plugins") or {}).get(plugin_id) or {})


def chat_attached_plugins(cfg: dict, chat: str, resolved=None) -> list[str]:
    """IDs in the chat's `[chat_profiles.<chat>.plugins]` table (a paused `false` still counts as attached):
    registered plugins in registry order, then unknown ones."""
    from .. import plugins
    ptbl = chat_profile(cfg, chat, resolved=resolved).get("plugins") or {}
    known = plugins.plugin_ids()
    return [p for p in known if p in ptbl] + sorted(p for p in ptbl if p not in known)


def chat_plugin_cfg(cfg, chat: str, plugin_id: str, resolved=None) -> dict:
    """Global plugin settings with the chat's `plugins.<id>` on top: `true`/`false` sets `enabled`, a table
    overrides keys (enabled unless it says otherwise). Not enabled when the plugin is not attached, or when it
    pushes and the chat is not proactive (a reply tool needs no 主动消息)."""
    from .. import plugins
    base = plugin_global_cfg(cfg, plugin_id)
    prof = chat_profile(cfg, chat, resolved=resolved)
    p = plugins.get_plugin(plugin_id)
    on = prof.get("proactive", False) or (p is not None and p.reply_tool)
    val = (prof.get("plugins") or {}).get(plugin_id, False) if on else False
    if isinstance(val, dict):
        return {"enabled": True, **_merge(base, val)}
    return {**base, "enabled": bool(val)}


def chat_quiet_hours(cfg, chat: str, resolved=None) -> tuple[str, str]:
    """(start_hhmm, end_hhmm) quiet window in the chat's local timezone (default 23:00-06:00)."""
    prof = chat_profile(cfg, chat, resolved=resolved)
    start, end = prof.get("quiet_hours") or (cfg.get("proactive") or {}).get("quiet_hours") or ["23:00", "06:00"]
    return str(start), str(end)


def chat_llm_cfg(cfg, chat: str, resolved=None) -> dict:
    """Effective [llm] config for `chat`: global [llm] overridden by [chat_profiles.<chat>.llm]
    and flat convenience keys (`system_prompt`, `group_prompt`, `search_location`), plus what `ai` needs to
    pick a role's model: `models` ([models] with [chat_profiles.<chat>.models] over it) and `providers`.
    chat "" = no chat (the global settings).

    `location` / `search_location` replaces the whole location dict rather than merging keys (`_merge`),
    so a chat can set `{}` (no location bias) or a different country without keeping the default's fields.
    """
    out = copy.deepcopy(cfg.get("llm") or {})
    prof = chat_profile(cfg, chat, resolved=resolved)
    if isinstance(prof.get("llm"), dict):
        _merge(out, prof["llm"])
    for key in ("system_prompt", "group_prompt"):
        if prof.get(key) is not None:
            out[key] = prof[key]
    if prof.get("search_location") is not None:
        out["location"] = copy.deepcopy(prof["search_location"])
    out["models"] = copy.deepcopy(cfg.get("models") or {})
    if isinstance(prof.get("models"), dict):
        _merge(out["models"], prof["models"])
    out["providers"] = copy.deepcopy(cfg.get("providers") or {})
    return out


def chat_models_cfg(cfg, chat: str, resolved=None) -> dict:
    """The whole config with `chat`'s [chat_profiles.<chat>.models] merged into [models], for code that takes
    the whole config and calls a model (videos, links)."""
    return {**cfg, "models": chat_llm_cfg(cfg, chat, resolved=resolved)["models"]}


def chat_group_cfg(cfg, chat: str, resolved=None) -> dict:
    """Effective [group] config for `chat`: global [group] overridden by [chat_profiles.<chat>.group]
    and flat prompt keys (`judge_prompt`, `mention_prompt`, `auto_prompt`)."""
    out = copy.deepcopy(cfg.get("group") or {})
    prof = chat_profile(cfg, chat, resolved=resolved)
    if isinstance(prof.get("group"), dict):
        _merge(out, prof["group"])
    for key in ("judge_prompt", "mention_prompt", "auto_prompt"):
        if prof.get(key) is not None:
            out[key] = prof[key]
    return out


def chat_summary_cfg(cfg, chat: str, resolved=None) -> dict:
    """Effective [summary] config for `chat`: global [summary] overridden by [chat_profiles.<chat>.summary]
    and flat convenience key `summary_prompt`."""
    out = copy.deepcopy(cfg.get("summary") or {})
    prof = chat_profile(cfg, chat, resolved=resolved)
    if isinstance(prof.get("summary"), dict):
        _merge(out, prof["summary"])
    if prof.get("summary_prompt") is not None:
        out["prompt"] = prof["summary_prompt"]
    return out


def chat_emoji_cfg(cfg, chat: str, resolved=None) -> dict:
    """Effective [emoji] config for `chat`: global [emoji] (with defaults) overridden by
    [chat_profiles.<chat>.emoji] (bool toggles `send_enabled`; dict overrides keys)."""
    from ..media.emoticons import DEFAULTS as EMOJI_DEFAULTS
    out = {**copy.deepcopy(EMOJI_DEFAULTS), **copy.deepcopy(cfg.get("emoji") or {})}
    prof = chat_profile(cfg, chat, resolved=resolved)
    val = prof.get("emoji")
    if isinstance(val, bool):
        out["send_enabled"] = val
    elif isinstance(val, dict):
        _merge(out, val)
    return out


def chat_members(cfg, chat: str, resolved=None) -> str:
    """Who is who in a group: [chat_profiles.<chat>].members."""
    return str(chat_profile(cfg, chat, resolved=resolved).get("members") or "").strip()


def chat_stt_terms(cfg, chat: str, resolved=None) -> list[str]:
    """Names for the speech step: the bot's [group] names (effective for this chat), followed by
    the chat's own [chat_profiles.<chat>].stt_terms."""
    own = chat_group_cfg(cfg, chat, resolved=resolved).get("names") or []
    extra = chat_profile(cfg, chat, resolved=resolved).get("stt_terms") or []
    return list(dict.fromkeys(str(x) for x in [*own, *extra]))


# ---- validation & atomic write of config.local.toml (the /agent page edits it) ----

def _check_hhmm(val, label: str):
    if not isinstance(val, str):
        raise ValueError(f"{label} 必须是 HH:MM 字符串")
    m = _HHMM_RE.match(val)
    if not m:
        raise ValueError(f"{label} 格式无效：{val!r}（应为 HH:MM，如 23:00）")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"{label} 时间超出范围：{val!r}")


def _check_tz(val, label: str):
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{label} 不能为空")
    try:
        ZoneInfo(val.strip())
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        raise ValueError(f"{label} 不是有效的 IANA 时区：{val!r}") from None


def _check_quiet_hours(val, label: str):
    if not isinstance(val, list) or len(val) != 2:
        raise ValueError(f"{label} 必须是包含 2 个 HH:MM 字符串的数组，如 [\"23:00\", \"06:00\"]（关闭免打扰请填 [\"00:00\", \"00:00\"]）")
    _check_hhmm(val[0], f"{label}[0]")
    _check_hhmm(val[1], f"{label}[1]")


def _check_num(val, label: str, *, lo=None, hi=None):
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ValueError(f"{label} 必须是有限数字")
    if lo is not None and val < lo:
        raise ValueError(f"{label} 不能小于 {lo}")
    if hi is not None and val > hi:
        raise ValueError(f"{label} 不能大于 {hi}")


def _check_str_list(val, label: str):
    if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
        raise ValueError(f"{label} 必须是字符串数组")


# settings that moved to [models] / [providers]: (section, key) -> where they are now
MOVED = {("llm", "model"): "models.reply.use", ("llm", "reasoning_effort"): "models.reply.effort",
         ("links", "summary_model"): "models.link_summary.use", ("links", "summary_effort"): "models.link_summary.effort",
         ("group", "judge_model"): "models.judge.use", ("group", "judge_effort"): "models.judge.effort",
         ("summary", "model"): "models.summary.use", ("summary", "effort"): "models.summary.effort",
         ("emoji", "vision_model"): "models.vision.use", ("emoji", "vision_effort"): "models.vision.effort",
         ("memory", "model"): "models.memory.use", ("memory", "effort"): "models.memory.effort",
         ("proactive", "model"): "models.proactive.use", ("proactive", "effort"): "models.proactive.effort",
         ("channels", "provider"): "models.video.use", ("channels", "openrouter_model"): "models.video.use",
         ("channels", "model"): "models.video.use", ("channels", "thinking"): "models.video.thinking",
         ("channels", "base_url"): "providers.ark.base_url"}


def _check_moved(tbl: dict, pfx: str):
    """`pfx` "" for the top level, "chat_profiles.<chat>." for a chat's profile."""
    for (sec, k), new in MOVED.items():
        if isinstance(tbl.get(sec), dict) and k in tbl[sec]:
            raise ValueError(f"{pfx}{sec}.{k} 已移到 {pfx if new.startswith('models.') else ''}{new}")


def validate_config(cfg: dict) -> None:
    """Validate a merged config dict before persisting or hot-reloading. Raises ValueError on error."""
    if not isinstance(cfg, dict):
        raise ValueError("配置必须是 TOML 表")
    _check_moved(cfg, "")
    ai_registry.check(cfg)
    for key in ("chats", "mention", "listen"):
        if key in cfg:
            _check_str_list(cfg[key], key)

    wc = cfg.get("wechat")
    if wc is not None:
        from ..transport.base import KINDS, validate_agent_wechat_url
        if not isinstance(wc, dict):
            raise ValueError("[wechat] 必须是表")
        if wc.get("transport") is not None and wc["transport"] not in KINDS:
            raise ValueError(f"wechat.transport 必须是 {' / '.join(KINDS)}")
        for sk in ("agent_wechat_url", "agent_wechat_account"):
            if sk in wc and not isinstance(wc[sk], str):
                raise ValueError(f"wechat.{sk} 必须是字符串")
        if wc.get("agent_wechat_url"):
            validate_agent_wechat_url(wc["agent_wechat_url"])

    rep = cfg.get("reply")
    if rep is not None:
        if not isinstance(rep, dict):
            raise ValueError("[reply] 必须是表")
        for k, lo in (("debounce_seconds", 0), ("history_hours", 0.01), ("max_age_seconds", 0),
                      ("max_per_minute", 1), ("pending_ttl_seconds", 0)):
            if k in rep:
                _check_num(rep[k], f"reply.{k}", lo=lo)
        for k in ("off_words", "on_words"):
            if k in rep:
                _check_str_list(rep[k], f"reply.{k}")

    llm_cfg = cfg.get("llm")
    if llm_cfg is not None:
        if not isinstance(llm_cfg, dict):
            raise ValueError("[llm] 必须是表")
        for sk in ("system_prompt", "style_prompt"):
            if sk in llm_cfg and not isinstance(llm_cfg[sk], str):
                raise ValueError(f"llm.{sk} 必须是字符串")
        if "location" in llm_cfg and not isinstance(llm_cfg["location"], dict):
            raise ValueError("llm.location 必须是表")
        for k, lo in (("max_images", 0), ("timeout_seconds", 1)):
            if k in llm_cfg:
                _check_num(llm_cfg[k], f"llm.{k}", lo=lo)

    grp = cfg.get("group")
    if grp is not None:
        if not isinstance(grp, dict):
            raise ValueError("[group] 必须是表")
        _validate_group_table(grp, "group")

    sum_cfg = cfg.get("summary")
    if sum_cfg is not None:
        if not isinstance(sum_cfg, dict):
            raise ValueError("[summary] 必须是表")
        _validate_summary_table(sum_cfg, "summary")

    stt_cfg = cfg.get("stt")
    if stt_cfg is not None:
        if not isinstance(stt_cfg, dict):
            raise ValueError("[stt] 必须是表")
        if stt_cfg.get("provider", "openai") not in ("openai", "http"):
            raise ValueError("stt.provider 只能是 openai 或 http")
        if stt_cfg.get("fallback", "") not in ("", "openai"):
            raise ValueError("stt.fallback 只能是 openai 或空")
        for k in ("prompt", "url"):
            if not isinstance(stt_cfg.get(k, ""), str):
                raise ValueError(f"stt.{k} 必须是字符串")
        if "languages" in stt_cfg:
            _check_str_list(stt_cfg["languages"], "stt.languages")
        if "timeout_seconds" in stt_cfg:
            _check_num(stt_cfg["timeout_seconds"], "stt.timeout_seconds", lo=1)
        url = urlparse(stt_cfg.get("url", ""))
        web = url.scheme in ("http", "https") and bool(url.hostname)
        if stt_cfg.get("provider") == "http" and not web:
            raise ValueError("stt.provider = http 时，stt.url 要是 http(s) 地址")
        if not isinstance(stt_cfg.get("offline", False), bool):
            raise ValueError("stt.offline 必须是 true 或 false")
        if (stt_cfg.get("offline") and stt_cfg.get("provider") == "http"  # it acts only with the HTTP service
                and url.hostname not in ("127.0.0.1", "localhost", "::1")):  # 关闭 chats' audio stays here
            raise ValueError("stt.offline 要求 stt.url 是本机地址（127.0.0.1 / localhost）")

    em_cfg = cfg.get("emoji")
    if em_cfg is not None:
        if not isinstance(em_cfg, dict):
            raise ValueError("[emoji] 必须是表")
        _validate_emoji_table(em_cfg, "emoji")

    files_cfg = cfg.get("files")
    if files_cfg is not None:
        if not isinstance(files_cfg, dict):
            raise ValueError("[files] 必须是表")
        _validate_files_table(files_cfg, "files")

    for sec in ("amap", "google_maps"):  # map providers (wxbot/maps)
        mcfg = cfg.get(sec)
        if mcfg is None:
            continue
        if not isinstance(mcfg, dict):
            raise ValueError(f"[{sec}] 必须是表")
        for bk in ("enabled", "details"):
            if bk in mcfg and not isinstance(mcfg[bk], bool):
                raise ValueError(f"{sec}.{bk} 必须是布尔值")
        if "language" in mcfg and not isinstance(mcfg["language"], str):
            raise ValueError(f"{sec}.language 必须是字符串")
        for k, lo, hi in (("max_results", 1, 20), ("radius_meters", 1, 50000), ("timeout_seconds", 1, None)):
            if k in mcfg:
                _check_num(mcfg[k], f"{sec}.{k}", lo=lo, hi=hi)

    mem_cfg = cfg.get("memory")
    if mem_cfg is not None:
        if not isinstance(mem_cfg, dict):
            raise ValueError("[memory] 必须是表")
        if "implicit_min_confidence" in mem_cfg:
            _check_num(mem_cfg["implicit_min_confidence"], "memory.implicit_min_confidence", lo=0, hi=1)
        if "daily_compact_hour" in mem_cfg:
            _check_num(mem_cfg["daily_compact_hour"], "memory.daily_compact_hour", lo=0, hi=23)
        if "default_reminder_hour" in mem_cfg:
            _check_num(mem_cfg["default_reminder_hour"], "memory.default_reminder_hour", lo=0, hi=23)
        for k, lo in (("extract_idle_seconds", 0), ("extract_max_messages", 1), ("core_max_items", 1),
                      ("recent_episodes_hours", 0), ("recent_episodes_limit", 0), ("timeout_seconds", 1)):
            if k in mem_cfg:
                _check_num(mem_cfg[k], f"memory.{k}", lo=lo)

    from .. import plugins as _plugins
    reg_plugins = {p.id: p for p in _plugins.list_plugins()}

    pro = cfg.get("proactive")
    if pro is not None:
        if not isinstance(pro, dict):
            raise ValueError("[proactive] 必须是表")
        if pro.get("timezone"):
            _check_tz(pro["timezone"], "proactive.timezone")
        if pro.get("quiet_hours"):
            _check_quiet_hours(pro["quiet_hours"], "proactive.quiet_hours")
        for k, lo in (("min_gap_minutes", 0), ("check_interval_seconds", 5), ("reminder_interval_seconds", 5),
                      ("pre_check_hours", 0), ("cron_min_gap_minutes", 1), ("timeout_seconds", 1)):
            if k in pro:
                _check_num(pro[k], f"proactive.{k}", lo=lo)
        for k in ("max_market_per_day", "max_news_per_day", "news_threshold", *reg_plugins):
            if k in pro:  # moved to [plugins.<id>]: say so rather than silently ignore it
                raise ValueError(f"proactive.{k} 已移到 [plugins.*]（见 config.toml）")

    plugs_cfg = cfg.get("plugins")
    if plugs_cfg is not None:
        if not isinstance(plugs_cfg, dict):
            raise ValueError("[plugins] 必须是表")
        for pid, pval in plugs_cfg.items():
            if not isinstance(pval, dict):
                raise ValueError(f"[plugins.{pid}] 必须是表")
            if pid in reg_plugins:
                reg_plugins[pid].validate_config(pval, f"plugins.{pid}")

    profs = cfg.get("chat_profiles")
    if profs is not None:
        if not isinstance(profs, dict):
            raise ValueError("[chat_profiles] 必须是表")
        for cid, prof in profs.items():
            if not isinstance(prof, dict):
                raise ValueError(f"[chat_profiles.{cid!r}] 必须是表")
            pfx = f"chat_profiles.{cid}"
            for bk in ("memory", "proactive"):
                if bk in prof and not isinstance(prof[bk], bool):
                    raise ValueError(f"{pfx}.{bk} 必须是布尔值")
            if prof.get("timezone"):
                _check_tz(prof["timezone"], f"{pfx}.timezone")
            if prof.get("quiet_hours"):
                _check_quiet_hours(prof["quiet_hours"], f"{pfx}.quiet_hours")
            if "location" in prof:
                loc = prof["location"]
                if not isinstance(loc, dict):
                    raise ValueError(f"{pfx}.location 必须是表")
                if "lat" in loc:
                    _check_num(loc["lat"], f"{pfx}.location.lat", lo=-90, hi=90)
                if "lon" in loc:
                    _check_num(loc["lon"], f"{pfx}.location.lon", lo=-180, hi=180)
            if "search_location" in prof and not isinstance(prof["search_location"], dict):
                raise ValueError(f"{pfx}.search_location 必须是表")
            if "stt_terms" in prof:
                _check_str_list(prof["stt_terms"], f"{pfx}.stt_terms")
            _check_moved(prof, pfx + ".")
            if "models" in prof:
                if not isinstance(prof["models"], dict):
                    raise ValueError(f"{pfx}.models 必须是表")
                try:
                    ai_registry.check(chat_llm_cfg({**cfg, "chat_profiles": {cid: prof}}, cid))
                except ValueError as e:
                    raise ValueError(f"[{pfx}] {e}") from None
            for sk in ("system_prompt", "group_prompt", "members", "places", "judge_prompt",
                       "mention_prompt", "auto_prompt", "summary_prompt"):
                if sk in prof and not isinstance(prof[sk], str):
                    raise ValueError(f"{pfx}.{sk} 必须是字符串")
            if "llm" in prof:
                if not isinstance(prof["llm"], dict):
                    raise ValueError(f"{pfx}.llm 必须是表")
                for k, lo in (("max_images", 0), ("timeout_seconds", 1)):
                    if k in prof["llm"]:
                        _check_num(prof["llm"][k], f"{pfx}.llm.{k}", lo=lo)
            if "group" in prof:
                if not isinstance(prof["group"], dict):
                    raise ValueError(f"{pfx}.group 必须是表")
                _validate_group_table(prof["group"], f"{pfx}.group")
            if "summary" in prof:
                if not isinstance(prof["summary"], dict):
                    raise ValueError(f"{pfx}.summary 必须是表")
                _validate_summary_table(prof["summary"], f"{pfx}.summary")
            if "emoji" in prof:
                ev = prof["emoji"]
                if isinstance(ev, dict):
                    _validate_emoji_table(ev, f"{pfx}.emoji")
                elif not isinstance(ev, bool):
                    raise ValueError(f"{pfx}.emoji 必须是布尔值或表")
            if "plugins" in prof:
                ptbl = prof["plugins"]
                if not isinstance(ptbl, dict):
                    raise ValueError(f"{pfx}.plugins 必须是表")
                for pid, fv in ptbl.items():
                    if isinstance(fv, dict):
                        if "enabled" in fv and not isinstance(fv["enabled"], bool):
                            raise ValueError(f"{pfx}.plugins.{pid}.enabled 必须是布尔值")
                        if pid in reg_plugins:  # as merged with [plugins.<id>]: catches clashes across the two
                            reg_plugins[pid].validate_config(_merge(plugin_global_cfg(cfg, pid), fv),
                                                             f"{pfx}.plugins.{pid}")
                    elif not isinstance(fv, bool):
                        raise ValueError(f"{pfx}.plugins.{pid} 必须是布尔值或表")
            for pid in reg_plugins:
                if pid in prof:
                    raise ValueError(f"{pfx}.{pid} 已移到 {pfx}.plugins.{pid}")


def _validate_group_table(grp: dict, pfx: str):
    if "judge_api" in grp and grp["judge_api"] not in ("decisions", "responses"):
        raise ValueError(f"{pfx}.judge_api 必须是 'decisions' 或 'responses'")
    if "names" in grp:
        _check_str_list(grp["names"], f"{pfx}.names")
    if "topics" in grp and not (isinstance(grp["topics"], str) and grp["topics"].strip()):
        raise ValueError(f"{pfx}.topics 必须是非空字符串")
    for k in ("reply_threshold", "voice_reply_threshold"):
        if k in grp:
            _check_num(grp[k], f"{pfx}.{k}", lo=0, hi=1)
    if "fact_thresholds" in grp:
        ft = grp["fact_thresholds"]
        if not isinstance(ft, dict):
            raise ValueError(f"{pfx}.fact_thresholds 必须是表")
        for fk, fv in ft.items():
            _check_num(fv, f"{pfx}.fact_thresholds.{fk}", lo=0, hi=1)
    for k, lo in (("wait_seconds", 0), ("cooldown_minutes", 0), ("share_cooldown_minutes", 0), ("judge_context", 1)):
        if k in grp:
            _check_num(grp[k], f"{pfx}.{k}", lo=lo)


def _validate_summary_table(scfg: dict, pfx: str):
    if "words" in scfg:
        _check_str_list(scfg["words"], f"{pfx}.words")
    for k, lo in (("min_voices", 1), ("wait_seconds", 0), ("max_hours", 0.1), ("timeout_seconds", 1)):
        if k in scfg:
            _check_num(scfg[k], f"{pfx}.{k}", lo=lo)


def _validate_emoji_table(ecfg: dict, pfx: str):
    for bk in ("enabled", "send_enabled", "auto_judge", "sync_emoticon_db", "collect_received"):
        if bk in ecfg and not isinstance(ecfg[bk], bool):
            raise ValueError(f"{pfx}.{bk} 必须是布尔值")
    for k, lo in (("min_gap_seconds", 0), ("reply_to_sticker_cooldown_seconds", 0), ("max_per_hour", 0),
                  ("max_per_turn", 1), ("inline_catalog_limit", 1), ("download_timeout_seconds", 1),
                  ("vision_timeout_seconds", 1), ("wait_seconds", 0), ("max_bytes", 1024)):
        if k in ecfg:
            _check_num(ecfg[k], f"{pfx}.{k}", lo=lo)


def _validate_files_table(fcfg: dict, pfx: str):
    for bk in ("enabled", "summary"):
        if bk in fcfg and not isinstance(fcfg[bk], bool):
            raise ValueError(f"{pfx}.{bk} 必须是布尔值")
    if "kinds" in fcfg:
        _check_str_list(fcfg["kinds"], f"{pfx}.kinds")
    for k, lo in (("max_bytes", 0), ("max_chars", 100), ("wait_seconds", 0), ("reply_wait_seconds", 0),
                  ("textutil_timeout_seconds", 1), ("cache_minutes", 0), ("max_summary_chars", 0)):
        if k in fcfg:
            _check_num(fcfg[k], f"{pfx}.{k}", lo=lo)


def write_local_config(text: str, base_path: str = os.path.join(ROOT, "config.toml")) -> float:
    """Validate `text` (merged on top of `base_path`) and atomically materialize it to `config.local.toml`.
    Returns the new file's mtime."""
    try:
        parsed_local = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"TOML 语法错误：{e}") from None
    base_cfg = {}
    if os.path.exists(base_path):
        with open(base_path, "rb") as f:
            base_cfg = tomllib.load(f)
    merged = _merge(copy.deepcopy(base_cfg), copy.deepcopy(parsed_local))
    validate_config(merged)

    local_p = local_config_path(base_path)
    out = text if (not text or text.endswith("\n")) else (text + "\n")
    with CONFIG_LOCK:
        mode = None
        try:
            mode = os.stat(local_p).st_mode & 0o777
        except FileNotFoundError:
            pass
        tmp = f"{local_p}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(out)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, mode if mode is not None else 0o600)
            os.replace(tmp, local_p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return os.path.getmtime(local_p)
