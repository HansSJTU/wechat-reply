"""L0: what the config may hold, declared by the modules that own each part, checked in one place.

A module states its config table once (`register(Section(...))` at import): the fields' types and ranges, its
defaults, a `check` for what a type cannot say (a URL that must be local, a rule across two keys), and the
table a chat may override in its [chat_profiles.<chat>] (`per_chat`). Checks over the whole config (the
plugins, which validate their own tables) register with `register_check`. Nothing here imports upward:
wxbot.bootstrap imports the owners, and `validate` refuses to run before it has (a check that quietly
skipped half the config would be worse than none).
"""
import math
from collections.abc import Callable
from typing import Any, NamedTuple


class Field(NamedTuple):
    """One key of a table. kind: bool | num | str | strlist | table | bool_or_table (a bool switches it, a
    table overrides keys) | any. lo / hi bound a num; `check(value, label)` raises ValueError for the rest."""
    key: str
    kind: str = "any"
    lo: float | None = None
    hi: float | None = None
    check: Callable[[Any, str], None] | None = None


class Section(NamedTuple):
    """A config table at `path` ("reply", "plugins.weather"); `per_chat`: the key under [chat_profiles.<chat>]
    holding the chat's own copy of the same table ("group"), checked with the same fields."""
    path: str
    fields: tuple[Field, ...] = ()
    defaults: dict = {}
    check: Callable[[dict, str], None] | None = None   # (table, label)
    per_chat: str = ""
    per_chat_bool: bool = False   # a chat may also write just true / false there (a switch, the defaults kept)


_SECTIONS: dict[str, Section] = {}
_CHECKS: list[Callable[[dict], None]] = []
_loaded = False


def register(section: Section) -> Section:
    _SECTIONS[section.path] = section
    return section


def register_check(check: Callable[[dict], None]) -> None:
    """`check(cfg)` over the whole merged config, after the tables' own checks."""
    if check not in _CHECKS:
        _CHECKS.append(check)


def mark_loaded() -> None:
    """Every owner has registered (wxbot.bootstrap.load_all)."""
    global _loaded
    _loaded = True


def require_loaded() -> None:
    if not _loaded:
        raise RuntimeError("registries not loaded: call wxbot.bootstrap.load_all()")


def defaults(path: str) -> dict:
    """The registered defaults of the table at `path` (a copy)."""
    require_loaded()
    sec = _SECTIONS.get(path)
    return dict(sec.defaults) if sec else {}


def sections() -> dict[str, Section]:
    return dict(_SECTIONS)


def bounds() -> dict[str, dict]:
    """{"<table>.<key>": {"min": lo, "max": hi}} of every bounded number, for the panel's inputs (stored units)."""
    require_loaded()
    out = {}
    for path, sec in _SECTIONS.items():
        for f in sec.fields:
            b = {k: v for k, v in (("min", f.lo), ("max", f.hi)) if v is not None}
            if f.kind == "num" and b:
                out[f"{path}.{f.key}"] = b
    return out


# ---- checking values ------------------------------------------------------------------------------------
def check_num(val, label: str, *, lo=None, hi=None):
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ValueError(f"{label} 必须是有限数字")
    if lo is not None and val < lo:
        raise ValueError(f"{label} 不能小于 {lo}")
    if hi is not None and val > hi:
        raise ValueError(f"{label} 不能大于 {hi}")


def check_str_list(val, label: str):
    if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
        raise ValueError(f"{label} 必须是字符串数组")


def check_field(f: Field, val, label: str) -> None:
    if f.kind == "bool" and not isinstance(val, bool):
        raise ValueError(f"{label} 必须是布尔值")
    if f.kind == "num":
        check_num(val, label, lo=f.lo, hi=f.hi)
    if f.kind == "str" and not isinstance(val, str):
        raise ValueError(f"{label} 必须是字符串")
    if f.kind == "strlist":
        check_str_list(val, label)
    if f.kind == "table" and not isinstance(val, dict):
        raise ValueError(f"{label} 必须是表")
    if f.kind == "bool_or_table" and not isinstance(val, (bool, dict)):
        raise ValueError(f"{label} 必须是布尔值或表")
    if f.check is not None:
        f.check(val, label)


def check_table(sec: Section, tbl, label: str) -> None:
    """`tbl` against `sec`'s fields and check; `label` names it in errors ("group", "chat_profiles.x.group")."""
    if not isinstance(tbl, dict):
        raise ValueError(f"[{label}] 必须是表" if "." not in label else f"{label} 必须是表")
    for f in sec.fields:
        if f.key in tbl:
            check_field(f, tbl[f.key], f"{label}.{f.key}")
    if sec.check is not None:
        sec.check(tbl, label)


def validate(cfg: dict) -> None:
    """Every registered table that `cfg` has, then every chat's own copies (`per_chat`), then the checks."""
    require_loaded()
    for path, sec in _SECTIONS.items():
        tbl = cfg
        for part in path.split("."):
            tbl = tbl.get(part) if isinstance(tbl, dict) else None
        if tbl is not None:
            check_table(sec, tbl, path)
    for cid, prof in (cfg.get("chat_profiles") or {}).items():
        if not isinstance(prof, dict):
            continue  # config.validate_config says so
        for sec in _SECTIONS.values():
            if sec.per_chat and sec.per_chat in prof:
                val, label = prof[sec.per_chat], f"chat_profiles.{cid}.{sec.per_chat}"
                if sec.per_chat_bool and not isinstance(val, (bool, dict)):
                    raise ValueError(f"{label} 必须是布尔值或表")
                if not (sec.per_chat_bool and isinstance(val, bool)):
                    check_table(sec, val, label)
    for check in _CHECKS:
        check(cfg)
