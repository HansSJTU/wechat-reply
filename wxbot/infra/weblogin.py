"""Shared native macOS WKWebView login window (`wxbot/infra/web_login.m` -> `data/bin/web-login`).

One compiled helper serves every window-login source (知乎, 微博, …), and at most one login window
stays open at a time across the process. Opening a new window closes any previous one, and open
windows are closed automatically on logout or process exit.
"""
import atexit
import contextlib
import json
import os
import re
import secrets
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import native_helper, net

DEFAULT_TIMEOUT = 300
_TOKEN_RE = re.compile(r"^[0-9A-Za-z_-]{8,128}$")
_HELPER_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_login.m")
_FRAMEWORKS = ("Cocoa", "WebKit")


@dataclass
class _Session:
    site: str
    token: str
    proc: subprocess.Popen
    started_at: float
    timeout: float
    done: bool = False
    result: dict | None = None


_build_lock = threading.Lock()
_lock = threading.Lock()
_active: _Session | None = None


def ensure_helper() -> str:
    """Compile `wxbot/infra/web_login.m` into `data/bin/web-login` on demand (macOS only)."""
    return native_helper.ensure_helper(
        _HELPER_SRC,
        "web-login",
        frameworks=_FRAMEWORKS,
        flags=("-O2", "-fobjc-arc"),
        lock=_build_lock,
        non_macos_error="弹窗扫码登录仅支持 macOS",
        missing_src_error="缺少登录窗口源码（wxbot/infra/web_login.m）",
        compile_error_prefix="编译登录窗口失败",
        warm=False,
    )


def _watch(sess: _Session) -> None:
    raw, rc = "", -1
    try:
        if sess.proc.stdout is not None:
            raw = sess.proc.stdout.read() or ""
        rc = sess.proc.wait(timeout=5)
    except Exception as e:
        if not raw:
            raw = json.dumps({"status": "error", "detail": f"{type(e).__name__}: {e}"})
        native_helper.terminate_process(sess.proc)
        rc = sess.proc.returncode if sess.proc.returncode is not None else -1
    finally:
        for stream in (sess.proc.stdin, sess.proc.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
    parsed = native_helper.parse_json_output(
        raw,
        rc,
        default_detail=f"{sess.site}登录窗口异常退出 (code={rc})",
        zero_exit_status="canceled",
    )
    with _lock:
        sess.result = parsed
        sess.done = True


def cancel_all() -> None:
    """Close any open login window across all sites."""
    global _active
    with _lock:
        sess, _active = _active, None
    if sess is not None:
        native_helper.terminate_process(sess.proc)


atexit.register(cancel_all)


@dataclass(frozen=True)
class WindowLogin:
    """One site's macOS WKWebView login session manager (`start`, `poll`, `cancel`)."""
    name: str
    url: str
    domain: str
    cookies: tuple[str, ...]
    required: tuple[str, ...]
    save: Callable[[str], None]
    fallback_hint: str = ""

    def _err(self, msg: str) -> str:
        return msg + self.fallback_hint

    def start(self, timeout: float = DEFAULT_TIMEOUT) -> dict:
        """Open the site's login window (closing any other open login window first)."""
        try:
            bin_path = ensure_helper()
        except RuntimeError as e:
            raise RuntimeError(self._err(str(e))) from None
        cancel_all()

        timeout_sec = max(10, min(1800, int(timeout)))
        token = secrets.token_urlsafe(18)
        cmd = [
            bin_path,
            "--url", self.url,
            "--title", f"{self.name}扫码登录",
            "--domain", self.domain,
            "--cookies", ",".join(self.cookies),
            "--require", ",".join(self.required),
            "--timeout", str(timeout_sec),
            "--watch-stdin",
        ]
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace",
            )
        except OSError as e:
            raise RuntimeError(self._err(f"无法打开{self.name}登录窗口：{e}")) from None

        sess = _Session(site=self.name, token=token, proc=proc,
                        started_at=time.monotonic(), timeout=float(timeout_sec))
        global _active
        with _lock:
            prev, _active = _active, sess
        if prev is not None:
            native_helper.terminate_process(prev.proc)
        threading.Thread(target=_watch, args=(sess,), name="web-login-watch", daemon=True).start()
        return {
            "token": token,
            "mode": "window",
            "detail": f"已在桌面打开「{self.name}扫码登录」窗口，请用手机{self.name} App 扫码（若提示安全验证可在窗口内直接完成）",
        }

    def poll(self, token: str) -> dict:
        """Poll login window state (`waiting`, `canceled`, `expired`, `error`, or `ok`)."""
        tok = (token or "").strip()
        if not _TOKEN_RE.fullmatch(tok):
            raise ValueError("无效的登录会话标识")

        global _active
        to_stop: subprocess.Popen | None = None
        result: dict | None = None
        with _lock:
            sess = _active if (_active and _active.token == tok and _active.site == self.name) else None
            if sess is None:
                return {"state": "expired", "detail": "登录会话已结束，请重新打开"}
            if not sess.done:
                if time.monotonic() - sess.started_at > sess.timeout + 5.0:
                    _active = None
                    to_stop = sess.proc
                else:
                    return {"state": "waiting", "detail": f"请在弹出的「{self.name}扫码登录」窗口中用手机{self.name} App 扫码"}
            else:
                _active = None
                result = sess.result or {}

        if to_stop is not None:
            native_helper.terminate_process(to_stop)
            return {"state": "expired", "detail": "登录窗口已超时，请重新打开"}

        status = str((result or {}).get("status") or "")
        if status == "ok":
            raw = result.get("cookies") if isinstance(result.get("cookies"), dict) else {}
            cookies = {k: v for k in self.cookies if (v := net.clean_cookie_value(raw.get(k)))}
            missing = [k for k in self.required if not cookies.get(k)]
            if missing:
                return {"state": "error",
                        "detail": self._err(f"{self.name}登录成功但未捕获到 {' / '.join(missing)} Cookie")}
            self.save(net.format_cookies(cookies, self.cookies))
            return {"state": "ok", "detail": "登录成功"}
        if status == "canceled":
            return {"state": "canceled", "detail": f"已关闭{self.name}登录窗口"}
        if status == "expired":
            return {"state": "expired", "detail": "登录窗口已超时，请重新打开"}
        detail = str((result or {}).get("detail") or f"{self.name}登录窗口异常关闭")
        return {"state": "error", "detail": self._err(detail)}

    def cancel(self, token: str = "") -> None:
        """Close this site's active login window (`token`, or any active window of this site when empty)."""
        tok = (token or "").strip()
        global _active
        to_stop: subprocess.Popen | None = None
        with _lock:
            if _active and _active.site == self.name and (not tok or _active.token == tok):
                to_stop, _active = _active.proc, None
        if to_stop is not None:
            native_helper.terminate_process(to_stop)
