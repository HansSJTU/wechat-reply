"""Offscreen macOS WKWebView HTML -> single long PNG renderer (`wxbot/infra/web_render.m` -> `data/bin/web-render`),
plus a measure-only pass (`measure_html`) that reports block positions so long reports can be paginated.

Compiles the tiny Objective-C helper on demand via `wxbot/infra/native_helper.py`, renders self-contained local
HTML strictly offline with native CoreText PingFang SC / Songti SC typography, and returns high-DPI PNG bytes.
"""
from __future__ import annotations

import dataclasses
import hashlib
import os
import struct
import tempfile
import threading
import time

from ..core import paths
from . import native_helper, runtime

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_HELPER_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_render.m")
_FRAMEWORKS = ("Cocoa", "WebKit", "ImageIO", "UniformTypeIdentifiers")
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


def _run_helper(args: list[str], timeout: float) -> dict:
    """Run `web-render` with `args` (plus --timeout/--watch-stdin) and return its JSON payload; raises RenderError."""
    bin_path = ensure_helper()
    to = max(5.0, min(120.0, float(timeout)))
    cmd = [bin_path, *args, "--timeout", f"{to:g}", "--watch-stdin"]
    try:
        res = native_helper.run_helper(
            cmd,
            timeout=to,
            grace_seconds=5.0,
            concurrency=_concurrency,
        )
    except OSError as e:
        raise RenderError(f"长图渲染失败：{type(e).__name__}: {e}") from e
    if res.busy:
        raise RenderError("长图渲染器繁忙，请稍后再试")
    if res.timed_out and not res.stdout.strip():
        raise RenderError(f"长图渲染超时（超过 {int(to)} 秒）")
    payload = native_helper.parse_json_output(
        res.stdout,
        res.returncode,
        default_detail=f"web-render exited (code={res.returncode})",
    )
    if payload.get("status") != "ok":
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
