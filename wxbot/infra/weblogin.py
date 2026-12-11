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
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from ..core import paths
from . import net

DEFAULT_TIMEOUT = 300
_TOKEN_RE = re.compile(r"^[0-9A-Za-z_-]{8,128}$")
_HELPER_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_login.m")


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
    if sys.platform != "darwin":
        raise RuntimeError("弹窗扫码登录仅支持 macOS")
    if not os.path.isfile(_HELPER_SRC):
        raise RuntimeError("缺少登录窗口源码（wxbot/infra/web_login.m）")
    with _build_lock:
        dst = os.path.join(paths.DATA, "bin", "web-login")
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
                [clang, "-O2", "-fobjc-arc", "-framework", "Cocoa", "-framework", "WebKit",
                 "-o", tmp, _HELPER_SRC],
                check=False, capture_output=True, text=True, timeout=60,
            )
            if res.returncode != 0:
                err = (res.stderr or res.stdout or f"exit {res.returncode}").strip().splitlines()[-1]
                raise RuntimeError(f"编译登录窗口失败：{err[:160]}")
            os.chmod(tmp, 0o700)
            os.replace(tmp, dst)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        return dst


def _parse_output(raw: str, returncode: int, name: str) -> dict:
    """Parse the final JSON status line emitted by `web-login`."""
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
    if returncode == 0:
        return {"status": "canceled"}
    return {"status": "error", "detail": f"{name}登录窗口异常退出 (code={returncode})"}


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


def _watch(sess: _Session) -> None:
    raw, rc = "", -1
    try:
        if sess.proc.stdout is not None:
            raw = sess.proc.stdout.read() or ""
        rc = sess.proc.wait(timeout=5)
    except Exception as e:
        if not raw:
            raw = json.dumps({"status": "error", "detail": f"{type(e).__name__}: {e}"})
        _terminate(sess.proc)
        rc = sess.proc.returncode if sess.proc.returncode is not None else -1
    finally:
        for stream in (sess.proc.stdin, sess.proc.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
    parsed = _parse_output(raw, rc, sess.site)
    with _lock:
        sess.result = parsed
        sess.done = True


def cancel_all() -> None:
    """Close any open login window across all sites."""
    global _active
    with _lock:
        sess, _active = _active, None
    if sess is not None:
        _terminate(sess.proc)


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
            _terminate(prev.proc)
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
            _terminate(to_stop)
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
            _terminate(to_stop)
