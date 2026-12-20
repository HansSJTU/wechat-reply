"""Chinese traditional almanac (老黄历) structured data extractor."""

from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo

from lunar_python import Solar

_DEFAULT_TZ = ZoneInfo("Asia/Shanghai")
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_MIN_YEAR = 1900
_MAX_YEAR = 2100


def _resolve_date(
    date_str: str | None,
    *,
    tz: ZoneInfo | None = None,
    now: float | None = None,
) -> dt.date:
    if date_str is None or not date_str.strip():
        zone = tz or _DEFAULT_TZ
        if now is not None:
            resolved = dt.datetime.fromtimestamp(now, tz=zone).date()
        else:
            resolved = dt.datetime.now(zone).date()
        if not (_MIN_YEAR <= resolved.year <= _MAX_YEAR):
            raise ValueError(f"日期年份需在 {_MIN_YEAR}–{_MAX_YEAR} 之间：{resolved.isoformat()}")
        return resolved

    raw = date_str.strip()
    m = _DATE_RE.match(raw)
    if not m:
        raise ValueError(f"无效日期格式，请使用 YYYY-MM-DD：{date_str!r}")
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (_MIN_YEAR <= year <= _MAX_YEAR):
        raise ValueError(f"日期年份需在 {_MIN_YEAR}–{_MAX_YEAR} 之间：{raw}")
    try:
        return dt.date(year, month, day)
    except ValueError as exc:
        raise ValueError(f"无效公历日期：{raw}") from exc


def get_almanac(
    date_str: str | None = None,
    *,
    tz: ZoneInfo | None = None,
    now: float | None = None,
) -> dict:
    """Return structured Chinese almanac data for ``date_str`` (YYYY-MM-DD) or today."""
    target = _resolve_date(date_str, tz=tz, now=now)
    solar = Solar.fromYmd(target.year, target.month, target.day)
    lunar = solar.getLunar()

    next_jq = lunar.getNextJieQi(True)
    next_jieqi = {
        "name": next_jq.getName(),
        "date": next_jq.getSolar().toYmd(),
    }

    sha = lunar.getDaySha()
    chong = f"冲{lunar.getDayChongShengXiao()}({lunar.getDayChongGan()}{lunar.getDayChong()})煞{sha}"

    # lunar.getTimes() returns 13 slots: early 子 (00:00-00:59), 丑..亥, late 子 (23:00-23:59).
    # Deduplicate to the 12 canonical Chinese double-hours (子..亥) for a clean 6x2 grid.
    raw_times = lunar.getTimes()
    shichen: list[dict] = []
    for idx, item in enumerate(raw_times[:12]):
        time_range = "23:00-00:59" if idx == 0 else f"{item.getMinHm()}-{item.getMaxHm()}"
        shichen.append({
            "name": item.getZhi(),
            "gz": item.getGanZhi(),
            "range": time_range,
            "luck": item.getTianShenLuck(),
            "tian_shen": item.getTianShen(),
        })

    year_gz = lunar.getYearInGanZhi()
    month_gz = lunar.getMonthInGanZhi()
    day_gz = lunar.getDayInGanZhi()
    lunar_text = f"{year_gz}年{lunar.getMonthInChinese()}月{lunar.getDayInChinese()}"

    return {
        "date": target.isoformat(),
        "year": target.year,
        "month": target.month,
        "day": target.day,
        "weekday": f"星期{solar.getWeekInChinese()}",
        "zodiac_sign": f"{solar.getXingZuo()}座",
        "lunar_text": lunar_text,
        "lunar_year_gz": year_gz,
        "lunar_month_gz": month_gz,
        "lunar_day_gz": day_gz,
        "zodiac": lunar.getYearShengXiao(),
        "jieqi": lunar.getJieQi() or "",
        "next_jieqi": next_jieqi,
        "yi": [x for x in lunar.getDayYi() if x],
        "ji": [x for x in lunar.getDayJi() if x],
        "chong": chong,
        "sha": sha,
        "zhi_xing": lunar.getZhiXing(),
        "xiu": f"{lunar.getXiu()}({lunar.getXiuLuck()})",
        "pengzu": [lunar.getPengZuGan(), lunar.getPengZuZhi()],
        "positions": {
            "cai": lunar.getDayPositionCaiDesc(),
            "xi": lunar.getDayPositionXiDesc(),
            "fu": lunar.getDayPositionFuDesc(),
        },
        "ji_shen": [x for x in lunar.getDayJiShen() if x],
        "xiong_sha": [x for x in lunar.getDayXiongSha() if x],
        "shichen": shichen,
    }
