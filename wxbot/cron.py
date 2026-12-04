"""5-field cron expressions for repeating reminders (via cronsim), evaluated in the chat's local timezone.

Fields: minute hour day-of-month month day-of-week; `*`, `N`, `A-B`, `*/S`, `A-B/S`, comma lists, and English
month / weekday names. Weekday 0 and 7 are both Sunday. As in Vixie cron, when both day-of-month and
day-of-week are restricted, a day matches if EITHER does. Aliases: @hourly @daily @midnight @weekly @monthly
@yearly @annually.
"""
import datetime
from zoneinfo import ZoneInfo

from cronsim import CronSim, CronSimError

_ALIASES = {
    "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0", "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@hourly": "0 * * * *",
}


class CronError(ValueError):
    pass


class Cron:
    def __init__(self, expr: str):
        raw = " ".join((expr or "").split())
        self.expr = _ALIASES.get(raw.lower(), raw)
        self._sims(datetime.datetime.now(datetime.timezone.utc))  # validate now (also: a date that never exists)

    def _sims(self, start: datetime.datetime) -> CronSim:
        try:
            return CronSim(self.expr, start)
        except CronSimError as e:
            raise CronError(f"{e} (分 时 日 月 周): {self.expr!r}") from e

    def upcoming(self, tz: ZoneInfo, from_ts: float, n: int = 64) -> list[float]:
        """The next `n` firings strictly after `from_ts`, wall-clock in `tz`."""
        it = self._sims(datetime.datetime.fromtimestamp(from_ts, tz))
        return [next(it).timestamp() for _ in range(n)]

    def next_after(self, after_ts: float, tz: ZoneInfo) -> float:
        """First firing strictly after `after_ts` (UTC seconds), wall-clock in `tz`."""
        return self.upcoming(tz, after_ts, 1)[0]


def build_rule(expr: str, tz: ZoneInfo, now: float, min_gap_minutes: float = 30) -> tuple[dict, float]:
    """Validate `expr` for a reminder; return ({"type": "cron", "expr": ...}, next trigger ts).

    Raises CronError for a malformed expression or one that would fire more often than every
    `min_gap_minutes` (each firing costs an LLM pre-check and a WeChat message)."""
    c = Cron(expr)
    ts = c.upcoming(tz, now)
    gap = min(b - a for a, b in zip(ts, ts[1:]))
    if min_gap_minutes > 0 and gap < min_gap_minutes * 60:
        raise CronError(f"fires every {gap / 60:.0f} min; reminders must be at least {min_gap_minutes:g} min apart")
    return {"type": "cron", "expr": c.expr}, ts[0]
