"""Offscreen macOS WKWebView HTML -> single long PNG renderer (`wxbot/infra/web_render.m` -> `data/bin/web-render`),
plus a measure-only pass (`measure_html`) that reports block positions so long reports can be paginated.

Compiles the tiny Objective-C helper on demand via `clang` (same pattern as `wxbot/infra/webfetch.py`),
renders self-contained local HTML strictly offline with native CoreText PingFang SC / Songti SC typography,
and returns high-DPI PNG bytes.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time

from ..core import paths
from . import runtime

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_HELPER_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_render.m")
_build_lock = threading.Lock()
_concurrency = threading.Semaphore(2)


class RenderError(RuntimeError):
    """Raised when WKWebView HTML -> PNG rendering fails."""


@dataclasses.dataclass(frozen=True)
class RenderedImage:
    png: bytes
    width: int
    height: int
    title: str
    sha256: str
    logical_width: int = 0
    logical_height: int = 0
    tiles: int = 1


def ensure_helper() -> str:
    """Compile `wxbot/infra/web_render.m` into `data/bin/web-render` on demand (macOS only)."""
    if sys.platform != "darwin":
        raise RenderError("WKWebView 长图渲染仅支持 macOS")
    if not os.path.isfile(_HELPER_SRC):
        raise RenderError("缺少长图渲染器源码（wxbot/infra/web_render.m）")
    with _build_lock:
        dst = os.path.join(paths.DATA, "bin", "web-render")
        with contextlib.suppress(OSError):
            if (os.path.isfile(dst) and os.access(dst, os.X_OK)
                    and os.path.getmtime(dst) >= os.path.getmtime(_HELPER_SRC)):
                return dst
        clang = shutil.which("clang")
        if not clang:
            raise RenderError("未找到 clang，请先安装 Xcode Command Line Tools")
        os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
        tmp = f"{dst}.{os.getpid()}.tmp"
        try:
            res = subprocess.run(
                [clang, "-O2", "-fobjc-arc", "-Wall", "-Wextra",
                 "-framework", "Cocoa", "-framework", "WebKit",
                 "-framework", "ImageIO", "-framework", "UniformTypeIdentifiers",
                 "-o", tmp, _HELPER_SRC],
                check=False, capture_output=True, text=True, timeout=60,
            )
            if res.returncode != 0:
                err = (res.stderr or res.stdout or f"exit {res.returncode}").strip().splitlines()[-1]
                raise RenderError(f"编译长图渲染器失败：{err[:160]}")
            os.chmod(tmp, 0o700)
            os.replace(tmp, dst)
            # Warm macOS AMFI / XProtect check once upfront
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
    return {"status": "error", "detail": f"web-render exited (code={returncode})"}


def _run_helper(args: list[str], timeout: float) -> dict:
    """Run `web-render` with `args` (plus --timeout/--watch-stdin) and return its JSON payload; raises RenderError."""
    bin_path = ensure_helper()
    to = max(5.0, min(120.0, float(timeout)))
    cmd = [bin_path, *args, "--timeout", f"{to:g}", "--watch-stdin"]
    if not _concurrency.acquire(timeout=to):
        raise RenderError("长图渲染器繁忙，请稍后再试")
    proc: subprocess.Popen | None = None
    timed_out = False
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            if proc is not None:
                _terminate(proc)

        timer = threading.Timer(to + 5.0, _kill_on_timeout)
        timer.daemon = True
        timer.start()
        try:
            stdout = (proc.stdout.read() if proc.stdout is not None else "") or ""
            rc = proc.wait(timeout=2.0)
        except subprocess.SubprocessError:
            _terminate(proc)
            rc = proc.returncode if proc.returncode is not None else -1
        finally:
            timer.cancel()
    finally:
        if proc is not None:
            _terminate(proc)
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
        _concurrency.release()

    if timed_out and not stdout.strip():
        raise RenderError(f"长图渲染超时（超过 {int(to)} 秒）")
    payload = _parse_output(stdout, rc)
    if payload.get("status") != "ok":
        detail = payload.get("detail") or payload.get("status") or f"exit {rc}"
        raise RenderError(f"长图渲染失败：{detail}")
    return payload


def measure_html(html_doc: str, *, width: int = 440, timeout: float = 30.0) -> tuple[int, list[float]]:
    """Lay `html_doc` out at `width` without capturing: `(logical height, tops of its [data-u] blocks)`."""
    if not (html_doc or "").strip():
        raise RenderError("HTML 内容为空")
    w = max(280, min(1600, int(width)))
    with tempfile.TemporaryDirectory(prefix="wxbot_render_") as td:
        in_html = os.path.join(td, "report.html")
        with open(in_html, "w", encoding="utf-8") as f:
            f.write(html_doc)
        payload = _run_helper(["--input", in_html, "--width", str(w), "--measure-only"], timeout)
    tops = [float(x) for x in (payload.get("units") or ()) if isinstance(x, (int, float))]
    return int(payload.get("logical_height") or 0), tops


def render_html(
    html_doc: str,
    *,
    title: str = "",
    width: int = 440,
    scale: float = 2.0,
    max_height: int = 18000,
    timeout: float = 45.0,
) -> RenderedImage:
    """Render a self-contained HTML string to one seamless high-DPI PNG via offscreen WKWebView."""
    if not (html_doc or "").strip():
        raise RenderError("HTML 内容为空")
    w = max(280, min(1600, int(width)))
    sc = max(1.0, min(3.0, float(scale)))
    mh = max(800, min(28000, int(max_height)))

    with tempfile.TemporaryDirectory(prefix="wxbot_render_") as td:
        in_html = os.path.join(td, "report.html")
        out_png = os.path.join(td, "report.png")
        with open(in_html, "w", encoding="utf-8") as f:
            f.write(html_doc)
        payload = _run_helper([
            "--input", in_html,
            "--output", out_png,
            "--width", str(w),
            "--scale", f"{sc:g}",
            "--max-height", str(mh),
        ], timeout)
        if not os.path.isfile(out_png):
            raise RenderError("长图渲染未生成 PNG 文件")
        with open(out_png, "rb") as f:
            png = f.read()

    if len(png) < 24 or not png.startswith(PNG_MAGIC):
        raise RenderError("渲染输出不是有效的 PNG 图片")
    out_w, out_h = struct.unpack(">II", png[16:24])
    if out_w <= 0 or out_h <= 0:
        raise RenderError("渲染图片尺寸无效")
    return RenderedImage(
        png=png,
        width=out_w,
        height=out_h,
        title=" ".join((title or "").split())[:60],
        sha256=hashlib.sha256(png).hexdigest(),
        logical_width=int(payload.get("logical_width") or w),
        logical_height=int(payload.get("logical_height") or round(out_h / sc)),
        tiles=int(payload.get("tiles") or 1),
    )


def save_report_png(png: bytes) -> str:
    """Atomically save a rendered report PNG under `data/media/` (expired by `[housekeeping] image_days`)."""
    media_dir = os.path.join(paths.DATA, "media")
    os.makedirs(media_dir, mode=0o700, exist_ok=True)
    sha8 = hashlib.sha256(png).hexdigest()[:8]
    path = os.path.join(media_dir, f"report_{int(time.time() * 1000)}_{sha8}.png")
    runtime.atomic_write(path, png)
    return path
