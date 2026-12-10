#!/usr/bin/env -S uv run
"""One-time conversion of a config file to the per-site tables (docs/architecture-refactor.md, step 4b):

  [links] xhs_images = false        ->  [links.xhs] images = false        (every site: mp, xhs, douyin, bili,
                                                                          weibo, zhihu, douban, toutiao, tencent)
  [channels] finder_enabled = false ->  [links.finder] enabled = false
  [channels] <anything else>        ->  [video] <the same>

  uv run scripts/convert_config_tables.py [config.local.toml]      (prints what moved; run it once)

Comments stay with their keys, and the rest of the file as it is; a file already converted is left alone.
scripts/setup.sh runs it on every install and update. The video model keys an older version moved out of
[channels] (provider, model, …) are not settings of [video]: they stay in [channels], and the bot names where
each one goes.
"""
import os
import sys

import tomlkit

SITES = ("mp", "xhs", "douyin", "bili", "weibo", "zhihu", "douban", "toutiao", "tencent")
# [channels] keys that went to [models.video] / [providers.ark] before (wxbot/core/config.py MOVED)
MODEL_KEYS = ("provider", "openrouter_model", "model", "thinking", "base_url")


def _table(doc):
    return tomlkit.table() if hasattr(doc, "as_string") else {}


def _item(tbl, k):
    """The key's value with its trailing comment (a tomlkit item), or the plain value of a dict."""
    return tbl.item(k) if hasattr(tbl, "item") else tbl[k]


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
                links[site][rest] = _item(links, k)
                del links[k]
                moved.append(f"links.{k} -> links.{site}.{rest}")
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
                doc["links"]["finder"]["enabled"] = _item(channels, k)
                moved.append("channels.finder_enabled -> links.finder.enabled")
            else:
                if "video" not in doc:
                    doc["video"] = _table(doc)
                doc["video"][k] = _item(channels, k)
                moved.append(f"channels.{k} -> video.{k}")
            del channels[k]
        if not left:  # nothing of it is left (an empty [channels] too): the old table goes
            del doc["channels"]
            if not moved:
                moved.append("channels (empty) removed")
    return moved, left


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                              "config.local.toml")
    if not os.path.exists(path):
        sys.exit(f"{path}: not found")
    with open(path, encoding="utf-8") as f:
        doc = tomlkit.parse(f.read())
    moved, left = convert(doc)
    if moved:
        tmp = path + ".converting"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(tomlkit.dumps(doc))
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
        os.replace(tmp, path)
        print(f"{path}:")
        for m in moved:
            print("  " + m)
    if left:
        print(f"{path}: move these by hand (the bot says where each one goes): {', '.join(left)}")
    if not moved and not left:
        print(f"{path}: nothing to convert")


if __name__ == "__main__":
    main()
