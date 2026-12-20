"""Offscreen browser page loader (macOS WKWebView `web_fetch.m` / Linux Chromium `web_chromium.py`).

Used by site readers whose web pages require browser-side JS cookie/request signing (such as Douyin's
`__ac_signature` + `a_bogus` on `/aweme/v1/web/aweme/detail/`). Runs strictly headless and ephemeral
(no window, no media autoplay, no access to user browser cookies) and restricts main-frame navigation to
explicit public HTTPS `allow_hosts`. Optional login cookies are delivered via `WEBFETCH_COOKIES` env on
macOS or via stdin (`--cookies-stdin`) on Linux so secrets never appear in process `argv`.
"""
import importlib.util
import json
import os
import sys
import threading
from urllib.parse import urlsplit

from ..core.log import log
from . import native_helper, net

_HELPER_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_fetch.m")
_CHROMIUM_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_chromium.py")
_FRAMEWORKS = ("Cocoa", "WebKit")
_build_lock = threading.Lock()
_chromium_ok = False
_concurrency = threading.Semaphore(2)


def ensure_helper() -> str:
    """Compile `wxbot/infra/web_fetch.m` into `data/bin/web-fetch` on demand (macOS only)."""
    return native_helper.ensure_helper(
        _HELPER_SRC,
        "web-fetch",
        frameworks=_FRAMEWORKS,
        lock=_build_lock,
        non_macos_error="WebKit 页面解析仅支持 macOS",
        missing_src_error="缺少 WebKit 解析器源码（wxbot/infra/web_fetch.m）",
        compile_error_prefix="编译 WebKit 解析器失败",
        warm=True,
    )


def ensure_chromium() -> str:
    """Verify the Linux Chromium fetch helper script and Playwright package are available."""
    global _chromium_ok
    if _chromium_ok and os.path.isfile(_CHROMIUM_HELPER):
        return _CHROMIUM_HELPER
    if not os.path.isfile(_CHROMIUM_HELPER):
        raise RuntimeError("缺少 Chromium 解析器脚本（wxbot/infra/web_chromium.py）")
    if importlib.util.find_spec("playwright") is None:
        raise RuntimeError("未安装 playwright，请运行 uv sync && uv run playwright install chromium")
    _chromium_ok = True
    return _CHROMIUM_HELPER


def _fetch_command() -> tuple[list[str], bool]:
    if sys.platform == "linux":
        return [sys.executable, ensure_chromium(), "fetch"], True
    return [ensure_helper()], False


def fetch_api_json(url: str, *, api_match: str, allow_hosts: tuple[str, ...], timeout: float = 15.0,
                   body_match: str = "", cookie_header: str = "", cookie_domain: str = "") -> dict:
    """Load `url` in an ephemeral offscreen WKWebView and return the helper's status payload for its API answer
    (`{status: 'ok', url, http_status, body}` or `{status: 'timeout' | 'error', ...}`). An HTTP 2xx answer whose
    body has `body_match` ends the load at once; any other one (a refusal the page may retry, another post's)
    is returned only if no better one follows within a few seconds."""
    args = ["--api-match", api_match, *(["--body-match", body_match] if body_match else [])]
    return _load(url, args, allow_hosts=allow_hosts, timeout=timeout, cookie_header=cookie_header,
                 cookie_domain=cookie_domain)


def fetch_render_data(url: str, *, allow_hosts: tuple[str, ...], timeout: float = 15.0,
                      cookie_header: str = "", cookie_domain: str = "") -> dict:
    """The same for the page's `<script id="RENDER_DATA">` (ByteDance's SSR pages), as soon as it is there:
    `{status: 'ok', href, render_data}`."""
    return _load(url, ["--render-data"], allow_hosts=allow_hosts, timeout=timeout, cookie_header=cookie_header,
                 cookie_domain=cookie_domain)


def _load(url: str, args: list[str], *, allow_hosts: tuple[str, ...], timeout: float, cookie_header: str,
          cookie_domain: str) -> dict:
    p = urlsplit((url or "").strip())
    if p.scheme != "https" or not net.host_in(p.hostname, allow_hosts):
        raise ValueError(f"disallowed WebKit fetch URL: {url[:80]}")
    if cookie_domain and not net.host_in(cookie_domain, allow_hosts):
        raise ValueError(f"disallowed cookie_domain: {cookie_domain}")
    net.public_host(url)
    cmd_prefix, browser_mode = _fetch_command()
    timeout_sec = max(3.0, min(120.0, float(timeout)))
    cmd = [
        *cmd_prefix,
        "--url", url,
        "--allow-hosts", ",".join(allow_hosts),
        *args,
        "--timeout", f"{timeout_sec:.1f}",
        "--watch-stdin",
    ]
    env = None
    stdin_data = None
    run_kw: dict = {
        "timeout": timeout_sec,
        "grace_seconds": 3.0,
        "concurrency": _concurrency,
    }
    if browser_mode:
        if cookie_header and cookie_domain:
            cmd.append("--cookies-stdin")
            stdin_data = json.dumps({"cookies": cookie_header, "domain": cookie_domain})
        run_kw["browser_mode"] = True
        run_kw["slot_kind"] = "worker"
        run_kw["stdin_data"] = stdin_data
    elif cookie_header and cookie_domain:
        cmd.extend(["--cookie-domain", cookie_domain])
        env = {**os.environ, "WEBFETCH_COOKIES": cookie_header}
    run_kw["env"] = env
    res = native_helper.run_helper(cmd, **run_kw)
    if res.busy:
        return {"status": "timeout", "detail": "busy"}
    if res.timed_out and not res.stdout.strip():
        return {"status": "timeout"}
    payload = native_helper.parse_json_output(
        res.stdout,
        res.returncode,
        default_detail=f"web-fetch exited (code={res.returncode})",
    )
    if payload.get("sandbox") is False:
        warn = payload.get("sandbox_warning") or "Chromium 沙箱已禁用（chromium_sandbox=False）"
        log(f"[webfetch] WARNING: {warn}")
    return payload
