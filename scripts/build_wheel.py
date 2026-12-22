#!/usr/bin/env -S uv run
"""Build the wheel that release.yml publishes to PyPI: dist/wechat_reply-<version>-py3-none-any.whl

  uv run scripts/build_wheel.py [--version 99.0.0] [--out dist]      (--version: for trying out an update)

It is made from a copy of the project, with three things pyproject.toml does not say:
- the exact versions of uv.lock: `uv tool install` never sees that file, and would take whatever is newest;
- the packages that need a C compiler as the extra `full`: `uvx wechat-reply setup` then starts on a bare machine,
  and scripts/setup.sh installs `wechat-reply[full]` once it has put a compiler there;
- the `wechat-reply` command (in a checkout uv would warn on every sync that it is not installed).
"""
import argparse
import os
import re
import shutil
import subprocess
import tempfile

import tomlkit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NEEDS_COMPILER = {"pilk"}  # no ready-made wheels for macOS or Linux


def pinned() -> tuple[list[str], list[str]]:
    """Every package the bot needs at its version in uv.lock: (from wheels, built on the user's machine)."""
    out = subprocess.run(["uv", "export", "-q", "--frozen", "--no-dev", "--no-emit-project", "--no-hashes", "--no-header"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    reqs = [ln.strip() for ln in out.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    name = lambda r: re.split(r"[=; ]", r, maxsplit=1)[0]
    if odd := [r for r in reqs if "==" not in r]:
        raise SystemExit(f"not pinned by uv.lock: {odd}")
    if gone := NEEDS_COMPILER - {name(r) for r in reqs}:
        raise SystemExit(f"NEEDS_COMPILER names packages uv.lock does not have: {gone}")
    return [r for r in reqs if name(r) not in NEEDS_COMPILER], [r for r in reqs if name(r) in NEEDS_COMPILER]


def build(out_dir: str, version: str = "") -> None:
    files = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                           capture_output=True, text=True, check=True).stdout.split("\0")
    with tempfile.TemporaryDirectory() as tmp:
        for rel in files:  # never data/, secrets/ or config.local.toml: git ignores them
            if rel and os.path.isfile(os.path.join(ROOT, rel)):
                os.makedirs(os.path.dirname(os.path.join(tmp, rel)), exist_ok=True)
                shutil.copy2(os.path.join(ROOT, rel), os.path.join(tmp, rel))
        path = os.path.join(tmp, "pyproject.toml")
        with open(path, encoding="utf-8") as f:
            doc = tomlkit.parse(f.read())
        ready, compiled = pinned()
        project = doc["project"]
        project["dependencies"] = ready
        project["optional-dependencies"] = {"full": compiled}
        project["scripts"] = {"wechat-reply": "wechat_reply:main"}
        if version:
            project["version"] = version
            init = os.path.join(tmp, "wxbot", "__init__.py")
            with open(init, encoding="utf-8") as f:
                src = f.read()
            with open(init, "w", encoding="utf-8") as f:
                f.write(re.sub(r'(?m)^__version__ = ".*"', f'__version__ = "{version}"', src))
        with open(path, "w", encoding="utf-8") as f:
            f.write(tomlkit.dumps(doc))
        subprocess.run(["uv", "build", "--wheel", "--out-dir", os.path.abspath(out_dir), tmp], check=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", default="")
    ap.add_argument("--out", default=os.path.join(ROOT, "dist"))
    a = ap.parse_args()
    build(a.out, a.version)
