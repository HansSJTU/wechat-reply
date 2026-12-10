#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["tomlkit"]
# ///
"""One-time conversion of a config file to the per-site tables (docs/architecture-refactor.md, step 4b):

  [links] xhs_images = false        ->  [links.xhs] images = false        (every site: mp, xhs, douyin, bili,
                                                                          weibo, zhihu, douban, toutiao, tencent)
  [channels] finder_enabled = false ->  [links.finder] enabled = false
  [channels] <anything else>        ->  [video] <the same>

  uv run scripts/convert_config_tables.py [config.local.toml]      (prints what moved; run it once)

Comments and the rest of the file stay as they are. A file already converted is left alone.
"""
import os
import sys

import tomlkit

SITES = ("mp", "xhs", "douyin", "bili", "weibo", "zhihu", "douban", "toutiao", "tencent")


def convert(doc) -> list[str]:
    """Move the old keys of `doc` (a tomlkit document or a plain dict) in place; returns what moved."""
    moved = []
    links = doc.get("links")
    if links is not None:
        for k in list(links.keys()):
            site, _, rest = k.partition("_")
            if site in SITES and rest and not isinstance(links[k], dict):
                if site not in links:
                    links[site] = tomlkit.table() if hasattr(doc, "as_string") else {}
                links[site][rest] = links[k]
                del links[k]
                moved.append(f"links.{k} -> links.{site}.{rest}")
    channels = doc.get("channels")
    if channels is not None:
        if "video" not in doc:
            doc["video"] = tomlkit.table() if hasattr(doc, "as_string") else {}
        for k in list(channels.keys()):
            if k == "finder_enabled":
                if "links" not in doc:
                    doc["links"] = tomlkit.table() if hasattr(doc, "as_string") else {}
                if "finder" not in doc["links"]:
                    doc["links"]["finder"] = tomlkit.table() if hasattr(doc, "as_string") else {}
                doc["links"]["finder"]["enabled"] = channels[k]
                moved.append("channels.finder_enabled -> links.finder.enabled")
            else:
                doc["video"][k] = channels[k]
                moved.append(f"channels.{k} -> video.{k}")
        del doc["channels"]
    return moved


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                              "config.local.toml")
    if not os.path.exists(path):
        sys.exit(f"{path}: not found")
    with open(path, encoding="utf-8") as f:
        doc = tomlkit.parse(f.read())
    moved = convert(doc)
    if not moved:
        print(f"{path}: nothing to convert")
        return
    tmp = path + ".converting"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(tomlkit.dumps(doc))
    os.chmod(tmp, os.stat(path).st_mode & 0o777)
    os.replace(tmp, path)
    print(f"{path}:")
    for m in moved:
        print("  " + m)


if __name__ == "__main__":
    main()
