"""Port Authority Trans-Hudson (PATH) train commute disruption monitor plugin.

Polls the official PANYNJ PATH alerts feed (`/bin/portauthority/alerts?agency=PATH`, zero API keys)
strictly during configured commute windows (default: Mon-Fri `07:00-10:30 to_ny` & `17:00-18:30 to_nj`
America/New_York, skipping US federal holidays). Stays completely silent during normal operation, elevator
outages, planned schedules, and minor delays; notifies only when an active train service incident on a
watched line (`lines`, or the lines through the chat's `stations`) reaches `min_severity` (default:
`significant_delay` or `suspended`), and re-notifies only if an already-notified incident escalates.

Whether an incident matters for this window's direction (to Manhattan in the morning, back to New Jersey
in the evening) and for the chat's own stations is left to the drafting LLM, which answers [不回] when not:
alert prose is too varied for rules, and an alert worth drafting is rare enough to afford one call.
"""
import datetime
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import holidays
import httpx

from ..core import schema
from ..core.config import _check_hhmm, chat_timezone
from ..core.log import log_throttled
from ..core.lunar import WEEKDAYS, parse_hhmm
from . import ChatAttachable, Pusher, chat_plugin_cfg, register_attachable, register_pusher

PATH_ALERTS_URL = "https://www.panynj.gov/bin/portauthority/alerts"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
      "Accept": "application/json"}

SEVERITY_RANK = {
    "normal": 0,
    "minor_delay": 1,
    "significant_delay": 2,
    "suspended": 3,
}
SEVERITY_LABEL_ZH = {
    "normal": "正常运行",
    "minor_delay": "轻微延误",
    "significant_delay": "严重延误",
    "suspended": "线路停运",
    "resolved": "已恢复",  # the all-clear after one the chat was told about
}

LINE_ALIASES = {
    "NWK-WTC": "NWK-WTC", "WTC-NWK": "NWK-WTC", "RED": "NWK-WTC",
    "JSQ-33": "JSQ-33", "33-JSQ": "JSQ-33", "JSQ-33S": "JSQ-33", "33S-JSQ": "JSQ-33", "YELLOW": "JSQ-33",
    "HOB-WTC": "HOB-WTC", "WTC-HOB": "HOB-WTC", "GREEN": "HOB-WTC",
    "HOB-33": "HOB-33", "33-HOB": "HOB-33", "HOB-33S": "HOB-33", "33S-HOB": "HOB-33", "BLUE": "HOB-33",
}
CANONICAL_LINES = ("NWK-WTC", "JSQ-33", "HOB-WTC", "HOB-33")
LINE_STATIONS = {  # weekday stops, NJ terminus first
    "NWK-WTC": ("NWK", "HAR", "JSQ", "GRV", "EXP", "WTC"),
    "JSQ-33": ("JSQ", "GRV", "NPT", "CHR", "09S", "14S", "23S", "33S"),
    "HOB-WTC": ("HOB", "NPT", "EXP", "WTC"),
    "HOB-33": ("HOB", "CHR", "09S", "14S", "23S", "33S"),
}
STATIONS = {  # code: (display name, other accepted spellings); spaces and punctuation are ignored when matching
    "NWK": ("Newark", "Newark Penn", "Newark Penn Station"),
    "HAR": ("Harrison",),
    "JSQ": ("Journal Square", "Journal Sq"),
    "GRV": ("Grove Street", "Grove St", "Grove"),
    "EXP": ("Exchange Place", "Exchange Pl", "Exch Pl"),
    "NPT": ("Newport", "Pavonia", "Pavonia/Newport"),
    "HOB": ("Hoboken",),
    "WTC": ("World Trade Center", "World Trade"),
    "CHR": ("Christopher St", "Christopher Street"),
    "09S": ("9th St", "9th Street", "9 St"),
    "14S": ("14th St", "14th Street", "14 St"),
    "23S": ("23rd St", "23rd Street", "23 St"),
    "33S": ("33rd St", "33rd Street", "33 St"),
}
_STATION_KEYS = {re.sub(r"[^A-Z0-9]", "", name.upper()): code
                 for code, names in STATIONS.items() for name in (code, *names)}
DIRECTION_LABEL_ZH = {"to_ny": "去曼哈顿", "to_nj": "回新泽西", "both": "双向"}
US_HOLIDAYS = holidays.US()  # the 11 federal holidays plus observed Fri / Mon; years fill in on first lookup
_WINDOW_RE = re.compile(r"^\s*(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})(?:\s+(to_ny|to_nj|both))?\s*$")
_LINE_PAT = r"(?:NWK-WTC|WTC-NWK|JSQ-33S?|33S?-JSQ|HOB-WTC|WTC-HOB|HOB-33S?|33S?-HOB)"
_LINE_CODE_RE = re.compile(rf"\b({_LINE_PAT})\b", re.I)
# "… HOB-33 suspended. NWK-WTC, JSQ-33, HOB-WTC running." names the lines that are fine
_RUNNING_LINES_RE = re.compile(
    rf"\b{_LINE_PAT}(?:\s*(?:,|&|\band\b)\s*{_LINE_PAT})*"
    r"\s+(?:(?:trains?|service)\s+)?(?:are\s+|is\s+)?(?:running|operating)"
    r"(?:\s+normally|\s+on\s+(?:or\s+close\s+to\s+)?schedule)?\s*(?:[.;]|$)", re.I)
_MS_DATE_RE = re.compile(r"\((\d+)\)")
_LEAD_TIME_RE = re.compile(r"^\s*\d{1,2}:\d{2}\s*[APap][Mm]:\s*")

# Classification patterns
_ELEVATOR_RE = re.compile(r"\b(?:elevator|escalator)s?\b", re.I)
_TRAIN_DISRUPT_OVERRIDE_RE = re.compile(
    r"\b(?:NWK-WTC|WTC-NWK|JSQ-33S?|HOB-WTC|HOB-33S?|trains?\s+(?:are\s+)?(?:suspend|stopped|halted|experiencing\s+significant))\b",
    re.I,
)
_PLANNED_RE = re.compile(
    r"\b(?:planned\s+service|weekend\s+service|daytime\s+service|thanksgiving|holiday\s+service|"
    r"overnight\s+service\s+advisory|service\s+schedule)\b",
    re.I,
)
_ROUTINE_OVERNIGHT_RE = re.compile(
    r"overnight\s+trains?\s+(?:may|subject\s+to).{0,40}delays?\s+of\s+up\s+to\s+1\d\s+min", re.I
)
_UNPLANNED_OVERRIDE_RE = re.compile(r"\b(?:emergency|unplanned|unexpected)\b", re.I)
_NORMAL_RECOVERY_RE = re.compile(
    r"\b(?:resuming\s+normal\s+service|back\s+to\s+normal|normal\s+service\s+(?:has\s+)?resumed|"
    r"operating\s+on\s+or\s+close\s+to\s+schedule|all\s+clear)\b",
    re.I,
)
_RESUMING_DELAYS_RE = re.compile(r"\bresuming(?:\s+service)?\s+with\s+(?:residual\s+)?delays?\b", re.I)
_SUSPENDED_RE = re.compile(
    r"\b(?:suspend(?:ed|ing)?|suspension|no\s+(?:train\s+)?service|"
    r"(?:trains?|service)\s+(?:are\s+|is\s+)?(?:temporarily\s+)?(?:stopped|halted|held|out\s+of\s+service)|"
    r"service\s+outage|evacuat(?:ed|ion|ing)|"
    r"shuttle\s+bus(?:es)?\s+(?:are\s+)?(?:replacing|in\s+place|operating)|"
    r"station\s+(?:is\s+)?(?:temporarily\s+)?closed)\b",
    re.I,
)
_SIGNIFICANT_RE = re.compile(
    r"\b(?:significant|major|severe|heavy|extensive|extended|long|considerable|substantial|extreme)"
    r"\s+(?:residual\s+)?delays?\b",
    re.I,
)
_DISRUPT_ACTION_RE = re.compile(
    r"\b(?:cross[- ]?honor(?:ing|ed)?|bypass(?:ing|ed)|(?:not|without)\s+stopping\s+at|"
    r"skipping\s+(?:stops?|stations?))\b",
    re.I,
)
_DELAY_MINS_RE = re.compile(
    r"\bdelays?\s+(?:of\s+)?(?:up\s+to\s+)?(\d+)(?:\s*[-–to]+\s*(\d+))?\s*(?:min(?:ute)?s?)\b|"
    r"\b(\d+)(?:\s*[-–to]+\s*(\d+))?\s*[- ]?min(?:ute)?\s+delays?\b",
    re.I,
)
_DELAY_HOURS_RE = re.compile(
    r"\bdelays?\s+(?:of\s+)?(?:up\s+to\s+)?(\d+(?:\.\d+)?)\s*(?:hr|hour)s?\b|"
    r"\b(\d+(?:\.\d+)?)\s*[- ]?(?:hr|hour)\s+delays?\b",
    re.I,
)
_MINOR_DELAY_RE = re.compile(
    r"\b(?:delay(?:s|ed|ing)?|single[- ]?track(?:ing)?|mechanical\s+problem|signal\s+(?:problem|malfunction)|"
    r"track\s+condition|switch\s+problem|track/platform\s+changes?)\b",
    re.I,
)

def parse_window(spec: str) -> tuple[int, int, str]:
    """`'07:00-10:30 to_ny'` -> `(start, end, direction)`, minutes of the day and `to_ny` / `to_nj` / `both`
    (no direction = both). Raises ValueError if invalid."""
    m = _WINDOW_RE.match(spec) if isinstance(spec, str) else None
    if not m:
        raise ValueError(f"时间段格式无效：{spec!r}（应为 HH:MM-HH:MM [to_ny|to_nj|both]，如 07:00-10:30 to_ny）")
    for part in m.group(1, 2):
        _check_hhmm(part, f"时间段 {spec!r}")
    (sh, sm), (eh, em) = map(parse_hhmm, m.group(1, 2))
    if sh * 60 + sm >= eh * 60 + em:
        raise ValueError(f"时间段开始时间必须早于结束时间：{spec!r}")
    return sh * 60 + sm, eh * 60 + em, m.group(3) or "both"


def window_label(spec: str) -> str:
    """`'07:00 - 10:30 to_ny'` -> `'07:00-10:30 去曼哈顿'` for the /agent panel."""
    start, end, direction = parse_window(spec)
    return f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d} {DIRECTION_LABEL_ZH[direction]}"


def normalize_line(raw: str) -> str:
    """Normalize a PATH line code or alias to canonical form (`NWK-WTC`, `JSQ-33`, `HOB-WTC`, `HOB-33`)."""
    s = re.sub(r"\s+", "", raw).upper()
    return LINE_ALIASES.get(s, "")


def normalize_station(raw: str) -> str:
    """A station name or code (`Grove Street`, `grove st`, `GRV`) as its code, or "" if unknown."""
    return _STATION_KEYS.get(re.sub(r"[^A-Z0-9]", "", raw.upper()), "")


def watched_lines(pcfg: dict) -> list[str]:
    """Lines to watch: `lines`, or the lines through `stations`, or both narrowed to their overlap; [] = all."""
    lines = [normalize_line(x) for x in pcfg["lines"]]
    stations = {normalize_station(x) for x in pcfg["stations"]}
    via = [ln for ln, stops in LINE_STATIONS.items() if stations & set(stops)]
    return [ln for ln in lines if ln in via] if lines and stations else lines or via


def extract_lines(text: str) -> list[str]:
    """Line codes the alert is about, leaving out the ones it only names as running (all of them, if it
    names nothing else)."""
    def codes(t: str) -> list[str]:
        return list(dict.fromkeys(LINE_ALIASES[m.group(1).upper()] for m in _LINE_CODE_RE.finditer(t)))
    return codes(_RUNNING_LINES_RE.sub(" ", text)) or codes(text)


def parse_alert_timestamp(raw: dict) -> float | None:
    """Parse PANYNJ `/Date(<ms>)/` or UTC `SentDate` + `SentTime` into a Unix timestamp."""
    m = _MS_DATE_RE.search(str(raw.get("sentdate2") or ""))
    if m:
        return int(m.group(1)) / 1000.0
    sd = str(raw.get("SentDate") or "").strip()
    st = str(raw.get("SentTime") or "").strip()
    if sd:
        for fmt in ("%m/%d/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y"):
            try:
                dt = datetime.datetime.strptime(f"{sd} {st}".strip() if "%H" in fmt else sd, fmt)
                return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
            except ValueError:
                continue
    return None


def _clean_message(msg: str) -> str:
    return re.sub(r"\s+", " ", _LEAD_TIME_RE.sub("", str(msg or ""))).strip()


def normalize_incidents(raw_items: list[dict]) -> list[dict]:
    """Group raw PANYNJ Everbridge alert rows by incident (`ebid` / `messageid`), keeping the latest update."""
    by_key: dict[str, dict] = {}
    for item in raw_items:
        ebid = item.get("ebid")
        mid = item.get("messageid")
        if ebid not in (None, ""):
            key = f"ebid:{ebid}"
        elif mid not in (None, ""):
            key = f"mid:{mid}"
        else:
            continue
        sent_at = parse_alert_timestamp(item) or 0.0
        mid_num = int(mid) if isinstance(mid, (int, float)) or (isinstance(mid, str) and mid.isdigit()) else 0
        rec = {
            "incident_key": key,
            "ebid": ebid,
            "messageid": mid_num,
            "sent_at": sent_at,
            "started_at": sent_at,
            "update_count": 1,
            "state": str(item.get("state") or "").strip(),
            "template": str(item.get("TemplateName") or "").strip(),
            "subject": str(item.get("Subject") or "").strip(),
            "message": _clean_message(item.get("SentMessage") or ""),
            "raw_message": str(item.get("SentMessage") or "").strip(),
        }
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = rec
            continue
        cnt = prev["update_count"] + 1
        earliest = min(t for t in (prev["started_at"], sent_at) if t > 0) if (prev["started_at"] or sent_at) else 0.0
        if (sent_at, mid_num) >= (prev["sent_at"], prev["messageid"]):
            rec["started_at"] = earliest
            rec["update_count"] = cnt
            by_key[key] = rec
        else:
            prev["started_at"] = earliest
            prev["update_count"] = cnt
    out = list(by_key.values())
    out.sort(key=lambda x: (x["sent_at"], x["messageid"]), reverse=True)
    return out


def classify_incident(inc: dict) -> tuple[str, int, str]:
    """Classify one normalized PATH incident into `(severity_name, severity_rank, reason)`."""
    if str(inc.get("state") or "").strip().lower() == "closed":
        return "normal", 0, "closed"

    template = inc.get("template") or ""
    subject = inc.get("subject") or ""
    message = inc.get("message") or ""
    meta_text = f"{template} {subject}".strip()
    body_text = f"{subject} {message}".strip()
    all_text = f"{template} {subject} {message}".strip()

    # 1. Elevator / escalator outages are never train service delays (unless they also report train suspension)
    if _ELEVATOR_RE.search(all_text) and not _TRAIN_DISRUPT_OVERRIDE_RE.search(body_text):
        return "normal", 0, "elevator_or_escalator"

    # 2. Planned / holiday / routine overnight advisories
    if (_PLANNED_RE.search(meta_text) or _ROUTINE_OVERNIGHT_RE.search(body_text)) and not _UNPLANNED_OVERRIDE_RE.search(body_text):
        return "normal", 0, "planned_advisory"

    # 3. Recovery / normal service updates
    if _NORMAL_RECOVERY_RE.search(body_text):
        return "normal", 0, "resuming_normal"
    if _RESUMING_DELAYS_RE.search(body_text) and not _SUSPENDED_RE.search(body_text) and not _SIGNIFICANT_RE.search(body_text):
        return "minor_delay", 1, "resuming_with_delays"

    # 4. Suspension / service halt / evacuation (rank 3)
    m_susp = _SUSPENDED_RE.search(body_text)
    if m_susp:
        return "suspended", 3, m_susp.group(0).lower()

    # 5. Significant / major / severe delays, >= 20 min delays, bypassing / cross-honoring (rank 2)
    m_sig = _SIGNIFICANT_RE.search(body_text)
    if m_sig:
        return "significant_delay", 2, m_sig.group(0).lower()

    for m_min in _DELAY_MINS_RE.finditer(body_text):
        nums = [int(g) for g in m_min.groups() if g and g.isdigit()]
        if nums and max(nums) >= 20:
            return "significant_delay", 2, f"delay_{max(nums)}min"

    if _DELAY_HOURS_RE.search(body_text):
        return "significant_delay", 2, "delay_hours"

    m_act = _DISRUPT_ACTION_RE.search(body_text)
    if m_act:
        return "significant_delay", 2, m_act.group(0).lower()

    # 6. Minor delays / track or platform changes (rank 1)
    if _MINOR_DELAY_RE.search(body_text):
        return "minor_delay", 1, "minor_delay"

    return "normal", 0, "other"


def fetch_path_alerts(hours: int = 8, timeout: float = 12.0) -> list[dict]:
    """Fetch raw alert rows from PANYNJ's official PATH alerts endpoint."""
    r = httpx.get(PATH_ALERTS_URL, params={"agency": "PATH", "hours": str(int(hours))}, headers=UA, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"PATH alerts HTTP {r.status_code}")
    data = r.json()
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        return data["data"]
    return []


def path_timezone(cfg: dict, chat: str, pcfg: dict, profiles: dict[str, dict] | None = None) -> ZoneInfo:
    """The commute schedule's zone: the plugin's `timezone`, or the chat's when that is empty."""
    tz_name = pcfg["timezone"].strip()
    return ZoneInfo(tz_name) if tz_name else chat_timezone(cfg, chat, resolved=profiles)


def active_commute_direction(now: float, tz: ZoneInfo, pcfg: dict) -> str | None:
    """The commute direction being watched at `now` (`to_ny` / `to_nj` / `both` when windows of both kinds
    overlap), or None outside the windows, on other weekdays and, with `exclude_holidays`, on US holidays."""
    dt = datetime.datetime.fromtimestamp(now, tz)
    if dt.isoweekday() not in pcfg["weekdays"] or (pcfg["exclude_holidays"] and dt.date() in US_HOLIDAYS):
        return None
    hm = dt.hour * 60 + dt.minute
    dirs = {d for start, end, d in map(parse_window, pcfg["windows"]) if start <= hm <= end}
    return None if not dirs else dirs.pop() if len(dirs) == 1 else "both"


def in_commute_window(now: float, tz: ZoneInfo, pcfg: dict) -> bool:
    return active_commute_direction(now, tz, pcfg) is not None


def _station_label(raw: str) -> str:
    code = normalize_station(raw)
    return f"{STATIONS[code][0]} ({code})"


def _line_matches(alert_lines: list[str], filter_lines: list[str]) -> bool:
    """Empty filter monitors all lines; system-wide alerts (empty alert_lines) match any filter."""
    if not filter_lines or not alert_lines:
        return True
    return bool(set(alert_lines) & set(filter_lines))


def evaluate_path_alerts(chat: str, raw_items: list[dict], pcfg: dict, prev_state: dict,
                         now: float, direction: str = "both") -> tuple[list[dict], dict, dict]:
    """Pure evaluation: turn raw PANYNJ alert rows into proactive events + next state + UI snapshot.
    `direction` is the commute direction being watched; incidents are remembered per direction, so one the
    drafter judged irrelevant for the morning commute can still be said for the evening one. An incident asked
    about in this direction that then resumes normal service or closes yields one all-clear event, whose
    `payload.resolves` lists the dedup keys it follows up on (`check_path` keeps it only if one went out)."""
    incidents = normalize_incidents(raw_items)
    min_rank = SEVERITY_RANK[pcfg["min_severity"].strip().lower()]
    max_age_sec = float(pcfg["max_alert_age_hours"]) * 3600.0
    filter_lines = watched_lines(pcfg)

    prev_notified = {
        k: v for k, v in ((prev_state or {}).get("notified") or {}).items()
        if now - v["at"] < max(max_age_sec, 6 * 3600.0)
    }
    next_notified = dict(prev_notified)

    events: list[dict] = []
    active_alerts: list[dict] = []
    worst_sev = "normal"
    worst_rank = 0

    def event(inc: dict, sev: str, dedup_key: str, lines: list[str], **extra) -> dict:
        return {
            "chat": chat,
            "source": "path",
            "dedup_key": dedup_key,
            "dedup_window_hours": max(6.0, float(pcfg["max_alert_age_hours"])),
            "kind": sev,
            "payload": {
                "incident_key": inc["incident_key"],
                "severity": sev,
                "severity_zh": SEVERITY_LABEL_ZH.get(sev, sev),
                "lines": lines,
                "direction": direction,
                "subject": inc["subject"],
                "message": inc["message"],
                "template": inc["template"],
                "sent_at": inc["sent_at"],
                "update_count": inc["update_count"],
                **extra,
            },
        }

    for inc in incidents:
        sev, rank, reason = classify_incident(inc)
        if inc["sent_at"] and now - inc["sent_at"] > max_age_sec:
            continue
        lines = extract_lines(f"{inc['subject']} {inc['message']}")
        key = f"{inc['incident_key']}:{direction}"
        prev_rec = prev_notified.get(key)
        if reason in ("closed", "resuming_normal"):
            if prev_rec and not prev_rec.get("resolved"):
                next_notified[key] = {**prev_rec, "resolved": True, "at": now}
                events.append(event(inc, "resolved", f"path:{inc['incident_key']}:resolved:{direction}", lines,
                                    reason=reason, escalated_from=None,
                                    severity_zh="已恢复（官方已关闭该警报）" if reason == "closed" else "已恢复（官方恢复通知）",
                                    resolves=[f"path:{inc['incident_key']}:{s}:{direction}"
                                              for s, r in SEVERITY_RANK.items() if r >= min_rank]))
            continue
        entry = {
            "incident_key": inc["incident_key"],
            "state": inc["state"] or "Open",
            "severity": sev,
            "severity_zh": SEVERITY_LABEL_ZH.get(sev, sev),
            "rank": rank,
            "reason": reason,
            "lines": lines,
            "subject": inc["subject"],
            "message": inc["message"],
            "sent_at": inc["sent_at"],
            "update_count": inc["update_count"],
        }

        if not _line_matches(lines, filter_lines):
            continue  # not this chat's lines (or its stations' lines): neither its status nor its alert cards
        if rank > 0:
            active_alerts.append(entry)
        if rank > worst_rank:
            worst_rank = rank
            worst_sev = sev
        if rank < min_rank:
            continue

        prev_rank = prev_rec["max_rank"] if prev_rec else 0
        if rank < prev_rank or (rank == prev_rank and inc["messageid"] == prev_rec["mid"]):
            # Already asked at this severity or higher, and nothing new: refresh without asking again
            next_notified[key] = {**prev_rec, "at": now}
            continue
        # New, worse, or an update of one asked at this severity: an update goes to the drafter again
        # under the same dedup key, so the scheduler drops it if it went out, and re-asks if the drafter
        # had declined it (e.g. the NJ-bound suspension that now runs in both directions)
        next_notified[key] = {"max_rank": rank, "mid": inc["messageid"], "at": now}
        events.append(event(inc, sev, f"path:{inc['incident_key']}:{sev}:{direction}", lines, reason=reason,
                            escalated_from=next((k for k, r in SEVERITY_RANK.items() if r == prev_rank), None)
                            if 0 < prev_rank < rank else None))

    next_state = {**(prev_state or {}), "notified": next_notified}
    snapshot = {
        "fetched_at": now,
        "status": worst_sev,
        "status_zh": SEVERITY_LABEL_ZH.get(worst_sev, worst_sev),
        "active_alerts": active_alerts[:10],
        "total_fetched": len(incidents),
    }
    return events, next_state, snapshot


def check_path(cfg, store, profiles: dict[str, dict], is_chat_on, now: float | None = None,
               force: bool = False, sent_statuses: tuple[str, ...] = ("sent",), **_) -> list[dict]:
    """Poll PANYNJ PATH alerts for all path-enabled chats currently inside their commute window."""
    now = time.time() if now is None else now
    due_chats: list[tuple[str, dict, dict, str]] = []

    for chat in profiles:
        pcfg = chat_plugin_cfg(cfg, chat, "path", resolved=profiles)
        if not pcfg.get("enabled"):
            continue
        if not force and not is_chat_on(chat):
            continue
        tz = path_timezone(cfg, chat, pcfg, profiles=profiles)
        direction = active_commute_direction(now, tz, pcfg)
        if not force and direction is None:
            continue
        prev = store.get_state(f"path:state:{chat}", {})
        if not force and now - prev.get("last_poll", 0.0) < float(pcfg["poll_minutes"]) * 60.0:
            continue
        due_chats.append((chat, pcfg, prev, direction or "both"))

    if not due_chats:
        return []

    feed_cache: dict[int, list[dict]] = {}
    out_events: list[dict] = []

    for chat, pcfg, prev, direction in due_chats:
        hours = int(pcfg["lookback_hours"])
        if hours not in feed_cache:  # chats sharing a lookback share one request
            try:
                feed_cache[hours] = fetch_path_alerts(hours=hours)
            except Exception as e:
                log_throttled(f"path:fetch:{hours}", f"path alerts fetch failed: {e}", every=1800.0, now=now)
                continue
        evs, next_state, snap = evaluate_path_alerts(chat, feed_cache[hours], pcfg, prev, now, direction)
        next_state["last_poll"] = now
        store.set_state(f"path:state:{chat}", next_state, at=now)
        store.set_state(f"path:snapshot:{chat}", snap, at=now)
        # an all-clear only follows a disruption the chat was actually told about, not one the drafter declined
        out_events.extend(ev for ev in evs if "resolves" not in ev["payload"] or any(
            store.has_proactive_dedup(chat, "path", k, since=now - ev["dedup_window_hours"] * 3600.0,
                                      statuses=sent_statuses) for k in ev["payload"]["resolves"]))

    return out_events


class PathPlugin(ChatAttachable, Pusher):
    id = "path"
    name = "PATH 通勤监控"
    description = ("工作日通勤时段监控纽约/新泽西 PATH 地铁官方警报（默认早去曼哈顿、晚回新泽西，排除美国法定假日，"
                   "可限定起点站），仅在严重延误或停运时通知")
    category = "交通"
    ability = "工作日通勤时段 PATH 地铁严重延误或停运时，主动提醒"
    min_gap = False  # a disrupted commute is said right away, whatever was said a minute ago
    supports_test = True
    defaults = {
        "poll_minutes": 3,
        "timezone": "America/New_York",
        "weekdays": [1, 2, 3, 4, 5],
        "windows": ["07:00-10:30 to_ny", "17:00-18:30 to_nj"],
        "exclude_holidays": True,
        "min_severity": "significant_delay",
        "stations": [],
        "lines": [],
        "lookback_hours": 8,
        "max_alert_age_hours": 6.0,
        "max_per_day": 6,
    }
    # how the /agent panel shows each setting: label, help, unit, advanced (folded under 高级设置), enum {value: label}
    param_meta = {
        "weekdays": {"label": "通勤日", "kind": "weekdays"},
        "windows": {"label": "通勤时段",
                    "help": "输入后回车添加，如「07:00-10:30 to_ny」：to_ny 去曼哈顿，to_nj 回新泽西，不写就是双向"},
        "stations": {"label": "出发站", "help": "输入站名后回车添加，如 Grove Street；只提醒经过这些站的线路，留空不限"},
        "min_severity": {"label": "最低提醒级别",
                         "enum": {"minor_delay": "轻微延误", "significant_delay": "严重延误", "suspended": "只有停运"}},
        "exclude_holidays": {"label": "节假日静默", "help": "11 个联邦假日和它们的补休日"},
        "max_per_day": {"label": "每日推送上限", "unit": "条"},
        "lines": {"label": "线路", "advanced": True,
                  "help": "可选 NWK-WTC / JSQ-33 / HOB-WTC / HOB-33，回车添加；留空按出发站推算"},
        "timezone": {"label": "通勤时区", "list": "tzList", "advanced": True, "help": "留空用会话的时区"},
        "poll_minutes": {"label": "轮询间隔", "unit": "分钟", "advanced": True},
        "lookback_hours": {"label": "警报回溯时长", "unit": "小时", "advanced": True, "help": "1～24"},
        "max_alert_age_hours": {"label": "警报过期时长", "unit": "小时", "advanced": True},
    }

    def validate_config(self, pcfg: dict, pfx: str) -> None:
        if "timezone" in pcfg:
            tz_val = pcfg["timezone"]
            if not isinstance(tz_val, str):
                raise ValueError(f"{pfx}.timezone 必须是字符串")
            if tz_val.strip():
                try:
                    ZoneInfo(tz_val.strip())
                except (ZoneInfoNotFoundError, KeyError, ValueError):
                    raise ValueError(f"{pfx}.timezone 不是有效的 IANA 时区：{tz_val!r}") from None
        if "weekdays" in pcfg:
            wds = pcfg["weekdays"]
            if not isinstance(wds, list) or any(isinstance(x, bool) or not isinstance(x, int) or not (1 <= x <= 7) for x in wds):
                raise ValueError(f"{pfx}.weekdays 必须是 1~7 的整数数组（1=周一 .. 7=周日）")
        if "windows" in pcfg:
            ws = pcfg["windows"]
            schema.check_str_list(ws, f"{pfx}.windows")
            for w in ws:
                parse_window(w)
        if "exclude_holidays" in pcfg and not isinstance(pcfg["exclude_holidays"], bool):
            raise ValueError(f"{pfx}.exclude_holidays 必须是布尔值")
        if "min_severity" in pcfg:
            sev = str(pcfg["min_severity"]).strip().lower()
            if sev not in ("minor_delay", "significant_delay", "suspended"):
                raise ValueError(
                    f"{pfx}.min_severity 无效：{pcfg['min_severity']!r}（可选 minor_delay / significant_delay / suspended）"
                )
        if "lines" in pcfg:
            schema.check_str_list(pcfg["lines"], f"{pfx}.lines")
            for ln in pcfg["lines"]:
                if not normalize_line(ln):
                    raise ValueError(
                        f"{pfx}.lines 包含未知线路：{ln!r}（可选 {', '.join(CANONICAL_LINES)}）"
                    )
        if "stations" in pcfg:
            schema.check_str_list(pcfg["stations"], f"{pfx}.stations")
            for st in pcfg["stations"]:
                if not normalize_station(st):
                    raise ValueError(f"{pfx}.stations 包含未知站点：{st!r}（可选 {', '.join(v[0] for v in STATIONS.values())}）")
        if pcfg.get("lines") and pcfg.get("stations") and not watched_lines(pcfg):
            raise ValueError(f"{pfx}.lines 与 stations 没有共同线路：没有任何线路会被监控")
        if "lookback_hours" in pcfg:
            schema.check_num(pcfg["lookback_hours"], f"{pfx}.lookback_hours", lo=1, hi=24)
        for k, lo in (("poll_minutes", 1), ("max_alert_age_hours", 0.5), ("max_per_day", 0)):
            if k in pcfg:
                schema.check_num(pcfg[k], f"{pfx}.{k}", lo=lo)

    check = staticmethod(check_path)

    def draft_event(self, scheduler, ev: dict, now: float) -> str:
        chat = ev["chat"]
        payload = ev["payload"]
        pcfg = chat_plugin_cfg(scheduler.cfg, chat, "path", resolved=scheduler.profiles)
        tz = path_timezone(scheduler.cfg, chat, pcfg, profiles=scheduler.profiles)
        direction = payload["direction"]
        stations = "、".join(_station_label(x) for x in pcfg["stations"])
        if payload["severity"] == "resolved":
            instructions = (
                "你是一个纽约/新泽西通勤微信群的贴心助手。之前在群里报过的这次 PATH 故障已经结束："
                "官方发了恢复通知，或者直接关闭了这条警报（这时官方内容还是关闭前最后一条故障描述，以已恢复为准）。"
                "请用一句简短的简体中文（纯文本，不用 Markdown）告诉大家哪条线、哪个方向已经恢复；"
                "原文如果还提到残余延误，就顺带说一句。"
            )
            return scheduler.generate(chat, instructions, self._facts(payload, tz, now, stations))
        instructions = (
            "你是一个纽约/新泽西通勤微信群的贴心助手。现在正值通勤时段，PATH 地铁刚出现严重延误或停运故障。"
            "请用 1~2 句简短清晰的简体中文（纯文本，不用 Markdown）说清受影响的线路、方向、故障状态（严重延误/停运及原因），"
            "如果原文提到了替代方案（如 NJT / HBLR / 渡轮 cross-honoring 或接驳巴士）一定顺带写上，方便大家调整出门或换乘。"
            "如果仔细看原文只是常规通知、电梯故障、已经恢复正常或轻微延误，就只输出 [不回]。"
        )
        if direction != "both":
            instructions += (f"现在只关心{DIRECTION_LABEL_ZH[direction]}方向的通勤：原文写明故障只在另一个方向"
                             "（例如 WTC-bound / 33 St-bound / NY-bound 是去曼哈顿，NWK / JSQ / HOB / NJ-bound 是回新泽西）时，就只输出 [不回]。")
        if stations:
            instructions += (f"群友从【{stations}】出发往返曼哈顿：故障明确只影响与这些站无关的地方"
                             "（不经过这些站的线路、只是绕过别的车站、只在这些站和曼哈顿之间以外的区段停运）时，就只输出 [不回]。")
        return scheduler.generate(chat, instructions, self._facts(payload, tz, now, stations))

    @staticmethod
    def _facts(payload: dict, tz: ZoneInfo, now: float, stations: str) -> str:
        cur = datetime.datetime.fromtimestamp(now, tz)
        esc = payload["escalated_from"]
        esc_note = f"（已从{SEVERITY_LABEL_ZH[esc]}升级）" if esc else ""
        return (
            f"当前当地时间：{cur:%Y-%m-%d %H:%M} 星期{WEEKDAYS[cur.weekday()]} ({tz.key})\n"
            f"当前监控方向：{DIRECTION_LABEL_ZH[payload['direction']]}\n"
            f"关注起点站：{stations or '不限'}\n"
            f"判定级别：{payload['severity_zh']}{esc_note}\n"
            f"受影响线路：{'、'.join(payload['lines']) or '未指定（可能全线）'}\n"
            f"官方标题：{payload['subject']}\n"
            f"官方内容：{payload['message']}"
        )

    def snapshot(self, store, chat: str, cfg: dict, profiles: dict[str, dict]) -> dict | None:
        """The last poll's result plus what the current settings mean right now (window, holiday, filters)."""
        now = time.time()
        pcfg = chat_plugin_cfg(cfg, chat, "path", resolved=profiles)
        tz = path_timezone(cfg, chat, pcfg, profiles=profiles)
        direction = active_commute_direction(now, tz, pcfg)
        today = datetime.datetime.fromtimestamp(now, tz).date()
        snap = store.get_state(f"path:snapshot:{chat}") or {
            "fetched_at": None, "status": "normal", "status_zh": "尚未拉取", "active_alerts": []}
        return {
            **snap,
            "in_window": direction is not None,
            "active_direction_zh": DIRECTION_LABEL_ZH[direction] if direction else "",
            "holiday": US_HOLIDAYS.get(today) if pcfg["exclude_holidays"] else None,
            "exclude_holidays": pcfg["exclude_holidays"],
            "windows_zh": [window_label(w) for w in pcfg["windows"]],
            "weekdays": pcfg["weekdays"],
            "stations_zh": [_station_label(x) for x in pcfg["stations"]],
            "lines_filter": watched_lines(pcfg),
            "timezone": tz.key,
        }

    def test_chat(self, cfg: dict, store, chat: str, profiles: dict[str, dict]) -> dict:
        now = time.time()
        pcfg = chat_plugin_cfg(cfg, chat, "path", resolved=profiles)
        raw = fetch_path_alerts(hours=int(pcfg["lookback_hours"]))
        direction = active_commute_direction(now, path_timezone(cfg, chat, pcfg, profiles=profiles), pcfg)
        evs, _, snap = evaluate_path_alerts(chat, raw, pcfg, {}, now, direction or "both")
        store.set_state(f"path:snapshot:{chat}", snap, at=now)
        snap = self.snapshot(store, chat, cfg, profiles)
        return {"ok": True, "plugin": self.id, "in_window": snap["in_window"], "snapshot": snap,
                "matched_events": evs}


PLUGIN = PathPlugin()
register_attachable(PLUGIN)
register_pusher(PLUGIN)
