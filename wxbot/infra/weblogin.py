"""Shared browser login session manager (macOS native WKWebView `web_login.m` / Linux remote Chromium `web_chromium.py`).

One helper serves every window/remote-login source (知乎, 微博, 抖音, …), and at most one login session
stays active at a time across the process. Opening a new session closes any previous one, and open
sessions are closed automatically on logout or process exit.

- On macOS (`darwin`): compiles `wxbot/infra/web_login.m` into `data/bin/web-login` on demand and opens
  a local WKWebView window (`mode: "window"`).
- On Linux (`linux`): launches `wxbot/infra/web_chromium.py login` under a cross-process `flock` slot
  and streams CDP JPEG frames + accepts sanitized mouse/wheel/keyboard input over NDJSON (`mode: "remote"`).
"""
from __future__ import annotations

import atexit
import contextlib
import importlib.util
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from ..core.log import log
from . import native_helper, net

DEFAULT_TIMEOUT = 300
_DEFAULT_REMOTE_WIDTH = 920
_DEFAULT_REMOTE_HEIGHT = 680
_MAX_INPUT_EVENTS = 32
_TOKEN_RE = re.compile(r"^[0-9A-Za-z_-]{8,128}$")
_HELPER_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_login.m")
_CHROMIUM_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_chromium.py")
_FRAMEWORKS = ("Cocoa", "WebKit")

_ALLOWED_LOGIN_KEYS: frozenset[str] = frozenset({
    "Backspace",
    "Delete",
    "Enter",
    "Escape",
    "Tab",
    "ArrowLeft",
    "ArrowRight",
    "ArrowUp",
    "ArrowDown",
})

_build_lock = threading.Lock()
_chromium_lock = threading.Lock()
_chromium_ok = False
_lock = threading.Lock()


@dataclass
class _Session:
    site: str
    token: str
    proc: subprocess.Popen
    started_at: float
    timeout: float
    mode: str = "window"
    run_token: str = ""
    slot: native_helper.BrowserSlot | None = None
    width: int = _DEFAULT_REMOTE_WIDTH
    height: int = _DEFAULT_REMOTE_HEIGHT
    frame_seq: int = 0
    frame_mime: str = ""
    frame_data: str = ""
    frame_url: str = ""
    done: bool = False
    saving: bool = False
    saved: bool = False
    save_error: str = ""
    cancel_requested: bool = False
    result: dict | None = None
    cond: threading.Condition = field(default_factory=lambda: threading.Condition(_lock))
    stdin_lock: threading.Lock = field(default_factory=threading.Lock)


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


def ensure_chromium() -> str:
    """Verify the Linux Chromium login helper script and Playwright package are available."""
    global _chromium_ok
    with _chromium_lock:
        if _chromium_ok and os.path.isfile(_CHROMIUM_HELPER):
            return _CHROMIUM_HELPER
        if not os.path.isfile(_CHROMIUM_HELPER):
            raise RuntimeError("缺少远程登录辅助脚本（wxbot/infra/web_chromium.py）")
        if importlib.util.find_spec("playwright") is None:
            raise RuntimeError("未安装 playwright，请运行 uv sync && uv run playwright install chromium")
        _chromium_ok = True
        return _CHROMIUM_HELPER


def mode_for_platform(site: str = "") -> str:
    """Return login mode for the current OS: `'window'` on macOS, `'remote'` on Linux, else `''`.

    On Linux, honors optional `WXBOT_REMOTE_LOGIN_SITES` env override (comma-separated site IDs,
    `all`/`*`, or `none`/`off`/empty to disable; unset defaults to all supported sites enabled).
    """
    if sys.platform == "darwin":
        return "window"
    if sys.platform == "linux":
        if not os.path.isfile(_CHROMIUM_HELPER):
            return ""
        raw = os.environ.get("WXBOT_REMOTE_LOGIN_SITES")
        if raw is not None:
            s = raw.strip().lower()
            if s in ("", "none", "off", "0", "false"):
                return ""
            if s not in ("*", "all"):
                allowed = {part.strip().lower() for part in s.split(",") if part.strip()}
                if not allowed:
                    return ""
                if site and site.strip().lower() not in allowed:
                    return ""
        return "remote"
    return ""


def _is_finite_number(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _sanitize_input_event(ev, width: int, height: int) -> dict:
    """Strictly validate and clamp one remote-login input event; raises `ValueError` on invalid input."""
    if not isinstance(ev, dict):
        raise ValueError("远程交互事件格式无效")
    ev_type = ev.get("type")
    if ev_type in ("mousedown", "mousemove", "mouseup"):
        x, y = ev.get("x"), ev.get("y")
        if not (_is_finite_number(x) and _is_finite_number(y)):
            raise ValueError("鼠标坐标必须是有限数字")
        cx = max(0.0, min(float(width), float(x)))
        cy = max(0.0, min(float(height), float(y)))
        if ev_type == "mousemove":
            if "button" in ev and ev["button"] not in ("left", "right"):
                raise ValueError("无效的鼠标按键")
            return {"type": "mousemove", "x": cx, "y": cy}
        button = ev.get("button", "left")
        if button not in ("left", "right"):
            raise ValueError("无效的鼠标按键")
        return {"type": ev_type, "x": cx, "y": cy, "button": button}

    if ev_type == "wheel":
        dx = ev.get("dx", 0.0)
        dy = ev.get("dy", 0.0)
        if not (_is_finite_number(dx) and _is_finite_number(dy)):
            raise ValueError("滚轮偏移必须是有限数字")
        return {
            "type": "wheel",
            "dx": max(-2000.0, min(2000.0, float(dx))),
            "dy": max(-2000.0, min(2000.0, float(dy))),
        }

    if ev_type == "type":
        text = ev.get("text")
        if not isinstance(text, str) or len(text) > 128:
            raise ValueError("输入文本无效或超过 128 字符")
        cleaned = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
        if not cleaned:
            raise ValueError("输入文本为空")
        return {"type": "type", "text": cleaned}

    if ev_type == "key":
        key = ev.get("key")
        if not isinstance(key, str) or key not in _ALLOWED_LOGIN_KEYS:
            raise ValueError(f"不支持的按键：{key!r}")
        return {"type": "key", "key": key}

    if ev_type in ("reload", "home"):
        return {"type": ev_type}

    raise ValueError(f"不支持的远程交互事件：{ev_type!r}")


def _stop_session(sess: _Session, *, mark_canceled: bool = False) -> None:
    """Mark a session canceled (optional), wake waiters, terminate its helper, and release any slot."""
    with _lock:
        if mark_canceled:
            sess.cancel_requested = True
            if not sess.done:
                sess.result = {"status": "canceled"}
                sess.done = True
        sess.cond.notify_all()
    # Terminate helper FIRST to unblock any wedged `send_input` write before touching `stdin_lock`.
    if sess.mode == "remote":
        native_helper.terminate_browser(sess.proc, sess.run_token, close_stdin=False)
    else:
        native_helper.terminate_process(sess.proc, close_stdin=False)
    if sess.stdin_lock.acquire(timeout=0.2):
        try:
            if sess.proc.stdin is not None:
                with contextlib.suppress(OSError):
                    sess.proc.stdin.close()
        finally:
            sess.stdin_lock.release()
    slot = None
    with _lock:
        if sess.saving:
            save_deadline = time.monotonic() + 5.0
            while sess.saving:
                rem = save_deadline - time.monotonic()
                if rem <= 0.0:
                    break
                sess.cond.wait(timeout=rem)
        slot, sess.slot = sess.slot, None
        sess.cond.notify_all()
    if slot is not None:
        slot.release()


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
        if not sess.done:
            sess.result = parsed
            sess.done = True
        sess.cond.notify_all()


def _handle_remote_done(sess: _Session, owner: WindowLogin, obj: dict) -> None:
    status = str(obj.get("status") or "")
    cookie_str: str | None = None
    with _lock:
        if sess.done:
            return
        if sess.cancel_requested:
            sess.result = {"status": "canceled"}
            sess.done = True
            sess.cond.notify_all()
            return
        if status == "ok":
            raw = obj.get("cookies") if isinstance(obj.get("cookies"), dict) else {}
            cookies = {k: v for k in owner.cookies if (v := net.clean_cookie_value(raw.get(k)))}
            missing = [k for k in owner.required if not cookies.get(k)]
            if missing:
                err = owner._err(f"{owner.name}登录成功但未捕获到 {' / '.join(missing)} Cookie")
                sess.save_error = err
                sess.result = {"status": "error", "detail": err}
                sess.done = True
                sess.cond.notify_all()
                return
            cookie_str = net.format_cookies(cookies, owner.cookies)
            sess.saving = True
        elif status in ("canceled", "expired"):
            sess.result = {"status": status, **({"detail": str(obj["detail"])} if obj.get("detail") else {})}
            sess.done = True
            sess.cond.notify_all()
            return
        else:
            detail = str(obj.get("detail") or f"{owner.name}远程登录异常关闭")
            sess.result = {"status": "error", "detail": detail}
            sess.done = True
            sess.cond.notify_all()
            return

    # Run `owner.save(...)` (tomlkit + fsync) outside global `_lock` so wait_frame/poll never stall.
    save_exc: Exception | None = None
    try:
        owner.save(cookie_str)
    except Exception as e:
        save_exc = e

    with _lock:
        sess.saving = False
        if sess.cancel_requested:
            if not sess.done:
                sess.result = {"status": "canceled"}
                sess.done = True
        elif not sess.done:
            if save_exc is not None:
                err = owner._err(str(save_exc) or f"保存{owner.name}登录状态失败")
                sess.save_error = err
                sess.result = {"status": "error", "detail": err}
            else:
                sess.saved = True
                sess.result = {"status": "ok"}
            sess.done = True
        sess.cond.notify_all()


def _watch_remote(sess: _Session, owner: WindowLogin) -> None:
    rc = -1
    got_done = False
    try:
        stdout = sess.proc.stdout
        if stdout is not None:
            while True:
                line = stdout.readline()
                if not line:
                    break
                s = line.strip()
                if not s.startswith("{"):
                    continue
                try:
                    obj = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                ev_type = obj.get("type")
                if ev_type == "ready":
                    if obj.get("sandbox") is False:
                        warn = obj.get("sandbox_warning") or "Chromium 沙箱已禁用（chromium_sandbox=False）"
                        log(f"[weblogin] WARNING: {warn}")
                    w = obj.get("width")
                    h = obj.get("height")
                    with _lock:
                        if isinstance(w, int) and not isinstance(w, bool) and 320 <= w <= 1920:
                            sess.width = w
                        if isinstance(h, int) and not isinstance(h, bool) and 320 <= h <= 1200:
                            sess.height = h
                        sess.cond.notify_all()
                elif ev_type == "frame":
                    seq = obj.get("seq")
                    data = obj.get("data")
                    mime = obj.get("mime") or "image/jpeg"
                    url = obj.get("url") or ""
                    if not isinstance(data, str) or not data:
                        continue
                    if mime not in ("image/jpeg", "image/png", "image/webp"):
                        continue
                    with _lock:
                        next_seq = (
                            seq
                            if (isinstance(seq, int) and not isinstance(seq, bool) and seq > sess.frame_seq)
                            else (sess.frame_seq + 1)
                        )
                        sess.frame_seq = next_seq
                        sess.frame_mime = mime
                        sess.frame_data = data
                        sess.frame_url = str(url)
                        sess.cond.notify_all()
                elif ev_type == "done" or (ev_type is None and isinstance(obj.get("status"), str)):
                    got_done = True
                    _handle_remote_done(sess, owner, obj)
                    break
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            rc = sess.proc.wait(timeout=5)
    except Exception as e:
        if not got_done:
            with _lock:
                if not sess.done:
                    sess.result = {"status": "error", "detail": f"{type(e).__name__}: {e}"}
                    sess.done = True
                    sess.cond.notify_all()
    finally:
        if sess.proc.stdout is not None:
            with contextlib.suppress(OSError):
                sess.proc.stdout.close()
        native_helper.terminate_browser(sess.proc, sess.run_token, close_stdin=False)
        if sess.stdin_lock.acquire(timeout=0.2):
            try:
                if sess.proc.stdin is not None:
                    with contextlib.suppress(OSError):
                        sess.proc.stdin.close()
            finally:
                sess.stdin_lock.release()
        if rc == -1 and sess.proc.returncode is not None:
            rc = sess.proc.returncode
        slot = None
        with _lock:
            if not sess.done:
                if sess.cancel_requested or rc == 0:
                    sess.result = {"status": "canceled"}
                else:
                    sess.result = {"status": "error", "detail": f"{sess.site}远程登录异常退出 (code={rc})"}
                sess.done = True
            slot, sess.slot = sess.slot, None
            sess.cond.notify_all()
        if slot is not None:
            slot.release()


def cancel_all() -> None:
    """Close any open login window or remote login session across all sites."""
    global _active
    with _lock:
        sess, _active = _active, None
        if sess is not None:
            sess.cancel_requested = True
            if not sess.done:
                sess.result = {"status": "canceled"}
                sess.done = True
            sess.cond.notify_all()
    if sess is not None:
        _stop_session(sess, mark_canceled=True)


atexit.register(cancel_all)


@dataclass(frozen=True)
class WindowLogin:
    """One site's login session manager (`start`, `poll`, `cancel`, plus Linux remote `wait_frame`/`send_input`)."""
    name: str
    url: str
    domain: str
    cookies: tuple[str, ...]
    required: tuple[str, ...]
    save: Callable[[str], None]
    fallback_hint: str = ""
    site_id: str = ""

    def _err(self, msg: str) -> str:
        return msg + self.fallback_hint

    def _site_key(self) -> str:
        if self.site_id:
            return self.site_id.strip().lower()
        d = self.domain.strip().lower().strip(".")
        return d.split(".")[0] if d else self.name.strip().lower()

    def _done_state(self, result: dict | None, *, saved: bool = False, save_error: str = "") -> tuple[str, str]:
        status = str((result or {}).get("status") or "")
        if status == "ok" and saved:
            return "ok", "登录成功"
        if status == "canceled":
            return "canceled", f"已关闭{self.name}登录窗口"
        if status == "expired":
            return "expired", "登录窗口已超时，请重新打开"
        if save_error:
            return "error", save_error
        detail = str((result or {}).get("detail") or f"{self.name}登录窗口异常关闭")
        return "error", self._err(detail)

    def _start_remote(self, timeout_sec: int) -> dict:
        try:
            helper_path = ensure_chromium()
        except RuntimeError as e:
            raise RuntimeError(self._err(str(e))) from None
        if mode_for_platform(self._site_key()) != "remote":
            raise RuntimeError(self._err(f"{self.name}远程登录已禁用"))
        cancel_all()

        slot = native_helper.acquire_browser_slot(kind="login", timeout=0.5)
        if slot is None:
            raise RuntimeError(self._err("已有正在进行的远程登录会话，请稍候或关闭后再试"))

        token = secrets.token_urlsafe(18)
        cmd = [
            sys.executable,
            helper_path,
            "login",
            "--url", self.url,
            "--title", f"{self.name}扫码登录",
            "--domain", self.domain,
            "--cookies", ",".join(self.cookies),
            "--require", ",".join(self.required),
            "--timeout", str(timeout_sec),
            "--width", str(_DEFAULT_REMOTE_WIDTH),
            "--height", str(_DEFAULT_REMOTE_HEIGHT),
            "--watch-stdin",
        ]
        try:
            proc, run_token = native_helper.start_browser_process(cmd)
        except OSError as e:
            slot.release()
            raise RuntimeError(self._err(f"无法启动{self.name}远程登录：{e}")) from None

        sess = _Session(
            site=self.name,
            token=token,
            proc=proc,
            started_at=time.monotonic(),
            timeout=float(timeout_sec),
            mode="remote",
            run_token=run_token,
            slot=slot,
            width=_DEFAULT_REMOTE_WIDTH,
            height=_DEFAULT_REMOTE_HEIGHT,
        )
        global _active
        with _lock:
            prev, _active = _active, sess
        if prev is not None:
            _stop_session(prev, mark_canceled=True)
        threading.Thread(target=_watch_remote, args=(sess, self), name="web-login-remote", daemon=True).start()
        return {
            "token": token,
            "mode": "remote",
            "width": _DEFAULT_REMOTE_WIDTH,
            "height": _DEFAULT_REMOTE_HEIGHT,
            "detail": f"已在面板打开「{self.name}远程登录」窗口，请扫码或按提示完成验证",
        }

    def start(self, timeout: float = DEFAULT_TIMEOUT) -> dict:
        """Open the site's login window (macOS) or remote browser session (Linux), closing any previous one."""
        timeout_sec = max(10, min(1800, int(timeout)))
        if sys.platform == "linux":
            return self._start_remote(timeout_sec)

        try:
            bin_path = ensure_helper()
        except RuntimeError as e:
            raise RuntimeError(self._err(str(e))) from None
        cancel_all()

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
                        started_at=time.monotonic(), timeout=float(timeout_sec), mode="window")
        global _active
        with _lock:
            prev, _active = _active, sess
        if prev is not None:
            _stop_session(prev, mark_canceled=True)
        threading.Thread(target=_watch, args=(sess,), name="web-login-watch", daemon=True).start()
        return {
            "token": token,
            "mode": "window",
            "detail": f"已在桌面打开「{self.name}扫码登录」窗口，请用手机{self.name} App 扫码（若提示安全验证可在窗口内直接完成）",
        }

    def wait_frame(self, token: str, after: int = 0, timeout: float = 1.5) -> dict:
        """Wait up to `timeout` seconds for a newer screencast frame (`seq > after`) or session completion."""
        tok = (token or "").strip()
        if not _TOKEN_RE.fullmatch(tok):
            raise ValueError("无效的登录会话标识")
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError("无效的帧序号")

        expired_out = {
            "state": "expired",
            "changed": False,
            "seq": 0,
            "width": _DEFAULT_REMOTE_WIDTH,
            "height": _DEFAULT_REMOTE_HEIGHT,
            "url": "",
            "image": "",
            "detail": "登录会话已结束，请重新打开",
        }

        global _active
        wait_sec = max(0.0, float(timeout))
        deadline = time.monotonic() + wait_sec
        timed_out_sess: _Session | None = None

        with _lock:
            sess = _active if (_active and _active.token == tok and _active.site == self.name) else None
            if sess is None or sess.mode != "remote":
                return expired_out
            while True:
                if sess.done:
                    state, detail = self._done_state(sess.result, saved=sess.saved, save_error=sess.save_error)
                    return {
                        "state": state,
                        "changed": False,
                        "seq": sess.frame_seq,
                        "width": sess.width,
                        "height": sess.height,
                        "url": sess.frame_url,
                        "image": "",
                        "detail": detail,
                    }
                if time.monotonic() - sess.started_at > sess.timeout + 5.0:
                    if _active is sess:
                        _active = None
                    sess.cancel_requested = True
                    sess.result = {"status": "expired"}
                    sess.done = True
                    sess.cond.notify_all()
                    timed_out_sess = sess
                    break
                if sess.frame_seq > after and sess.frame_data:
                    return {
                        "state": "waiting",
                        "changed": True,
                        "seq": sess.frame_seq,
                        "width": sess.width,
                        "height": sess.height,
                        "url": sess.frame_url,
                        "image": f"data:{sess.frame_mime};base64,{sess.frame_data}",
                        "detail": "",
                    }
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return {
                        "state": "waiting",
                        "changed": False,
                        "seq": sess.frame_seq,
                        "width": sess.width,
                        "height": sess.height,
                        "url": sess.frame_url,
                        "image": "",
                        "detail": "",
                    }
                sess.cond.wait(timeout=rem)
                # Re-check if session was replaced while waiting
                if _active is not sess and not sess.done:
                    return expired_out

        if timed_out_sess is not None:
            _stop_session(timed_out_sess, mark_canceled=True)
            return {
                "state": "expired",
                "changed": False,
                "seq": timed_out_sess.frame_seq,
                "width": timed_out_sess.width,
                "height": timed_out_sess.height,
                "url": timed_out_sess.frame_url,
                "image": "",
                "detail": "登录窗口已超时，请重新打开",
            }
        return expired_out

    def send_input(self, token: str, events: list) -> dict:
        """Validate, sanitize, and forward a batch of input events to the active remote login helper."""
        tok = (token or "").strip()
        if not _TOKEN_RE.fullmatch(tok):
            raise ValueError("无效的登录会话标识")
        if not isinstance(events, list) or len(events) > _MAX_INPUT_EVENTS:
            raise ValueError(f"events 必须是长度不超过 {_MAX_INPUT_EVENTS} 的数组")

        with _lock:
            sess = _active if (_active and _active.token == tok and _active.site == self.name) else None
            if sess is None or sess.mode != "remote" or sess.done or sess.cancel_requested:
                raise ValueError("登录会话已结束")
            width, height = sess.width, sess.height

        sanitized = [_sanitize_input_event(ev, width, height) for ev in events]
        if not sanitized:
            return {"ok": True, "accepted": 0}

        payload = "".join(
            json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n"
            for ev in sanitized
        )
        with sess.stdin_lock:
            with _lock:
                if sess.done or sess.cancel_requested:
                    raise ValueError("登录会话已结束")
            stdin = sess.proc.stdin
            if stdin is None:
                raise ValueError("登录会话已结束")
            try:
                stdin.write(payload)
                stdin.flush()
            except (OSError, ValueError):
                raise ValueError("登录会话已结束") from None
        return {"ok": True, "accepted": len(sanitized)}

    def poll(self, token: str) -> dict:
        """Poll login window state (`waiting`, `canceled`, `expired`, `error`, or `ok`)."""
        tok = (token or "").strip()
        if not _TOKEN_RE.fullmatch(tok):
            raise ValueError("无效的登录会话标识")

        global _active
        to_stop: _Session | None = None
        result: dict | None = None
        sess_mode = "window"
        sess_saved = False
        sess_save_error = ""
        with _lock:
            sess = _active if (_active and _active.token == tok and _active.site == self.name) else None
            if sess is None:
                return {"state": "expired", "detail": "登录会话已结束，请重新打开"}
            sess_mode = sess.mode
            if not sess.done:
                if time.monotonic() - sess.started_at > sess.timeout + 5.0:
                    _active = None
                    sess.cancel_requested = True
                    sess.result = {"status": "expired"}
                    sess.done = True
                    sess.cond.notify_all()
                    to_stop = sess
                else:
                    if sess_mode == "remote":
                        return {"state": "waiting", "detail": f"请在面板的「{self.name}远程登录」窗口中扫码或按提示完成验证"}
                    return {"state": "waiting", "detail": f"请在弹出的「{self.name}扫码登录」窗口中用手机{self.name} App 扫码"}
            else:
                _active = None
                result = sess.result or {}
                sess_saved = sess.saved
                sess_save_error = sess.save_error

        if to_stop is not None:
            _stop_session(to_stop, mark_canceled=True)
            return {"state": "expired", "detail": "登录窗口已超时，请重新打开"}

        if sess_mode == "remote":
            state, detail = self._done_state(result, saved=sess_saved, save_error=sess_save_error)
            return {"state": state, "detail": detail}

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
        to_stop: _Session | None = None
        with _lock:
            if _active and _active.site == self.name and (not tok or _active.token == tok):
                to_stop, _active = _active, None
                to_stop.cancel_requested = True
                if not to_stop.done:
                    to_stop.result = {"status": "canceled"}
                    to_stop.done = True
                to_stop.cond.notify_all()
        if to_stop is not None:
            _stop_session(to_stop, mark_canceled=True)
