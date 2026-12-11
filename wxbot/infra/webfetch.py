"""Offscreen macOS WKWebView page loader (a page's JSON API answer, or the data it was rendered with:
`wxbot/infra/web_fetch.m` -> `data/bin/web-fetch`).

Used by site readers whose web pages require browser-side JS cookie/request signing (such as Douyin's
`__ac_signature` + `a_bogus` on `/aweme/v1/web/aweme/detail/`). Runs strictly headless with an ephemeral
`nonPersistentDataStore` (no Dock icon, no window, no media autoplay, no access to user browser cookies)
and restricts main-frame navigation to explicit public HTTPS `allow_hosts`. Optional login cookies are
delivered via environment variable (`WEBFETCH_COOKIES`) so secrets never appear in process `argv`.
"""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
from urllib.parse import urlsplit

from ..core import paths
from . import net

_HELPER_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_fetch.m")
_build_lock = threading.Lock()
_concurrency = threading.Semaphore(2)


def ensure_helper() -> str:
    """Compile `wxbot/infra/web_fetch.m` into `data/bin/web-fetch` on demand (macOS only)."""
    if sys.platform != "darwin":
        raise RuntimeError("WebKit 页面解析仅支持 macOS")
    if not os.path.isfile(_HELPER_SRC):
        raise RuntimeError("缺少 WebKit 解析器源码（wxbot/infra/web_fetch.m）")
    with _build_lock:
        dst = os.path.join(paths.DATA, "bin", "web-fetch")
        with contextlib.suppress(OSError):
            if (os.path.isfile(dst) and os.access(dst, os.X_OK)
                    and os.path.getmtime(dst) >= os.path.getmtime(_HELPER_SRC)):
                return dst
        clang = shutil.which("clang")
        if not clang:
            raise RuntimeError("未找到 clang，请先安装 Xcode Command Line Tools")
        os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
        tmp = f"{dst}.{os.getpid()}.tmp"
        try:
            res = subprocess.run(
                [clang, "-O2", "-fobjc-arc", "-Wall", "-Wextra",
                 "-framework", "Cocoa", "-framework", "WebKit", "-o", tmp, _HELPER_SRC],
                check=False, capture_output=True, text=True, timeout=60,
            )
            if res.returncode != 0:
                err = (res.stderr or res.stdout or f"exit {res.returncode}").strip().splitlines()[-1]
                raise RuntimeError(f"编译 WebKit 解析器失败：{err[:160]}")
            os.chmod(tmp, 0o700)
            os.replace(tmp, dst)
            # Warm macOS XProtect / AMFI binary scan once upfront so it never eats into the first fetch timeout
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run([dst], capture_output=True, timeout=30)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        return dst


def _terminate(proc: subprocess.Popen) -> None:
    if proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()
    with contextlib.suppress(OSError):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)


def _parse_output(raw: str, returncode: int) -> dict:
    for line in reversed((raw or "").splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("status"), str):
            return obj
    return {"status": "error", "detail": f"web-fetch exited (code={returncode})"}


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
    bin_path = ensure_helper()
    timeout_sec = max(3.0, min(120.0, float(timeout)))
    if not _concurrency.acquire(timeout=timeout_sec):
        return {"status": "timeout", "detail": "busy"}
    proc: subprocess.Popen | None = None
    try:
        cmd = [
            bin_path,
            "--url", url,
            "--allow-hosts", ",".join(allow_hosts),
            *args,
            "--timeout", f"{timeout_sec:.1f}",
            "--watch-stdin",
        ]
        env = None
        if cookie_header and cookie_domain:
            cmd.extend(["--cookie-domain", cookie_domain])
            env = {**os.environ, "WEBFETCH_COOKIES": cookie_header}
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", env=env,
        )
        timed_out = False

        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            _terminate(proc)

        timer = threading.Timer(timeout_sec + 3.0, _kill_on_timeout)
        timer.daemon = True
        timer.start()
        try:
            raw = (proc.stdout.read() if proc.stdout is not None else "") or ""
            rc = proc.wait(timeout=2.0)
        except subprocess.SubprocessError:
            _terminate(proc)
            rc = proc.returncode if proc.returncode is not None else -1
        finally:
            timer.cancel()
        if timed_out and not raw.strip():
            return {"status": "timeout"}
        return _parse_output(raw, rc)
    finally:
        if proc is not None:
            _terminate(proc)
            if proc.stdout is not None:
                proc.stdout.close()
        _concurrency.release()
