"""Shared native helper compiler, Linux browser lifecycle/locking, process runner, and JSON status-line parser.

On macOS: compiles `.m` helpers on demand via `clang` into `data/bin/<name>` with mtime caching and per-target
locking. On Linux: adds cross-process `flock` browser slot locking, memory-aware concurrency limits, and
session/environ-tagged process-tree termination (`WXBOT_BROWSER_RUN`) so orphaned Chromium helpers never survive.
Provides unified process termination (`--watch-stdin` EOF + SIGTERM -> SIGKILL escalation), parses the last JSON
status line from stdout, and runs one-shot helpers under bounded concurrency.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass

from ..core import paths

DEFAULT_CFLAGS: tuple[str, ...] = ("-O2", "-fobjc-arc", "-Wall", "-Wextra")
DEFAULT_MISSING_CLANG = "未找到 clang，请先安装 Xcode Command Line Tools"
_TOTAL_TIMEOUT_MIN_REM = 4.0
_FAST_TERM_TIMEOUT = 0.3
_FAST_KILL_TIMEOUT = 0.2
_LOW_MEM_BYTES = int(2.5 * 1024 * 1024 * 1024)
_SLOT_POLL_INTERVAL = 0.05
_PROC_ROOT = "/proc"
_PROC_MEMINFO = "/proc/meminfo"
_CGROUP_V2_MEM_MAX = "/sys/fs/cgroup/memory.max"
_CGROUP_V1_MEM_LIMIT = "/sys/fs/cgroup/memory/memory.limit_in_bytes"
BROWSER_RUN_ENV = "WXBOT_BROWSER_RUN"

_locks_guard = threading.Lock()
_build_locks: dict[str, threading.Lock] = {}


def _lock_for(path: str) -> threading.Lock:
    key = os.path.abspath(path)
    with _locks_guard:
        lock = _build_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _build_locks[key] = lock
        return lock


def ensure_helper(
    src: str,
    name: str,
    *,
    frameworks: Sequence[str] = ("Cocoa", "WebKit"),
    flags: Sequence[str] = DEFAULT_CFLAGS,
    lock: threading.Lock | None = None,
    error_cls: type[Exception] = RuntimeError,
    non_macos_error: str = "原生辅助程序仅支持 macOS",
    missing_src_error: str = "",
    missing_clang_error: str = DEFAULT_MISSING_CLANG,
    compile_error_prefix: str = "编译原生辅助程序失败",
    warm: bool = True,
) -> str:
    """Compile an Objective-C helper `src` into `data/bin/<name>` on demand (macOS only)."""
    if sys.platform != "darwin":
        raise error_cls(non_macos_error)
    if not os.path.isfile(src):
        raise error_cls(missing_src_error or f"缺少辅助程序源码（{src}）")
    dst = os.path.join(paths.DATA, "bin", name)
    build_lock = lock if lock is not None else _lock_for(dst)
    with build_lock:
        with contextlib.suppress(OSError):
            if (os.path.isfile(dst) and os.access(dst, os.X_OK)
                    and os.path.getmtime(dst) >= os.path.getmtime(src)):
                return dst
        clang = shutil.which("clang")
        if not clang:
            raise error_cls(missing_clang_error)
        try:
            os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
        except OSError as e:
            raise error_cls(f"{compile_error_prefix}：{type(e).__name__}: {e}") from e
        tmp = f"{dst}.{os.getpid()}.{threading.get_ident()}.tmp"
        cmd = [clang, *flags]
        for fw in frameworks:
            cmd.extend(["-framework", fw])
        cmd.extend(["-o", tmp, src])
        try:
            res = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if res.returncode != 0:
                lines = (res.stderr or res.stdout or "").strip().splitlines()
                err = lines[-1] if lines else f"exit {res.returncode}"
                raise error_cls(f"{compile_error_prefix}：{err[:160]}")
            os.chmod(tmp, 0o700)
            os.replace(tmp, dst)
            if warm:
                # Warm macOS XProtect / AMFI binary scan once upfront so it never eats into the first run timeout
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    subprocess.run([dst], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as e:
            raise error_cls(f"{compile_error_prefix}：{type(e).__name__}: {e}") from e
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        return dst


def terminate_process(
    proc: subprocess.Popen,
    *,
    term_timeout: float = 1.5,
    kill_timeout: float = 1.0,
    close_stdin: bool = True,
) -> None:
    """Terminate a helper process (escalating to SIGKILL) and optionally close stdin afterward."""
    with contextlib.suppress(OSError):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=term_timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=kill_timeout)
    if close_stdin and proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()


def _read_meminfo_bytes() -> int | None:
    try:
        with open(_PROC_MEMINFO, encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        val = int(parts[1])
                        if val > 0:
                            return val * 1024
                    return None
    except (OSError, ValueError):
        return None
    return None


def _read_cgroup_mem_bytes() -> int | None:
    limits: list[int] = []
    for path in (_CGROUP_V2_MEM_MAX, _CGROUP_V1_MEM_LIMIT):
        try:
            with open(path, encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError:
            continue
        if not raw or raw == "max":
            continue
        try:
            val = int(raw)
        except ValueError:
            continue
        if val > 0:
            limits.append(val)
    return min(limits) if limits else None


def browser_concurrency() -> int:
    """Max concurrent headless browser workers.

    Honors `WXBOT_BROWSER_CONCURRENCY` (int >= 1). On Linux without an explicit override, reads
    `min(/proc/meminfo MemTotal, cgroup memory limit)` and returns `1` when <= 2.5 GiB, else `2`.
    """
    raw = (os.environ.get("WXBOT_BROWSER_CONCURRENCY") or "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            val = int(raw)
            if val >= 1:
                return val
    if sys.platform != "linux":
        return 2
    limits = [v for v in (_read_meminfo_bytes(), _read_cgroup_mem_bytes()) if v is not None]
    if limits and min(limits) <= _LOW_MEM_BYTES:
        return 1
    return 2


class BrowserSlot:
    """Handle for a cross-process browser `flock` slot."""

    def __init__(self, fd: int | None, path: str = "") -> None:
        self._fd = fd
        self.path = path

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)

    def __enter__(self) -> BrowserSlot:
        return self

    def __exit__(self, *_exc) -> None:
        self.release()

    def __del__(self) -> None:
        if getattr(self, "_fd", None) is not None:
            with contextlib.suppress(Exception):
                self.release()


def acquire_browser_slot(kind: str = "worker", timeout: float | None = None) -> BrowserSlot | None:
    """Acquire a cross-process `flock` browser slot on Linux (`worker` or `login`).

    Returns a `BrowserSlot` with `.release()` on success, or `None` if busy / timed out.
    `timeout=None` or `<= 0` performs a single non-blocking attempt across candidate slots.
    On non-Linux platforms, returns a no-op `BrowserSlot`.
    """
    if kind not in ("worker", "login"):
        raise ValueError(f"unknown browser slot kind: {kind}")
    if sys.platform != "linux":
        return BrowserSlot(None, "")

    lock_dir = os.path.join(paths.DATA, "locks")
    os.makedirs(lock_dir, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(lock_dir, 0o700)

    if kind == "login":
        candidates = [os.path.join(lock_dir, "browser-login.lock")]
    else:
        candidates = [os.path.join(lock_dir, f"browser-{i}.lock") for i in range(browser_concurrency())]

    wait_sec = 0.0 if timeout is None else max(0.0, float(timeout))
    deadline = time.monotonic() + wait_sec

    while True:
        for path in candidates:
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return BrowserSlot(fd, path)
            except OSError as e:
                with contextlib.suppress(OSError):
                    os.close(fd)
                if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    raise
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            return None
        time.sleep(min(_SLOT_POLL_INTERVAL, rem))


def start_browser_process(
    cmd: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,
    text: bool = True,
    encoding: str = "utf-8",
    errors: str = "replace",
) -> tuple[subprocess.Popen, str]:
    """Launch a browser helper subprocess.

    On Linux: creates a new session (`start_new_session=True`) and injects a random `WXBOT_BROWSER_RUN`
    token into the child environment so `terminate_browser()` can reap Chromium grandchildren even if
    they moved into their own process group.
    """
    popen_kw: dict = {
        "stdin": stdin,
        "stdout": stdout,
        "stderr": stderr,
        "text": text,
    }
    if text:
        popen_kw["encoding"] = encoding
        popen_kw["errors"] = errors
    if sys.platform == "linux":
        run_token = secrets.token_hex(12)
        child_env = dict(os.environ if env is None else env)
        child_env[BROWSER_RUN_ENV] = run_token
        popen_kw["env"] = child_env
        popen_kw["start_new_session"] = True
        return subprocess.Popen(list(cmd), **popen_kw), run_token
    popen_kw["env"] = env
    return subprocess.Popen(list(cmd), **popen_kw), ""


def _find_browser_run_pgrps(run_token: str) -> set[int]:
    """Scan own-UID `/proc/<pid>/environ` for `WXBOT_BROWSER_RUN=<run_token>` and return unique pgrps
    (strictly excluding our own process group)."""
    needle = f"{BROWSER_RUN_ENV}={run_token}".encode()
    my_uid = os.getuid()
    my_pid = os.getpid()
    my_pgrp = os.getpgrp()
    pgrps: set[int] = set()
    try:
        entries = os.listdir(_PROC_ROOT)
    except OSError:
        return pgrps
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        proc_dir = os.path.join(_PROC_ROOT, entry)
        try:
            if os.stat(proc_dir).st_uid != my_uid:
                continue
            with open(os.path.join(proc_dir, "environ"), "rb") as f:
                raw = f.read()
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
            continue
        if needle not in raw.split(b"\x00"):
            continue
        try:
            pgrp = os.getpgid(pid)
        except (ProcessLookupError, PermissionError, OSError):
            continue
        if pgrp > 0 and pgrp != my_pgrp:
            pgrps.add(pgrp)
    return pgrps


def _kill_browser_run_token(run_token: str, *, kill_timeout: float = 1.0) -> None:
    deadline = time.monotonic() + max(0.0, float(kill_timeout))
    while True:
        pgrps = _find_browser_run_pgrps(run_token)
        if not pgrps:
            return
        for pgrp in pgrps:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgrp, signal.SIGKILL)
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            return
        time.sleep(min(_SLOT_POLL_INTERVAL, rem))


def terminate_browser(
    proc: subprocess.Popen,
    run_token: str = "",
    *,
    term_timeout: float = 1.5,
    kill_timeout: float = 1.0,
    close_stdin: bool = True,
) -> None:
    """Terminate a browser helper and (on Linux) sweep all own-UID process groups carrying `run_token`."""
    if sys.platform != "linux":
        terminate_process(proc, term_timeout=term_timeout, kill_timeout=kill_timeout, close_stdin=close_stdin)
        return

    if isinstance(proc, subprocess.Popen):
        with contextlib.suppress(OSError):
            if proc.poll() is None:
                my_pgrp = os.getpgrp()
                if proc.pid and proc.pid != my_pgrp:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=term_timeout)
                except subprocess.TimeoutExpired:
                    if proc.pid and proc.pid != my_pgrp:
                        with contextlib.suppress(ProcessLookupError, PermissionError):
                            os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=kill_timeout)
    else:
        terminate_process(proc, term_timeout=term_timeout, kill_timeout=kill_timeout, close_stdin=False)

    # ALWAYS sweep /proc when run_token is present — even if proc already exited, because Chromium may
    # have created its own process group and survived helper exit or SIGKILL.
    if run_token:
        _kill_browser_run_token(run_token, kill_timeout=kill_timeout)
        if isinstance(proc, subprocess.Popen) and proc.poll() is None:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=min(0.2, max(0.05, kill_timeout)))

    if close_stdin and proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()


def parse_json_output(
    raw: str,
    returncode: int,
    *,
    default_detail: str = "",
    zero_exit_status: str | None = None,
) -> dict:
    """Parse the last JSON status line (`{"status": "<str>"}`) emitted by a native helper."""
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
    if zero_exit_status is not None and returncode == 0:
        return {"status": zero_exit_status}
    return {"status": "error", "detail": default_detail or f"helper exited (code={returncode})"}


@dataclass(frozen=True)
class HelperResult:
    stdout: str
    returncode: int
    timed_out: bool = False
    busy: bool = False


def run_helper(
    cmd: Sequence[str],
    *,
    timeout: float,
    grace_seconds: float = 3.0,
    concurrency: threading.Semaphore | None = None,
    env: dict[str, str] | None = None,
    total_timeout: float | None = None,
    browser_mode: bool = False,
    stdin_data: str | None = None,
    slot_kind: str | None = None,
) -> HelperResult:
    """Run a one-shot helper with bounded concurrency, open stdin for `--watch-stdin`,
    optional Linux cross-process `flock` slot (`slot_kind`), Linux browser-tree cleanup (`browser_mode`),
    optional `stdin_data` written while keeping stdin open, and a hard termination timer."""
    cmd_list = list(cmd)
    deadline: float | None = None
    timeout_sec = max(0.0, float(timeout))
    grace_sec = max(0.0, float(grace_seconds))
    if total_timeout is not None:
        deadline = time.monotonic() + max(0.0, float(total_timeout))
        wait_budget = max(0.0, deadline - time.monotonic())
        if concurrency is not None and not concurrency.acquire(timeout=wait_budget):
            return HelperResult(stdout="", returncode=-1, timed_out=False, busy=True)
    else:
        if concurrency is not None and not concurrency.acquire(timeout=timeout_sec):
            return HelperResult(stdout="", returncode=-1, timed_out=False, busy=True)
    term_kw = (
        {"term_timeout": _FAST_TERM_TIMEOUT, "kill_timeout": _FAST_KILL_TIMEOUT}
        if deadline is not None
        else {}
    )
    use_linux_browser = browser_mode and sys.platform == "linux"
    slot: BrowserSlot | None = None
    proc: subprocess.Popen | None = None
    run_token = ""
    stop_lock = threading.Lock()
    timed_out = False
    stdout = ""
    rc = -1

    def _stop_proc() -> None:
        with stop_lock:
            if proc is None:
                return
            if use_linux_browser:
                terminate_browser(proc, run_token, **term_kw)
            else:
                terminate_process(proc, **term_kw)

    try:
        if slot_kind is not None and sys.platform == "linux":
            slot_budget = max(0.0, deadline - time.monotonic()) if deadline is not None else timeout_sec
            slot = acquire_browser_slot(slot_kind, timeout=slot_budget)
            if slot is None:
                return HelperResult(stdout="", returncode=-1, timed_out=False, busy=True)

        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem < _TOTAL_TIMEOUT_MIN_REM:
                return HelperResult(stdout="", returncode=-1, timed_out=False, busy=True)
            grace_sec = min(1.0, rem * 0.2)
            render_sec = max(3.0, rem - grace_sec)
            for idx in range(len(cmd_list) - 1):
                if cmd_list[idx] == "--timeout":
                    cmd_list[idx + 1] = f"{round(render_sec, 2):g}"
                    break
            kill_budget = _FAST_TERM_TIMEOUT + _FAST_KILL_TIMEOUT
            hard_timeout = max(
                0.0,
                min(render_sec + max(0.0, grace_sec - kill_budget), deadline - time.monotonic() - kill_budget),
            )
        else:
            hard_timeout = timeout_sec + grace_sec

        if use_linux_browser:
            proc, run_token = start_browser_process(cmd_list, env=env)
        else:
            proc = subprocess.Popen(
                cmd_list,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )

        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            _stop_proc()

        timer = threading.Timer(hard_timeout, _kill_on_timeout)
        timer.daemon = True
        timer.start()
        try:
            if stdin_data is not None and proc.stdin is not None:
                with contextlib.suppress(OSError, ValueError):
                    payload = stdin_data if stdin_data.endswith("\n") else (stdin_data + "\n")
                    proc.stdin.write(payload)
                    proc.stdin.flush()
            stdout = (proc.stdout.read() if proc.stdout is not None else "") or ""
            wait_to = 2.0 if deadline is None else min(0.2, max(0.05, deadline - time.monotonic()))
            rc = proc.wait(timeout=wait_to)
        except (OSError, subprocess.SubprocessError):
            _stop_proc()
            rc = proc.returncode if proc.returncode is not None else -1
        finally:
            timer.cancel()
        return HelperResult(stdout=stdout, returncode=rc, timed_out=timed_out, busy=False)
    finally:
        if proc is not None:
            _stop_proc()
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
        if slot is not None:
            slot.release()
        if concurrency is not None:
            concurrency.release()
