"""Offscreen HTML -> single long PNG renderer (macOS WKWebView `web_render.m` / Linux Chromium `web_chromium.py`),
plus a measure-only pass (`measure_html`) that reports block positions so long reports can be paginated.

On macOS: compiles the tiny Objective-C helper on demand via `wxbot/infra/native_helper.py`, renders
self-contained local HTML strictly offline with native CoreText typography. On Linux: dispatches to
`wxbot/infra/web_chromium.py render` under cross-process `flock` concurrency control and full-tree cleanup.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import importlib.util
import os
import struct
import sys
import tempfile
import threading
import time

from ..core import paths
from ..core.log import log
from . import native_helper, runtime

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_HELPER_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_render.m")
_CHROMIUM_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_chromium.py")
_FRAMEWORKS = ("Cocoa", "WebKit", "ImageIO", "UniformTypeIdentifiers")
_build_lock = threading.Lock()
_bg_compile_lock = threading.Lock()
_bg_compiling = False
_chromium_ok = False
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


def _start_background_compile() -> None:
    """Kick off `ensure_helper()` once in a daemon thread so a cold compile never blocks a budgeted render."""
    global _bg_compiling
    with _bg_compile_lock:
        if _bg_compiling:
            return
        _bg_compiling = True

    def _worker() -> None:
        global _bg_compiling
        try:
            ensure_helper()
        except Exception as e:
            log(f"webrender background compile failed: {e}")
        finally:
            with _bg_compile_lock:
                _bg_compiling = False

    threading.Thread(target=_worker, name="webrender-compile", daemon=True).start()


def ensure_helper(*, background_if_missing: bool = False) -> str:
    """Compile `wxbot/infra/web_render.m` into `data/bin/web-render` on demand (macOS only).

    When `background_if_missing=True`, returns the cached binary immediately if up to date;
    otherwise starts compilation in a background daemon thread and raises `RenderError` immediately
    so tight-budget callers never block on a 60s clang + 30s warmup cycle.
    """
    if background_if_missing:
        if sys.platform != "darwin":
            raise RenderError("WKWebView 长图渲染仅支持 macOS")
        if not os.path.isfile(_HELPER_SRC):
            raise RenderError("缺少长图渲染器源码（wxbot/infra/web_render.m）")
        if _build_lock.acquire(blocking=False):
            try:
                dst = os.path.join(paths.DATA, "bin", "web-render")
                with contextlib.suppress(OSError):
                    if (os.path.isfile(dst) and os.access(dst, os.X_OK)
                            and os.path.getmtime(dst) >= os.path.getmtime(_HELPER_SRC)):
                        return dst
            finally:
                _build_lock.release()
            _start_background_compile()
        raise RenderError("长图渲染器正在初始化，已先发文字")
    return native_helper.ensure_helper(
        _HELPER_SRC,
        "web-render",
        frameworks=_FRAMEWORKS,
        lock=_build_lock,
        error_cls=RenderError,
        non_macos_error="WKWebView 长图渲染仅支持 macOS",
        missing_src_error="缺少长图渲染器源码（wxbot/infra/web_render.m）",
        compile_error_prefix="编译长图渲染器失败",
        warm=True,
    )


def ensure_chromium() -> str:
    """Verify the Linux Chromium render helper script and Playwright package are available."""
    global _chromium_ok
    if _chromium_ok and os.path.isfile(_CHROMIUM_HELPER):
        return _CHROMIUM_HELPER
    if not os.path.isfile(_CHROMIUM_HELPER):
        raise RenderError("缺少 Chromium 渲染器脚本（wxbot/infra/web_chromium.py）")
    if importlib.util.find_spec("playwright") is None:
        raise RenderError("未安装 playwright，请运行 uv sync && uv run playwright install chromium")
    _chromium_ok = True
    return _CHROMIUM_HELPER


def _render_command(*, background_if_missing: bool = False) -> tuple[list[str], bool]:
    if sys.platform == "linux":
        return [sys.executable, ensure_chromium(), "render"], True
    return [ensure_helper(background_if_missing=background_if_missing)], False


def _run_helper(args: list[str], timeout: float, *, total_timeout: float | None = None) -> dict:
    """Run the platform HTML renderer with `args` (plus --timeout/--watch-stdin) and return its JSON payload."""
    if total_timeout is not None:
        budget = max(0.0, float(total_timeout))
        deadline = time.monotonic() + budget
        cmd_prefix, browser_mode = _render_command(background_if_missing=True)
        rem_budget = max(0.0, deadline - time.monotonic())
        grace_est = min(1.0, rem_budget * 0.2)
        to = max(3.0, rem_budget - grace_est)
        cmd = [*cmd_prefix, *args, "--timeout", f"{round(to, 2):g}", "--watch-stdin"]
        run_kw: dict = {
            "timeout": to,
            "grace_seconds": grace_est,
            "concurrency": _concurrency,
            "total_timeout": rem_budget,
        }
        err_to = budget
    else:
        cmd_prefix, browser_mode = _render_command()
        to = max(5.0, min(120.0, float(timeout)))
        cmd = [*cmd_prefix, *args, "--timeout", f"{to:g}", "--watch-stdin"]
        run_kw = {
            "timeout": to,
            "grace_seconds": 5.0,
            "concurrency": _concurrency,
        }
        err_to = to
    if browser_mode:
        run_kw["browser_mode"] = True
        run_kw["slot_kind"] = "worker"
    try:
        res = native_helper.run_helper(cmd, **run_kw)
    except OSError as e:
        raise RenderError(f"长图渲染失败：{type(e).__name__}: {e}") from e
    if res.busy:
        raise RenderError("长图渲染器繁忙，请稍后再试")
    if res.timed_out and not res.stdout.strip():
        raise RenderError(f"长图渲染超时（超过 {int(err_to)} 秒）")
    payload = native_helper.parse_json_output(
        res.stdout,
        res.returncode,
        default_detail=f"web-render exited (code={res.returncode})",
    )
    if payload.get("sandbox") is False:
        warn = payload.get("sandbox_warning") or "Chromium 沙箱已禁用（chromium_sandbox=False）"
        log(f"[webrender] WARNING: {warn}")
    if payload.get("status") != "ok":
        if res.timed_out and payload.get("status") in ("canceled", "timeout"):
            raise RenderError(f"长图渲染超时（超过 {int(err_to)} 秒）")
        detail = payload.get("detail") or payload.get("status") or f"exit {res.returncode}"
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
    total_timeout: float | None = None,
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
        ], timeout, total_timeout=total_timeout)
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


def save_png(png: bytes, prefix: str = "report") -> str:
    """Atomically save a rendered PNG under `data/media/` (expired by `[housekeeping] image_days`)."""
    media_dir = os.path.join(paths.DATA, "media")
    os.makedirs(media_dir, mode=0o700, exist_ok=True)
    safe_prefix = "".join(c for c in (prefix or "report") if c.isalnum() or c in ("-", "_")) or "report"
    sha8 = hashlib.sha256(png).hexdigest()[:8]
    path = os.path.join(media_dir, f"{safe_prefix}_{int(time.time() * 1000)}_{sha8}.png")
    runtime.atomic_write(path, png)
    return path
