"""Shared macOS Objective-C helper compiler, process runner, and JSON status-line parser.

Compiles `.m` helpers on demand via `clang` into `data/bin/<name>` with mtime caching and per-target
locking, provides unified process termination (`--watch-stdin` EOF + SIGTERM -> SIGKILL escalation),
parses the last JSON status line from stdout, and runs one-shot helpers under bounded concurrency.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass

from ..core import paths

DEFAULT_CFLAGS: tuple[str, ...] = ("-O2", "-fobjc-arc", "-Wall", "-Wextra")
DEFAULT_MISSING_CLANG = "未找到 clang，请先安装 Xcode Command Line Tools"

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


def terminate_process(proc: subprocess.Popen) -> None:
    """Close stdin (signaling `--watch-stdin` helpers) and terminate, escalating to SIGKILL."""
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
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=1.0)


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
) -> HelperResult:
    """Run a one-shot native helper with bounded concurrency, open stdin for `--watch-stdin`,
    and a hard termination timer at `timeout + grace_seconds`."""
    timeout_sec = max(0.0, float(timeout))
    grace_sec = max(0.0, float(grace_seconds))
    if concurrency is not None and not concurrency.acquire(timeout=timeout_sec):
        return HelperResult(stdout="", returncode=-1, timed_out=False, busy=True)
    proc: subprocess.Popen | None = None
    timed_out = False
    stdout = ""
    rc = -1
    try:
        proc = subprocess.Popen(
            list(cmd),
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
            if proc is not None:
                terminate_process(proc)

        timer = threading.Timer(timeout_sec + grace_sec, _kill_on_timeout)
        timer.daemon = True
        timer.start()
        try:
            stdout = (proc.stdout.read() if proc.stdout is not None else "") or ""
            rc = proc.wait(timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            terminate_process(proc)
            rc = proc.returncode if proc.returncode is not None else -1
        finally:
            timer.cancel()
        return HelperResult(stdout=stdout, returncode=rc, timed_out=timed_out, busy=False)
    finally:
        if proc is not None:
            terminate_process(proc)
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
        if concurrency is not None:
            concurrency.release()
