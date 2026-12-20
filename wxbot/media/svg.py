"""L2: SVG validation, extraction from model text, and rasterization to 2x Retina PNG via resvg-py."""
import dataclasses
import functools
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

import resvg_py

from ..core.paths import DATA
from ..infra import runtime

MAX_SVG_BYTES = 256_000
HARD_MAX_SIDE = 4096
DEFAULT_WIDTH = 800.0
DEFAULT_HEIGHT = 600.0
SVG_NS = "http://www.w3.org/2000/svg"
XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# An opening code fence, and what ends its block: a fence that does not itself open one ("```svg\n")
_FENCE_OPEN_RE = re.compile(r"```([A-Za-z]*)[ \t]*\n?")
_FENCE_CLOSE_RE = re.compile(r"```(?![A-Za-z]+[ \t]*\n)")
_SVG_FENCE_LANGS = ("", "svg", "xml", "html")
_SVG_FENCE_BODY_RE = re.compile(r"(?:\s|<\?xml[^>]*>|<!--.*?-->)*<svg(?![A-Za-z0-9_-])", re.I | re.S)
_EMPTY_FENCE_RE = re.compile(r"```(?:svg|xml|html)?[ \t]*\n?[ \t]*```", re.I)
_SVG_START_RE = re.compile(r"<svg(?![A-Za-z0-9_-])", re.I)
_SVG_TAG_RE = re.compile(r"""<(/?)svg\b(?:[^>"']|"[^"]*"|'[^']*')*>""", re.I | re.S)
_SVG_ATTR_RE = re.compile(r"""<svg\s+[\w:-]+\s*=\s*["']""", re.I)
_CHILD_RE = re.compile(r"\s*<(?:[A-Za-z]|!--)")
_OPEN_SVG_RE = re.compile(r"""<svg\b(?:[^>"']|"[^"]*"|'[^']*')*>""", re.I | re.S)
_BROKEN_XMLNS_RE = re.compile(
    r"""\bxmlns\s*=\s*["']?\[https?://www\.w3\.org/2000/svg["']?\]\([^)]*\);?""",
    re.I,
)
_BARE_AMP_RE = re.compile(r"&(?!#?[A-Za-z0-9]+;)")
_DOCTYPE_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
_LEN_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*(px|pt)?\s*$", re.I)
_ATTR_RE_CACHE: dict[str, re.Pattern] = {}
# a drawing has at least one of these; without any it renders as a blank image
_SHAPES = {"path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text", "image", "use"}

_MAC_FONTS = ("PingFang SC", "Songti SC", "Menlo")
_LINUX_SANS_CANDIDATES = ("Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei", "Noto Sans SC")
_LINUX_SERIF_CANDIDATES = ("Noto Serif CJK SC", "Source Han Serif SC", "Noto Serif SC")
_LINUX_MONO_CANDIDATES = ("DejaVu Sans Mono", "Liberation Mono", "Noto Sans Mono")
_LINUX_DEFAULT_FONTS = ("Noto Sans CJK SC", "Noto Serif CJK SC", "DejaVu Sans Mono")


def _fc_match_families(fc_match: str, pattern: str) -> list[str]:
    env = os.environ.copy()
    env["LC_ALL"] = "C.UTF-8"
    try:
        proc = subprocess.run(
            [fc_match, "-f", "%{family}\n", pattern],
            capture_output=True,
            text=True,
            timeout=2.0,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    for line in proc.stdout.splitlines():
        fams = [part.strip() for part in line.split(",") if part.strip()]
        if fams:
            return fams
    return []


def _probe_font_family(
    fc_match: str,
    candidates: tuple[str, ...],
    fallback_pattern: str,
    default: str,
) -> str:
    for cand in candidates:
        cand_cf = cand.casefold()
        for fam in _fc_match_families(fc_match, cand):
            if fam.casefold() == cand_cf:
                return fam
    if fallback_pattern:
        fams = _fc_match_families(fc_match, fallback_pattern)
        if fams:
            return next((f for f in fams if f.isascii()), fams[0])
    return default


@functools.lru_cache(maxsize=1)
def _default_fonts() -> tuple[str, str, str]:
    """Resolve default `(sans, serif, mono)` font families for resvg on the current platform."""
    if sys.platform == "darwin":
        return _MAC_FONTS
    fc_match = shutil.which("fc-match")
    if not fc_match:
        return _LINUX_DEFAULT_FONTS
    sans = _probe_font_family(fc_match, _LINUX_SANS_CANDIDATES, "sans-serif:lang=zh-cn", _LINUX_DEFAULT_FONTS[0])
    serif = _probe_font_family(fc_match, _LINUX_SERIF_CANDIDATES, "serif:lang=zh-cn", _LINUX_DEFAULT_FONTS[1])
    mono = _probe_font_family(fc_match, _LINUX_MONO_CANDIDATES, "monospace", _LINUX_DEFAULT_FONTS[2])
    return (sans, serif, mono)


def reset_font_cache() -> None:
    """Clear cached platform font probe results (primarily for unit tests)."""
    _default_fonts.cache_clear()


class SvgError(ValueError):
    """Invalid or unsafe SVG markup; worded so the reply model can fix and retry."""


@dataclasses.dataclass(frozen=True)
class RenderedSvg:
    png: bytes
    width: int
    height: int
    title: str
    svg: str
    sha256: str


def _local(tag: str) -> str:
    return tag.split("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _parse_len(raw: str | None) -> float | None:
    if not raw:
        return None
    m = _LEN_RE.match(raw)
    if not m:
        return None
    val = float(m.group(1))
    if (m.group(2) or "").lower() == "pt":
        val *= 96.0 / 72.0
    return val if val > 0 else None


def _parse_viewbox(raw: str | None) -> tuple[float, float] | None:
    if not raw:
        return None
    parts = [p for p in re.split(r"[\s,]+", raw.strip()) if p]
    if len(parts) != 4:
        return None
    try:
        vw, vh = float(parts[2]), float(parts[3])
    except ValueError:
        return None
    return (vw, vh) if vw > 0 and vh > 0 else None


def _set_root_attr(open_tag: str, name: str, value: str) -> str:
    pat = _ATTR_RE_CACHE.get(name)
    if pat is None:
        pat = _ATTR_RE_CACHE[name] = re.compile(
            rf"""(?<![\w:-]){re.escape(name)}\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+)""",
            re.I,
        )
    replacement = f'{name}="{value}"'
    if pat.search(open_tag):
        return pat.sub(replacement, open_tag, count=1)
    end = -2 if open_tag.endswith("/>") else -1
    return f"{open_tag[:end]} {replacement}{open_tag[end:]}"


def _balance(text: str, pos: int, end: int) -> tuple[int, str, bool]:
    """The `<svg` element at `pos` -> `(its end, its markup, closed)`, a missing `</svg>` supplied. The markup is
    "" when the opening tag itself is cut off before its `>`."""
    first = _OPEN_SVG_RE.match(text, pos, end)
    if not first:
        return end, "", False
    if first.group(0).endswith("/>"):
        return first.end(), first.group(0), True
    depth = 1
    for m in _SVG_TAG_RE.finditer(text, first.end(), end):
        if m.group(1):
            depth -= 1
            if depth == 0:
                return m.end(), text[pos:m.end()], True
        elif not m.group(0).endswith("/>"):
            depth += 1
    return end, text[pos:end] + "</svg>" * depth, False


def _drawing_at(text: str, pos: int, lo: int, end: int) -> tuple[int, str] | None:
    """The drawing whose `<svg` is at `pos` in `text[lo:end]` -> `(its end, its markup; "" if cut off too early to
    draw)`. None when the text only talks about the tag ("用 <svg> 标签就能画圆")."""
    stop, raw, closed = _balance(text, pos, end)
    if not raw:
        return (stop, "") if _SVG_ATTR_RE.match(text, pos, end) else None
    tag = _OPEN_SVG_RE.match(raw).group(0)
    body = raw[len(tag):]
    has_attrs = "=" in tag
    if tag.endswith("/>"):
        return None
    if not closed:
        # cut off mid-drawing: goes straight on with an element, or ends with the opening tag
        if not has_attrs or not (_CHILD_RE.match(body) or stop == pos + len(tag)):
            return None
    elif not (_CHILD_RE.match(body) or (has_attrs and re.search(r"<[A-Za-z]", body))):
        return None
    if (pos > lo and text[pos - 1] == "`" and text[stop:stop + 1] == "`" and "\n" not in raw
            and "xmlns" not in tag):
        return None  # `<svg>…</svg>` in inline code: a snippet being explained
    return stop, raw


def _drawings(text: str, lo: int, end: int) -> list[tuple[int, int, str]]:
    """`(start, end, markup)` of every drawing in `text[lo:end]`, fences not considered."""
    out, pos = [], lo
    while m := _SVG_START_RE.search(text, pos, end):
        hit = _drawing_at(text, m.start(), lo, end)
        if hit:
            out.append((m.start(), hit[0], hit[1]))
        pos = hit[0] if hit else m.end()
    return out


def _svg_regions(text: str) -> list[tuple[int, int, list[str]]]:
    """`(start, end, drawings)` of each part of `text` that is SVG, in order: a code block holding a drawing (with
    its fences), or a bare drawing. Fences pair up from the start, so one closing a block never opens the next."""
    out, pos = [], 0
    while m := _SVG_START_RE.search(text, pos):
        fence = text.find("```", pos)
        if fence < 0 or m.start() < fence:
            hit = _drawing_at(text, m.start(), pos, len(text))
            if hit:
                out.append((m.start(), hit[0], [hit[1]]))
            pos = hit[0] if hit else m.end()
            continue
        opened = _FENCE_OPEN_RE.match(text, fence)
        lo = opened.end()
        closing = _FENCE_CLOSE_RE.search(text, lo)
        hi, after = closing.span() if closing else (len(text), len(text))
        found = _drawings(text, lo, hi)
        if found and opened.group(1).lower() in _SVG_FENCE_LANGS and _SVG_FENCE_BODY_RE.match(text, lo, hi):
            out.append((fence, after, [raw for _, _, raw in found]))
        else:  # some other code: only the drawings in it
            out.extend((a, b, [raw]) for a, b, raw in found)
        pos = after
    return out


def extract_svgs(text: str) -> tuple[str, list[str]]:
    """Strip every drawing (fenced or bare) from `text` in order -> `(cleaned_text, svg_blocks)`. A block is "" when
    the drawing was cut off too early to render. Text that only mentions `<svg>` is left alone."""
    regions = _svg_regions(text or "")
    if not regions:
        return text or "", []
    found: list[str] = []
    pieces: list[str] = []
    pos = 0
    for start, end, raws in regions:
        pieces += [text[pos:start], "\n"]
        found += [raw.strip() for raw in raws]
        pos = end
    pieces.append(text[pos:])

    rem = _EMPTY_FENCE_RE.sub("", "".join(pieces))
    rem = re.sub(r"[ \t]+\n", "\n", rem)
    rem = re.sub(r"\n{3,}", "\n\n", rem).strip()
    return rem, found


def map_non_svg(text: str, fn) -> str:
    """Apply `fn` only to the text around drawings, so SVG markup stays verbatim."""
    out: list[str] = []
    pos = 0
    for start, end, _ in _svg_regions(text):
        out += [fn(text[pos:start]), text[start:end]]
        pos = end
    return "".join(out) + fn(text[pos:])


def _extract_title(root: ET.Element) -> str:
    for el in root.iter():
        if _local(el.tag) == "title":
            t = " ".join("".join(el.itertext()).split())
            if t:
                return t[:48]
    for el in root.iter():
        if _local(el.tag) == "text":
            t = " ".join("".join(el.itertext()).split())
            if t:
                return t[:48]
    return ""


def _check_safety(root: ET.Element) -> None:
    for el in root.iter():
        name = _local(el.tag)
        if name == "script":
            raise SvgError("SVG 不能包含 <script> 脚本标签")
        if name == "foreignobject":
            raise SvgError("不支持 <foreignObject>（HTML 嵌套），请改用标准 SVG 的 <rect>、<path>、<text>、<tspan> 绘制")
        for k, v in el.attrib.items():
            kl = _local(k)
            if kl.startswith("on"):
                raise SvgError(f"SVG 不能包含事件属性 {kl}")
            if k in ("href", XLINK_HREF) or kl == "href":
                href = (v or "").strip()
                if not href or href.startswith("#"):
                    continue
                if href.lower().startswith("data:image/"):
                    continue
                raise SvgError("SVG 不能引用外部链接或本地文件图片，请直接用矢量图形绘制")


def normalize_svg(raw: str) -> tuple[str, float, float, str]:
    """Validate and normalize raw SVG markup -> `(clean_svg, width, height, title)`."""
    s = (raw or "").strip()
    start = _SVG_START_RE.search(s)
    s = _balance(s, start.start(), len(s))[1].strip() if start else ""
    if not s:
        raise SvgError("未找到有效的 <svg>...</svg> 内容")
    if len(s.encode("utf-8")) > MAX_SVG_BYTES:
        raise SvgError(f"SVG 超过大小上限（{MAX_SVG_BYTES // 1000} KB），请精简路径")
    if _DOCTYPE_RE.search(s):
        raise SvgError("SVG 不能包含 DOCTYPE 或 ENTITY 声明")

    s = _BROKEN_XMLNS_RE.sub(f'xmlns="{SVG_NS}"', s)
    m = _OPEN_SVG_RE.search(s)
    if not m:
        raise SvgError("根 <svg> 标签不完整")
    open_tag = m.group(0)
    if not re.search(r"(?<![\w:-])xmlns\s*=", open_tag, re.I):
        open_tag = _set_root_attr(open_tag, "xmlns", SVG_NS)
        s = s[:m.start()] + open_tag + s[m.end():]

    try:
        root = ET.fromstring(s)
    except ET.ParseError:
        fixed = _BARE_AMP_RE.sub("&amp;", s)
        try:
            root = ET.fromstring(fixed)
            s = fixed
        except ET.ParseError as e:
            raise SvgError(f"SVG XML 语法错误（检查未闭合标签或未转义的 & / < 字符）：{e}") from None

    if _local(root.tag) != "svg":
        raise SvgError("根元素必须是 <svg>")
    _check_safety(root)
    if not any(_local(el.tag) in _SHAPES for el in root.iter()):
        raise SvgError("SVG 里没有任何图形或文字，渲染出来是空白图")

    vb = _parse_viewbox(root.attrib.get("viewBox") or root.attrib.get("viewbox"))
    w = _parse_len(root.attrib.get("width"))
    h = _parse_len(root.attrib.get("height"))
    if w is None or h is None:
        if vb:  # the missing side keeps the viewBox's proportions
            if w is None:
                w = h * vb[0] / vb[1] if h else vb[0]
            if h is None:
                h = w * vb[1] / vb[0]
        else:
            w = w or DEFAULT_WIDTH
            h = h or DEFAULT_HEIGHT
        m2 = _OPEN_SVG_RE.search(s)
        if m2:
            tag2 = _set_root_attr(m2.group(0), "width", f"{w:g}")
            tag2 = _set_root_attr(tag2, "height", f"{h:g}")
            s = s[:m2.start()] + tag2 + s[m2.end():]
    return s, w, h, _extract_title(root)


def render_svg(
    raw: str,
    *,
    title: str = "",
    scale: float = 2.0,
    max_side: int = 2400,
    background: str = "#ffffff",
) -> RenderedSvg:
    """Validate and rasterize `raw` SVG into a high-DPI PNG on a solid background."""
    clean_svg, w, h, auto_title = normalize_svg(raw)
    cap = min(HARD_MAX_SIDE, max(256, int(max_side or 2400)))
    zoom = max(0.1, float(scale or 2.0))
    longest = max(w, h)
    if longest * zoom > cap:
        zoom = cap / longest
    if min(w, h) * zoom < 1.0:
        zoom = max(zoom, 1.0 / max(min(w, h), 1e-3))

    sans, serif, mono = _default_fonts()
    try:
        png = resvg_py.svg_to_bytes(
            svg_string=clean_svg,
            background=background or None,
            zoom=zoom,
            font_family=sans,
            sans_serif_family=sans,
            serif_family=serif,
            monospace_family=mono,
            languages=["zh-CN", "zh", "en"],
        )
    except ValueError as e:
        raise SvgError(f"SVG 渲染失败：{e}") from None

    if not png or len(png) < 24 or not png.startswith(PNG_MAGIC):
        raise SvgError("SVG 渲染未生成有效的 PNG 图片")
    out_w, out_h = struct.unpack(">II", png[16:24])
    if out_w <= 0 or out_h <= 0:
        raise SvgError("SVG 渲染尺寸无效（宽高必须大于 0）")
    final_title = " ".join((title or auto_title or "").split())[:48]
    return RenderedSvg(
        png=png,
        width=out_w,
        height=out_h,
        title=final_title,
        svg=clean_svg,
        sha256=hashlib.sha256(png).hexdigest(),
    )


def save_svg_png(png: bytes) -> str:
    """Atomically save a rendered SVG PNG under `data/media/` (expired by `[housekeeping] image_days`)."""
    media_dir = os.path.join(DATA, "media")
    os.makedirs(media_dir, mode=0o700, exist_ok=True)
    sha8 = hashlib.sha256(png).hexdigest()[:8]
    path = os.path.join(media_dir, f"svg_{int(time.time() * 1000)}_{sha8}.png")
    runtime.atomic_write(path, png)
    return path
