#!/usr/bin/env python3
"""Checks of a native Linux install, run by .github/workflows/install-linux.yml on a throwaway machine.

  linux_install_check.py up            the three services run and stay up, and the panel sees the bot
  linux_install_check.py render        a card renders in sandboxed Chromium with a CJK font
  linux_install_check.py recover       systemd brings a killed bot back and the panel notices
  linux_install_check.py login SITE    open SITE's remote login in the panel and save what it shows (manual runs)

Standard library only: it runs with the system's python3, outside the package's environment.
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit

PANEL = "http://127.0.0.1:8766"
UNITS = ("agent-wechat", "wechat-monitor", "wechat-panel")
os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")  # CI has no login session to set it


def _api(path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        PANEL + path, data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _unit(name: str) -> dict:
    out = subprocess.run(["systemctl", "--user", "show", f"{name}.service", "-p", "ActiveState,SubState,NRestarts,MainPID"],
                         capture_output=True, text=True, check=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def _problems() -> list[str]:
    """What is not right yet; empty when everything runs."""
    bad = [f"{n}: {u}" for n in UNITS if (u := _unit(n))["SubState"] != "running"]
    try:
        cfg = _api("/api/agent/config")
    except (OSError, ValueError) as e:
        return bad + [f"panel: {type(e).__name__}: {e}"]
    want = {"platform": "linux", "transport": "agent-wechat", "error": "", "bot_running": True, "bot_synced": True}
    return bad + [f"panel config {k}={cfg.get(k)!r}, expected {v!r}" for k, v in want.items() if cfg.get(k) != v]


def _wait_ok(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while bad := _problems():
        if time.monotonic() > deadline:
            sys.exit("not up:\n  " + "\n  ".join(bad))
        time.sleep(1)


def up() -> None:
    _wait_ok(90)
    before = {n: _unit(n)["MainPID"] for n in UNITS}
    time.sleep(15)  # longer than RestartSec=10: a service that keeps dying shows a new pid or is down
    if bad := _problems():
        sys.exit("did not stay up:\n  " + "\n  ".join(bad))
    after = {n: _unit(n)["MainPID"] for n in UNITS}
    if after != before:
        sys.exit(f"restarted by itself: {before} -> {after}")
    print("up:", after)


def _python() -> str:
    """The Python of the installed package."""
    tools = subprocess.run(["uv", "tool", "dir"], capture_output=True, text=True, check=True).stdout.strip()
    return os.path.join(tools, "wechat-reply", "bin", "python")


def render() -> None:
    helper = subprocess.run([_python(), "-P", "-c", "from wxbot.infra import webrender as w; print(w._CHROMIUM_HELPER)"],
                            capture_output=True, text=True, check=True).stdout.strip()
    with tempfile.TemporaryDirectory() as d:
        src, dst = os.path.join(d, "card.html"), os.path.join(d, "card.png")
        with open(src, "w", encoding="utf-8") as f:
            f.write('<!doctype html><meta charset="utf-8"><div id="report-root" style="padding:20px;font-family:'
                    "'Noto Sans CJK SC'\">今日运势：宜部署</div>")
        r = subprocess.run([_python(), helper, "render", "--input", src, "--output", dst],
                           capture_output=True, text=True, timeout=90)
        print(r.stdout.strip(), r.stderr.strip())
        out = json.loads(r.stdout.strip().splitlines()[-1])
        if r.returncode or out.get("status") != "ok" or out.get("sandbox") is not True or not os.path.getsize(dst):
            sys.exit(f"render failed (exit {r.returncode}): the card must render with the sandbox on")


def recover() -> None:
    old = _unit("wechat-monitor")["MainPID"]
    subprocess.run(["systemctl", "--user", "kill", "-s", "KILL", "wechat-monitor.service"], check=True)
    deadline = time.monotonic() + 20
    while _api("/api/agent/config").get("bot_running"):
        if time.monotonic() > deadline:
            sys.exit("the panel still shows the killed bot as running")
        time.sleep(0.2)
    _wait_ok(90)
    print(f"recovered: {old} -> {_unit('wechat-monitor')['MainPID']}")


def login(site: str) -> None:
    start = _api("/api/agent/source/qr/start", {"source": site})
    print({k: v for k, v in start.items() if k != "token"})
    ref = {"source": site, "token": start["token"]}
    seq, url, image, quiet_since = 0, "", "", time.monotonic()
    deadline = time.monotonic() + 45
    try:
        while time.monotonic() < deadline:
            f = _api("/api/agent/source/qr/frame", {**ref, "after": seq})
            if f["state"] != "waiting":
                sys.exit(f"{site}: login ended early: {f['state']} {f.get('detail')}")
            if f["changed"]:
                seq, url, image, quiet_since = f["seq"], f["url"], f["image"], time.monotonic()
            elif url.startswith("http") and time.monotonic() - quiet_since > 8:
                break  # the page has settled
    finally:
        _api("/api/agent/source/qr/cancel", ref)
    if not url.startswith("http"):
        sys.exit(f"{site}: the login page never loaded (last address: {url or 'none'})")
    out = f"login-{site}.jpg"
    with open(out, "wb") as fh:
        fh.write(base64.b64decode(image.split(",", 1)[1]))
    print(f"{site}: {seq} frame(s), now at {urlsplit(url).hostname}{urlsplit(url).path}, saved {out}")


if __name__ == "__main__":
    {"up": up, "render": render, "recover": recover, "login": login}[sys.argv[1]](*sys.argv[2:])
