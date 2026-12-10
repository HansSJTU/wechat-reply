"""Editing config.local.toml in place: tomlkit keeps the owner's comments and layout, only changed keys
are rewritten, and dotted panel paths (`links.xhs.images`) are read, set and deleted in nested tables."""
import json
import os
import tomllib

import tomlkit

from wxbot.core.config import local_config_path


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
        # tables of tables: no bare [chat_profiles] / [plugins] / [models] / [providers] header above sub-tables,
        # nor [links] above [links.<site>] while it holds no setting of its own
        super_tbl = (key == "chat_profiles"
                     or (key == "links" and not path and bool(val) and all(isinstance(v, dict) for v in val.values()))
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


def read_local_and_base(root: str) -> tuple[str, str, dict, dict]:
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


def split_dotted(path: str) -> list[str]:
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f"无效的配置路径：{path!r}")
    segs = [s.strip() for s in path.split(".")]
    if any(not s for s in segs):
        raise ValueError(f"无效的配置路径：{path!r}")
    return segs


def coerce_value(val, default_val=None):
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
        return [coerce_value(x) for x in val]
    if isinstance(val, dict):
        dmap = default_val if isinstance(default_val, dict) else {}
        return {str(k): coerce_value(v, dmap.get(k)) for k, v in val.items()}
    raise ValueError(f"不支持的配置值类型：{type(val).__name__}")


def nested_get(d: dict, segs: list[str], default=None):
    cur = d
    for s in segs:
        if not isinstance(cur, dict) or s not in cur:
            return default
        cur = cur[s]
    return cur


def nested_set(d: dict, segs: list[str], val):
    cur = d
    for s in segs[:-1]:
        nxt = cur.get(s)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[s] = nxt
        cur = nxt
    cur[segs[-1]] = val


def nested_del(d: dict, segs: list[str]):
    if not segs or not isinstance(d, dict):
        return
    if len(segs) == 1:
        d.pop(segs[0], None)
        return
    sub = d.get(segs[0])
    if isinstance(sub, dict):
        nested_del(sub, segs[1:])
        if not sub:
            d.pop(segs[0], None)
