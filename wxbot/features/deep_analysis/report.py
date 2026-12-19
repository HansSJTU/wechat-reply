"""L2: Editorial / research-report minimalist HTML builder & deterministic SVG data visualization engine.

Turns the free-form Markdown summary written by `deep_analysis`'s high-thinking model (see `parse_draft` for the few
conventions that drive the components) into:
  1. A self-contained, strictly offline mobile-first HTML document (440px logical width) styled like a
     minimalist magazine / institutional research brief (`Songti SC` headlines + `PingFang SC` body +
     `tabular-nums` numbers + three-line tables + clean causal flow diagrams + exact SVG bar/hbar/line charts).
  2. A high-DPI continuous PNG via `wxbot/infra/webrender.py` (native macOS WKWebView).
  3. A concise structured plain-text digest for `bot.db` history so follow-up questions in WeChat retain
     every key number, framework, and conclusion from the sent image.
"""
from __future__ import annotations

import html as _html
import json
import math
import re
from typing import Any

from ...infra import webrender

# Editorial color palette: warm archival paper, charcoal ink, restrained navy + terracotta accents
PALETTE = ("#1B3B5A", "#B84A39", "#3F7260", "#B98532", "#6A5A8C")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_CODE_RE = re.compile(r"`([^`]+)`")
# Strip OpenAI web_search markdown citations such as "([stats.gov.cn](https://...utm_source=openai))",
# empty citations "([])" / "([]())", or inline markdown links "[label](https://...)"
# Leading blanks are horizontal only ([ \t]*): a citation that opens a line must not pull that line into the one above.
_MD_PAREN_LINK_RE = re.compile(r"[ \t]*\([ \t]*\[[^\]]*\]\([^)]*\)[ \t]*\)")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(https?://[^)]*\)")
_BARE_URL_RE = re.compile(r"[ \t]*\(?https?://[^\s)）\]]+\)?")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


# ---- Text sanitization & formatting helpers --------------------------------

def strip_citations(s: Any) -> str:
    """Remove OpenAI web_search markdown citations (`([site](https://...))`) and stray URLs from copy."""
    text = str(s or "")
    if not text:
        return ""
    text = _MD_PAREN_LINK_RE.sub("", text)
    text = _MD_IMAGE_RE.sub("", text)
    text = _MD_LINK_RE.sub(lambda m: m.group(1), text)
    text = _BARE_URL_RE.sub("", text)
    text = re.sub(r"\(\s*\[\s*\]\s*\(\s*\)\s*\)", "", text)
    text = re.sub(r"\(\s*\)", "", text)
    text = _MULTI_SPACE_RE.sub(" ", text)
    text = re.sub(r"\s+([，。；：！？、])", r"\1", text)
    return text.strip()


def strip_links_md(text: str) -> str:
    """Like `strip_citations`, for a whole Markdown draft: drops citations, links and URLs but keeps line breaks
    and indentation, so lists and tables survive."""
    text = _MD_PAREN_LINK_RE.sub("", str(text or ""))
    text = _MD_IMAGE_RE.sub("", text)
    text = _MD_LINK_RE.sub(lambda m: m.group(1), text)
    text = _BARE_URL_RE.sub("", text)
    return text.strip()


def _esc(s: Any) -> str:
    return _html.escape(strip_citations(s), quote=True)


def _inline_md(s: Any) -> str:
    """Strip citation URLs, escape HTML, and turn `**bold**` and `` `code` `` into safe inline markup."""
    escaped = _esc(s)
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _CODE_RE.sub(r"<code>\1</code>", escaped)
    return escaped


def _display_width(s: str) -> float:
    """Approximate visual width in half-width chars (CJK = 1.85, ASCII = 1.0)."""
    w = 0.0
    for ch in s or "":
        w += 1.85 if ord(ch) > 127 else 1.0
    return w


def _fmt_num(val: float, unit: str = "") -> str:
    """Compact editorial number formatter (e.g. `12.4%`, `1,250`, `3.2`)."""
    if not math.isfinite(val):
        return "-"
    av = abs(val)
    if av == 0:
        num = "0"
    elif abs(val - round(val)) < 1e-6 and av < 1e9:
        num = f"{int(round(val)):,}"
    elif av >= 1000:
        num = f"{val:,.1f}".rstrip("0").rstrip(".")
    elif av >= 10:
        num = f"{val:.1f}".rstrip("0").rstrip(".")
    else:
        num = f"{val:.2f}".rstrip("0").rstrip(".")
    u = strip_citations(unit)
    if not u:
        return num
    if u in ("%", "‰", "x", "X", "倍", "亿", "万", "元", "万美元", "亿美元", "万亿", "天"):
        return f"{num}{u}"
    if u in ("$", "¥", "€", "£"):
        return f"-{u}{num.lstrip('-')}" if val < 0 else f"{u}{num}"
    return f"{num} {u}"


def _nice_bounds(vmin: float, vmax: float, *, include_zero: bool = True, ticks: int = 4) -> tuple[float, float, list[float]]:
    """Compute clean rounded axis bounds and tick marks."""
    lo = min(0.0, vmin) if include_zero else vmin
    hi = max(0.0, vmax) if include_zero else vmax
    if not math.isfinite(lo) or not math.isfinite(hi):
        return 0.0, 1.0, [0.0, 0.5, 1.0]
    span = hi - lo
    if span <= 1e-9:
        pad = abs(hi) * 0.2 if hi != 0 else 1.0
        lo = min(0.0, lo - pad) if include_zero else lo - pad
        hi = max(0.0, hi + pad) if include_zero else hi + pad
        span = hi - lo

    raw_step = span / max(2, ticks)
    mag = 10.0 ** math.floor(math.log10(raw_step))
    norm = raw_step / mag
    if norm <= 1.0:
        step = 1.0 * mag
    elif norm <= 2.0:
        step = 2.0 * mag
    elif norm <= 2.5:
        step = 2.5 * mag
    elif norm <= 5.0:
        step = 5.0 * mag
    else:
        step = 10.0 * mag

    nice_lo = math.floor(lo / step) * step
    nice_hi = math.ceil(hi / step) * step
    if include_zero and vmin >= 0:
        nice_lo = 0.0
    if nice_hi <= nice_lo:
        nice_hi = nice_lo + step

    out_ticks: list[float] = []
    cur = nice_lo
    for _ in range(12):
        out_ticks.append(0.0 if abs(cur) < step * 1e-6 else cur)
        if cur >= nice_hi - step * 1e-6:
            break
        cur += step
    return nice_lo, nice_hi, out_ticks


# ---- Deterministic SVG Chart Engine ----------------------------------------

def _clean_chart(chart: dict) -> tuple[str, list[str], list[tuple[str, list[float]]], str] | None:
    if not isinstance(chart, dict):
        return None
    kind = str(chart.get("kind") or "hbar").strip().lower()
    if kind not in ("hbar", "bar", "line"):
        kind = "hbar"
    labels = [strip_citations(x) for x in (chart.get("labels") or ()) if strip_citations(x)]
    raw_series = chart.get("series") or []
    series: list[tuple[str, list[float]]] = []
    for idx, s in enumerate(raw_series):
        if not isinstance(s, dict):
            continue
        vals_raw = s.get("values") or []
        vals: list[float] = []
        for v in vals_raw:
            try:
                fv = float(v)
                vals.append(fv if math.isfinite(fv) else 0.0)
            except (TypeError, ValueError):
                vals.append(0.0)
        if vals:
            name = strip_citations(s.get("name")) or f"系列{idx + 1}"
            series.append((name, vals))
    if not labels or not series:
        return None
    n = min(len(labels), *(len(v) for _, v in series))
    if n < 2:
        return None
    labels = labels[:n]
    series = [(name, vals[:n]) for name, vals in series[:4]]
    unit = strip_citations(chart.get("unit"))

    if kind == "bar":
        max_lbl = max(_display_width(lb) for lb in labels)
        if n > 7 or max_lbl > 10.5 or (len(series) >= 3 and n > 5):
            kind = "hbar"
    return kind, labels, series, unit


def _legend_html(series: list[tuple[str, list[float]]]) -> str:
    if len(series) <= 1:
        return ""
    items = []
    for idx, (name, _) in enumerate(series):
        color = PALETTE[idx % len(PALETTE)]
        items.append(
            f'<span class="chart-legend-item">'
            f'<i class="chart-swatch" style="background:{color}"></i>{_esc(name)}</span>'
        )
    return f'<div class="chart-legend">{"".join(items)}</div>'


def _render_hbar_svg(labels: list[str], series: list[tuple[str, list[float]]], unit: str) -> str:
    """Editorial label-above-bar horizontal bar chart: zero label truncation on mobile screens."""
    W = 368.0
    pad_x = 2.0
    bar_w = W - pad_x * 2
    all_vals = [v for _, vals in series for v in vals]
    vmin, vmax = min(all_vals), max(all_vals)
    has_neg = vmin < 0
    lo, hi, _ = _nice_bounds(vmin, vmax, include_zero=True, ticks=4)
    span = max(hi - lo, 1e-9)
    zero_x = pad_x + ((0.0 - lo) / span) * bar_w

    n_series = len(series)
    bar_h = 10.0 if n_series == 1 else (7.5 if n_series == 2 else 6.0)
    bar_gap = 3.5
    row_gap = 13.0 if n_series == 1 else 15.0
    label_h = 17.0
    row_h = label_h + n_series * bar_h + max(0, n_series - 1) * bar_gap + row_gap
    H = 6.0 + len(labels) * row_h + (8.0 if has_neg else 2.0)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W:g} {H:g}" '
        f'width="100%" style="display:block;overflow:visible">'
    ]
    y = 6.0
    for i, lbl in enumerate(labels):
        parts.append(
            f'<text x="{pad_x:g}" y="{y + 11.5:g}" font-size="11.5" font-weight="500" fill="#23262D" '
            f'font-family="PingFang SC,-apple-system,sans-serif">{_esc(lbl)}</text>'
        )
        if n_series == 1:
            v0 = series[0][1][i]
            val_col = PALETTE[1] if v0 < 0 else PALETTE[0]
            parts.append(
                f'<text x="{W - pad_x:g}" y="{y + 11.5:g}" text-anchor="end" font-size="11.5" font-weight="600" '
                f'fill="{val_col}" font-family="PingFang SC,-apple-system,sans-serif" '
                f'style="font-variant-numeric:tabular-nums">{_esc(_fmt_num(v0, unit))}</text>'
            )
        else:
            summary_vals = " / ".join(_fmt_num(vals[i], unit) for _, vals in series)
            parts.append(
                f'<text x="{W - pad_x:g}" y="{y + 11.5:g}" text-anchor="end" font-size="10.5" font-weight="500" '
                f'fill="#555961" font-family="PingFang SC,-apple-system,sans-serif" '
                f'style="font-variant-numeric:tabular-nums">{_esc(summary_vals)}</text>'
            )
        by = y + label_h
        for s_idx, (_, vals) in enumerate(series):
            v = vals[i]
            color = PALETTE[1] if (n_series == 1 and v < 0) else PALETTE[s_idx % len(PALETTE)]
            parts.append(
                f'<rect x="{pad_x:g}" y="{by:g}" width="{bar_w:g}" height="{bar_h:g}" rx="2" fill="#EFECE4"/>'
            )
            vx = pad_x + ((v - lo) / span) * bar_w
            x0 = min(zero_x, vx)
            bw = max(2.0 if v != 0 else 0.0, abs(vx - zero_x))
            if bw > 0:
                parts.append(
                    f'<rect x="{x0:g}" y="{by:g}" width="{bw:g}" height="{bar_h:g}" rx="2" fill="{color}"/>'
                )
            by += bar_h + bar_gap
        y += row_h

    if has_neg:
        parts.append(
            f'<line x1="{zero_x:g}" y1="4" x2="{zero_x:g}" y2="{H - 4:g}" stroke="#9A958B" stroke-width="1"/>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _render_bar_svg(labels: list[str], series: list[tuple[str, list[float]]], unit: str) -> str:
    """Editorial vertical bar chart (single or grouped multi-series) with clean gridlines."""
    W, H = 368.0, 212.0
    all_vals = [v for _, vals in series for v in vals]
    lo, hi, ticks = _nice_bounds(min(all_vals), max(all_vals), include_zero=True, ticks=4)
    span = max(hi - lo, 1e-9)

    y_tick_strs = [_fmt_num(t, "") for t in ticks]
    pad_l = max(30.0, min(54.0, max(_display_width(s) for s in y_tick_strs) * 6.2 + 8.0))
    pad_r, pad_t, pad_b = 10.0, 22.0, 30.0
    plot_w = W - pad_l - pad_r
    plot_h = H - pad_t - pad_b

    def y_of(v: float) -> float:
        return pad_t + (1.0 - (v - lo) / span) * plot_h

    zero_y = y_of(0.0)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W:g} {H:g}" '
        f'width="100%" style="display:block;overflow:visible">'
    ]
    for t, ts in zip(ticks, y_tick_strs):
        yy = y_of(t)
        is_zero = abs(t) < 1e-9
        stroke = "#8E897E" if is_zero else "#E6E1D6"
        dash = "" if is_zero else ' stroke-dasharray="2,3"'
        parts.append(f'<line x1="{pad_l:g}" y1="{yy:g}" x2="{W - pad_r:g}" y2="{yy:g}" stroke="{stroke}" stroke-width="1"{dash}/>')
        parts.append(
            f'<text x="{pad_l - 6:g}" y="{yy + 3.5:g}" text-anchor="end" font-size="9.5" fill="#767A82" '
            f'font-family="PingFang SC,-apple-system,sans-serif" style="font-variant-numeric:tabular-nums">{_esc(ts)}</text>'
        )

    n_cats = len(labels)
    n_ser = len(series)
    slot_w = plot_w / n_cats
    group_w = min(slot_w * 0.68, 44.0 * n_ser)
    inner_gap = 3.0 if n_ser > 1 else 0.0
    bw = max(6.0, (group_w - inner_gap * (n_ser - 1)) / n_ser)
    show_val_labels = (n_ser == 1) or (n_ser == 2 and n_cats <= 5)

    for i, lbl in enumerate(labels):
        cx = pad_l + (i + 0.5) * slot_w
        gx0 = cx - (bw * n_ser + inner_gap * (n_ser - 1)) * 0.5
        for s_idx, (_, vals) in enumerate(series):
            v = vals[i]
            bx = gx0 + s_idx * (bw + inner_gap)
            vy = y_of(v)
            by = min(zero_y, vy)
            bh = max(1.5 if v != 0 else 0.0, abs(vy - zero_y))
            color = PALETTE[1] if (n_ser == 1 and v < 0) else PALETTE[s_idx % len(PALETTE)]
            if bh > 0:
                parts.append(f'<rect x="{bx:g}" y="{by:g}" width="{bw:g}" height="{bh:g}" rx="2" fill="{color}"/>')
            if show_val_labels:
                ly = by - 5.0 if v >= 0 else by + bh + 11.0
                parts.append(
                    f'<text x="{bx + bw * 0.5:g}" y="{ly:g}" text-anchor="middle" font-size="9.5" font-weight="600" '
                    f'fill="{color}" font-family="PingFang SC,-apple-system,sans-serif" '
                    f'style="font-variant-numeric:tabular-nums">{_esc(_fmt_num(v, unit if n_ser == 1 else ""))}</text>'
                )
        parts.append(
            f'<text x="{cx:g}" y="{H - 8:g}" text-anchor="middle" font-size="10.5" fill="#464A52" '
            f'font-family="PingFang SC,-apple-system,sans-serif">{_esc(lbl)}</text>'
        )

    parts.append("</svg>")
    return "".join(parts)


def _render_line_svg(labels: list[str], series: list[tuple[str, list[float]]], unit: str) -> str:
    """Editorial multi-series line chart with clean axes, dashed grid, subtle area tint, and smart callouts."""
    W, H = 368.0, 218.0
    all_vals = [v for _, vals in series for v in vals]
    vmin, vmax = min(all_vals), max(all_vals)
    include_zero = (vmin <= 0 <= vmax) or (vmin > 0 and vmin / max(vmax, 1e-9) < 0.35)
    lo, hi, ticks = _nice_bounds(vmin, vmax, include_zero=include_zero, ticks=4)
    span = max(hi - lo, 1e-9)

    y_tick_strs = [_fmt_num(t, "") for t in ticks]
    pad_l = max(32.0, min(56.0, max(_display_width(s) for s in y_tick_strs) * 6.2 + 8.0))
    pad_r, pad_t, pad_b = 18.0, 26.0, 30.0
    plot_w = W - pad_l - pad_r
    plot_h = H - pad_t - pad_b
    n = len(labels)

    def x_of(i: int) -> float:
        return pad_l + (i / max(1, n - 1)) * plot_w

    def y_of(v: float) -> float:
        return pad_t + (1.0 - (v - lo) / span) * plot_h

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W:g} {H:g}" '
        f'width="100%" style="display:block;overflow:visible">'
    ]
    if len(series) == 1:
        parts.append(
            '<defs><linearGradient id="area-grad" x1="0" y1="0" x2="0" y2="1">'
            f'<stop offset="0%" stop-color="{PALETTE[0]}" stop-opacity="0.14"/>'
            f'<stop offset="100%" stop-color="{PALETTE[0]}" stop-opacity="0.01"/>'
            '</linearGradient></defs>'
        )

    for idx_t, (t, ts) in enumerate(zip(ticks, y_tick_strs)):
        yy = y_of(t)
        is_base = idx_t == 0 or abs(t) < 1e-9
        stroke = "#9A958B" if is_base else "#E6E1D6"
        dash = "" if is_base else ' stroke-dasharray="2,3"'
        parts.append(f'<line x1="{pad_l:g}" y1="{yy:g}" x2="{W - pad_r:g}" y2="{yy:g}" stroke="{stroke}" stroke-width="1"{dash}/>')
        parts.append(
            f'<text x="{pad_l - 6:g}" y="{yy + 3.5:g}" text-anchor="end" font-size="9.5" fill="#767A82" '
            f'font-family="PingFang SC,-apple-system,sans-serif" style="font-variant-numeric:tabular-nums">{_esc(ts)}</text>'
        )

    max_x_ticks = 6
    if n <= max_x_ticks:
        x_indices = list(range(n))
    else:
        step = max(1, math.ceil((n - 1) / (max_x_ticks - 1)))
        x_indices = list(range(0, n, step))
        if x_indices[-1] != n - 1:
            if n - 1 - x_indices[-1] < step * 0.55 and len(x_indices) > 1:
                x_indices[-1] = n - 1
            else:
                x_indices.append(n - 1)
    for i in x_indices:
        xx = x_of(i)
        anchor = "start" if i == 0 else ("end" if i == n - 1 else "middle")
        parts.append(
            f'<text x="{xx:g}" y="{H - 8:g}" text-anchor="{anchor}" font-size="10" fill="#464A52" '
            f'font-family="PingFang SC,-apple-system,sans-serif">{_esc(labels[i])}</text>'
        )

    all_series_pts = [[(x_of(i), y_of(v)) for i, v in enumerate(vals)] for _, vals in series]
    placed_labels: list[tuple[float, float]] = []
    for s_idx, (_, vals) in enumerate(series):
        color = PALETTE[s_idx % len(PALETTE)]
        pts = all_series_pts[s_idx]
        if len(series) == 1:
            base_y = y_of(lo)
            area_d = (
                f"M {pts[0][0]:g} {base_y:g} "
                + " ".join(f"L {px:g} {py:g}" for px, py in pts)
                + f" L {pts[-1][0]:g} {base_y:g} Z"
            )
            parts.append(f'<path d="{area_d}" fill="url(#area-grad)"/>')
        poly = " ".join(f"{px:g},{py:g}" for px, py in pts)
        parts.append(f'<polyline points="{poly}" fill="none" stroke="{color}" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>')

        if len(series) == 1 and n <= 7:
            annotate = set(range(n))
        else:
            max_i = max(range(n), key=lambda k: vals[k])
            min_i = min(range(n), key=lambda k: vals[k])
            annotate = {0, n - 1, max_i} if len(series) > 1 else {0, n - 1, max_i, min_i}

        for i, (px, py) in enumerate(pts):
            parts.append(f'<circle cx="{px:g}" cy="{py:g}" r="3.2" fill="#FFFFFF" stroke="{color}" stroke-width="2"/>')
            if i in annotate:
                has_point_just_above = any(
                    o_idx != s_idx and 0.0 <= (py - all_series_pts[o_idx][i][1]) < 22.0
                    for o_idx in range(len(series))
                )
                ly = (py + 15.0) if has_point_just_above else (py - 8.5)
                if ly < 11.0:
                    ly = py + 15.0
                elif ly > H - 18.0:
                    ly = py - 8.5
                for ox, oy in placed_labels:
                    if abs(px - ox) < 36.0 and abs(ly - oy) < 13.0:
                        ly = py + 15.5 if ly < py else py - 9.5
                placed_labels.append((px, ly))
                anchor = "start" if i == 0 else ("end" if i == n - 1 else "middle")
                lx = px + 4.0 if i == 0 else (px - 2.0 if i == n - 1 else px)
                parts.append(
                    f'<text x="{lx:g}" y="{ly:g}" text-anchor="{anchor}" font-size="9.5" font-weight="600" '
                    f'fill="{color}" stroke="#FFFFFF" stroke-width="3" paint-order="stroke" stroke-linejoin="round" '
                    f'font-family="PingFang SC,-apple-system,sans-serif" '
                    f'style="font-variant-numeric:tabular-nums">{_esc(_fmt_num(vals[i], unit if len(series) == 1 else ""))}</text>'
                )

    parts.append("</svg>")
    return "".join(parts)


def render_chart_block(chart: dict) -> str:
    """Render a chart card (title, subtitle, legend, deterministic SVG chart, footnote)."""
    cleaned = _clean_chart(chart)
    if not cleaned:
        return ""
    kind, labels, series, unit = cleaned
    if kind == "hbar":
        svg = _render_hbar_svg(labels, series, unit)
    elif kind == "bar":
        svg = _render_bar_svg(labels, series, unit)
    else:
        svg = _render_line_svg(labels, series, unit)

    title = strip_citations(chart.get("title"))
    subtitle = strip_citations(chart.get("subtitle"))
    footnote = strip_citations(chart.get("footnote"))
    head = (
        (f'<div class="viz-title">{_esc(title)}</div>' if title else "")
        + (f'<div class="viz-sub">{_esc(subtitle)}</div>' if subtitle else "")
        + _legend_html(series)
    )
    foot = f'<div class="viz-foot">{_esc(footnote)}</div>' if footnote else ""
    return f'<figure class="viz-card">{head}<div class="viz-body">{svg}</div>{foot}</figure>'


# ---- HTML Editorial Components ---------------------------------------------

def _render_flow_block(flow: dict) -> str:
    """Render a crisp vertical causal/structural flow diagram with optional K-shaped / dual split."""
    if not isinstance(flow, dict):
        return ""
    steps = [s for s in (flow.get("steps") or ()) if isinstance(s, dict) and strip_citations(s.get("title"))]
    split = flow.get("split") if isinstance(flow.get("split"), dict) else None
    if not steps and not split:
        return ""
    title = strip_citations(flow.get("title"))
    parts: list[str] = []
    if title:
        parts.append(f'<div class="viz-title">{_esc(title)}</div>')
    parts.append('<div class="flow-stack">')
    for idx, st in enumerate(steps):
        if idx > 0:
            parts.append('<div class="flow-arrow" aria-hidden="true">↓</div>')
        tone = str(st.get("tone") or "neutral").strip().lower()
        if tone not in ("neutral", "up", "down", "accent"):
            tone = "neutral"
        det = strip_citations(st.get("detail"))
        parts.append(
            f'<div class="flow-node tone-{tone}">'
            f'<div class="flow-node-title">{_esc(st["title"])}</div>'
            + (f'<div class="flow-node-detail">{_inline_md(det)}</div>' if det else "")
            + "</div>"
        )
    if split:
        li = [strip_citations(x) for x in (split.get("left_items") or ()) if strip_citations(x)]
        ri = [strip_citations(x) for x in (split.get("right_items") or ()) if strip_citations(x)]
        if li or ri:
            if steps:
                parts.append('<div class="flow-arrow" aria-hidden="true">↓</div>')
            parts.append(
                '<div class="flow-split">'
                '<div class="flow-branch branch-up">'
                f'<div class="branch-head">{_esc(split.get("left_title") or "分支 A")}</div>'
                f'<div class="branch-tags">{"".join(f"<span>{_esc(x)}</span>" for x in li)}</div></div>'
                '<div class="flow-branch branch-down">'
                f'<div class="branch-head">{_esc(split.get("right_title") or "分支 B")}</div>'
                f'<div class="branch-tags">{"".join(f"<span>{_esc(x)}</span>" for x in ri)}</div></div>'
                "</div>"
            )
    parts.append("</div>")
    return f'<div class="viz-card flow-card">{"".join(parts)}</div>'


def _render_table_block(tbl: dict) -> str:
    if not isinstance(tbl, dict):
        return ""
    headers = [strip_citations(h) for h in (tbl.get("headers") or ())]
    rows = [r for r in (tbl.get("rows") or ()) if isinstance(r, list) and any(strip_citations(c) for c in r)]
    if not headers or not rows:
        return ""
    ncols = len(headers)
    raw_aligns = tbl.get("alignments") or []
    aligns = [
        (raw_aligns[i] if i < len(raw_aligns) and raw_aligns[i] in ("left", "right", "center") else "left")
        for i in range(ncols)
    ]
    title = strip_citations(tbl.get("title"))
    footnote = strip_citations(tbl.get("footnote"))
    hi_last = bool(tbl.get("highlight_last")) and len(rows) > 1

    # a column of short row labels (≤ 6 chars) keeps them on one line
    lead_short = ncols >= 3 and all(len(strip_citations(c).replace("**", "")) <= 6
                                    for c in [headers[0], *(r[0] if r else "" for r in rows)])
    ths = "".join(f'<th class="al-{aligns[i]}">{_esc(headers[i])}</th>' for i in range(ncols))
    trs = []
    for r_idx, row in enumerate(rows):
        cls = ' class="row-total"' if (hi_last and r_idx == len(rows) - 1) else ""
        cells = []
        for i in range(ncols):
            val = row[i] if i < len(row) else ""
            num_cls = " num" if aligns[i] == "right" else ""
            cells.append(f'<td class="al-{aligns[i]}{num_cls}">{_inline_md(val)}</td>')
        trs.append(f"<tr{cls}>{''.join(cells)}</tr>")

    head = f'<div class="viz-title">{_esc(title)}</div>' if title else ""
    foot = f'<div class="viz-foot">{_esc(footnote)}</div>' if footnote else ""
    return (
        f'<figure class="viz-card table-card">{head}'
        f'<table class="ed-table{" wide" if ncols >= 5 else ""}{" lead-nowrap" if lead_short else ""}"><thead><tr>{ths}</tr></thead>'
        f'<tbody>{"".join(trs)}</tbody></table>{foot}</figure>'
    )


# ---- Markdown draft → blocks -------------------------------------------------
#
# The analyst model writes a free-form Markdown summary; these few conventions drive the editorial components:
#   `# 标题` (first one)            → masthead title;   a `> 一句话` right after it → subtitle
#   text before the first `##`     → overview box (paragraphs → lead, lists → takeaway cards)
#   `## 一、……`                     → numbered section (the "一、" is dropped, the section number shows instead)
#   last `## 最值得带走的地方`        → closing box
#   GFM tables                      → three-line tables (numeric columns right-aligned)
#   a line `A → B → C`, or lines split by a lone `↓` → flow diagram
#   ```chart {json}```               → deterministic SVG chart (`render_chart_block`)
#   `###`, lists (nested), `>` quotes, **bold**, `code` → editorial body styles

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST_RE = re.compile(r"^(\s*)([-*+•]|\d{1,2}[.)、])\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)\s*([\w-]*)\s*$")
_HR_RE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_SEC_NUM_RE = re.compile(r"^(?:第?[一二三四五六七八九十百零〇]+[、.．:：]|\d{1,2}[、.．:：)]\s*)\s*")
_ARROW_RE = re.compile(r"\s*(?:→|⟶|->|=>)\s*")
_DOWN_ARROWS = {"↓", "⬇", "⇓", "⬇️", "|", "V", "v"}
_CLOSING_RE = re.compile(r"最值得带走|核心启发|延伸思考|深层思考")
_REFS_RE = re.compile(r"^(?:参考来源|参考资料|资料来源|参考文献|来源|references?|sources?)\s*$", re.I)
_NUMERIC_CELL_RE = re.compile(
    r"^[\s+\-−–~约≈<>≤≥]*[$¥€£]?\d[\d,.]*\s*[%％‰]?\s*[万亿千百十]*\s*[a-zA-Z元美港人倍个点年月日天周时分秒岁次家只台辆吨]{0,3}"
    r"(\s*[–\-~至/]\s*[$¥€£]?\d[\d,.]*\s*[%％‰]?\s*[万亿千百十]*\s*[a-zA-Z元美港人倍个点年月日天周时分秒岁次家只台辆吨]{0,3})?\s*$"
)
_MAX_FLOW_STEP = 40


def _join_lines(lines: list[str]) -> str:
    """Join soft-wrapped lines: a space only between two ASCII words, nothing between CJK."""
    out = ""
    for ln in (x.strip() for x in lines):
        if not ln:
            continue
        if out and out[-1].isascii() and out[-1].isalnum() and ln[0].isascii() and ln[0].isalnum():
            out += " "
        out += ln
    return out


def _flow_from_text(text: str) -> dict | None:
    """`前缀：A → B → C` (3+ short steps) → a flow dict, else None."""
    plain = text.replace("**", "").strip()
    parts = [p.strip(" 。；;，,") for p in _ARROW_RE.split(plain)]
    if len(parts) < 3:
        return None
    title = ""
    head = parts[0]
    for sep in ("：", ": "):  # not a bare ":" — "0:1 原创" and "09:30 跳水" are steps, not titles
        if sep in head:
            title, parts[0] = (x.strip() for x in head.rsplit(sep, 1))
            break
    if not all(parts) or any(len(p) > _MAX_FLOW_STEP or "。" in p for p in parts) or len(title) > 40:
        return None
    return _flow_dict(title, parts)


def _flow_dict(title: str, steps: list[str]) -> dict:
    n = len(steps)
    return {
        "title": title,
        "steps": [{"title": s, "detail": "", "tone": "accent" if i == n - 1 else "neutral"} for i, s in enumerate(steps)],
        "split": None,
    }


def _flow_from_lines(lines: list[str]) -> dict | None:
    """Vertical flow: lines separated by a lone `↓`."""
    if not any(ln.strip() in _DOWN_ARROWS for ln in lines):
        return None
    steps, cur = [], []
    for ln in lines:
        if ln.strip() in _DOWN_ARROWS:
            if cur:
                steps.append(_join_lines(cur).replace("**", ""))
            cur = []
        elif ln.strip():
            cur.append(ln)
    if cur:
        steps.append(_join_lines(cur).replace("**", ""))
    steps = [s for s in steps if s]
    if len(steps) < 2 or any(len(s) > 80 for s in steps):
        return None
    return _flow_dict("", steps)


def _split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", s)]


def _table_dict(header: list[str], sep: str, rows: list[list[str]], title: str = "") -> dict:
    n = len(header)
    rows = [(r + [""] * n)[:n] for r in rows]
    specs = _split_row(sep)
    aligns = []
    for i in range(n):
        spec = specs[i] if i < len(specs) else ""
        if spec.startswith(":") and spec.endswith(":"):
            aligns.append("center")
        elif spec.endswith(":"):
            aligns.append("right")
        elif spec.startswith(":"):
            aligns.append("left")
        else:
            col = [r[i].replace("**", "") for r in rows if r[i].strip() and r[i].strip() not in ("-", "—", "–")]
            aligns.append("right" if col and i > 0 and all(_NUMERIC_CELL_RE.match(c) for c in col) else "left")
    return {"title": title, "headers": header, "alignments": aligns, "rows": rows, "highlight_last": False, "footnote": ""}


def parse_blocks(lines: list[str]) -> list[tuple]:
    """Markdown lines → editorial blocks: ("p", text) ("h3", text) ("quote", text) ("list", ordered, [(level, text)])
    ("table", dict) ("flow", dict) ("chart", dict)."""
    blocks: list[tuple] = []
    para: list[str] = []

    def flush() -> None:
        if not para:
            return
        flow = _flow_from_lines(para)
        if flow:
            blocks.append(("flow", flow))
        else:
            text = _join_lines(para)
            flow = _flow_from_text(text) if len(para) == 1 else None
            blocks.append(("flow", flow) if flow else ("p", text))
        para.clear()

    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        s = line.strip()
        if m := _FENCE_RE.match(line):
            flush()
            fence, lang = m.group(1), m.group(2).lower()
            body = []
            i += 1
            while i < n and not lines[i].strip().startswith(fence):
                body.append(lines[i])
                i += 1
            i += 1
            if lang == "chart":
                try:
                    chart = json.loads("\n".join(body))
                except ValueError:
                    chart = None
                if isinstance(chart, dict) and _clean_chart(chart):
                    blocks.append(("chart", chart))
            elif any(x.strip() for x in body):
                blocks.append(("p", _join_lines(body)))
            continue
        if not s:
            flush()
            i += 1
            continue
        if m := _HEADING_RE.match(s):
            flush()
            blocks.append(("h3", m.group(2)))
            i += 1
            continue
        if _HR_RE.match(s):
            flush()
            i += 1
            continue
        if "|" in s and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]) and not _LIST_RE.match(line):
            flush()
            title = ""
            if blocks and blocks[-1][0] == "p":
                prev = blocks[-1][1].strip().rstrip("：: ")
                # a whole-bold short line (**表标题** or **表标题**：), not a sentence with bold words in it
                if prev.startswith("**") and prev.endswith("**") and "**" not in prev[2:-2] and len(prev) <= 40:
                    title = prev[2:-2].strip("：: ")
                    blocks.pop()
            header, sep = _split_row(line), lines[i + 1]
            rows = []
            i += 2
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_row(lines[i]))
                i += 1
            if rows:
                blocks.append(("table", _table_dict(header, sep, rows, title)))
            continue
        if s.startswith(">"):
            flush()
            quote = []
            while i < n and lines[i].strip().startswith(">"):
                quote.append(lines[i].strip()[1:])
                i += 1
            blocks.append(("quote", _join_lines(quote)))
            continue
        if m := _LIST_RE.match(line):
            flush()
            ordered = m.group(2)[0].isdigit()
            base = len(m.group(1).expandtabs(4))
            items: list[list] = []
            while i < n:
                ln = lines[i]
                lm = _LIST_RE.match(ln)
                if lm:
                    indent = len(lm.group(1).expandtabs(4))
                    items.append([1 if indent - base >= 2 else 0, lm.group(3).strip()])
                elif ln.strip() and items and (ln[:1] in (" ", "\t")):
                    items[-1][1] = _join_lines([items[-1][1], ln])
                else:
                    break
                i += 1
            blocks.append(("list", ordered, [(lv, t) for lv, t in items if t]))
            continue
        para.append(line)
        i += 1
    flush()
    return blocks


def parse_draft(md: str) -> dict:
    """Split the Markdown draft into {title, subtitle, intro, sections: [{heading, blocks}], closing}."""
    lines = strip_links_md(md).splitlines()
    title, subtitle = "", ""
    chunks: list[tuple[str, list[str]]] = [("", [])]
    fence = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        if fence or (fm := _FENCE_RE.match(line)):  # a "# 注释" inside a code block is no heading
            if not fence:
                fence = fm.group(1)
            elif line.strip().startswith(fence):
                fence = ""
            chunks[-1][1].append(line)
            i += 1
            continue
        m = _HEADING_RE.match(line.strip())
        if m and len(m.group(1)) == 1 and not title and not any(x.strip() for _, ls in chunks for x in ls):
            title = m.group(2).strip()
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and lines[j].strip().startswith(">"):
                sub = []
                while j < len(lines) and lines[j].strip().startswith(">"):
                    sub.append(lines[j].strip()[1:])
                    j += 1
                subtitle = _join_lines(sub)
                i = j
                continue
        elif m and len(m.group(1)) <= 2:
            chunks.append((m.group(2).strip(), []))
        else:
            chunks[-1][1].append(line)
        i += 1
    intro = parse_blocks(chunks[0][1])
    sections = [{"heading": _SEC_NUM_RE.sub("", h).strip() or h, "blocks": parse_blocks(ls)} for h, ls in chunks[1:]]
    sections = [s for s in sections if s["heading"] or s["blocks"]]
    # a reference list the model added at the end repeats the footer's REFERENCES (and hides the closing section)
    while sections and _REFS_RE.match(sections[-1]["heading"]):
        sections.pop()
    closing = None
    if sections and _CLOSING_RE.search(sections[-1]["heading"]):
        closing = sections.pop()
    return {"title": title, "subtitle": subtitle, "intro": intro, "sections": sections, "closing": closing}


def _render_list(ordered: bool, items: list[tuple[int, str]], cls: str = "ed-bullets") -> str:
    lis, num = [], 0
    for level, text in items:
        if level == 0 and ordered:
            num += 1
            lis.append(f'<li class="ol"><span class="li-num">{num}.</span>{_inline_md(text)}</li>')
        else:
            sub = ' class="sub"' if level else ""
            lis.append(f"<li{sub}>{_inline_md(text)}</li>")
    return f'<ul class="{cls}">{"".join(lis)}</ul>'


def _render_blocks(blocks: list[tuple], *, overview: bool = False) -> str:
    out = []
    for b in blocks:
        kind = b[0]
        if kind == "p":
            out.append(f'<p class="{"summary-lead" if overview else "ed-p"}">{_inline_md(b[1])}</p>')
        elif kind == "h3":
            out.append(f'<h3 class="ed-h3">{_inline_md(b[1])}</h3>')
        elif kind == "quote":
            out.append(f'<blockquote class="ed-quote">{_inline_md(b[1])}</blockquote>')
        elif kind == "list":
            if overview:
                out.append('<ul class="takeaway-list">' + "".join(
                    f'<li class="{"sub" if lv else ""}">{_inline_md(t)}</li>' for lv, t in b[2]) + "</ul>")
            else:
                out.append(_render_list(b[1], b[2]))
        elif kind == "table":
            out.append(_render_table_block(b[1]))
        elif kind == "flow":
            out.append(_render_flow_block(b[1]))
        elif kind == "chart":
            out.append(render_chart_block(b[1]))
    return "".join(out)


_CSS = """
:root {
  --paper: #FAF9F6;
  --surface: #FFFFFF;
  --tint: #F3EFE6;
  --ink: #181A1F;
  --ink-2: #343840;
  --muted: #6C707A;
  --navy: #1B3B5A;
  --terracotta: #B84A39;
  --sage: #2F6652;
  --rule: #DDD7CA;
  --rule-strong: #181A1F;
  --serif: "Songti SC", "STSong", "Noto Serif SC", "Source Han Serif SC", Georgia, serif;
  --sans: "PingFang SC", -apple-system, "Hiragino Sans GB", "Helvetica Neue", sans-serif;
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--paper);
  color: var(--ink);
  font-family: var(--sans);
  -webkit-font-smoothing: antialiased;
  text-rendering: optimizeLegibility;
}
#report-root {
  width: 100%;
  background: var(--paper);
  padding: 0 22px 28px 22px;
  overflow-wrap: break-word;
  word-break: break-word;
}
.top-bar {
  height: 4px;
  margin: 0 -22px 18px -22px;
  background: var(--navy);
}
.masthead {
  padding-bottom: 15px;
  border-bottom: 1.5px solid var(--rule-strong);
}
.eyebrow-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 9px;
}
.eyebrow {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.14em;
  color: var(--navy);
  text-transform: uppercase;
}
.brand-mark {
  font-size: 10px;
  letter-spacing: 0.1em;
  color: var(--muted);
  font-weight: 500;
}
h1.title {
  margin: 0 0 9px 0;
  font-family: var(--serif);
  font-size: 23.5px;
  font-weight: 700;
  line-height: 1.32;
  letter-spacing: -0.01em;
  color: var(--ink);
}
.subtitle {
  margin: 0 0 10px 0;
  font-size: 13.8px;
  line-height: 1.62;
  color: var(--ink-2);
}
.source-meta {
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

/* Executive Summary */
.summary-box {
  margin-top: 16px;
  padding: 14px 15px 13px 15px;
  background: var(--tint);
  border-left: 3px solid var(--navy);
  border-radius: 0 3px 3px 0;
}
.box-kicker {
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--navy);
  margin-bottom: 7px;
}
.summary-lead {
  margin: 0;
  font-size: 14px;
  line-height: 1.72;
  color: var(--ink);
}
.takeaway-list {
  margin: 11px 0 0 0;
  padding: 10px 0 0 0;
  list-style: none;
  border-top: 1px solid #DFD9CB;
}
.takeaway-list li {
  position: relative;
  padding-left: 16px;
  margin-bottom: 6px;
  font-size: 13.4px;
  line-height: 1.62;
  color: var(--ink-2);
}
.takeaway-list li:last-child { margin-bottom: 0; }
.summary-box .viz-card {
  margin: 13px 0 2px 0;
}
.takeaway-list li::before {
  content: "";
  position: absolute;
  left: 2px;
  top: 8.5px;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--navy);
}
strong { color: var(--ink); font-weight: 600; }
code {
  font-family: Menlo, monospace;
  font-size: 0.9em;
  background: rgba(27, 59, 90, 0.07);
  padding: 1px 4px;
  border-radius: 2px;
}

/* Editorial Sections */
.ed-section {
  margin-top: 22px;
}
.sec-header {
  padding-bottom: 7px;
  margin-bottom: 11px;
  border-bottom: 1px solid var(--rule);
}
.sec-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 3px;
}
.sec-num {
  font-family: var(--serif);
  font-size: 12px;
  font-weight: 700;
  color: var(--terracotta);
  font-variant-numeric: tabular-nums;
}
.sec-kicker {
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.08em;
  color: var(--muted);
}
h2.sec-heading {
  margin: 0;
  font-family: var(--serif);
  font-size: 17.5px;
  font-weight: 700;
  line-height: 1.35;
  color: var(--ink);
}
.ed-p {
  margin: 0 0 9px 0;
  font-size: 14.2px;
  line-height: 1.74;
  color: var(--ink-2);
  text-align: left;
}
.ed-p:last-child { margin-bottom: 0; }
.ed-bullets {
  margin: 7px 0 11px 0;
  padding: 0;
  list-style: none;
}
.ed-bullets li {
  position: relative;
  padding-left: 14px;
  margin-bottom: 5.5px;
  font-size: 13.8px;
  line-height: 1.66;
  color: var(--ink-2);
}
.ed-bullets li::before {
  content: "–";
  position: absolute;
  left: 0;
  top: 0;
  color: var(--navy);
  font-weight: 700;
}

.ed-bullets li.ol { padding-left: 20px; }
.ed-bullets li.ol::before { content: none; }
.li-num {
  position: absolute;
  left: 0;
  top: 0;
  color: var(--navy);
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}
.ed-bullets li.sub { margin-left: 16px; font-size: 13.4px; }
.ed-bullets li.sub::before { content: "·"; }
.takeaway-list li.sub { margin-left: 14px; font-size: 12.8px; }
.takeaway-list li.sub::before { background: #9AA6B2; }
.summary-lead + .summary-lead { margin-top: 8px; }
.summary-box .ed-h3 { margin-top: 12px; }
.ed-h3 {
  margin: 14px 0 6px 0;
  font-size: 14.6px;
  font-weight: 700;
  line-height: 1.45;
  color: var(--ink);
}
.ed-quote {
  margin: 10px 0 12px 0;
  padding: 2px 0 2px 11px;
  border-left: 2.5px solid var(--terracotta);
  font-family: var(--serif);
  font-size: 14.6px;
  line-height: 1.66;
  color: var(--ink);
}
.closing-box .ed-bullets li, .closing-box .ed-h3 { font-size: 13.6px; }

/* Visualization, Flow & Table Cards */
.viz-card {
  margin: 13px 0;
  padding: 12px 12px 11px 12px;
  background: var(--surface);
  border: 1px solid var(--rule);
  border-radius: 3px;
  min-width: 0;
}
.viz-title {
  font-size: 12.8px;
  font-weight: 700;
  color: var(--ink);
  line-height: 1.38;
  margin-bottom: 4px;
}
.viz-sub {
  font-size: 11px;
  color: var(--muted);
  line-height: 1.4;
  margin-bottom: 7px;
}
.chart-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin: 4px 0 8px 0;
}
.chart-legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  color: var(--ink-2);
}
.chart-swatch {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 1.5px;
}
.viz-body { margin-top: 4px; }
.viz-foot {
  margin-top: 7px;
  padding-top: 6px;
  border-top: 1px solid #EFECE4;
  font-size: 10.5px;
  line-height: 1.42;
  color: var(--muted);
}

/* Flow / Logic Diagram */
.flow-stack {
  margin-top: 7px;
  display: flex;
  flex-direction: column;
  align-items: stretch;
}
.flow-node {
  padding: 8px 11px;
  border-radius: 2px;
  background: #FAF9F6;
  border: 1px solid #E2DDD1;
  border-left: 3px solid #969084;
}
.flow-node.tone-accent {
  background: #F0F4F8;
  border-color: #C7D4E0;
  border-left-color: var(--navy);
}
.flow-node.tone-up {
  background: #EFF5F2;
  border-color: #C7DCD3;
  border-left-color: var(--sage);
}
.flow-node.tone-down {
  background: #FAF0EE;
  border-color: #E6CFCB;
  border-left-color: var(--terracotta);
}
.flow-node-title {
  font-size: 12.5px;
  font-weight: 700;
  color: var(--ink);
  line-height: 1.38;
}
.flow-node-detail {
  margin-top: 2px;
  font-size: 11.8px;
  line-height: 1.5;
  color: var(--ink-2);
}
.flow-arrow {
  text-align: center;
  font-size: 12px;
  line-height: 1.3;
  color: #8E897E;
  font-weight: 700;
  margin: 2px 0;
}
.flow-split {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 8px;
}
.flow-branch {
  padding: 8px 9px;
  border-radius: 2px;
  background: #FAF9F6;
  border: 1px solid #E2DDD1;
  border-top: 2.5px solid var(--navy);
  min-width: 0;
}
.flow-branch.branch-up { border-top-color: var(--sage); background: #F3F8F5; }
.flow-branch.branch-down { border-top-color: var(--terracotta); background: #FBF3F1; }
.branch-head {
  font-size: 11.8px;
  font-weight: 700;
  margin-bottom: 6px;
  color: var(--ink);
}
.branch-up .branch-head { color: var(--sage); }
.branch-down .branch-head { color: var(--terracotta); }
.branch-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.branch-tags span {
  font-size: 11px;
  line-height: 1.35;
  padding: 2px 6px;
  background: #FFFFFF;
  border: 1px solid #E2DDD1;
  border-radius: 2px;
  color: var(--ink-2);
}

/* Academic Three-Line Table */
.ed-table {
  width: 100%;
  border-collapse: collapse;
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.48;
  border-top: 1.5px solid var(--rule-strong);
  border-bottom: 1.5px solid var(--rule-strong);
  table-layout: auto;
}
.ed-table th {
  padding: 7px 6px;
  font-weight: 600;
  font-size: 11.4px;
  color: var(--ink);
  border-bottom: 1px solid #969084;
  background: #F8F6F0;
  vertical-align: bottom;
}
.ed-table td {
  padding: 6.5px 6px;
  color: var(--ink-2);
  border-bottom: 1px solid #ECE7DC;
  vertical-align: top;
  word-break: break-word;
}
.ed-table tbody tr:last-child td { border-bottom: none; }
.ed-table tr.row-total td {
  font-weight: 600;
  color: var(--ink);
  background: #F4F1EA;
  border-top: 1px solid #BDB7AA;
}
.al-left { text-align: left; }
.al-right { text-align: right; }
.al-center { text-align: center; }
.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
/* short row labels (地方政府 / 产业路径) stay on one line instead of being squeezed by long cells */
.ed-table.lead-nowrap th:first-child, .ed-table.lead-nowrap td:first-child { white-space: nowrap; }
.ed-table.wide { font-size: 10.8px; }
.ed-table.wide th { font-size: 10.4px; padding: 6px 4px; }
.ed-table.wide td { padding: 5.5px 4px; }
.ed-table.wide .num { white-space: normal; }

/* Pagination (long reports sent as a set of images) */
.run-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 8px;
  border-bottom: 1.5px solid var(--rule-strong);
  font-size: 11px;
  color: var(--muted);
  letter-spacing: 0.04em;
}
.run-title {
  font-family: var(--serif);
  font-weight: 700;
  color: var(--ink-2);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.run-page { flex: none; font-variant-numeric: tabular-nums; }
.run-head + .ed-section { margin-top: 16px; }
.page-next {
  margin-top: 22px;
  padding-top: 9px;
  border-top: 1px solid var(--rule);
  text-align: center;
  font-size: 11px;
  letter-spacing: 0.08em;
  color: var(--muted);
}

/* Closing Editorial Perspective */
.closing-box {
  margin-top: 22px;
  padding: 15px 15px 14px 15px;
  background: #F2EFE7;
  border-top: 2px solid var(--rule-strong);
  border-bottom: 1px solid var(--rule);
}
.closing-heading {
  margin: 0 0 10px 0;
  font-family: var(--serif);
  font-size: 17px;
  font-weight: 700;
  color: var(--ink);
}
.closing-box .ed-p {
  font-size: 13.6px;
  line-height: 1.7;
}

/* Sources Footer */
.doc-footer {
  margin-top: 20px;
  padding-top: 12px;
  border-top: 1.5px solid var(--rule-strong);
}
.src-heading {
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.1em;
  color: var(--muted);
  margin-bottom: 6px;
}
.src-list {
  margin: 0;
  padding: 0 0 0 16px;
  font-size: 11px;
  line-height: 1.56;
  color: var(--muted);
}
.src-list li { margin-bottom: 3px; }
.src-label { color: var(--ink-2); font-weight: 500; }
.colophon {
  margin-top: 11px;
  padding-top: 8px;
  border-top: 1px solid var(--rule);
  display: flex;
  justify-content: space-between;
  font-size: 10px;
  color: #8E9199;
  letter-spacing: 0.04em;
}
"""


# ---- Units, pages and the HTML document --------------------------------------
#
# The report is a flat list of units (masthead, overview, each section's header and each of its blocks, closing,
# footer). One measure pass lays them all out; when the whole would be taller than one image WeChat decodes well,
# the units are grouped into pages at block boundaries and every page is rendered as its own image (sent together
# as one set).

MAX_PAGE_PX = 5250           # physical height per image: about 3 phone screens, so even a long report stays
                             # within one set of nine (WeChat's limit per send)
                             # (the hard limit is far higher: 880 × 17634 sent fine, 880 × 24146 hit image_decode_limit)
_PAGE_CHROME = 240           # logical px a page spends on its running head, a continued header, "next" marker, padding
_UNIT_RE = re.compile(r"^<(\w+)")


def _mark(html: str) -> str:
    """Tag a unit's root element `data-u` so the measure pass can find its top."""
    return _UNIT_RE.sub(r"<\1 data-u", html, count=1)


def _sec_header(idx: int, heading: str, *, cont: bool = False) -> str:
    return (
        f'<div class="sec-header{" cont" if cont else ""}">'
        f'<div class="sec-meta"><span class="sec-num">{idx:02d}</span>'
        + ('<span class="sec-kicker">· 续</span>' if cont else "")
        + "</div>"
        + (f'<h2 class="sec-heading">{_inline_md(heading)}</h2>' if heading else "")
        + "</div>"
    )


def _units(doc: dict, *, sources, generated_at: str) -> list[dict]:
    units: list[dict] = []
    if doc["intro"]:
        units.append({"kind": "summary", "html": (
            '<section class="summary-box">'
            '<div class="box-kicker">核心观点总览 · OVERVIEW</div>'
            + _render_blocks(doc["intro"], overview=True)
            + "</section>")})
    for idx, sec in enumerate(doc["sections"], start=1):
        heading = strip_citations(sec["heading"])
        units.append({"kind": "sec_head", "sec": idx, "heading": heading, "html": _sec_header(idx, heading)})
        for b in sec["blocks"]:
            html = _render_blocks([b])
            if html:
                units.append({"kind": "block", "block": b[0], "sec": idx, "heading": heading, "html": html})
    if doc["closing"]:
        units.append({"kind": "closing", "html": (
            f'<section class="closing-box"><h2 class="closing-heading">{_inline_md(doc["closing"]["heading"])}</h2>'
            + _render_blocks(doc["closing"]["blocks"])
            + "</section>")})
    src_html = ""
    srcs = [s for s in (sources or ()) if isinstance(s, dict) and strip_citations(s.get("label"))]
    if srcs:
        li = []
        for s in srcs[:8]:
            det = strip_citations(s.get("detail"))
            li.append(f'<li><span class="src-label">{_esc(s["label"])}</span>' + (f" · {_esc(det)}" if det else "") + "</li>")
        src_html = f'<div class="src-heading">参考来源 · REFERENCES</div><ol class="src-list">{"".join(li)}</ol>'
    colophon_right = _esc(generated_at) if generated_at else "DEEP ANALYSIS"
    units.append({"kind": "footer", "html": (
        '<footer class="doc-footer">'
        + src_html
        + f'<div class="colophon"><span>深度分析 · 研报精读</span><span>{colophon_right}</span></div>'
        + "</footer>")})
    return units


def _page_html(units: list[dict], *, title: str, category: str, subtitle: str, source_meta: str,
               page: int = 1, pages: int = 1, mark: bool = False) -> str:
    """One self-contained HTML page: the masthead on page 1, a running head on later pages; consecutive units of
    one section share a `<section>`, and a page that opens mid-section repeats its header as 「续」."""
    parts = ['<div class="top-bar"></div>']
    if page == 1:
        parts.append(
            '<header class="masthead">'
            f'<div class="eyebrow-row"><span class="eyebrow">{_esc(category)}</span>'
            f'<span class="brand-mark">{f"{page} / {pages}" if pages > 1 else "DEEP BRIEF"}</span></div>'
            f'<h1 class="title">{_esc(title)}</h1>'
            + (f'<p class="subtitle">{_inline_md(subtitle)}</p>' if subtitle else "")
            + (f'<div class="source-meta">{_esc(source_meta)}</div>' if source_meta else "")
            + "</header>"
        )
    else:
        parts.append(f'<div class="run-head"><span class="run-title">{_esc(title)}</span>'
                     f'<span class="run-page">{page} / {pages}</span></div>')
    open_sec = None
    for u in units:
        sec = u.get("sec")
        if sec != open_sec and open_sec is not None:
            parts.append("</section>")
            open_sec = None
        if sec is not None and open_sec is None:
            parts.append('<section class="ed-section">')
            open_sec = sec
            if u["kind"] != "sec_head":
                parts.append(_sec_header(sec, u.get("heading") or "", cont=True))
        parts.append(_mark(u["html"]) if mark else u["html"])
    if open_sec is not None:
        parts.append("</section>")
    if page < pages:
        parts.append(f'<div class="page-next">下一张继续 · {page} / {pages}</div>')
    return (
        "<!doctype html>"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:;">'
        f"<title>{_esc(title)}</title>"
        f"<style>{_CSS}</style></head><body>"
        '<article id="report-root">'
        + "".join(parts)
        + "</article></body></html>"
    )


def _doc_parts(md: str, *, category: str, source_meta: str, sources, fallback_title: str, generated_at: str):
    doc = parse_draft(md)
    meta = {
        "title": strip_citations(doc["title"]) or strip_citations(fallback_title) or "深度分析报告",
        "category": strip_citations(category) or "深度研报",
        "subtitle": strip_citations(doc["subtitle"]),
        "source_meta": strip_citations(source_meta),
    }
    return _units(doc, sources=sources, generated_at=generated_at), meta


def build_html(md: str, *, category: str = "", source_meta: str = "", sources: list[dict] | tuple = (),
               fallback_title: str = "", generated_at: str = "") -> str:
    """The whole report as one self-contained, offline editorial HTML document (no pagination)."""
    units, meta = _doc_parts(md, category=category, source_meta=source_meta, sources=sources,
                             fallback_title=fallback_title, generated_at=generated_at)
    return _page_html(units, **meta)


def paginate(heights: list[float], heads: set[int], first_budget: float, budget: float) -> list[list[int]]:
    """Group unit indexes into pages: page 1 holds at most `first_budget` logical px of units (the masthead takes the
    rest), later pages `budget`. Breaks only between units and never leaves a section header (`heads`) last on a
    page; a unit taller than a page gets a page of its own."""
    pages: list[list[int]] = []
    cur: list[int] = []
    acc = 0.0
    for i, h in enumerate(heights):
        if cur and acc + h > (budget if pages else first_budget):
            carry: list[int] = []
            while len(cur) > 1 and cur[-1] in heads:
                carry.insert(0, cur.pop())
            pages.append(cur)
            cur, acc = carry, sum(heights[j] for j in carry)
        cur.append(i)
        acc += h
    if cur:
        pages.append(cur)
    return pages


def render_report(
    md: str,
    *,
    category: str = "",
    source_meta: str = "",
    sources: list[dict] | tuple = (),
    fallback_title: str = "",
    width: int = 440,
    scale: float = 2.0,
    generated_at: str = "",
    timeout: float = 45.0,
) -> list[webrender.RenderedImage]:
    """Render the Markdown draft to high-DPI PNG pages via native macOS WKWebView: one image when it fits within
    `MAX_PAGE_PX`, else several split at block boundaries (sent together as one set)."""
    units, meta = _doc_parts(md, category=category, source_meta=source_meta, sources=sources,
                             fallback_title=fallback_title, generated_at=generated_at)
    page_height = MAX_PAGE_PX / max(1.0, float(scale))
    whole = _page_html(units, **meta, mark=True)
    total, tops = webrender.measure_html(whole, width=width, timeout=timeout)
    if total <= page_height or len(tops) != len(units):
        return [webrender.render_html(whole, title=meta["title"], width=width, scale=scale, timeout=timeout)]
    heights = [(tops[i + 1] if i + 1 < len(tops) else total) - tops[i] for i in range(len(tops))]
    # section headers and ### subheadings never end a page: they move on with the block they introduce
    heads = {i for i, u in enumerate(units) if u["kind"] == "sec_head" or u.get("block") == "h3"}
    # the masthead sits above the first unit, on page 1 only
    first_budget, budget = page_height - tops[0] - _PAGE_CHROME / 2, page_height - _PAGE_CHROME
    groups = paginate(heights, heads, first_budget, budget)
    # two pages would go out as two separate pictures (WeChat merges three or more): make it three shorter ones
    want = 3 if len(groups) == 2 else len(groups)
    # even the pages out (no short last page): the smallest shared budget that still fits in as many pages
    n = want
    if n > 1:
        for f in (1.02, 1.05, 1.08, 1.12, 1.16, 1.2, 1.25, 1.3):
            even = (sum(heights) + tops[0]) / n * f
            if even >= budget:
                break
            balanced = paginate(heights, heads, min(first_budget, even - tops[0]), even)
            if len(balanced) == n:
                groups = balanced
                break
            if len(balanced) < n and n > len(groups):  # three wanted but the blocks only split in two
                break
    images = []
    for p, idxs in enumerate(groups, start=1):
        html_doc = _page_html([units[i] for i in idxs], **meta, page=p, pages=len(groups))
        images.append(webrender.render_html(html_doc, title=meta["title"], width=width, scale=scale, timeout=timeout))
    return images


def _block_text(b: tuple) -> str:
    if b[0] in ("p", "h3", "quote"):
        return strip_citations(b[1])
    if b[0] == "list":
        return "；".join(strip_citations(t) for _, t in b[2])
    return ""


def report_to_history_text(md: str, *, source_meta: str = "", fallback_title: str = "", max_chars: int = 2800) -> str:
    """Compact digest of the sent report stored in `bot.db` so follow-up questions remember its details."""
    doc = parse_draft(md)
    lines: list[str] = []
    title = strip_citations(doc["title"]) or strip_citations(fallback_title) or "深度分析报告"
    lines.append(f"[图片] 【深度分析】{title}")
    if sm := strip_citations(source_meta):
        lines.append(f"来源：{sm}")
    if doc["subtitle"]:
        lines.append(f"主线：{strip_citations(doc['subtitle'])}")
    lead = [_block_text(b) for b in doc["intro"] if b[0] == "p"]
    if lead:
        lines.append("总览：" + " ".join(x for x in lead if x)[:400])
    points = [strip_citations(t) for b in doc["intro"] if b[0] == "list" for lv, t in b[2] if lv == 0]
    if points:
        lines.append("核心判断：" + " | ".join(points[:12]))
    for idx, sec in enumerate(doc["sections"], start=1):
        h = strip_citations(sec["heading"])
        first = next((t for t in map(_block_text, sec["blocks"]) if t), "")
        marks = []
        for b in sec["blocks"]:
            if b[0] == "table" and b[1].get("headers"):
                marks.append("表《" + (b[1].get("title") or "/".join(b[1]["headers"][:3])) + "》")
            elif b[0] == "flow":
                marks.append("链条《" + " → ".join(s["title"] for s in b[1]["steps"][:5]) + "》")
            elif b[0] == "chart":
                marks.append(f"图《{strip_citations(b[1].get('title'))}》")
        tail = f"（含{'、'.join(marks[:3])}）" if marks else ""
        if h or first:
            lines.append(f"{idx}. {h}{tail}：{first[:150]}")
    if doc["closing"]:
        first = next((t for t in map(_block_text, doc["closing"]["blocks"]) if t), "")
        if first:
            lines.append(f"{strip_citations(doc['closing']['heading'])}：{first[:200]}")
    out = "\n".join(lines).replace("**", "")
    return out[:max_chars] + ("…" if len(out) > max_chars else "")
