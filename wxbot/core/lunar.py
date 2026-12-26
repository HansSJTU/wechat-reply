"""Chinese lunar calendar (via lunar_python) and chat-timezone scheduling helpers: quiet hours, local times,
repeat rules and their next firing."""
import datetime
import re
from zoneinfo import ZoneInfo

from lunar_python import Lunar, LunarMonth, LunarYear, Solar

from .cron import Cron, CronError

WEEKDAYS = "一二三四五六日"


def leap_month(year: int) -> int:
    """The leap month of lunar `year`, 0 if it has none."""
    return LunarYear.fromYear(year).getLeapMonth()


def lunar_to_solar(year: int, month: int, day: int, is_leap: bool = False) -> datetime.date:
    """Gregorian date of a lunar date. A leap month the year does not have falls back to the regular month,
    and a day past the month's end (三十 in a 29-day month) to its last day."""
    if not 1 <= month <= 12:
        raise ValueError(f"lunar month out of range: {month}")
    m = -month if is_leap and leap_month(year) == month else month
    s = Lunar.fromYmd(year, m, min(max(1, day), LunarMonth.fromYm(year, m).getDayCount())).getSolar()
    return datetime.date(s.getYear(), s.getMonth(), s.getDay())


def solar_to_lunar(d: datetime.date) -> tuple[int, int, int, bool]:
    """(lunar year, month, day, is leap month) of a Gregorian date."""
    lu = Solar.fromYmd(d.year, d.month, d.day).getLunar()
    return lu.getYear(), abs(lu.getMonth()), lu.getDay(), lu.getMonth() < 0


def lunar_text(d: datetime.date) -> str:
    """The lunar date of a Gregorian one, as the model is told it: 农历2025年闰6月15日."""
    year, month, day, leap = solar_to_lunar(d)
    return f"农历{year}年{'闰' if leap else ''}{month}月{day}日"


# ---- timezone, quiet hours & recurrence math -------------------------------

def parse_hhmm(hhmm: str) -> tuple[int, int]:
    parts = str(hhmm).strip().split(":")
    return int(parts[0]) % 24, int(parts[1]) if len(parts) > 1 else 0


def in_quiet_hours(now_ts: float, tz: ZoneInfo, quiet: tuple[str, str]) -> bool:
    """True when `now_ts` in `tz` falls inside `[start, end)` (supports midnight wrap like 23:00-06:00)."""
    dt = datetime.datetime.fromtimestamp(now_ts, tz)
    cur = dt.hour * 60 + dt.minute
    sh, sm = parse_hhmm(quiet[0])
    eh, em = parse_hhmm(quiet[1])
    start, end = sh * 60 + sm, eh * 60 + em
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def quiet_end_timestamp(now_ts: float, tz: ZoneInfo, quiet: tuple[str, str]) -> float:
    """Next UTC timestamp when quiet hours end (for deferring non-transient alerts)."""
    dt = datetime.datetime.fromtimestamp(now_ts, tz)
    eh, em = parse_hhmm(quiet[1])
    cand = dt.replace(hour=eh, minute=em, second=0, microsecond=0)
    if cand <= dt:
        cand += datetime.timedelta(days=1)
    return cand.timestamp()


def parse_local_iso(iso_str: str, tz: ZoneInfo, default_hour: int = 8) -> float | None:
    """Parse 'YYYY-MM-DD HH:MM' / 'YYYY-MM-DDTHH:MM' / 'YYYY-MM-DD' in `tz` to UTC timestamp."""
    s = (iso_str or "").strip()
    if not s:
        return None
    s = s.replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(s[:19], fmt)
            if fmt == "%Y-%m-%d":
                dt = dt.replace(hour=default_hour, minute=0, second=0)
            return dt.replace(tzinfo=tz).timestamp()
        except ValueError:
            continue
    try:
        dt = datetime.datetime.fromisoformat(iso_str.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.timestamp()
    except ValueError:
        return None


def calendar_table(now_ts: float, tz: ZoneInfo, days: int = 14) -> str:
    """Compact calendar reference for prompts so the LLM never miscalculates '下周三' or '后天'."""
    base = datetime.datetime.fromtimestamp(now_ts, tz).date()
    lines = []
    tags = {0: "（今天）", 1: "（明天）", 2: "（后天）"}
    for i in range(days):
        d = base + datetime.timedelta(days=i)
        _, lm, ld, leap = solar_to_lunar(d)
        lines.append(f"{d:%Y-%m-%d} 周{WEEKDAYS[d.weekday()]}{tags.get(i, '')} [农历{'闰' if leap else ''}{lm}月{ld}日]")
    return "\n".join(lines)


_LUNAR_ISO_RE = re.compile(
    r"^\s*(\d{4})-(闰)?(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?\s*$"
)


def parse_lunar_parts(iso_str: str, default_hour: int = 8,
                      is_leap: bool = False) -> tuple[int, int, int, bool, int, int, int] | None:
    """Parse lunar 'YYYY-MM-DD[ HH:MM[:SS]]' (or 'YYYY-闰MM-DD...') without Gregorian strptime validation."""
    m = _LUNAR_ISO_RE.match(iso_str or "")
    if not m:
        return None
    year, leap_tok, month, day = int(m.group(1)), bool(m.group(2)), int(m.group(3)), int(m.group(4))
    if not (1 <= month <= 12 and 1 <= day <= 30):
        return None
    hh = int(m.group(5)) if m.group(5) is not None else default_hour
    mm = int(m.group(6)) if m.group(6) is not None else 0
    ss = int(m.group(7)) if m.group(7) is not None else 0
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return None
    return year, month, day, bool(is_leap or leap_tok), hh, mm, ss


def parse_lunar_iso(iso_str: str, tz: ZoneInfo, default_hour: int = 8, is_leap: bool = False) -> float | None:
    """Parse a lunar local date/time string in `tz` and convert it to a UTC timestamp."""
    parts = parse_lunar_parts(iso_str, default_hour=default_hour, is_leap=is_leap)
    if parts is None:
        return None
    year, month, day, leap, hh, mm, ss = parts
    sd = lunar_to_solar(year, month, day, is_leap=leap)
    return datetime.datetime(sd.year, sd.month, sd.day, hh, mm, ss, tzinfo=tz).timestamp()


def _clamp_solar_date(year: int, month: int, day: int) -> datetime.date:
    # Clamp e.g. Feb 29 -> Feb 28 in non-leap years, day 31 -> 30 in 30-day months
    month = min(max(1, int(month)), 12)
    for d in range(min(max(1, int(day)), 31), 0, -1):
        try:
            return datetime.date(year, month, d)
        except ValueError:
            continue
    return datetime.date(year, month, 1)


def event_date(year: int, rule: dict, calendar_type: str) -> datetime.date:
    """The day a yearly rule's event falls on in `year` (lunar: that lunar year). ValueError for a month past 12."""
    month, day = int(rule.get("month", 1)), int(rule.get("day", 1))
    if calendar_type == "lunar":
        return lunar_to_solar(year, month, day, is_leap=bool(rule.get("is_leap", False)))
    return _clamp_solar_date(year, month, day)


def day_start(ts: float, tz: ZoneInfo) -> float:
    """Local midnight of the day `ts` falls on."""
    return datetime.datetime.fromtimestamp(ts, tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def repeat_rule(rtype: str, hour: int, minute: int, *, weekday: int = 0, month: int = 1, day: int = 1,
                is_leap: bool = False, advance_days=(0,)) -> dict | None:
    """A repeat_rule for daily / weekly (weekday 0 = Monday) / monthly / yearly; None for anything else."""
    if rtype == "daily":
        return {"type": "daily", "hour": hour, "minute": minute}
    if rtype == "weekly":
        return {"type": "weekly", "weekday": weekday, "hour": hour, "minute": minute}
    if rtype == "monthly":
        return {"type": "monthly", "day": day, "hour": hour, "minute": minute}
    if rtype == "yearly":
        return {"type": "yearly", "month": month, "day": day, "is_leap": is_leap, "hour": hour, "minute": minute,
                "advance_days": sorted({max(0, int(a)) for a in advance_days} or {0}, reverse=True)}
    return None


def next_trigger_at(rule: dict | None, calendar_type: str, tz: ZoneInfo, after_ts: float) -> float | None:
    """The next UTC trigger timestamp strictly > `after_ts` for a repeating reminder/anniversary. Yearly rules
    with `advance_days` (e.g. [1, 0]) fire on each of those days before the event: whichever comes next."""
    if not isinstance(rule, dict):
        return None
    rtype = rule.get("type")
    if rtype == "cron":  # always solar wall-clock in the chat timezone
        try:
            return Cron(str(rule.get("expr") or "")).next_after(after_ts, tz)
        except CronError:
            return None
    hour = int(rule.get("hour", 8))
    minute = int(rule.get("minute", 0))
    now_dt = datetime.datetime.fromtimestamp(after_ts, tz)

    if rtype == "daily":
        cand = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if cand.timestamp() <= after_ts:
            cand += datetime.timedelta(days=1)
        return cand.timestamp()

    if rtype == "weekly":
        wd = int(rule.get("weekday", 0)) % 7  # 0=Mon .. 6=Sun
        delta = (wd - now_dt.weekday()) % 7
        cand = (now_dt + datetime.timedelta(days=delta)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if cand.timestamp() <= after_ts:
            cand += datetime.timedelta(days=7)
        return cand.timestamp()

    if rtype == "monthly":
        day = int(rule.get("day", 1))
        if calendar_type == "lunar":
            ly, lm, _, cur_leap = solar_to_lunar(now_dt.date())
            for _ in range(15):
                slots = [True] if cur_leap else ([False, True] if leap_month(ly) == lm else [False])
                cur_leap = False
                for lp in slots:
                    d = lunar_to_solar(ly, lm, day, is_leap=lp)
                    cand = datetime.datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz)
                    if cand.timestamp() > after_ts:
                        return cand.timestamp()
                lm += 1
                if lm > 12:
                    ly, lm = ly + 1, 1
            return None
        y, m = now_dt.year, now_dt.month
        for _ in range(13):
            d = _clamp_solar_date(y, m, day)
            cand = datetime.datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz)
            if cand.timestamp() > after_ts:
                return cand.timestamp()
            m += 1
            if m > 12:
                y, m = y + 1, 1
        return None

    if rtype == "yearly":
        advance = {max(0, int(x)) for x in (rule.get("advance_days") or [0])}
        # previous, current, and next two years (a lunar year can lag the solar one by ~1 month)
        for y in range(now_dt.year - 1, now_dt.year + 3):
            try:
                ev = event_date(y, rule, calendar_type)
            except ValueError:
                continue
            fires = [datetime.datetime.combine(ev - datetime.timedelta(days=a), datetime.time(hour, minute),
                                               tzinfo=tz).timestamp() for a in advance]
            nxt = min((t for t in fires if t > after_ts), default=None)
            if nxt is not None:
                return nxt
    return None


def upcoming(rule: dict | None, calendar_type: str, tz: ZoneInfo, trigger_at: float | None, now: float,
             days: int = 371) -> dict:
    """When a reminder is on, for a calendar: {"days": local dates within `days` from now, "time": "HH:MM", "often"}.
    A yearly rule counts the day itself, not its advance notices. The month hides dots for frequent rules, but
    a selected day still needs them. Daily rules cover every day from their first date. Cron can skip days."""
    if not rule:
        at = datetime.datetime.fromtimestamp(trigger_at, tz) if trigger_at else None
        return {"days": [at.date().isoformat()] if at else [], "time": f"{at:%H:%M}" if at else "", "often": False}
    rule = {**rule, "advance_days": [0]}
    try:
        cron = Cron(str(rule.get("expr") or "")) if rule.get("type") == "cron" else None
    except CronError:
        return {"days": [], "time": "", "often": False}
    out, clock, t = [], "", now
    often, times = False, {}
    while True:
        t = cron.next_after(t, tz) if cron else next_trigger_at(rule, calendar_type, tz, t)
        if not t or t > now + days * 86400:
            break
        at = datetime.datetime.fromtimestamp(t, tz)
        day, hhmm = at.date(), f"{at:%H:%M}"
        if rule.get("type") == "daily":
            return {"days": [day.isoformat()], "time": hhmm, "often": True}
        clock = clock or hhmm
        if out and (day - out[-1]).days < 7:
            often = True
        out.append(day)
        if hhmm != clock:
            times[day.isoformat()] = hhmm
        if cron:  # one row per rule per day, at its first remaining firing
            t = at.replace(hour=23, minute=59, second=59).timestamp()
    result = {"days": [d.isoformat() for d in out], "time": clock, "often": often}
    if times:
        result["day_times"] = times
    return result
