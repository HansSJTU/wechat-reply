"""Four self-contained offline fortune cards with individual themes and optional reading."""
from __future__ import annotations

import dataclasses
import html
import re
from typing import Any, Callable

from ...core.log import log
from ...infra import webrender
from . import card_art, iching

_SERIF = '"Songti SC", "STSong", "Noto Serif CJK SC", "Noto Serif SC", "Source Han Serif SC", Georgia, serif'
_SANS = '"PingFang SC", -apple-system, "Hiragino Sans GB", "Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC", "Helvetica Neue", sans-serif'

_WUXING_ORDER = ("木", "火", "土", "金", "水")
_WUXING_COLORS = {
    "木": "#286850",
    "火": "#af4533",
    "土": "#a2662d",
    "金": "#79643d",
    "水": "#315e79",
}
_GAN_WUXING = {
    "甲": "木", "乙": "木",
    "丙": "火", "丁": "火",
    "戊": "土", "己": "土",
    "庚": "金", "辛": "金",
    "壬": "水", "癸": "水",
}
_ZHI_WUXING = {
    "寅": "木", "卯": "木",
    "巳": "火", "午": "火",
    "辰": "土", "戌": "土", "丑": "土", "未": "土",
    "申": "金", "酉": "金",
    "亥": "水", "子": "水",
}
_GENDER_ZH = {"male": "男", "female": "女", "unknown": "未知"}

_COURT_NUMERALS = frozenset({"P", "KN", "Q", "K", "PAGE", "KNIGHT", "QUEEN", "KING", "侍", "骑", "后", "王"})


# ---- Public card model -----------------------------------------------------

@dataclasses.dataclass(frozen=True)
class FortuneCard:
    png: bytes
    width: int
    height: int
    title: str
    sha256: str
    history_text: str
    save_prefix: str = "fortune"
    log_tag: str = "fortune card"
    on_sent: Callable[[], None] | None = None
    record_meta: dict[str, Any] | None = None  # kept with its row in bot.db (whose chart it is)
    ephemeral: bool = False                    # its file is not kept under data/media
    fallback_text: str = ""                    # sent as text when the picture can't go out


# ---- The reading (解读) on a card -------------------------------------------

READING_LIMITS = {"summary": 60, "title": 14, "text": 220, "advice": 120, "sections": 6}
ADVICE_LABELS: dict[str, str] = {
    "almanac": "提点",
    "bazi": "提点",
    "iching": "锦囊",
    "tarot": "指引",
}
_ADVICE_TITLES = frozenset({"建议", *ADVICE_LABELS.values()})


def advice_label(kind: str) -> str:
    return ADVICE_LABELS.get(kind, "提点")


@dataclasses.dataclass(frozen=True)
class Reading:
    """What the reply model says about a chart: one line, a few titled paragraphs, and a closing pointer."""
    summary: str = ""
    sections: tuple[tuple[str, str], ...] = ()
    advice: str = ""

    def __bool__(self) -> bool:
        return bool(self.summary or self.sections or self.advice)

    def plain(self, advice_label: str = "提点") -> str:
        """The reading as a WeChat message."""
        parts = [self.summary, *(f"{t}：{x}" if t else x for t, x in self.sections),
                 f"{advice_label}：{self.advice}" if self.advice else ""]
        return "\n".join(p for p in parts if p)


def _tidy(val: Any, limit: int) -> str:
    """Model text for a card: one paragraph without Markdown marks, cut at the end of a sentence when too long."""
    s = re.sub(r"\*\*|__|`|^\s*(?:#+|[-*•])\s+", "", str(val or ""), flags=re.M)
    s = " ".join(s.split())
    if len(s) <= limit:
        return s
    head = s[:limit]
    end = max(head.rfind(p) for p in "。！？；")
    return head[:end + 1] if end >= limit // 2 else head[:-1] + "…"


def make_reading(summary: Any = "", sections: Any = (), advice: Any = "") -> Reading:
    """A `Reading` from the model's tool arguments, trimmed to READING_LIMITS."""
    lim = READING_LIMITS
    rows = []
    for s in sections if isinstance(sections, (list, tuple)) else ():
        if isinstance(s, dict) and (text := _tidy(s.get("text"), lim["text"])):
            rows.append((_tidy(s.get("title"), lim["title"]), text))
    return Reading(_tidy(summary, lim["summary"]), tuple(rows[:lim["sections"]]), _tidy(advice, lim["advice"]))


def reading_from_text(text: str) -> Reading | None:
    """The whole of a plain reply as a `Reading`, a paragraph each (「过去：…」 gets its title). None when it is not one:
    a remark of a few words, something with a link, or more than a card holds without cutting."""
    lim = READING_LIMITS
    if len("".join((text or "").split())) < 60 or "http" in text:
        return None
    rows, advice = [], ""
    for para in filter(None, (_tidy(p, len(text)) for p in text.split("\n"))):
        m = re.match(r"([^：，。！？；\s]{1,8})：(.+)", para)
        title, body = m.groups() if m else ("", para)
        if title in _ADVICE_TITLES and not advice and len(body) <= lim["advice"]:
            advice = body
        else:
            rows.append((title, body))
    if not rows or len(rows) > lim["sections"] or any(len(body) > lim["text"] for _, body in rows):
        return None
    return Reading(sections=tuple(rows), advice=advice)


def with_on_sent(card: FortuneCard, cb: Callable[[], None] | None) -> FortuneCard:
    """Return a copy of `card` with its `on_sent` callback replaced."""
    return dataclasses.replace(card, on_sent=cb)


# ---- Shared helpers --------------------------------------------------------

def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def _str_list(val: Any) -> list[str]:
    if not isinstance(val, (list, tuple)):
        return []
    return [str(x).strip() for x in val if str(x or "").strip()]


# The cover scales with the image. Body text stays legible at the smallest
# configured width (320px), and the content, including the reading, sets the height.
_COMMON_CSS = """
* { box-sizing: border-box }
:root {
  --paper: #fcf9f0; --ink: #213732; --accent: #145749; --soft: #696c5f;
  --highlight: #ad422f; --line: #ddd7c5; --wash: #ebefe5;
  font-size: clamp(14px, 3.81vw, 21px);
}
body {
  margin: 0; color: var(--ink); background: var(--paper); font: .9rem/1.6 var(--sans);
  font-variant-numeric: tabular-nums; -webkit-font-smoothing: antialiased;
  overflow-wrap: anywhere; line-break: strict;
}
h1, h2, h3, p { margin: 0 }
h1, h2, h3, .serif { font-family: var(--serif); font-weight: 700 }
.cover { position: relative; padding: 4.6vw 0 12.6vw 5.7vw; min-height: 41vw; background: #fcf8ed }
.landscape { position: absolute; bottom: 0; right: 0; width: 100%; height: 41vw }
.cover-copy { position: relative; width: 54vw }
.mast { display: flex; align-items: center; gap: 2vw; color: var(--accent); font-size: 3.8vw; letter-spacing: .14em }
.mast svg { width: 5.5vw; height: 5.5vw }
.mast::after { content: ""; width: 9vw; height: 1px; background: linear-gradient(90deg, #bba06a, transparent) }
h1 { margin-top: 1.8vw; font-size: 8vw; line-height: 1.23; letter-spacing: .04em; color: #173c36 }
.subtitle { margin-top: .55vw; color: #625946; font-size: 3.35vw; letter-spacing: .05em }
main { padding: 0 5.7vw }
h2 { display: flex; align-items: center; gap: .72rem; font-size: 1.12rem; line-height: 1.4;
  color: var(--accent); letter-spacing: .075em; margin: 1.28rem 0 .78rem }
h2::after { content: ""; order: 1; flex: 1; height: 1px; background: var(--line) }
h2 small { order: 2; min-width: 0; font: .77rem/1.55 var(--sans); color: var(--soft); letter-spacing: 0 }
h2 small:empty { display: none }
.question { display: flex; gap: .85rem; align-items: baseline; margin: 1.12rem 0;
  font: 700 1.07rem/1.6 var(--serif); text-wrap: pretty }
.question span { flex: none; font: 600 .8rem var(--sans); color: var(--highlight); letter-spacing: .12em }
.reading { margin-top: 1.5rem }
.reading h2 { justify-content: center; gap: .8rem; letter-spacing: .2em; font-size: 1.2rem }
.reading h2::before, .reading h2::after { content: ""; height: 1px; flex: 1;
  background: linear-gradient(90deg, transparent, #ba9a5e) }
.reading h2::after { transform: scaleX(-1) }
.summary { font-size: 1.18rem; line-height: 1.58; color: var(--ink) }
.reading section { margin-top: .86rem }
.reading h3 { color: var(--accent); font-size: 1rem; margin-bottom: .18rem; letter-spacing: .06em }
.reading p { font-size: .94rem; line-height: 1.8; color: var(--ink) }
.reading .advice { display: grid; grid-template-columns: auto minmax(0,1fr); align-items: baseline;
  margin-top: 1rem; background: var(--wash); padding: .75rem;
  font-size: .9rem; line-height: 1.75; border-left: 2px solid var(--accent) }
.advice b { margin-right: .5rem; color: var(--accent) }
.short { word-break: keep-all }
.short, .balanced { text-wrap: balance }
.prose { text-wrap: wrap }
footer { padding: 1.35rem 5.7vw 1.15rem; color: var(--soft); text-align: center; font-size: .72rem;
  line-height: 1.7; letter-spacing: .04em }
footer::before { content: ""; display: block; margin: 0 auto .7rem; width: .38rem; height: .38rem;
  background: #b49359; transform: rotate(45deg) }
"""


def _cover(art: str, label: str, headline: str, subtitle: str = "") -> str:
    """Place the card's formatted heading over the illustration."""
    sub = f'<div class="subtitle">{_esc(subtitle)}</div>' if subtitle else ""
    return f"""
<header class="cover">
  {art}
  <div class="cover-copy">
    <div class="mast serif">{label}</div>
    <h1>{headline}</h1>
    {sub}
  </div>
</header>"""


def _question(text: str) -> str:
    return f'<div class="question"><span>所问</span><div class="{_flow(text)}">{_esc(text)}</div></div>' if text else ""


def _flow(text: str, *, max_clause: int = 16) -> str:
    """Keep short clauses together. At 320px even the advice column fits 16
    Chinese characters. Allow normal breaks for longer clauses so WebKit
    won't push a lone full stop onto the next line."""
    if len(text) > 40:
        return "prose"
    clauses = re.split(r"(?<=[，。！？；：、])", text)
    return "short" if all(len(c) <= max_clause for c in clauses) else "balanced"


def _reading_html(reading: Reading | None, *, advice_label: str = "提点") -> str:
    if not reading:
        return ""
    parts = ['<div class="reading"><h2>解读</h2>']
    if reading.summary:
        parts.append(f'<div class="summary serif {_flow(reading.summary)}">{_esc(reading.summary)}</div>')
    for title, text in reading.sections:
        head = f'<h3>{_esc(title)}</h3>' if title else ""
        parts.append(f'<section>{head}<p class="{_flow(text)}">{_esc(text)}</p></section>')
    if reading.advice:
        parts.append(f'<p class="advice"><b>{_esc(advice_label)}</b><span class="{_flow(reading.advice)}">{_esc(reading.advice)}</span></p>')
    return "".join(parts) + "</div>"


def _wrap_doc(
    title: str,
    css: str,
    cover: str,
    body: str,
    reading: Reading | None,
    *,
    notes: str = "",
    advice_label: str = "提点",
) -> str:
    disclaimer = "解读由 AI 撰写，仅供娱乐参考" if reading else "仅供娱乐参考"
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(title)}</title>
<style>
:root {{ --serif: {_SERIF}; --sans: {_SANS} }}
{_COMMON_CSS}
{css}
</style>
</head>
<body>
<div id="report-root">
  {cover}
  <main>{body}{_reading_html(reading, advice_label=advice_label)}{notes}</main>
  <footer>{disclaimer}</footer>
</div>
</body></html>"""


def _wuxing_color(wx: str, fallback: str = "#231F20") -> str:
    return _WUXING_COLORS.get(str(wx or "").strip(), fallback)


def _infer_gan_wx(pillar: dict[str, Any]) -> str:
    wx = str(pillar.get("gan_wuxing") or "").strip()
    if wx:
        return wx
    gan = str(pillar.get("gan") or "").strip()
    return _GAN_WUXING.get(gan[:1], "")


def _infer_zhi_wx(pillar: dict[str, Any]) -> str:
    wx = str(pillar.get("zhi_wuxing") or "").strip()
    if wx:
        return wx
    zhi = str(pillar.get("zhi") or "").strip()
    return _ZHI_WUXING.get(zhi[:1], "")


# ---- Almanac ---------------------------------------------------------------

_ALMANAC_CSS = """
:root { --paper: #fffbf3; --ink: #412e24; --accent: #a33324; --highlight: #ad3925;
  --soft: #776351; --line: #ead8c4; --wash: #faeddd; --good: #2c6754 }
.cover { padding-top: 5.8vw; padding-bottom: 6vw; background: #9d3021 }
.mast { color: #fff3d5; font-size: 4.5vw; letter-spacing: .22em }
.mast::after { background: linear-gradient(90deg, #f4ce83, transparent); width: 15vw }
h1 { color: #fff5df; display: flex; align-items: center; gap: 3.8vw; margin-top: 1.8vw }
.day { font: 500 19vw/.88 "Times New Roman", serif; letter-spacing: -.06em }
.month { font-size: 3.9vw; line-height: 1.6; letter-spacing: .02em }
.month span { display: block; color: #ffe3bf; font: 3.45vw/1.8 var(--sans); letter-spacing: .14em }
.lunar, .terms { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: .2rem }
.lunar { margin-top: .95rem; color: var(--accent); font-size: 1.15rem }
.lunar span { color: var(--soft); font: .8rem var(--sans) }
.terms { margin-top: .22rem; color: var(--soft); font-size: .81rem }
.terms b { color: var(--highlight) }
.yiji { margin: 1rem 0; padding: 1rem 0; border-block: 1px solid var(--line) }
.activities { display: flex; gap: 1rem; align-items: flex-start }
.activities + .activities { margin-top: .85rem }
.activities b { flex: none; width: 2.08rem; height: 2.08rem; color: #fffbee; background: var(--good);
  border-radius: 50%; text-align: center; font: 700 1.26rem/2.08rem var(--serif) }
.activities + .activities b { background: var(--highlight) }
.activities div { padding-block: .15rem; display: flex; flex-wrap: wrap; column-gap: .96rem;
  font: 700 1rem/1.8 var(--serif) }
.details { display: grid; grid-template-columns: 1.5fr 1fr 1fr; gap: .6rem .45rem; font-size: .85rem }
.details span { margin-right: .46rem; color: var(--soft); font-size: .77rem }
.pengzu { color: var(--soft); font-size: .79rem; margin-top: .65rem }
.hours { display: grid; grid-template-columns: repeat(4,minmax(0,1fr)); row-gap: .9rem; text-align: center;
  margin-inline: -1.4vw; font-size: .76rem }
.hour { border-left: 1px solid var(--line) }
.hour:nth-child(4n+1) { border: 0 }
.hour b { font: 700 1.06rem var(--serif); margin-right: .25rem }
.hour span { margin-left: .25rem; color: var(--good); font-weight: 600 }
.hour .bad { color: var(--highlight) }
.hour small { display: block; color: var(--soft); font-size: .72rem }
@media (max-width: 370px) {
  .details span { display: block }
  .activities div { column-gap: .8rem }
}
"""


def _activities(label: str, values: Any, default: str) -> str:
    tags = "".join(f"<span>{_esc(x)}</span>" for x in _str_list(values) or [default])
    return f'<div class="activities"><b>{label}</b><div>{tags}</div></div>'


def _hour_cell(item: dict[str, Any]) -> str:
    name = str(item.get("name") or "")
    luck = str(item.get("luck") or "—")
    gz = str(item.get("gz") or "")
    period = str(item.get("range") or "")
    style = "bad" if luck == "凶" else ""
    return (
        f'<div class="hour"><b>{_esc(name)}</b>{_esc(gz)}<span class="{style}">{_esc(luck)}</span>'
        f'<small>{_esc(period)}</small></div>'
    )


def build_almanac_html(data: dict[str, Any], reading: Reading | None = None) -> str:
    date_str = str(data.get("date") or "")
    parts = date_str.split("-")
    year, month, day = (str(data.get(k) or (parts[i] if len(parts) == 3 else "—"))
                        for i, k in enumerate(("year", "month", "day")))
    ym = f"{year}年{month.lstrip('0')}月"
    headline = (
        f'<div class="day">{_esc(day.zfill(2))}</div>'
        f'<div class="month">{_esc(ym)}<span>{_esc(data.get("weekday"))}</span></div>'
    )

    gz = "　".join(f"{data[k]}{s}" for k, s in (("lunar_year_gz", "年"), ("lunar_month_gz", "月"),
                                               ("lunar_day_gz", "日")) if data.get(k))
    zodiac = " · ".join(x for x in (f"生肖{data['zodiac']}" if data.get("zodiac") else "",
                                   str(data.get("zodiac_sign") or "")) if x)
    terms = []
    if data.get("jieqi"):
        terms.append(f'<b>{_esc(data["jieqi"])}</b>')
    nxt = data.get("next_jieqi")
    if isinstance(nxt, dict) and nxt.get("name"):
        nd = str(nxt.get("date") or "")
        match = re.fullmatch(r"\d{4}-(\d\d)-(\d\d)", nd)
        if match:
            nd = f"{int(match[1])}月{int(match[2])}日"
        terms.append(f'下个节气　<b>{_esc(nxt["name"])}</b> {_esc(nd)}')

    chong = str(data.get("chong") or "")
    if data.get("sha") and "煞" not in chong:
        chong += f" 煞{data['sha']}"
    pos = data.get("positions") if isinstance(data.get("positions"), dict) else {}
    facts = (("冲煞", chong), ("值星", data.get("zhi_xing")), ("星宿", data.get("xiu")),
             ("财神", pos.get("cai")), ("喜神", pos.get("xi")), ("福神", pos.get("fu")))
    details = "".join(f'<div><span>{k}</span>{_esc(v or "—")}</div>' for k, v in facts)
    pengzu = " · ".join(_str_list(data.get("pengzu")))
    hours = data.get("shichen") if isinstance(data.get("shichen"), list) else []
    cells = "".join(_hour_cell(x) for x in hours[:12] if isinstance(x, dict))

    body = f"""
    <div class="lunar serif">农历{_esc(data.get("lunar_text"))}<span>{_esc(zodiac)}</span></div>
    <div class="terms"><span>{_esc(gz)}</span><span>{"　".join(terms)}</span></div>
    <div class="yiji">
      {_activities("宜", data.get("yi"), "诸事不宜")}
      {_activities("忌", data.get("ji"), "无")}
    </div>
    <div class="details">{details}</div>
    """
    if pengzu:
        body += f'<div class="pengzu">彭祖百忌　{_esc(pengzu)}</div>'
    if cells:
        body += f'<h2>十二时辰<small>传统历法择日参考</small></h2><div class="hours">{cells}</div>'
    return _wrap_doc(
        f"老黄历 · {date_str}", _ALMANAC_CSS, _cover(card_art.PLUM, "老黄历", headline), body, reading,
        advice_label=ADVICE_LABELS["almanac"],
    )


# ---- Bazi ------------------------------------------------------------------

_BAZI_CSS = """
h1 small { font: 3.55vw var(--sans); margin-left: .65em; color: var(--soft); vertical-align: middle }
.bz-meta { margin: 1rem 0; line-height: 1.85; font-size: .87rem }
.bz-meta-row { display: grid; grid-template-columns: 3.4rem 1fr }
.bz-meta-k, .cell-muted, .dy-empty, .ex-k { color: var(--soft) }
.bz-flags, .dy-approx-pill, .has-miss { color: var(--highlight) }
.bz-flags { font-size: .81rem; margin-top: .28rem }
.jie-alert { padding: .8rem; background: #f7ebdb; font-size: .83rem; line-height: 1.7 }
.jie-alert-title { font-weight: 600; color: var(--highlight); margin-bottom: .2rem }
.jie-compare { margin-top: .3rem; display: flex; flex-wrap: wrap; justify-content: space-between }
.pillar-table { border-spacing: 0; table-layout: fixed; text-align: center; width: 100%; font-size: .84rem;
  border-bottom: 1px solid var(--line) }
.col-lbl { width: 13% }
.pillar-table th { padding: .4rem 0; font: 700 .96rem var(--serif); background: var(--accent); color: var(--paper) }
.pillar-table td { padding: .27rem 0 }
.pillar-table .row-lbl { font-size: .78rem; letter-spacing: .07em }
.pillar-table td.row-lbl { color: var(--soft) }
.pillar-table th.col-day { background: #924130 }
.pillar-table td.col-day { background: #f7ebdf }
.pillar-table .is-dm { font-weight: 600; color: var(--highlight) }
.cell-glyph { font: 700 1.9rem/1.15 var(--serif) }
.cell-glyph.is-unknown { font-size: .95rem; color: var(--soft) }
.cell-glyph.is-unknown div { font: .78rem/1.8 var(--sans) }
.wx-sub { font: .71rem var(--sans); margin-left: .12rem }
.cg-item { font-size: .77rem; line-height: 1.55 }
.cg-gan { font-weight: 600 }
.pillar-table tbody tr:nth-child(4) td { border-block: 1px solid var(--line); padding: .45rem 0 }
.pillar-table tbody tr:nth-child(3) td, .pillar-table tbody tr:last-child td { padding-bottom: .55rem }
.extras-strip, .wx-box { display: flex; text-align: center; padding-top: .8rem }
.extras-strip div, .wx-box div { flex: 1; font-size: .86rem }
.extras-strip small, .wx-box small, .ex-k { display: block; color: var(--soft); font-size: .75rem }
.wx-track { display: flex; height: .55rem; background: var(--wash); border-radius: 2px; overflow: hidden }
.wx-track span + span { border-left: 2px solid var(--paper) }
.wx-box b { margin-right: .36rem; font: 700 1.12rem var(--serif) }
.wx-box { padding-top: .55rem }
.dy-approx-pill { margin-left: .48rem }
.dy-grid { display: grid; grid-template-columns: repeat(8,minmax(0,1fr)); margin: 0 -1vw; font-size: .74rem;
  line-height: 1.65; text-align: center; row-gap: .5rem }
.dy-grid.cols-4 { grid-template-columns: repeat(4,minmax(0,1fr)) }
.dy-grid.cols-5 { grid-template-columns: repeat(5,minmax(0,1fr)) }
.dy-cell { padding: .5rem 0; border-top: 2px solid var(--line) }
.dy-gz { font: 700 1rem var(--serif) }
.dy-ss { margin: .17rem 0; color: var(--soft) }
.dy-yr { font-size: .68rem; color: var(--soft) }
.dy-cell.is-current { background: #f7ebdf; color: var(--highlight); border-color: var(--highlight) }
.dy-cell.is-current .dy-ss, .dy-cell.is-current .dy-yr { color: inherit }
.dy-empty, .liunian-bar { font-size: .84rem }
.liunian-bar { display: flex; justify-content: space-between; flex-wrap: wrap; gap: .28rem; margin-top: .62rem;
  background: var(--wash); padding: .48rem .72rem; color: var(--accent) }
.bz-notes { color: var(--soft); font-size: .75rem; line-height: 1.7; padding-top: .85rem;
  margin-top: 1.15rem; border-top: 1px solid var(--line) }
.bz-note-item { display: flex; gap: .46rem }
@media (max-width: 370px) {
  .cg-item { font-size: .74rem }
  .dy-grid { font-size: .7rem }
}
"""


def _normalize_pillars(raw: Any, time_known: bool) -> list[dict[str, Any]]:
    default_defs = (
        ("year", "年柱"),
        ("month", "月柱"),
        ("day", "日柱"),
        ("time", "时柱"),
    )
    if isinstance(raw, list) and raw:
        items = [p if isinstance(p, dict) else {} for p in raw[:4]]
        while len(items) < 4:
            k, lbl = default_defs[len(items)]
            items.append({"key": k, "label": lbl, "known": False, "gz": "未知"})
        return items
    if isinstance(raw, dict):
        out = []
        for k, lbl in default_defs:
            p = raw.get(k)
            if isinstance(p, dict):
                cp = dict(p)
                cp.setdefault("key", k)
                cp.setdefault("label", lbl)
                out.append(cp)
            else:
                out.append({"key": k, "label": lbl, "known": k != "time" or time_known, "gz": "未知"})
        return out
    return [{"key": k, "label": lbl, "known": False, "gz": "未知"} for k, lbl in default_defs]


def _pillar_known(p: dict[str, Any], idx: int, time_known: bool) -> bool:
    if "known" in p:
        return bool(p["known"])
    if idx == 3 and not time_known:
        return False
    gz = str(p.get("gz") or "").strip()
    gan = str(p.get("gan") or "").strip()
    zhi = str(p.get("zhi") or "").strip()
    if gz in ("", "未知", "前/后") and not (gan and zhi):
        return False
    return True


def build_bazi_html(data: dict[str, Any], reading: Reading | None = None) -> str:
    subject_name = str(data.get("subject_name") or "命主").strip() or "命主"
    gender = str(data.get("gender") or "unknown")
    gender_zh = str(data.get("gender_zh") or _GENDER_ZH.get(gender, "未知"))
    solar_str = str(data.get("solar_str") or data.get("input_birth") or "")
    lunar_str = str(data.get("lunar_str") or "")
    birth_place = str(data.get("birth_place") or "").strip()
    birth_tz = str(data.get("birth_tz") or "").strip()
    time_known = bool(data.get("time_known", True))
    is_overseas = bool(data.get("is_overseas"))
    dst_adjusted = bool(data.get("dst_adjusted"))
    jie_ambiguous = bool(data.get("jie_ambiguous"))

    dm_raw = data.get("day_master")
    if isinstance(dm_raw, dict):
        dm_label = str(dm_raw.get("label") or f"{dm_raw.get('gan', '')}{dm_raw.get('wuxing', '')}").strip()
    else:
        dm_label = str(dm_raw or "").strip()

    place_text = birth_place or "未填（默认东八区）"
    if birth_tz:
        place_text = f"{place_text} ({birth_tz})"

    flags = [text for active, text in ((dst_adjusted, "已扣夏令时"), (is_overseas, "海外分柱"),
                                      (not time_known and "时辰未知" not in solar_str, "时辰未知")) if active]
    flags_html = f'<div class="bz-flags">{" · ".join(flags)}</div>' if flags else ""

    # Jie ambiguity notice box
    jie_html = ""
    if jie_ambiguous:
        jie_warn = str(data.get("jie_warning") or "出生日期临近交节边界，年柱/月柱可能随交节前后变化。")
        alts = data.get("jie_alternatives") if isinstance(data.get("jie_alternatives"), dict) else None
        cmp_html = ""
        if alts:
            jname = str(alts.get("jie_name") or "交节")
            jtime = str(alts.get("jie_bj_time") or "")
            bef = alts.get("before") if isinstance(alts.get("before"), dict) else {}
            aft = alts.get("after") if isinstance(alts.get("after"), dict) else {}
            b_yr, b_mo = str(bef.get("year") or "—"), str(bef.get("month") or "—")
            a_yr, a_mo = str(aft.get("year") or "—"), str(aft.get("month") or "—")
            time_tag = f"（北京时间 {jtime}）" if jtime else ""
            extra = "" if jname in jie_warn and jtime in jie_warn else f"<div>{_esc(jname + time_tag)}</div>"
            cmp_html = (
                f'{extra}'
                '<div class="jie-compare">'
                f'<div class="jie-opt">交节前：<strong>{_esc(b_yr)}</strong>年 · <strong>{_esc(b_mo)}</strong>月</div>'
                f'<div class="jie-opt">交节后：<strong>{_esc(a_yr)}</strong>年 · <strong>{_esc(a_mo)}</strong>月</div>'
                "</div>"
            )
        jie_html = (
            '<div class="jie-alert">'
            '<div class="jie-alert-title">交节边界提示</div>'
            f'<div class="jie-alert-msg">{_esc(jie_warn)}</div>'
            f"{cmp_html}"
            "</div>"
        )

    # 4-pillar table
    pillars = _normalize_pillars(data.get("pillars"), time_known)
    th_cells = ['<th class="row-lbl">四柱</th>']
    row_ss = ['<td class="row-lbl">十神</td>']
    row_gan = ['<td class="row-lbl">天干</td>']
    row_zhi = ['<td class="row-lbl">地支</td>']
    row_cg = ['<td class="row-lbl">藏干</td>']
    row_ny = ['<td class="row-lbl">纳音</td>']
    row_ds = ['<td class="row-lbl">地势</td>']
    row_xk = ['<td class="row-lbl">旬空</td>']

    for idx, p in enumerate(pillars):
        is_day = (p.get("key") == "day") or idx == 2
        known = _pillar_known(p, idx, time_known)
        lbl = str(p.get("label") or ("年柱", "月柱", "日柱", "时柱")[idx])
        col_cls = "col-day" if is_day else ("" if known else "col-unknown")

        th_cells.append(f'<th class="{("col-day" if is_day else "")}">{_esc(lbl)}</th>')
        if not known:
            unknown = _esc(p.get("gz") or "未知")
            if jie_ambiguous and idx < 2 and unknown.count("/") == 1:
                before, after = unknown.split("/")
                unknown = f"<div>前 {before}</div><div>后 {after}</div>"
            row_ss.append('<td class="col-unknown cell-muted">—</td>')
            row_gan.append(f'<td rowspan="2" class="col-unknown cell-glyph is-unknown">{unknown}</td>')
            row_cg.append('<td class="col-unknown cell-muted">—</td>')
            row_ny.append('<td class="col-unknown cell-muted">—</td>')
            row_ds.append('<td class="col-unknown cell-muted">—</td>')
            row_xk.append('<td class="col-unknown cell-muted">—</td>')
            continue

        gan = str(p.get("gan") or (str(p.get("gz") or "")[:1]))
        zhi = str(p.get("zhi") or (str(p.get("gz") or "")[1:2]))
        g_wx = _infer_gan_wx(p)
        z_wx = _infer_zhi_wx(p)
        ss_gan = str(p.get("shishen_gan") or p.get("shishen") or ("日主" if is_day else "—"))
        ss_cls = "cell-ss is-dm" if is_day else "cell-ss"

        row_ss.append(f'<td class="{col_cls}"><span class="{ss_cls}">{_esc(ss_gan)}</span></td>')
        g_sub = f'<span class="wx-sub">{_esc(g_wx)}</span>' if g_wx else ""
        z_sub = f'<span class="wx-sub">{_esc(z_wx)}</span>' if z_wx else ""
        row_gan.append(
            f'<td class="{col_cls} cell-glyph" style="color:{_wuxing_color(g_wx)};">{_esc(gan)}{g_sub}</td>'
        )
        row_zhi.append(
            f'<td class="{col_cls} cell-glyph" style="color:{_wuxing_color(z_wx)};">{_esc(zhi)}{z_sub}</td>'
        )

        # Hidden stems (藏干)
        cg_items_html: list[str] = []
        raw_cg = p.get("canggan") if isinstance(p.get("canggan"), list) else []
        for cg in raw_cg:
            if isinstance(cg, dict):
                c_gan = str(cg.get("gan") or "")
                c_ss = str(cg.get("shishen") or "")
                c_wx = str(cg.get("wuxing") or _GAN_WUXING.get(c_gan[:1], ""))
                col_c = _wuxing_color(c_wx, "#231F20")
                ss_part = f"·{_esc(c_ss)}" if c_ss else ""
                cg_items_html.append(
                    f'<div class="cg-item"><span class="cg-gan" style="color:{col_c};">{_esc(c_gan)}</span>{ss_part}</div>'
                )
            elif str(cg or "").strip():
                cg_items_html.append(f'<div class="cg-item">{_esc(cg)}</div>')
        cg_inner = f'<div class="cg-list">{"".join(cg_items_html)}</div>' if cg_items_html else '<span class="cell-muted">—</span>'
        row_cg.append(f'<td class="{col_cls}">{cg_inner}</td>')

        nayin = str(p.get("nayin") or "—")
        dishi = str(p.get("dishi") or p.get("changsheng") or "—")
        xunkong = str(p.get("xunkong") or "—")
        row_ny.append(f'<td class="{col_cls} cell-sub">{_esc(nayin)}</td>')
        row_ds.append(f'<td class="{col_cls} cell-sub">{_esc(dishi)}</td>')
        row_xk.append(f'<td class="{col_cls} cell-muted">{_esc(xunkong)}</td>')

    # Extras strip (胎元/命宫/身宫/生肖/日空)
    extras = data.get("extras") if isinstance(data.get("extras"), dict) else {}
    ex_parts: list[str] = []
    for k, label in (("zodiac", "生肖"), ("taiyuan", "胎元"), ("minggong", "命宫"), ("shengong", "身宫"), ("day_xunkong", "日空")):
        val = str(extras.get(k) or "").strip()
        if val:
            ny = str(extras.get(f"{k}_nayin") or "").strip()
            detail = f"<small>{_esc(ny)}</small>" if ny and "待定" not in (val, ny) else ""
            ex_parts.append(f'<div><span class="ex-k">{label}</span>{_esc(val)}{detail}</div>')
    extras_html = f'<div class="extras-strip">{"".join(ex_parts)}</div>' if ex_parts else ""

    # Use one proportional strip and aligned counts, including absent elements.
    wx = data.get("wuxing_counts") if isinstance(data.get("wuxing_counts"), dict) else {}
    counts = {k: int(wx.get(k) or 0) for k in _WUXING_ORDER}
    total = sum(counts.values())
    missing = _str_list(data.get("wuxing_missing"))
    known_n = sum(_pillar_known(p, i, time_known) for i, p in enumerate(pillars))
    if known_n < 4:
        miss_html = f"仅计已确定的{known_n}柱"
    elif missing:
        miss_html = f'<span class="has-miss">缺{_esc("、".join(missing))}</span>'
    else:
        miss_html = "五行俱全"
    segments = []
    wx_rows = []
    for elem, count in counts.items():
        col = _WUXING_COLORS[elem]
        if count:
            segments.append(f'<span style="flex:{count};background:{col}"></span>')
        percent = f"{count / total:.1%}".replace(".0%", "%") if total else "0%"
        wx_rows.append(f'<div><b style="color:{col}">{elem}</b>{count}<small>{percent}</small></div>')

    # DaYun horizontal timeline
    dayun = data.get("dayun") if isinstance(data.get("dayun"), dict) else None
    liunian = data.get("liunian") if isinstance(data.get("liunian"), dict) else None
    dy_sub_html = ""
    if dayun and isinstance(dayun.get("items"), list) and dayun["items"]:
        direction = str(dayun.get("direction") or "")
        start_age = dayun.get("start_age")
        start_yr = dayun.get("start_year")
        approx = bool(dayun.get("approx"))
        cur_idx = dayun.get("current_index")
        meta_bits = []
        if direction:
            meta_bits.append(direction)
        if start_age is not None:
            meta_bits.append(f"{start_age}岁起运" + (f" ({start_yr})" if start_yr else ""))
        dy_sub_html = _esc(" · ".join(meta_bits))
        if approx:
            dy_sub_html += '<span class="dy-approx-pill">起运估算</span>'

        items = [x for x in dayun["items"] if isinstance(x, dict)][:10]
        grid_cls = "cols-4" if len(items) <= 4 else ("cols-8" if len(items) <= 8 else "cols-5")
        dy_cells: list[str] = []
        for i, item in enumerate(items):
            is_cur = cur_idx is not None and i == cur_idx
            gz = str(item.get("gz") or "")
            ss = str(item.get("shishen_gan") or item.get("shishen") or "")
            age = item.get("start_age")
            yr = item.get("start_year")
            if is_cur:
                dy_sub_html += f'　当运 {_esc(gz)}'
            dy_cells.append(
                f'<div class="dy-cell {"is-current" if is_cur else ""}">'
                f'<div class="dy-gz">{_esc(gz)}</div>'
                f'<div class="dy-ss">{_esc(ss)}</div>'
                f'<div class="dy-age">{_esc(f"{age}岁" if age is not None else "")}</div>'
                f'<div class="dy-yr">{_esc(str(yr) if yr is not None else "")}</div>'
                "</div>"
            )
        dayun_body_html = f'<div class="dy-grid {grid_cls}">{"".join(dy_cells)}</div>'
    else:
        if jie_ambiguous:
            why = "出生日临近交节且无法精确判定交节前后，暂不排大运。"
        elif gender == "unknown":
            why = "未提供性别，暂未排大运（补充男/女性别即可排大运）。"
        else:
            why = "当前条件暂未排大运。"
        dayun_body_html = f'<div class="dy-empty">{_esc(why)}</div>'

    liunian_html = ""
    if liunian and liunian.get("gz"):
        ln_yr = str(liunian.get("year") or "")
        ln_gz = str(liunian.get("gz") or "")
        ln_ss = str(liunian.get("shishen_gan") or "")
        ln_age = liunian.get("age")
        right_ln = f"{ln_age}岁" if ln_age is not None else ""
        ss_txt = f" · {ln_ss}" if ln_ss else ""
        liunian_html = (
            '<div class="liunian-bar">'
            f'<span>流年参考：<strong>{_esc(ln_yr)} {_esc(ln_gz)}</strong>{_esc(ss_txt)}</span>'
            f'<span>{_esc(right_ln)}</span>'
            "</div>"
        )

    # Footer notes (deduplicated, always preserving every item in data["notes"])
    notes_seen: list[str] = []
    for n in _str_list(data.get("notes")):
        if n not in notes_seen and not (jie_ambiguous and n == data.get("jie_warning")):
            notes_seen.append(n)
    for extra_note in (data.get("dst_note"), data.get("tz_note")):
        s = str(extra_note or "").strip()
        if s and s not in notes_seen:
            notes_seen.append(s)
    if not any("真太阳时" in n for n in notes_seen):
        notes_seen.append("未做真太阳时校正")
    notes_html = "".join(
        f'<div class="bz-note-item"><span class="bz-note-dot">·</span><span>{_esc(n)}</span></div>'
        for n in notes_seen
    )

    pillar_status = (
        "临近交节 · 年月柱待定"
        if jie_ambiguous
        else ("四柱完整" if time_known else "三柱（缺时辰）")
    )

    # Long names belong with the other birth details, clear of the landscape.
    long_name = len(subject_name) > 5
    name_html = _esc(subject_name)
    if gender_zh in ("男", "女"):
        name_html += f"（{gender_zh}）" if long_name else f"<small>{gender_zh}</small>"
    headline = "四柱排盘" if long_name else name_html
    name_row = ""
    if long_name:
        name_row = f'<div class="bz-meta-row"><span class="bz-meta-k">命主</span><span>{name_html}</span></div>'
    cover = _cover(card_art.LANDSCAPE, card_art.SEAL + "八字命盘", headline, f"日主　{dm_label}" if dm_label else "")
    body = f"""
      <div class="bz-meta">
        {name_row}
        <div class="bz-meta-row"><span class="bz-meta-k">公历</span><span>{_esc(solar_str or "—")}</span></div>
        <div class="bz-meta-row"><span class="bz-meta-k">农历</span><span>{_esc(lunar_str or "—")}</span></div>
        <div class="bz-meta-row"><span class="bz-meta-k">出生地</span><span>{_esc(place_text)}</span></div>
        {flags_html}
      </div>
      {jie_html}
      <h2>四柱命盘<small>{pillar_status}</small></h2>
      <table class="pillar-table">
        <colgroup><col class="col-lbl"><col><col><col><col></colgroup>
        <thead><tr>{"".join(th_cells)}</tr></thead>
        <tbody>
          <tr>{"".join(row_ss)}</tr>
          <tr>{"".join(row_gan)}</tr>
          <tr>{"".join(row_zhi)}</tr>
          <tr>{"".join(row_cg)}</tr>
          <tr>{"".join(row_ny)}</tr>
          <tr>{"".join(row_ds)}</tr>
          <tr>{"".join(row_xk)}</tr>
        </tbody>
      </table>
      {extras_html}
      <h2>五行分布<small>{miss_html}</small></h2>
      <div class="wx-track">{"".join(segments)}</div>
      <div class="wx-box">{"".join(wx_rows)}</div>
      <h2>大运<small>{dy_sub_html}</small></h2>
      {dayun_body_html}
      {liunian_html}
    """
    notes = f'<div class="bz-notes">{notes_html}</div>'
    return _wrap_doc(
        f"八字命盘 · {subject_name}", _BAZI_CSS, cover, body, reading,
        notes=notes, advice_label=ADVICE_LABELS["bazi"],
    )


# ---- I Ching ---------------------------------------------------------------

_ICHING_CSS = """
:root {
  --paper: #f9f7f0; --ink: #242927; --accent: #973c2b; --highlight: #b33521;
  --soft: #635f58; --wash: #ffffff82; --line: rgba(92,77,54,.2);
}
#report-root {
  background:
    radial-gradient(ellipse 56% 43vw at 79% 9vw, #f8f3e7 15%, transparent 94%),
    radial-gradient(ellipse 80% 56vw at 0 -12vw, #e4d7be, transparent 96%),
    radial-gradient(ellipse 90% 58vw at 100% 100%, #cfdad7, transparent),
    linear-gradient(160deg, #f4eee1 3%, #fbf9f3 32%, #f3f4f1 60%, #faf5eb 84%, #f1f1ea);
}
.yi-cover { position: relative; padding: 7.2vw 6vw }
.brush { position: absolute; right: 0; top: 0; width: 54vw; height: auto; overflow: visible }
.yi-cover h1 { margin: 0; color: var(--ink); font-size: 7.6vw; letter-spacing: .13em }
.method { margin-top: 1.2vw; color: var(--soft); font-size: 3.3vw; letter-spacing: .09em }
.question { padding-bottom: 1.15rem; margin: .45rem 0 1.35rem; border-bottom: 1px solid var(--line) }
.question div { min-width: 0 }
.gua-stage { text-align: center; --middle: 12vw; margin-top: .85rem }
.gua-line { display: grid; grid-template-columns: 1fr var(--middle) 1fr; align-items: center }
.gua-line > :last-child { grid-column: 3 }
.gua-line > :only-child { grid-column: 1 / -1; width: 48vw; justify-self: center }
.gua-label:first-child:not(:only-child), .trigram:first-child:not(:only-child) { padding-left: 6vw }
.gua-label:last-child:not(:only-child), .trigram:last-child:not(:only-child) { padding-right: 6vw }
.gua-label { font-size: .81rem; letter-spacing: .035em; color: var(--soft) }
.gua-name { display: block; margin-bottom: .24rem; color: var(--ink); font: 700 6.65vw/1.3 var(--serif);
  padding-left: .08em; letter-spacing: .08em }
.transition { display: grid; place-items: center; justify-self: center; align-self: start; margin-top: 1vw;
  width: 5.9vw; height: 6.3vw; color: var(--paper); background: var(--highlight); border-radius: 18% 14% 16% 12%;
  box-shadow: inset 0 0 0 1px var(--highlight), inset 0 0 0 1.6px #f9e1ce;
  font: 700 4.4vw var(--serif); transform: rotate(-4deg) }
.yao-stack { margin: 1rem 0 .7rem }
.yao { display: flex; align-items: center; gap: 2.25vw; font-size: .8rem; line-height: 1.2; height: 5.35vw;
  color: var(--soft) }
.yao:only-child::after { content: ""; width: 1.6rem }
.yao:last-child:not(:only-child) { flex-direction: row-reverse }
.yao-bar { flex: 1; display: flex; height: 2.25vw; gap: 15% }
.yao-bar i { flex: 1; background: linear-gradient(170deg, #3f4340, #1c201f) }
.is-changing .yao-bar i { background: linear-gradient(165deg, #c24832, #a22c1a) }
.is-changing .yao, .is-changing .mark { color: var(--highlight) }
.mark { font: 500 1.06rem/1 var(--sans) }
.trigram { color: var(--soft); font-size: .78rem }
.change-note { margin-top: 1.12rem; display: flex; gap: .5rem; flex-wrap: wrap; align-items: baseline;
  justify-content: space-between; font-size: .88rem; color: var(--accent) }
.legend { font: .74rem var(--sans); color: var(--soft) }
.rule { color: var(--soft); font-size: .84rem; margin-top: .37rem; line-height: 1.65 }
.gua-stage + .rule { text-align: center; margin-top: 1rem }
.verse { display: grid; grid-template-columns: 5rem minmax(0,1fr); gap: .68rem; margin: .85rem 0 }
.verse b { color: var(--accent); font: 700 .9rem/1.55 var(--serif); padding-top: .12rem }
.verse b span { display: block; color: var(--soft); font-size: .81rem }
.verse p { font: 1rem/1.72 var(--serif) }
.reading h3, h2 { color: var(--ink) }
.reading .advice { border-color: #b98b51 }
"""


def _gua_label(gua: dict[str, Any], role: str) -> str:
    name = gua.get("full_name") or gua.get("name") or "—"
    num = f' · 第 {_esc(gua["number"])} 卦' if gua.get("number") is not None else ""
    return f'<div class="gua-label"><b class="gua-name">{_esc(name)}</b>{role}{num}</div>'


def _trigrams(gua: dict[str, Any]) -> str:
    upper, lower = gua.get("upper"), gua.get("lower")
    text = f"上{_esc(upper)} · 下{_esc(lower)}" if upper or lower else ""
    return f'<div class="trigram">{text}</div>'


def _yao(label: str, yang: bool) -> str:
    bar = "<i></i>" if yang else "<i></i><i></i>"
    return f'<div class="yao">{_esc(label)}<span class="yao-bar">{bar}</span></div>'


def _hexagram_lines(ben: dict, bian: dict, lines: list[dict]) -> str:
    """Keep the same position on a single row, with the change mark between its two forms."""
    rows = []
    for idx in reversed(range(6)):
        line = lines[idx] if idx < len(lines) and isinstance(lines[idx], dict) else {}
        changing = bool(line.get("changing"))
        # The hexagram codes also encode each position, starting at the bottom.
        code = ben.get("code")
        yang = bool(line.get("is_yang", (code >> idx) & 1 if isinstance(code, int) else True))
        label = line.get("label") or iching.line_label(idx + 1, yang)
        content = _yao(label, yang)
        if bian:
            code = bian.get("code")
            other = bool(line.get("bian_yang", (code >> idx) & 1 if isinstance(code, int) else yang != changing))
            mark = (line.get("mark") or ("○" if yang else "×")) if changing else ""
            content += f'<span class="mark">{_esc(mark)}</span>' + _yao(iching.line_label(idx + 1, other), other)
        row_class = "gua-line is-changing" if changing else "gua-line"
        rows.append(f'<div class="{row_class}">{content}</div>')
    return "".join(rows)


def build_iching_html(data: dict[str, Any], reading: Reading | None = None) -> str:
    question = str(data.get("question") or "").strip()
    lines = data.get("lines") if isinstance(data.get("lines"), list) else []
    ben = data.get("ben_gua") if isinstance(data.get("ben_gua"), dict) else {}
    bian = data.get("bian_gua") if isinstance(data.get("bian_gua"), dict) else {}
    positions = data.get("changing_positions") if isinstance(data.get("changing_positions"), list) else []
    focus = data.get("focus_yaoci") if isinstance(data.get("focus_yaoci"), list) else []
    rule = str(data.get("reading_rule") or "").strip()

    title = card_title("iching", data)
    labels = []
    for pos in positions:
        line = lines[pos - 1] if isinstance(pos, int) and 1 <= pos <= len(lines) else None
        label = line.get("label") if isinstance(line, dict) else None
        labels.append(str(label or f"第{pos}爻"))
    method = "三铜钱起卦 · " + (f"{len(positions)} 爻动" if positions else "六爻皆静")
    cover = f"""
    <header class="yi-cover">
      {card_art.INK_CIRCLE}
      <h1>周易卦象</h1>
      <div class="method">{method}</div>
    </header>"""
    headings = _gua_label(ben, "本卦")
    trigrams = _trigrams(ben)
    if bian:
        headings += '<span class="transition">之</span>' + _gua_label(bian, "变卦")
        trigrams += _trigrams(bian)

    verses = [("本卦卦辞", ben.get("guaci")), ("大象传", ben.get("xiang")), ("变卦卦辞", bian.get("guaci"))]
    # For zero, three or six moving lines the focus can point back to a
    # judgment already on the page. Keep the rule and print the passage once.
    for item in focus:
        if isinstance(item, dict):
            text = item.get("text")
            label = str(item.get("label") or "")
            if label.endswith("卦辞") and text in (ben.get("guaci"), bian.get("guaci")):
                continue
            tag = _esc(item.get("gua_name"))
            if label:
                tag += f"<span>{_esc(label)}</span>"
            verses.append((tag, text))
        elif str(item or "").strip():
            verses.append(("爻辞", str(item)))

    passages = "".join(
        f'<div class="verse"><b>{tag}</b><p class="{_flow(str(text), max_clause=14)}">{_esc(text)}</p></div>'
        for tag, text in verses if text
    )
    if passages:
        passages = '<h2>卦爻辞<small>通行本《周易》</small></h2>' + passages
    changes = ""
    if labels:
        changes = (
            f'<div class="change-note serif">动爻　{_esc("、".join(labels))}'
            '<span class="legend">○ 老阳动　× 老阴动</span></div>'
        )
    body = f"""
      {_question(question)}
      <div class="gua-stage">
        <div class="gua-line">{headings}</div>
        <div class="yao-stack">{_hexagram_lines(ben, bian, lines)}</div>
        <div class="gua-line">{trigrams}</div>
      </div>
      {changes}
      <div class="rule">{_esc(rule)}</div>
      {passages}
    """
    return _wrap_doc(title, _ICHING_CSS, cover, body, reading, advice_label=ADVICE_LABELS["iching"])


# ---- Tarot -----------------------------------------------------------------

_TAROT_CSS = """
:root { --paper: #1c172f; --ink: #f8f1f8; --soft: #c1b7d4; --accent: #f4d492; --highlight: #f3bcbe;
  --line: #534263; --wash: #332941 }
#report-root { background: radial-gradient(ellipse 72% 23rem at 50% 0, #4a315f, transparent),
  linear-gradient(150deg, #1b1832, #26203e 40%, #191529) }
.tarot-head { position: relative; padding: 15.3vw 5.7vw 0; text-align: center }
.stars { position: absolute; width: 100%; height: auto; top: 0; left: 0 }
h1 { position: relative; margin: 0; color: #ffe8b9; font-size: 5.85vw; letter-spacing: .085em }
.asked { font-size: 1rem; margin: .78rem 0 0; color: #eee3f3; position: relative }
.spread { display: grid; grid-template-columns: repeat(3, minmax(0,1fr)); gap: 2.8vw; margin: 1.32rem -.6vw;
  text-align: center }
.position { margin-bottom: .6rem; font-size: .94rem; line-height: 1.2; color: #decaed; letter-spacing: .16em }
.face { display: block; width: 100%; height: auto }
.card-name { font-size: 1.14rem; letter-spacing: .04em; margin-top: .6rem; color: #ffe6b1 }
.english { font: italic .76rem/1.5 Georgia,serif; color: #d1c2de }
.orientation { display: flex; justify-content: center; align-items: center; gap: .4rem;
  margin: .38rem 0 .5rem; font-size: .76rem; color: var(--soft) }
.orientation b { color: #90d8ca }
.orientation b.reversed { color: var(--highlight) }
.orientation i { width: .16rem; height: .16rem; border-radius: 50%; background: var(--soft) }
.keywords { font-size: .82rem; line-height: 1.74; color: #e3daef; letter-spacing: .04em }
.keywords::before { content: ""; display: block; width: 2.35rem; margin: 0 auto .44rem; border-top: 1px solid #726184 }
.single { display: flex; align-items: center; justify-content: space-evenly; margin: 1.6rem 0; gap: 3vw }
.single .face { width: 38vw; flex: none }
.single .caption { flex: 1; text-align: center }
.single .card-name { margin: 0; font-size: 1.5rem }
.single .english { font-size: .86rem }
.single .keywords { font-size: .92rem; line-height: 1.9 }
.single .orientation { margin: .7rem 0; font-size: .86rem }
.single .keywords::before { margin-bottom: .65rem }
.reading h3 { color: #dbb9ef }
.reading .summary { color: #ffecd0 }
.reading p { color: #eee7f5 }
@media (max-width: 379px) {
  .spread { margin-inline: -1.3vw; gap: 2vw }
  .card-name { font-size: 1.04rem }
  .english { font-size: .7rem }
}
"""


def _tarot_card_face_svg(card: dict[str, Any], idx: int) -> str:
    numeral = str(card.get("numeral") or "")
    glyph = str(card.get("glyph") or card.get("suit") or "")
    element = str(card.get("element") or "")
    is_court = card.get("arcana") == "minor" and numeral.strip().upper() in _COURT_NUMERALS
    return card_art.tarot_frame(idx, numeral, glyph, element, is_court=is_court, reversed_card=bool(card.get("reversed")))


def build_tarot_html(data: dict[str, Any], reading: Reading | None = None) -> str:
    question = str(data.get("question") or "").strip()
    cards = data.get("cards") if isinstance(data.get("cards"), list) else []
    single = data.get("spread") == "single" or len(cards) == 1
    spread = str(data.get("spread_zh") or ("单张指引" if single else "三牌阵"))
    # The three position headings already spell out the timeline.
    heading = spread.removesuffix("（过去·现在·未来）")
    q_html = f'<p class="asked {_flow(question)}">{_esc(question)}</p>' if question else ""
    cover = f"""
    <header class="tarot-head">
      {card_art.STARS}
      <h1>韦特塔罗 · {_esc(heading)}</h1>
      {q_html}
    </header>"""

    cols = []
    for idx, card in enumerate(cards):
        if not isinstance(card, dict):
            continue
        pos = card.get("position") or ("指引" if single else f"第{idx + 1}张")
        rev = bool(card.get("reversed"))
        orientation = card.get("orientation") or ("逆位" if rev else "正位")
        elem = f'<i></i>{_esc(card["element"])}元素' if card.get("element") else ""
        keywords = _str_list(card.get("keywords")) or _str_list(card.get("reversed_keywords" if rev else "upright_keywords"))
        kw = "<br>".join(_esc(k) for k in keywords[:3])
        position = f'<div class="position serif">{_esc(pos)}</div>' if not single else ""
        cols.append(f"""
        <div class="{"single" if single else "card"}">
          {position}
          {_tarot_card_face_svg(card, idx)}
          <div class="caption">
            <div class="card-name serif">{_esc(card.get("name_zh"))}</div>
            <div class="english">{_esc(card.get("name_en"))}</div>
            <div class="orientation"><b class="{"reversed" if rev else "upright"}">{_esc(orientation)}</b>{elem}</div>
            <div class="keywords">{kw}</div>
          </div>
        </div>""")

    body = "".join(cols)
    if not single:
        body = f'<div class="spread">{body}</div>'
    return _wrap_doc(f"塔罗牌阵 · {spread}", _TAROT_CSS, cover, body, reading, advice_label=ADVICE_LABELS["tarot"])


# ============================================================================
# 5. History text builders (stored in bot.db for accurate follow-up context)
# ============================================================================

def almanac_history_text(data: dict[str, Any]) -> str:
    """Concise, fact-complete plain-text summary of an almanac card for chat history."""
    date_str = str(data.get("date") or "")
    weekday = str(data.get("weekday") or "")
    lunar_text = str(data.get("lunar_text") or "")
    gz = " ".join(
        f"{data.get(k)}{suf}"
        for k, suf in (("lunar_year_gz", "年"), ("lunar_month_gz", "月"), ("lunar_day_gz", "日"))
        if data.get(k)
    )
    zodiac = str(data.get("zodiac") or "")
    jieqi = str(data.get("jieqi") or "").strip()
    next_jq = data.get("next_jieqi") if isinstance(data.get("next_jieqi"), dict) else None

    head_bits = [f"{date_str} {weekday}".strip(), lunar_text]
    if gz:
        head_bits.append(gz)
    if zodiac:
        head_bits.append(f"生肖{zodiac}")
    if jieqi:
        head_bits.append(f"今日节气：{jieqi}")
    elif next_jq and next_jq.get("name"):
        head_bits.append(f"下节气：{next_jq['name']}({next_jq.get('date', '')})")

    yi = "、".join(_str_list(data.get("yi"))) or "诸事不宜"
    ji = "、".join(_str_list(data.get("ji"))) or "无"
    pos = data.get("positions") if isinstance(data.get("positions"), dict) else {}
    chong = str(data.get("chong") or "—")
    zhi_xing = str(data.get("zhi_xing") or "—")
    xiu = str(data.get("xiu") or "—")

    lines = [
        f"[图片] 【老黄历】{' · '.join(b for b in head_bits if b)}",
        f"宜：{yi}",
        f"忌：{ji}",
        f"冲煞：{chong} | 值星：{zhi_xing} | 星宿：{xiu} | 财神：{pos.get('cai', '—')} · 喜神：{pos.get('xi', '—')} · 福神：{pos.get('fu', '—')}",
    ]
    sc = [x for x in (data.get("shichen") or ()) if isinstance(x, dict)]
    if sc:
        good = [f"{x.get('name', '')}({x.get('range', '')})" for x in sc if x.get("luck") == "吉"]
        bad = [str(x.get("name") or "") for x in sc if x.get("luck") == "凶"]
        lines.append(f"吉时：{'、'.join(good) or '无'} | 凶时：{'、'.join(bad) or '无'}")
    return "\n".join(lines)


def bazi_history_text(data: dict[str, Any]) -> str:
    """Plain-text summary of a Bazi card for chat history: the chart, never the birth date, time or place."""
    name = str(data.get("subject_name") or "命主")
    gender_zh = str(data.get("gender_zh") or _GENDER_ZH.get(str(data.get("gender") or ""), "未知"))
    dm = data.get("day_master")
    dm_lbl = str(dm.get("label") if isinstance(dm, dict) else (dm or "")).strip()
    time_known = bool(data.get("time_known", True))

    head = f"[图片] 【八字命盘】{name}（{gender_zh}）" + (f" · 日主：{dm_lbl}" if dm_lbl else "")
    lines = [head]

    pillars = _normalize_pillars(data.get("pillars"), time_known)
    p_parts = []
    for idx, p in enumerate(pillars):
        lbl = str(p.get("label") or ("年柱", "月柱", "日柱", "时柱")[idx])
        if not _pillar_known(p, idx, time_known):
            p_parts.append(f"{lbl} {p.get('gz') or '未知'}")
        else:
            gz = str(p.get("gz") or f"{p.get('gan', '')}{p.get('zhi', '')}")
            ss = str(p.get("shishen_gan") or p.get("shishen") or "")
            p_parts.append(f"{lbl} {gz}" + (f"({ss})" if ss else ""))
    lines.append("四柱：" + " · ".join(p_parts))

    if data.get("jie_ambiguous"):
        alts = data.get("jie_alternatives") if isinstance(data.get("jie_alternatives"), dict) else {}
        bef, aft = alts.get("before") or {}, alts.get("after") or {}
        lines.append("交节提示：出生日临近交节，年柱/月柱未定"
                     f"（前 {bef.get('year', '—')}年/{bef.get('month', '—')}月，后 {aft.get('year', '—')}年/{aft.get('month', '—')}月）")

    wx = data.get("wuxing_counts") if isinstance(data.get("wuxing_counts"), dict) else {}
    wx_str = " ".join(f"{k}{int(wx.get(k) or 0)}" for k in _WUXING_ORDER)
    missing = _str_list(data.get("wuxing_missing"))
    known_n = sum(_pillar_known(p, i, time_known) for i, p in enumerate(pillars))
    lines.append(f"五行：{wx_str}" + (f"（仅计已确定的{known_n}柱）" if known_n < 4
                                     else f"（缺{'、'.join(missing)}）" if missing else "（五行俱全）"))

    dayun = data.get("dayun") if isinstance(data.get("dayun"), dict) else None
    if dayun and isinstance(dayun.get("items"), list) and dayun["items"]:
        cur_idx = dayun.get("current_index")
        dy_items = []
        for i, it in enumerate(dayun["items"][:8]):
            if not isinstance(it, dict):
                continue
            tag = "[当运]" if (cur_idx is not None and i == cur_idx) else ""
            dy_items.append(f"{it.get('gz', '')}({it.get('start_age', '')}岁){tag}")
        approx_txt = "·估算" if dayun.get("approx") else ""
        lines.append(
            f"大运（{dayun.get('direction', '')} {dayun.get('start_age', '')}岁起运{approx_txt}）："
            + " / ".join(dy_items)
        )
    else:
        lines.append("大运：未排")

    liunian = data.get("liunian") if isinstance(data.get("liunian"), dict) else None
    if liunian and liunian.get("gz"):
        lines.append(
            f"流年：{liunian.get('year', '')} {liunian.get('gz', '')}"
            + (f"({liunian['shishen_gan']})" if liunian.get("shishen_gan") else "")
        )

    return "\n".join(lines)


def iching_history_text(data: dict[str, Any]) -> str:
    """Concise, fact-complete plain-text summary of an I Ching hexagram card for chat history."""
    question = str(data.get("question") or "").strip()
    ben = data.get("ben_gua") if isinstance(data.get("ben_gua"), dict) else {}
    bian = data.get("bian_gua") if isinstance(data.get("bian_gua"), dict) else None
    lines_raw = data.get("lines") if isinstance(data.get("lines"), list) else []
    chg_pos = data.get("changing_positions") if isinstance(data.get("changing_positions"), list) else []
    focus = data.get("focus_yaoci") if isinstance(data.get("focus_yaoci"), list) else []
    rule = str(data.get("reading_rule") or "").strip()

    ben_name = str(ben.get("full_name") or ben.get("name") or "—")
    ben_num = f"第{ben['number']}卦" if ben.get("number") is not None else ""
    if bian:
        bian_name = str(bian.get("full_name") or bian.get("name") or "—")
        bian_num = f"第{bian['number']}卦" if bian.get("number") is not None else ""
        head = f"[图片] 【周易卦象】{ben_name}({ben_num}) → {bian_name}({bian_num})"
    else:
        head = f"[图片] 【周易卦象】{ben_name}({ben_num} · 静卦)"

    out = [head]
    if question:
        out.append(f"所问：{question}")
    out.append(
        f"本卦：{ben_name}（上{ben.get('upper', '')}下{ben.get('lower', '')}）"
        f"｜卦辞：{ben.get('guaci', '')}｜大象：{ben.get('xiang', '')}"
    )
    if bian:
        out.append(
            f"变卦：{bian.get('full_name') or bian.get('name', '')}（上{bian.get('upper', '')}下{bian.get('lower', '')}）"
            f"｜卦辞：{bian.get('guaci', '')}"
        )
    if lines_raw:
        yao_desc = [
            f"{ln.get('label', '')}({ln.get('kind', '')}{ln.get('mark', '')})"
            for ln in lines_raw
            if isinstance(ln, dict)
        ]
        out.append("六爻（初→上）：" + "、".join(yao_desc))
    out.append(f"动爻：{'第' + '、'.join(str(p) for p in chg_pos) + '爻' if chg_pos else '无'}")
    if rule:
        out.append(f"断卦规则：{rule}")
    if focus:
        f_parts = []
        for it in focus:
            if isinstance(it, dict):
                f_parts.append(f"{it.get('gua_name', '')}·{it.get('label', '')}：{it.get('text', '')}")
            elif str(it or "").strip():
                f_parts.append(str(it))
        if f_parts:
            out.append("重点爻辞：" + " | ".join(f_parts))
    return "\n".join(out)


def tarot_history_text(data: dict[str, Any]) -> str:
    """Concise, fact-complete plain-text summary of a Tarot spread card for chat history."""
    question = str(data.get("question") or "").strip()
    cards = data.get("cards") if isinstance(data.get("cards"), list) else []
    spread_zh = str(data.get("spread_zh") or ("单张指引" if len(cards) <= 1 else "圣三角牌阵"))
    head = f"[图片] 【塔罗牌阵】{spread_zh}" + (f" · 所问：{question}" if question else "")
    lines = [head]
    for idx, c in enumerate(cards):
        if not isinstance(c, dict):
            continue
        pos = str(c.get("position") or f"第{idx + 1}张")
        name_zh = str(c.get("name_zh") or "")
        name_en = str(c.get("name_en") or "")
        is_rev = bool(c.get("reversed"))
        ori = str(c.get("orientation") or ("逆位" if is_rev else "正位"))
        elem = str(c.get("element") or "")
        kws = _str_list(c.get("keywords")) or _str_list(c.get("reversed_keywords" if is_rev else "upright_keywords"))
        meta = "，".join(x for x in (name_en, ori, f"{elem}元素" if elem else "") if x)
        kw_str = "、".join(kws[:3])
        lines.append(f"- {pos}：{name_zh}（{meta}）｜关键词：{kw_str}")
    return "\n".join(lines)


# ============================================================================
# 6. Unified card renderer (8s hard budget via webrender, graceful degradation)
# ============================================================================

def card_title(kind: str, data: dict[str, Any]) -> str:
    if kind == "almanac":
        return f"老黄历 · {data.get('date') or ''}".strip(" ·")
    if kind == "bazi":
        return f"八字命盘 · {data.get('subject_name') or '命主'}"
    if kind == "iching":
        ben = data.get("ben_gua") if isinstance(data.get("ben_gua"), dict) else {}
        bian = data.get("bian_gua") if isinstance(data.get("bian_gua"), dict) else None
        ben_n = ben.get("full_name") or ben.get("name") or ""
        if bian:
            bian_n = bian.get("full_name") or bian.get("name") or ""
            return f"周易卦象 · {ben_n} → {bian_n}"
        return f"周易卦象 · {ben_n}".strip(" ·")
    if kind == "tarot":
        spread_zh = data.get("spread_zh") or "塔罗牌阵"
        return f"塔罗牌阵 · {spread_zh}"
    raise ValueError(f"unsupported fortune card kind: {kind!r}")


_HTML_BUILDERS = {
    "almanac": build_almanac_html,
    "bazi": build_bazi_html,
    "iching": build_iching_html,
    "tarot": build_tarot_html,
}
_HISTORY_BUILDERS = {
    "almanac": almanac_history_text,
    "bazi": bazi_history_text,
    "iching": iching_history_text,
    "tarot": tarot_history_text,
}


def history_text(kind: str, data: dict[str, Any], reading: Reading | None = None) -> str:
    """A card in words, as the chat history keeps it."""
    return _HISTORY_BUILDERS[kind](data) + (f"\n解读：{reading.plain(advice_label(kind))}" if reading else "")


def render_card(
    kind: str,
    data: dict[str, Any],
    *,
    width: int = 420,
    scale: float = 2.0,
    total_timeout: float = 8.0,
    on_sent: Callable[[], None] | None = None,
    reading: Reading | None = None,
    record_meta: dict[str, Any] | None = None,
    ephemeral: bool = False,
    fallback_text: str = "",
) -> FortuneCard | None:
    """Render a fortune card, with the model's `reading` under the chart, to a high-DPI PNG via WKWebView.

    Returns `None` if building or rendering fails (including timeouts, busy helper, or OS errors),
    so callers smoothly degrade to text-only replies without aborting a tool call.
    """
    if kind not in _HTML_BUILDERS:
        raise ValueError(f"unsupported fortune card kind: {kind!r}")

    try:
        html_doc = _HTML_BUILDERS[kind](data, reading)
        in_words = history_text(kind, data, reading)
        title = card_title(kind, data)
        img = webrender.render_html(
            html_doc,
            title=title,
            width=width,
            scale=scale,
            total_timeout=total_timeout,
        )
    except Exception as e:
        detail = str(e) if isinstance(e, webrender.RenderError) else f"{type(e).__name__}: {e}"
        log(f"fortune: render {kind} card failed: {detail}")
        return None

    return FortuneCard(
        png=img.png,
        width=img.width,
        height=img.height,
        title=img.title or title,
        sha256=img.sha256,
        history_text=in_words,
        on_sent=on_sent,
        record_meta=record_meta,
        ephemeral=ephemeral,
        fallback_text=fallback_text,
    )
