"""config.toml, with config.local.toml (gitignored: chats, location, prompts) merged on top key by key."""
import copy
import os
import re
import threading
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ai import registry as ai_registry

from . import schema
from .log import log
from .paths import HOME, ROOT

_REPLACE_DICTS = {"location", "search_location"}
CONFIG_LOCK = threading.RLock()
_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")


def local_config_path(base_path: str = os.path.join(ROOT, "config.toml")) -> str:
    """For the shipped `config.toml`: `WECHAT_REPLY_LOCAL_CONFIG` when set, else `config.local.toml` among the
    user's files (paths.HOME). For any other: its sibling `config.local.toml`."""
    if os.path.abspath(base_path) == os.path.abspath(os.path.join(ROOT, "config.toml")):
        override = os.environ.get("WECHAT_REPLY_LOCAL_CONFIG", "").strip()
        return os.path.abspath(override or os.path.join(HOME, "config.local.toml"))
    return os.path.join(os.path.dirname(os.path.abspath(base_path)), "config.local.toml")


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict) and k not in _REPLACE_DICTS and v:
            base[k] = _merge(base[k], v)
        else:
            base[k] = copy.deepcopy(v) if isinstance(v, dict) else v
    return base


def load_config(path=os.path.join(ROOT, "config.toml")):
    """`path`, then its local override (`local_config_path(path)`) on top."""
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    local = local_config_path(path)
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


def chat_quiet_hours(cfg, chat: str, resolved=None) -> tuple[str, str]:
    """(start_hhmm, end_hhmm) quiet window in the chat's local timezone (default 23:00-06:00)."""
    prof = chat_profile(cfg, chat, resolved=resolved)
    start, end = prof.get("quiet_hours") or (cfg.get("proactive") or {}).get("quiet_hours") or ["23:00", "06:00"]
    return str(start), str(end)


# A chat profile's flat keys and the table key each stands for: `system_prompt = "…"` in [chat_profiles.<chat>]
# is that chat's llm.system_prompt. One table for the bot, the panel's saving and its page (config_view).
FLAT_KEYS = {
    "system_prompt": ("llm", "system_prompt"),
    "group_prompt": ("llm", "group_prompt"),
    "search_location": ("llm", "location"),
    "judge_prompt": ("group", "judge_prompt"),
    "mention_prompt": ("group", "mention_prompt"),
    "auto_prompt": ("group", "auto_prompt"),
    "summary_prompt": ("summary", "prompt"),
}


def _flat_over(out: dict, prof: dict, table: str) -> None:
    """`prof`'s flat keys for `table` written into `out` (a dict value replaces the whole one: a location)."""
    for flat, (tbl, key) in FLAT_KEYS.items():
        if tbl == table and prof.get(flat) is not None:
            out[key] = copy.deepcopy(prof[flat])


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
    _flat_over(out, prof, "llm")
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
    _flat_over(out, prof, "group")
    return out


def chat_summary_cfg(cfg, chat: str, resolved=None) -> dict:
    """Effective [summary] config for `chat`: global [summary] overridden by [chat_profiles.<chat>.summary]
    and flat convenience key `summary_prompt`."""
    out = copy.deepcopy(cfg.get("summary") or {})
    prof = chat_profile(cfg, chat, resolved=resolved)
    if isinstance(prof.get("summary"), dict):
        _merge(out, prof["summary"])
    _flat_over(out, prof, "summary")
    return out


def chat_section_cfg(cfg, chat: str, name: str, resolved=None) -> dict:
    """Effective per-chat section `name`: registered defaults + global table + chat's bool/dict override."""
    sec = schema.per_chat_sections().get(name)
    path = sec.path if sec else name
    out = copy.deepcopy(sec.defaults) if sec else schema.defaults(name)
    tbl = cfg or {}
    for part in path.split("."):
        tbl = tbl.get(part) if isinstance(tbl, dict) else None
    if isinstance(tbl, dict):
        _merge(out, copy.deepcopy(tbl))
    prof = chat_profile(cfg, chat, resolved=resolved)
    val = prof.get(name)
    if isinstance(val, bool) and sec and sec.per_chat_bool:
        out[sec.per_chat_switch] = val
    elif isinstance(val, dict):
        _merge(out, copy.deepcopy(val))
    return out


def chat_emoji_cfg(cfg, chat: str, resolved=None) -> dict:
    """Effective [emoji] config for `chat`: global [emoji] (with defaults) overridden by
    [chat_profiles.<chat>.emoji] (bool toggles `send_enabled`; dict overrides keys)."""
    return chat_section_cfg(cfg, chat, "emoji", resolved=resolved)


def chat_red_packet_cfg(cfg, chat: str, resolved=None) -> dict:
    """Effective [red_packet] config for `chat`: global [red_packet] (with defaults) overridden by
    [chat_profiles.<chat>.red_packet] (bool toggles `enabled`; dict overrides keys)."""
    return chat_section_cfg(cfg, chat, "red_packet", resolved=resolved)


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


def check_quiet_hours(val, label: str):
    if not isinstance(val, list) or len(val) != 2:
        raise ValueError(f"{label} 必须是包含 2 个 HH:MM 字符串的数组，如 [\"23:00\", \"06:00\"]（关闭免打扰请填 [\"00:00\", \"00:00\"]）")
    _check_hhmm(val[0], f"{label}[0]")
    _check_hhmm(val[1], f"{label}[1]")


def if_set(check):
    """A check that lets an empty value (unset) through."""
    return lambda val, label: check(val, label) if val else None


def _check_topics(val, label):
    if not (isinstance(val, str) and val.strip()):
        raise ValueError(f"{label} 必须是非空字符串")


def _check_judge_api(val, label):
    if val not in ("decisions", "responses"):
        raise ValueError(f"{label} 必须是 'decisions' 或 'responses'")


def _check_fact_thresholds(val, label):
    for fk, fv in val.items():
        schema.check_num(fv, f"{label}.{fk}", lo=0, hi=1)


# the tables config itself owns; every other module registers its own (wxbot/app/bootstrap.py loads them)
F = schema.Field


def _check_think_effort(v, label):
    if v not in ("", "medium", "high", "xhigh"):
        raise ValueError(f"{label} 只能是 \"\"（不调高）、medium、high 或 xhigh")

schema.register(schema.Section("reply", (
    F("debounce_seconds", "num", lo=0), F("history_hours", "num", lo=0.01), F("max_age_seconds", "num", lo=0),
    F("max_per_minute", "num", lo=1), F("pending_ttl_seconds", "num", lo=0),
    F("off_words", "strlist"), F("on_words", "strlist"), F("typing", "bool"),
    F("think_effort", "str", check=_check_think_effort))))
schema.register(schema.Section("llm", (
    F("system_prompt", "str"), F("style_prompt", "str"), F("location", "table"),
    F("max_images", "num", lo=0), F("timeout_seconds", "num", lo=1)), per_chat="llm"))
schema.register(schema.Section("group", (
    F("judge_api", check=_check_judge_api), F("names", "strlist"), F("topics", check=_check_topics),
    F("reply_threshold", "num", lo=0, hi=1), F("voice_reply_threshold", "num", lo=0, hi=1),
    F("fact_thresholds", "table", check=_check_fact_thresholds),
    F("wait_seconds", "num", lo=0), F("cooldown_minutes", "num", lo=0), F("share_cooldown_minutes", "num", lo=0),
    F("judge_context", "num", lo=1), F("quote_reply", "bool")), per_chat="group"))
schema.register(schema.Section("summary", (
    F("words", "strlist"), F("min_voices", "num", lo=1), F("wait_seconds", "num", lo=0),
    F("max_hours", "num", lo=0.1), F("timeout_seconds", "num", lo=1)), per_chat="summary"))
schema.register(schema.Section("proactive", (
    F("timezone", check=if_set(_check_tz)), F("quiet_hours", check=if_set(check_quiet_hours)),
    F("min_gap_minutes", "num", lo=0), F("check_interval_seconds", "num", lo=5),
    F("reminder_interval_seconds", "num", lo=5), F("pre_check_hours", "num", lo=0),
    F("cron_min_gap_minutes", "num", lo=1), F("timeout_seconds", "num", lo=1))))
del F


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
         ("channels", "base_url"): "providers.ark.base_url",
         # [channels] became [video] (step 4b): the same keys there say the same
         ("video", "provider"): "models.video.use", ("video", "openrouter_model"): "models.video.use",
         ("video", "model"): "models.video.use", ("video", "thinking"): "models.video.thinking",
         ("video", "base_url"): "providers.ark.base_url"}


def _check_moved(tbl: dict, pfx: str):
    """`pfx` "" for the top level, "chat_profiles.<chat>." for a chat's profile."""
    for (sec, k), new in MOVED.items():
        if isinstance(tbl.get(sec), dict) and k in tbl[sec]:
            raise ValueError(f"{pfx}{sec}.{k} 已移到 {pfx if new.startswith('models.') else ''}{new}")


def validate_config(cfg: dict) -> None:
    """Validate a merged config dict before persisting or hot-reloading. Raises ValueError on error.
    Here: the overall shape, the models and what each chat's profile holds; the tables are checked by
    wxbot/core/schema.py as their modules declared them."""
    if not isinstance(cfg, dict):
        raise ValueError("配置必须是 TOML 表")
    schema.require_loaded()
    _check_moved(cfg, "")
    ai_registry.check(cfg)
    for key in ("chats", "mention", "listen"):
        if key in cfg:
            schema.check_str_list(cfg[key], key)
    profs = cfg.get("chat_profiles")
    if profs is not None and not isinstance(profs, dict):
        raise ValueError("[chat_profiles] 必须是表")
    for cid, prof in (profs or {}).items():
        if not isinstance(prof, dict):
            raise ValueError(f"[chat_profiles.{cid!r}] 必须是表")
        _validate_profile(cfg, cid, prof)
    schema.validate(cfg)


def _validate_profile(cfg: dict, cid: str, prof: dict) -> None:
    pfx = f"chat_profiles.{cid}"
    for bk in ("memory", "proactive"):
        if bk in prof and not isinstance(prof[bk], bool):
            raise ValueError(f"{pfx}.{bk} 必须是布尔值")
    if prof.get("timezone"):
        _check_tz(prof["timezone"], f"{pfx}.timezone")
    if prof.get("quiet_hours"):
        check_quiet_hours(prof["quiet_hours"], f"{pfx}.quiet_hours")
    if "location" in prof:
        loc = prof["location"]
        if not isinstance(loc, dict):
            raise ValueError(f"{pfx}.location 必须是表")
        if "lat" in loc:
            schema.check_num(loc["lat"], f"{pfx}.location.lat", lo=-90, hi=90)
        if "lon" in loc:
            schema.check_num(loc["lon"], f"{pfx}.location.lon", lo=-180, hi=180)
    if "search_location" in prof and not isinstance(prof["search_location"], dict):
        raise ValueError(f"{pfx}.search_location 必须是表")
    if "stt_terms" in prof:
        schema.check_str_list(prof["stt_terms"], f"{pfx}.stt_terms")
    _check_moved(prof, pfx + ".")
    if "models" in prof:
        if not isinstance(prof["models"], dict):
            raise ValueError(f"{pfx}.models 必须是表")
        try:
            ai_registry.check(chat_llm_cfg({**cfg, "chat_profiles": {cid: prof}}, cid))
        except ValueError as e:
            raise ValueError(f"[{pfx}] {e}") from None
    for sk in ("members", "places", *(k for k in FLAT_KEYS if k != "search_location")):
        if sk in prof and not isinstance(prof[sk], str):
            raise ValueError(f"{pfx}.{sk} 必须是字符串")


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
        os.makedirs(os.path.dirname(local_p), exist_ok=True)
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
