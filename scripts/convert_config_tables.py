#!/usr/bin/env -S uv run
"""One-time conversion of a config file to the per-site tables (docs/architecture-refactor.md, step 4b):

  [links] xhs_images = false        ->  [links.xhs] images = false        (every site: mp, xhs, douyin, bili,
                                                                          weibo, zhihu, douban, toutiao, tencent)
  [channels] finder_enabled = false ->  [links.finder] enabled = false
  [channels] <anything else>        ->  [video] <the same>

  uv run scripts/convert_config_tables.py [config.local.toml]      (prints what moved; run it once)

Comments stay with their keys, and the rest of the file as it is; a file already converted is left alone. A key
written both ways keeps its new value. The file as it was is kept beside it (config.local.toml.bak): an older
version reads only that layout. scripts/setup.sh runs this on every install and update. The video model keys
an older version moved out of [channels] (provider, model, …) are not settings of [video]: they stay in
[channels], and the bot names where each one goes.
"""
import copy
import os
import shutil
import sys
import tomllib

import tomlkit

SITES = ("mp", "xhs", "douyin", "bili", "youtube", "weibo", "zhihu", "douban", "toutiao", "tencent")
REWRITTEN = ("links", "video", "channels")  # the tables a conversion touches
# [channels] keys that went to [models.video] / [providers.ark] before (wxbot/core/config.py MOVED)
MODEL_KEYS = ("provider", "openrouter_model", "model", "thinking", "base_url")


def _table(doc):
    return tomlkit.table() if hasattr(doc, "as_string") else {}


def _item(tbl, k):
    """The key's value with its trailing comment (a tomlkit item), or the plain value of a dict."""
    return tbl.item(k) if hasattr(tbl, "item") else tbl[k]


def _move(src, k, dst, key, old: str, new: str) -> str:
    """src[k] becomes dst[key], unless that is set already (the bot reads that one); says which."""
    said = f"{old} dropped ({new} is set already)" if key in dst else f"{old} -> {new}"
    if key not in dst:
        dst[key] = _item(src, k)
    del src[k]
    return said


def convert(doc) -> tuple[list[str], list[str]]:
    """Move the old keys of `doc` (a tomlkit document or a plain dict) in place; returns (what moved, keys left for
    the owner to move by hand)."""
    moved, left = [], []
    links = doc.get("links")
    if links is not None:
        for k in list(links.keys()):
            site, _, rest = k.partition("_")
            if site in SITES and rest and not isinstance(links[k], dict):
                if site not in links:
                    links[site] = _table(doc)
                moved.append(_move(links, k, links[site], rest, f"links.{k}", f"links.{site}.{rest}"))
    channels = doc.get("channels")
    if channels is not None:
        for k in list(channels.keys()):
            if k in MODEL_KEYS:
                left.append(f"channels.{k}")
                continue
            if k == "finder_enabled":
                if "links" not in doc:
                    doc["links"] = tomlkit.table(is_super_table=True) if hasattr(doc, "as_string") else {}
                if "finder" not in doc["links"]:
                    doc["links"]["finder"] = _table(doc)
                moved.append(_move(channels, k, doc["links"]["finder"], "enabled", f"channels.{k}", "links.finder.enabled"))
            else:
                if "video" not in doc:
                    doc["video"] = _table(doc)
                moved.append(_move(channels, k, doc["video"], k, f"channels.{k}", f"video.{k}"))
        if not left:  # nothing of it is left (an empty [channels] too): the old table goes
            del doc["channels"]
            if not moved:
                moved.append("channels (empty) removed")
    return moved, left


def convert_text(text: str) -> tuple[str, list[str], list[str], bool]:
    """(the converted file, what moved, keys left, whether its comments were all kept). tomlkit edits ordinary
    [tables] in place, but not `links = {…}` or `links.x = …` lines: those tables are written anew. Either way
    the result must say what converting the plain values says; ValueError when it does not."""
    want = tomllib.loads(text)
    before = copy.deepcopy(want)
    moved, left = convert(want)
    if want == before:
        return text, moved, left, True
    doc = tomlkit.parse(text)
    try:
        convert(doc)
        out = tomlkit.dumps(doc)
        if tomllib.loads(out) == want:
            return out, moved, left, True
    except Exception:  # whatever tomlkit makes of a layout it cannot edit: written anew below
        pass
    doc = tomlkit.document()
    for key, item in tomlkit.parse(text).body:
        if key is None or key.key not in REWRITTEN:
            doc.append(key, item)
    for key in REWRITTEN:
        if key in want:
            doc[key] = want[key]
    out = tomlkit.dumps(doc)
    if tomllib.loads(out) != want:
        raise ValueError("cannot edit this layout; move these by hand: " + ", ".join(moved))
    return out, moved, left, False


def _backup(path: str) -> str:
    """A copy of the file beside it, under a name not taken yet."""
    n, bak = 1, path + ".bak"
    while os.path.exists(bak):
        n += 1
        bak = f"{path}.bak{n}"
    shutil.copy2(path, bak)
    return bak


def main():
    if len(sys.argv) > 1:
        path = sys.argv[1]
    else:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if root not in sys.path:
            sys.path.insert(0, root)
        from wxbot.core.config import local_config_path
        path = local_config_path()
    if not os.path.exists(path):
        sys.exit(f"{path}: not found")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        out, moved, left, kept = convert_text(text)
    except ValueError as e:  # not TOML (tomllib's error is one), or a layout it can't edit
        sys.exit(f"{path}: not converted: {e}")
    if moved:
        bak = _backup(path)
        tmp = path + ".converting"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(out)
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
        os.replace(tmp, path)
        print(f"{path}:")
        for m in moved:
            print("  " + m)
        if not kept:
            print("  (comments on these settings are only in the backup)")
        print(f"  the file as it was: {bak}")
    if left:
        print(f"{path}: move these by hand (the bot says where each one goes): {', '.join(left)}")
    if not moved and not left:
        print(f"{path}: nothing to convert")


if __name__ == "__main__":
    main()
