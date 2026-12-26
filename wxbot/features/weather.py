"""QWeather (和风天气) proactive weather plugin: official alerts, minutely rain, and forecast drops.

Supports QWeather Ed25519 JWT auth (PyJWT)
or plain `X-QW-Api-Key` header fallback. Credentials live in `secrets/keys.toml` (or env vars).

Endpoints:
  /weatheralert/v1/current/{lat}/{lon}   official alerts (the old /v7/warning/now was shut down)
  /v7/minutely/5m                        minutely precipitation (next 2 h, 5-min steps)
  /v7/weather/3d                         3-day forecast
"""
import datetime
import json
import os
import re
import time

import httpx
import jwt

from ai import keys, usage

from ..core import schema
from ..core.config import _check_hhmm, chat_llm_cfg, chat_profile, chat_quiet_hours, chat_timezone
from ..core.log import log, log_throttled
from ..core.lunar import WEEKDAYS, calendar_table, in_quiet_hours, parse_hhmm, parse_local_iso, quiet_end_timestamp
from ..core.paths import HOME
from ..infra import llm
from . import ChatAttachable, Pusher, chat_plugin_cfg, register_attachable, register_pusher

SEVERITY_RANK = {
    "white": 0, "白色": 0,
    "blue": 1, "蓝色": 1, "minor": 1,
    "yellow": 2, "黄色": 2, "moderate": 2,
    "orange": 3, "橙色": 3, "severe": 3,
    "red": 4, "红色": 4, "extreme": 4,
}
SEVERE_WEATHER_WORDS = ("暴雨", "大暴雨", "特大暴雨", "暴雪", "大暴雪", "特大暴雪", "冰雹", "台风", "强对流", "龙卷风")
NO_RAIN_DATA = "该地点没有分钟级降水数据"
NO_RAIN_DATA_WAIT = (3600.0, 86400.0)  # no minutely data for a place: first and longest wait, doubling in between
_no_rain_data: dict[str, tuple[float, float]] = {}  # coord -> (ask again at, the wait that led there)
ALERT_GONE_HOURS = 6  # an alert missing from the feed this long has ended; the same type and color later is news

TIMING_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["start_local", "notify_local", "reason"],
    "properties": {"start_local": {"type": "string"}, "notify_local": {"type": "string"},
                   "reason": {"type": "string"}},
}

TIMING_INSTRUCTIONS = """你是一位很懂人情世故的私人秘书，负责决定一条天气提醒什么时候发到家人的微信群里最合适。
提醒的价值在于：让人在需要的时候刚好想起来，而且还来得及做点什么。太早说（提前一两天）大家早忘了；太晚说（人已经睡了、已经出门了、天气已经来了）就没用了。

家里的作息：{quiet_end} 以后陆续起床，{morning} 左右刚起床、出门前看手机；{bedtime} 左右准备睡觉；{quiet_start}–{quiet_end} 在睡觉，不要打扰。

先想清楚这次天气“什么时候来、怎么影响人、人需要做什么”，再定时间：
- 影响出门、穿衣、通勤的（降温、霜冻、大雾、高温、白天下雨或刮风、道路结冰、雾霾）：当天早上 {morning} 左右说，出门前知道怎么穿、带不带伞、要不要早点出门就够了。
- 夜里或凌晨才来、睡前要动手的（夜里大风暴雨雷电要关窗、收阳台的衣服花草、凌晨降温要盖厚被子）：前一晚睡前 {bedtime} 左右说。
- 要提前准备、采购或改行程的（台风登陆、暴雪、会影响航班和出行计划的极端天气）：在大家还有时间行动的前一晚（20:00–21:00）说；只有台风这类影响极大的才可以再早，但最多提前一天。
- 当天晚些时候才来的（比如下午才起风、傍晚才下雨）：当天早上说，或者在来之前两三个小时、人还来得及调整时说。
- 已经开始、或者两三个小时内就到：现在就说。
- 不要在睡觉时间发，除非是橙色/红色预警而且危险就在这一夜里到来。

输出：
- start_local：这次天气真正开始影响的本地时间 "YYYY-MM-DD HH:MM"（按正文里的“预计明天早晨”“10 am Thursday”等换算；凌晨 03:00、早晨 06:00、上午 08:00、下午 14:00、傍晚 17:00、夜里 20:00；已经开始或说不清就填空字符串）。
- notify_local：你认为最合适的发送时间 "YYYY-MM-DD HH:MM"；最合适的时间已经过了就填现在。
- reason：一句话说明为什么选这个时间。"""

_JWT_CACHE: dict[str, tuple[float, str]] = {}
def _qweather_jwt(project_id: str, key_id: str, pem_path: str, now: float | None = None,
                  developer_id: str = "") -> str:
    """Sign a QWeather EdDSA (Ed25519) JWT valid for 15 minutes; cached until 1 min before expiry."""
    now = time.time() if now is None else now
    cache_key = f"{developer_id}:{project_id}:{key_id}:{pem_path}"
    cached = _JWT_CACHE.get(cache_key)
    if cached and cached[0] > now + 60:
        return cached[1]
    with open(pem_path if os.path.isabs(pem_path) else os.path.join(HOME, pem_path), "rb") as f:
        pem = f.read()
    exp = int(now) + 900
    claims = {**({"iss": developer_id} if developer_id else {}), "sub": project_id, "iat": int(now) - 30, "exp": exp}
    token = jwt.encode(claims, pem, algorithm="EdDSA", headers={"kid": key_id, "typ": None})  # QWeather: alg + kid only
    _JWT_CACHE[cache_key] = (exp, token)
    return token


def _qweather_creds() -> tuple[str, str, str, str, str, str]:
    """(host, developer_id, project_id, key_id, private_key_path, api_key) from secrets, stripped."""
    host = (keys.get("qweather_host") or "").strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    return (host, *((keys.get(k) or "").strip() for k in ("qweather_developer_id", "qweather_project_id",
                                                           "qweather_key_id", "qweather_private_key_path",
                                                           "qweather_api_key")))


def _qweather_configured() -> bool:
    """What _qweather_auth needs: the JWT set (host, project, key id, private key) or an API key."""
    host, _, pid, kid, pem, api_key = _qweather_creds()
    return bool((host and pid and kid and pem) or api_key)


def _qweather_auth() -> tuple[str, dict[str, str]] | None:
    """Return (host, auth_headers) or None if QWeather credentials are not configured.
    Raises if credentials are configured but unusable (e.g. the private key file is missing)."""
    host, dev_id, pid, kid, pem, api_key = _qweather_creds()
    if host and pid and kid and pem:
        return host, {"Authorization": f"Bearer {_qweather_jwt(pid, kid, pem, developer_id=dev_id)}"}
    if api_key:
        return host or "devapi.qweather.com", {"X-QW-Api-Key": api_key}
    return None


class NoDataError(RuntimeError):
    """QWeather has no such data for the place (minutely rain covers only some regions)."""


def _qget(host: str, headers: dict, path: str, params: dict, timeout: float = 15.0) -> dict:
    url = f"https://{host}{path}"
    r = httpx.get(url, headers=headers, params=params, timeout=timeout)
    if r.status_code != 200:
        err = NoDataError if r.status_code == 400 and "data-not-available" in r.text else RuntimeError
        raise err(f"QWeather HTTP {r.status_code} ({path}): {' '.join(r.text.split())[:200]}")
    data = r.json()
    code = str(data.get("code", ""))  # v7 endpoints carry a "code"; v1 endpoints use the HTTP status only
    if code and code not in ("200", "204"):
        raise RuntimeError(f"QWeather code {code} ({path})")
    return data


def normalize_alert(a: dict) -> dict:
    """Map one /weatheralert/v1 alert to the flat fields the rules and the panel use."""
    color = a.get("color") if isinstance(a.get("color"), dict) else {}
    event = a.get("eventType") if isinstance(a.get("eventType"), dict) else {}
    mtype = a.get("messageType") if isinstance(a.get("messageType"), dict) else {}
    return {
        "id": str(a.get("id") or ""),
        "title": a.get("headline") or "",
        "color": str(color.get("code") or "").lower(),
        "severity": str(a.get("severity") or "").lower(),
        "event_code": str(event.get("code") or event.get("name") or ""),
        "event_name": event.get("name") or "",
        "message_type": str(mtype.get("code") or "").lower(),
        "text": a.get("description") or "",
        "instruction": a.get("instruction") or "",
        "issued": a.get("issuedTime") or "",
        "onset": a.get("onsetTime") or a.get("effectiveTime") or "",
        "expires": a.get("expireTime") or "",
        "sender": a.get("senderName") or "",
    }


def _severity_rank(alert: dict) -> int:
    for key in ("color", "severity"):
        v = str(alert.get(key) or "").strip().lower()
        if v in SEVERITY_RANK:
            return SEVERITY_RANK[v]
    title = str(alert.get("title") or "")
    for word, rank in (("红色", 4), ("橙色", 3), ("黄色", 2), ("蓝色", 1)):
        if word in title:
            return rank
    return 1


def _max_wind_scale(scale_str: str) -> int:
    nums = [int(x) for x in re.findall(r"\d+", str(scale_str or ""))]
    return max(nums) if nums else 0


def _location_param(loc: dict) -> tuple[str, str]:
    """Return (v7 location string "lon,lat" or LocationID, display_name) from profile['location']."""
    name = str(loc.get("name") or loc.get("city") or "").strip()
    if loc.get("lon") is not None and loc.get("lat") is not None:
        return f"{float(loc['lon']):.2f},{float(loc['lat']):.2f}", name or f"{loc['lat']},{loc['lon']}"
    if loc.get("location_id"):
        return str(loc["location_id"]), name or str(loc["location_id"])
    return "", name


def place(cfg, store, chat: str, profiles) -> dict:
    """Where `chat`'s weather is asked, as {name, lat, lon} or {name, location_id}: its [chat_profiles.<chat>.location],
    or the place somebody set in the chat (weather_place.py) until that location is changed."""
    loc = chat_profile(cfg, chat, resolved=profiles).get("location") or {}
    said = (store.get_state(f"weather:place:{chat}") if store is not None else None) or {}
    return said["place"] if said and said["over"] == loc else loc


def set_place(cfg, store, chat: str, profiles, new: dict | None):
    """`new` = {name, lat, lon} in place of the configured location; None: back to that one."""
    over = chat_profile(cfg, chat, resolved=profiles).get("location") or {}
    store.set_state(f"weather:place:{chat}", {"place": new, "over": over} if new else None)
    if _location_param(new or over)[0] != asked_at(store, chat):
        drop_pending(store, chat)  # check_weather does it too, but one may be due before that runs


def asked_at(store, chat: str) -> str:
    """The coordinates the chat's weather was last asked for ("" before the first time): what is scheduled is about there."""
    for key in ("state", "snapshot"):  # a state from before it kept its coord: the snapshot saved with it has one
        if coord := (store.get_state(f"weather:{key}:{chat}", {}) or {}).get("coord"):
            return coord
    return ""


def drop_pending(store, chat: str, at: float | None = None):
    """The chat's weather is asked elsewhere now: what was scheduled for the old place is not said. The rows go
    altogether (none was sent), so moving back schedules them again."""
    for r in store.delete_source_reminders(chat, "weather"):
        log(f"[{chat}] weather #{r['id']} {r['source_key']} dropped: the place changed")
        store.log_proactive(chat, "weather", r["source_key"], "cancelled_by_source", r["title"], "天气地点改了", at=at)


def fetch_weather_snapshot(loc: dict, include_forecast: bool = True) -> dict:
    """Fetch alerts + minutely precipitation (+ optional 3-day forecast) for one location."""
    auth = _qweather_auth()
    if not auth:
        raise RuntimeError("和风天气凭据未配置（请在 secrets/keys.toml 配置 qweather_host + JWT 或 qweather_api_key）")
    host, headers = auth
    loc_str, name = _location_param(loc)
    if not loc_str:
        raise RuntimeError("该群未配置 location 经纬度（lat/lon）")

    snap = {"location": name, "coord": loc_str, "fetched_at": time.time(), "warnings": [], "minutely": {}, "daily": []}
    if loc.get("lat") is not None and loc.get("lon") is not None:
        path = f"/weatheralert/v1/current/{float(loc['lat']):.2f}/{float(loc['lon']):.2f}"
        try:
            w = _qget(host, headers, path, {"lang": "zh"})
            snap["warnings"] = [normalize_alert(a) for a in (w.get("alerts") or []) if isinstance(a, dict)]
        except Exception as e:
            snap["warning_error"] = str(e)
            log_throttled(f"weather:alert:{loc_str}", f"weather alert fetch ({name}) failed: {e}")
    else:
        snap["warning_error"] = "预警接口需要 lat/lon（LocationID 不支持）"

    ask_at, wait = _no_rain_data.get(loc_str, (0.0, 0.0))
    if snap["fetched_at"] < ask_at:
        snap["minutely_error"] = NO_RAIN_DATA
    else:
        try:
            m = _qget(host, headers, "/v7/minutely/5m", {"location": loc_str, "lang": "zh"})
            snap["minutely"] = {"summary": m.get("summary") or "", "items": m.get("minutely") or []}
            _no_rain_data.pop(loc_str, None)
        except NoDataError:
            snap["minutely_error"] = NO_RAIN_DATA
            first, longest = NO_RAIN_DATA_WAIT
            wait = min(wait * 2, longest) if wait else first
            _no_rain_data[loc_str] = (snap["fetched_at"] + wait, wait)
            log(f"weather: no minutely rain data for {name}; asking again in {wait / 3600:.0f} h")
        except Exception as e:
            snap["minutely_error"] = str(e)
            log_throttled(f"weather:minutely:{loc_str}", f"weather minutely fetch ({name}) failed: {e}")

    if include_forecast:
        try:
            d = _qget(host, headers, "/v7/weather/3d", {"location": loc_str, "lang": "zh"})
            snap["daily"] = d.get("daily") or []
        except Exception as e:
            snap["forecast_error"] = str(e)
            log_throttled(f"weather:3d:{loc_str}", f"weather 3d fetch ({name}) failed: {e}")

    return snap


def _parse_ts(value: str) -> float | None:
    """QWeather ISO time ("2026-11-24T06:42Z", "2026-11-24T14:42+08:00") -> UTC timestamp."""
    s = str(value or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _slot(day: datetime.date, hhmm: str, tz) -> float:
    h, m = parse_hhmm(hhmm)
    return datetime.datetime(day.year, day.month, day.day, h, m, tzinfo=tz).timestamp()


def default_notify(start: float | None, tz, now: float, morning: str = "06:30", bedtime: str = "22:30") -> float:
    """Rule-of-thumb send time when the LLM planner is unavailable (also the panel's dry run): weather in
    the small hours goes out at bedtime the evening before, late-night weather at bedtime that evening,
    everything else on the morning of its day; within 2 h (or unknown): now. Never in the past."""
    if not start or start - now <= 2 * 3600:
        return now
    day = datetime.datetime.fromtimestamp(start, tz).date()
    if start < _slot(day, morning, tz):
        t = _slot(day - datetime.timedelta(days=1), bedtime, tz)
    elif start >= _slot(day, bedtime, tz):
        t = _slot(day, bedtime, tz)
    else:
        t = _slot(day, morning, tz)
    return max(now, t)


def guard_notify(notify: float | None, start: float | None, urgent: bool, tz, quiet: tuple[str, str],
                 now: float, morning: str = "06:30", bedtime: str = "22:30") -> float:
    """Keep a planned send time sane: not in the past, not well after the weather has begun (an hour or
    two in is fine: dawn frost said at 06:30), not more than 36 h ahead of it, and not while people sleep
    (unless Orange/Red weather arrives that very night). A time in quiet hours moves to bedtime that
    evening, or to now / the next morning when bedtime has passed."""
    fallback = default_notify(start, tz, now, morning, bedtime)
    if not notify or (start and (notify > start + 2 * 3600 or notify < start - 36 * 3600)):
        notify = fallback
    notify = max(now, notify)
    if not in_quiet_hours(notify, tz, quiet):
        return notify
    q_end = quiet_end_timestamp(notify, tz, quiet)
    if urgent and start and start <= q_end + 3600:
        return notify
    n_dt = datetime.datetime.fromtimestamp(notify, tz)
    qs = parse_hhmm(quiet[0])
    night_of = n_dt.date() if (n_dt.hour, n_dt.minute) >= qs else n_dt.date() - datetime.timedelta(days=1)
    eve = _slot(night_of, bedtime, tz)
    if now <= eve and not in_quiet_hours(eve, tz, quiet):
        return eve
    if not in_quiet_hours(now, tz, quiet):
        return now
    return max(q_end, _slot(datetime.datetime.fromtimestamp(q_end, tz).date(), morning, tz))


FORECAST_KINDS = ("temp_drop", "severe_forecast")


def day_name(date_iso: str, now: float, tz) -> str:
    """A forecast day named relative to `now`: '今天（12-06 星期日）'. Forecast payloads carry dates, never
    '今天/明天': they are written the day before and said on the day, when the writer's 明天 is 今天."""
    try:
        d = datetime.date.fromisoformat(str(date_iso))
    except ValueError:
        return str(date_iso)
    rel = {-1: "昨天", 0: "今天", 1: "明天", 2: "后天"}.get((d - datetime.datetime.fromtimestamp(now, tz).date()).days)
    tag = f"{d:%m-%d} 星期{WEEKDAYS[d.weekday()]}"
    return f"{rel}（{tag}）" if rel else tag


def drop_text(p: dict) -> str:
    """'最低气温降 8°C，最高气温反而升 1°C（冷在早晚，白天不冷）': the low and the high apart, since either
    one dropping makes it a temperature drop, and a colder night under a warmer day is not "降温 8°C"."""
    def say(name: str, d) -> str:
        d = float(d or 0)
        return f"{name}降 {d:g}°C" if d > 0 else f"{name}反而升 {-d:g}°C" if d < 0 else f"{name}持平"
    lo, hi = float(p.get("drop_min") or 0), float(p.get("drop_max") or 0)
    note = "（冷在早晚，白天不冷）" if hi <= 0 else "（冷在白天，早晚没降）" if lo <= 0 else ""
    return f"{say('最低气温', lo)}，{say('最高气温', hi)}{note}"


def forecast_lines(kind: str, p: dict, now: float, tz) -> list[str]:
    """What a forecast event says, each day named as of `now` (planning time or sending time)."""
    day = day_name(p.get("date") or "", now, tz)
    if kind == "temp_drop":
        return [f"预报：{day} 降温，{drop_text(p)}",
                f"{day_name(p.get('prev_date') or '', now, tz)}：{p.get('prev')}",
                f"{day}：{p.get('day')}"]
    words = "、".join(p.get("severe_words") or [])
    return [f"预报：{day} 有恶劣天气", f"{day}：{p.get('day')}，风 {p.get('wind')}", f"关键词：{words or '无'}"]


def _event_data(kind: str, p: dict, now: float, tz) -> str:
    """The data line a draft prompt shows: forecast days named as of the sending time, other kinds as JSON."""
    if kind in FORECAST_KINDS:
        return "；".join(forecast_lines(kind, p, now, tz))
    return json.dumps(p, ensure_ascii=False)


def _describe_event(ev: dict, tz, now: float) -> str:
    p = ev.get("payload") or {}
    kind = ev.get("kind")
    if kind == "warning":
        lines = [f"官方预警：{p.get('title') or ''}（{p.get('level') or ''}）",
                 f"正文：{p.get('text') or ''}",
                 f"防御指南：{p.get('instruction') or ''}"]
    else:
        lines = forecast_lines(kind, p, now, tz)
    if ev.get("start_at"):
        st = datetime.datetime.fromtimestamp(ev["start_at"], tz)
        note = "（预警给出的开始时间）" if ev.get("start_exact") else "（只知道是这天，具体几点看预报内容）"
        lines.append(f"开始时间：{st:%Y-%m-%d %H:%M} 星期{WEEKDAYS[st.weekday()]}{note}")
    return "\n".join(lines)


def make_timing_planner(lcfg: dict, tz, now: float, quiet: tuple[str, str], morning: str = "06:30",
                        bedtime: str = "22:30"):
    """LLM secretary: plan(ev) -> (start, notify, reason) for one weather event. May raise."""
    instructions = TIMING_INSTRUCTIONS.format(quiet_start=quiet[0], quiet_end=quiet[1], morning=morning,
                                              bedtime=bedtime)

    def plan(ev: dict):
        cur = datetime.datetime.fromtimestamp(now, tz)
        user_text = (f"现在是当地时间 {cur:%Y-%m-%d %H:%M} 星期{WEEKDAYS[cur.weekday()]}。\n"
                     f"{calendar_table(now, tz, days=7)}\n\n地点：{ev.get('location') or ''}\n"
                     f"{_describe_event(ev, tz, now)}")
        with usage.scope(action="timing", chat=ev["chat"]):
            out = llm.structured(lcfg, "proactive", instructions, user_text, TIMING_SCHEMA, name="weather_timing",
                                 timeout=30)
        return (parse_local_iso(out.get("start_local") or "", tz, default_hour=8),
                parse_local_iso(out.get("notify_local") or "", tz, default_hour=8),
                str(out.get("reason") or ""))
    return plan


def plan_timing(ev: dict, tz, quiet: tuple[str, str], now: float, wcfg: dict, planner=None) -> dict:
    """{"start", "notify", "reason"} for one non-transient event: the planner's choice kept sane by
    `guard_notify`, or the rule of thumb without a planner. An exact start (an alert's onset field) wins
    over the planner's reading; a forecast's day-only start yields to it."""
    morning = str(wcfg.get("morning", "06:30"))
    bedtime = str(wcfg.get("bedtime", "22:30"))
    start = ev.get("start_at")
    notify, reason = None, "按常规时间"
    if planner is not None:
        p_start, notify, reason = planner(ev)
        if p_start and not ev.get("start_exact"):
            start = p_start
    if start and start <= now:
        start = None
    guarded = guard_notify(notify, start, bool(ev.get("urgent")), tz, quiet, now, morning, bedtime)
    if planner is not None and notify and abs(guarded - max(notify, now)) > 60:
        reason += f"（规则改到 {datetime.datetime.fromtimestamp(guarded, tz):%m-%d %H:%M}）"
    return {"start": start or 0.0, "notify": guarded, "reason": reason}


def evaluate_weather(chat: str, loc_name: str, snap: dict, wcfg: dict, prev_state: dict,
                     tz, now: float, planner=None, quiet: tuple[str, str] = ("23:00", "06:00"),
                     scheduled: frozenset = frozenset()) -> tuple[list[dict], dict]:
    """Rule evaluation: turn a QWeather snapshot into proactive candidate events + next state.

    Each non-transient event carries `start_at` (when the weather begins; None = already) and `notify_at`
    (when to say it), chosen the way a secretary would (`plan_timing`): Thursday's gale on Thursday
    morning, a 1 am gale at bedtime the evening before, tomorrow's cold early tomorrow morning. `planner`
    is the LLM secretary (`make_timing_planner`); each event's plan is cached in the state, so it runs once.

    `prev_state` says where the chat's weather is asked (`coord`) and where it was first (`home`). Keys made
    anywhere but home name the place: tomorrow's cold snap here is not the one already said for another city."""
    events: list[dict] = []
    coord = (prev_state or {}).get("coord") or ""
    at_place = "" if coord == ((prev_state or {}).get("home") or coord) else f"{coord}:"
    next_state = dict(prev_state or {})
    min_rank = SEVERITY_RANK.get(str(wcfg.get("alert_min_severity", "Blue")).strip().lower(), 1)
    rain_th = float(wcfg.get("rain_threshold_mm", 0.4))
    drop_th = float(wcfg.get("temp_drop_threshold", 7.0))

    # 1. Official meteorological alerts. Dedup by (event type, color) rather than alert id: a re-issued or
    #    updated alert of the same type and color is not news, an upgrade (yellow -> orange) is. One key per
    #    continuous spell (`alerts_seen`), so a 3-day 高温 alert is sent once, not again every 24h; after it has
    #    been gone for ALERT_GONE_HOURS, the same type and color is news again.
    #    "Gone" means missing from successful fetches for that long, not "not seen for that long": after the
    #    Mac slept through the night, a still-active alert is the same spell, not news again.
    fetched = "warning_error" not in snap  # a failed fetch says nothing about which alerts ended
    seen = {k: v for k, v in (next_state.get("alerts_seen") or {}).items() if isinstance(v, dict)}
    present: set[str] = set()
    for w in snap.get("warnings") or []:
        if w.get("message_type") == "cancel":
            continue
        rank = _severity_rank(w)
        if rank < min_rank:
            continue
        kind_key = w.get("event_code") or w.get("title") or w.get("id")
        if not kind_key:
            continue
        urgent = rank >= 3
        base = f"{kind_key}:{w.get('color') or rank}"
        first = float((seen.get(base) or {}).get("first") or now)
        seen[base] = {"first": first, "last": now}
        present.add(base)
        spell = f"{base}:{int(first)}"
        onset = _parse_ts(w.get("onset"))
        exact = onset is not None and onset > now + 1800  # NWS: "10 am Thursday"; Chinese alerts: issue time
        events.append({
            "chat": chat,
            "source": "weather",
            "dedup_key": f"warning:{at_place}{spell}",
            "start_at": onset if exact else None,
            "start_exact": exact,
            "urgent": urgent,  # Orange / Red arriving overnight may be said in quiet hours (guard_notify)
            "kind": "warning",
            "location": loc_name,
            "payload": {
                "title": w.get("title") or "",
                "level": w.get("color") or w.get("severity") or "",
                "type": w.get("event_name") or "",
                "text": w.get("text") or "",
                "instruction": w.get("instruction") or "",
                "expires": w.get("expires") or "",
            },
        })
    if fetched:
        for base, v in list(seen.items()):
            if base in present:
                continue
            missing = float(v.get("missing_since") or now)
            if now - missing > ALERT_GONE_HOURS * 3600:
                del seen[base]
            else:
                seen[base] = {**v, "missing_since": missing}
    next_state["alerts_seen"] = seen

    # 2. Minutely precipitation onset (transition from dry -> noticeable rain within 2h)
    items = (snap.get("minutely") or {}).get("items") or []
    if items:
        precips = [float(x.get("precip") or 0.0) for x in items]
        cur_rain = max(precips[:2], default=0.0) >= 0.15
        future = precips[2:] if len(precips) > 2 else precips
        peak_future = max(future, default=0.0)
        total_future = sum(future)
        significant = (peak_future >= rain_th) or (total_future >= rain_th * 3.0)
        was_raining = bool(prev_state.get("was_raining", False))
        next_state["was_raining"] = cur_rain
        if not cur_rain and not was_raining and significant:
            events.append({
                "chat": chat,
                "source": "weather",
                # one constant key: the cooldown window alone decides (a time-bucketed key re-fired
                # across bucket boundaries, e.g. 11:50 and 12:10)
                "dedup_key": f"rain:{coord}" if at_place else "rain",
                "dedup_window_hours": float(wcfg.get("rain_cooldown_hours", 4)),
                "transient": True,  # said right away by the scheduler, never scheduled (or replayed at 6 AM)
                "kind": "minutely_rain",
                "location": loc_name,
                "payload": {
                    "summary": (snap.get("minutely") or {}).get("summary") or "",
                    "peak_mm_5m": round(peak_future, 2),
                    "total_2h_mm": round(total_future, 2),
                },
            })

    # 3. 3-day forecast: sudden temperature drop / gale / storm tomorrow. Spotted the day before, said on
    #    that day (see step 4). By then tomorrow's forecast has moved on to the next day, so the events wait
    #    in `forecast_pending` until their day has passed.
    today = datetime.datetime.fromtimestamp(now, tz).date().isoformat()
    pending = {k: v for k, v in (next_state.get("forecast_pending") or {}).items()
               if isinstance(v, dict) and str((v.get("payload") or {}).get("date") or "") >= today}
    daily = snap.get("daily") or []
    if len(daily) >= 2:
        d0, tmrw = daily[0], daily[1]
        fx_date = tmrw.get("fxDate") or ""
        try:
            drop_min = float(d0["tempMin"]) - float(tmrw["tempMin"])
            drop_max = float(d0["tempMax"]) - float(tmrw["tempMax"])
        except (KeyError, ValueError, TypeError):
            drop_min, drop_max = 0.0, 0.0
        max_drop = max(drop_min, drop_max)
        day_start = parse_local_iso(fx_date, tz, default_hour=8) if fx_date else None  # the day, not the hour
        drop_key, severe_key = f"temp_drop:{at_place}{fx_date}", f"severe_forecast:{at_place}{fx_date}"
        for key in (drop_key, severe_key):
            pending.pop(key, None)  # re-decided from the latest forecast for that day
        if max_drop >= drop_th and fx_date:
            pending[drop_key] = {
                "chat": chat,
                "source": "weather",
                "dedup_key": drop_key,
                "start_at": day_start,
                "kind": "temp_drop",
                "location": loc_name,
                "payload": {  # dates, not 今天/明天: said on `date`, when this "tomorrow" is today
                    "date": fx_date,
                    "day": f"{tmrw.get('tempMin')}~{tmrw.get('tempMax')}°C {tmrw.get('textDay')}",
                    "prev_date": d0.get("fxDate") or "",
                    "prev": f"{d0.get('tempMin')}~{d0.get('tempMax')}°C {d0.get('textDay')}",
                    "drop_min": round(drop_min, 1),  # either one past the threshold is a drop
                    "drop_max": round(drop_max, 1),
                },
            }
        t_text = f"{tmrw.get('textDay', '')} {tmrw.get('textNight', '')}"
        wind_max = max(_max_wind_scale(tmrw.get("windScaleDay")), _max_wind_scale(tmrw.get("windScaleNight")))
        severe_hit = [w for w in SEVERE_WEATHER_WORDS if w in t_text]
        if (severe_hit or wind_max >= 7) and fx_date:
            pending[severe_key] = {
                "chat": chat,
                "source": "weather",
                "dedup_key": severe_key,
                "start_at": day_start,
                "kind": "severe_forecast",
                "location": loc_name,
                "payload": {
                    "date": fx_date,
                    "day": f"{tmrw.get('tempMin')}~{tmrw.get('tempMax')}°C 白天{tmrw.get('textDay')} 夜间{tmrw.get('textNight')}",
                    "wind": f"{tmrw.get('windDirDay', '')} {tmrw.get('windScaleDay', '')}级",
                    "severe_words": severe_hit,
                },
            }
    events.extend(pending.values())
    next_state["forecast_pending"] = pending

    # 4. When to say each one: planned once per event and cached (and not at all for events that already
    #    have a reminder row, `scheduled`). A planner failure leaves `notify_at` None: the event still counts
    #    as active, but nothing is scheduled until a later poll plans it, rather than at a guessed time.
    timing = dict(next_state.get("timing") or {})
    out = []
    for ev in events:
        if ev.get("transient"):
            out.append(ev)
            continue
        key = ev["dedup_key"]
        if key not in timing and key not in scheduled:
            try:
                timing[key] = {**plan_timing(ev, tz, quiet, now, wcfg, planner), "at": now}
            except Exception as e:
                log_throttled(f"weather:timing:{chat}:{key}", f"[{chat}] weather timing for {key} failed ({e}); retrying")
        t = timing.get(key)
        if t is None:
            out.append({**ev, "notify_at": None})
            continue
        out.append({**ev, "start_at": t["start"] or None, "notify_at": t["notify"], "timing_reason": t["reason"]})
    keys = {ev["dedup_key"] for ev in out}
    next_state["timing"] = {k: v for k, v in timing.items() if k in keys or now - float(v.get("at") or 0) < 86400}

    return out, next_state


def _reminder_title(ev: dict) -> str:
    """The row's name in the panel's lists, which already say it is weather."""
    p = ev.get("payload") or {}
    loc = ev.get("location") or ""
    if ev.get("kind") == "warning":
        headline, name = p.get("title") or "", p.get("type") or ""
        if name and not re.search(r"[\u4e00-\u9fff]", headline):  # NWS: "Flood Watch issued December 26 at 1:53AM EST …"
            return f"{loc} {name}".strip()
        return headline or "气象预警"
    if ev.get("kind") == "temp_drop":
        return f"{loc} {p.get('date')} 降温：{drop_text(p)}（{p.get('day')}）"
    words = "、".join(p.get("severe_words") or []) or f"大风 {p.get('wind') or ''}".strip()
    return f"{loc} {p.get('date')} {words}"


def sync_weather_reminders(store, chat: str, events: list[dict], fetched_alerts: bool, tz, quiet, now: float):
    """Scheduled weather pushes live in the reminders table (kind 'weather', one row per event key), so the
    reminder thread sends them on the minute and the panel lists them next to everything else. Each poll
    adds new events, refreshes pending ones, and cancels pending ones whose event is gone: an alert lifted
    (only judged when the alert fetch worked) or a forecast that no longer shows the cold snap / storm."""
    active = set()
    for ev in events:
        if ev.get("transient"):
            continue
        key = ev["dedup_key"]
        active.add(key)
        if not ev.get("notify_at"):
            continue  # not planned yet (planner failed): a later poll schedules it
        payload = {k: ev.get(k) for k in ("kind", "location", "payload", "start_at", "urgent")}
        rid, created = store.upsert_source_reminder(
            chat, "weather", key, _reminder_title(ev), float(ev["notify_at"]), payload,
            # guard_notify only lands in quiet hours for Orange/Red weather arriving that night
            allow_quiet_hours=in_quiet_hours(float(ev["notify_at"]), tz, quiet),
            context_note=ev.get("timing_reason") or "", at=now)
        if created:
            when = datetime.datetime.fromtimestamp(float(ev["notify_at"]), tz)
            log(f"[{chat}] weather scheduled #{rid} {key} for {when:%m-%d %H:%M}: {ev.get('timing_reason') or ''}")
    prefixes = ("temp_drop:", "severe_forecast:") + (("warning:",) if fetched_alerts else ())
    for r in store.cancel_source_reminders(chat, "weather", prefixes, active, at=now):
        log(f"[{chat}] weather #{r['id']} {r['source_key']} cancelled: no longer in the feed / forecast")
        store.log_proactive(chat, "weather", r["source_key"], "cancelled_by_source", r["title"],
                            "预警已解除或预报已变", at=now)


def save_snapshot(store, chat: str, snap: dict, at: float | None = None):
    """What the panel shows of the latest fetch; a fetch without the forecast keeps the last one."""
    key = f"weather:snapshot:{chat}"
    last = store.get_state(key, {}) or {}
    store.set_state(key, {
        "location": snap["location"],
        "coord": snap["coord"],
        "fetched_at": snap["fetched_at"],
        "warnings": snap.get("warnings") or [],
        "minutely_summary": (snap.get("minutely") or {}).get("summary") or "",
        "daily": (snap.get("daily") or [])[:3] or (last.get("daily") if last.get("coord") == snap["coord"] else None) or [],
    }, at=at)


def check_weather(cfg, store, profiles: dict[str, dict], is_chat_on, now: float | None = None,
                  force: bool = False, **_) -> list[dict]:
    """Poll QWeather for all weather-enabled chats (deduplicating API calls by coordinate)."""
    now = time.time() if now is None else now
    try:
        if not _qweather_auth():
            return []
    except Exception as e:  # configured but unusable (e.g. key file missing): say so hourly, not every tick
        log_throttled("weather:auth", f"weather: QWeather credentials unusable: {type(e).__name__}: {e}", now=now)
        return []

    coord_cache: dict[str, dict] = {}
    out_events: list[dict] = []

    for chat in profiles:
        wcfg = chat_plugin_cfg(cfg, chat, "weather", resolved=profiles)
        if not wcfg.get("enabled"):
            continue
        if not force and not is_chat_on(chat):
            continue
        loc = place(cfg, store, chat, profiles)
        coord, loc_name = _location_param(loc)
        if not coord:  # none, or none any more
            drop_pending(store, chat, at=now)
            continue

        poll_sec = float(wcfg.get("poll_minutes", 20)) * 60.0
        fc_sec = float(wcfg.get("forecast_poll_minutes", 180)) * 60.0
        st_key = f"weather:state:{chat}"
        prev = store.get_state(st_key, {}) or {}
        was = asked_at(store, chat) or coord
        home = prev.get("home") or was
        if was != coord:  # what was seen elsewhere says nothing about here: ask now, forecast included
            drop_pending(store, chat, at=now)
            prev = {}
        prev = {**prev, "coord": coord, "home": home}
        last_poll = float(prev.get("last_poll", 0.0))
        if not force and (now - last_poll) < poll_sec:
            continue

        need_fc = force or (now - float(prev.get("last_forecast", 0.0))) >= fc_sec
        cache_key = f"{coord}:{int(need_fc)}"
        snap = coord_cache.get(cache_key)
        if snap is None:
            try:
                snap = fetch_weather_snapshot(loc, include_forecast=need_fc)
                coord_cache[cache_key] = snap
            except Exception as e:
                log_throttled(f"weather:poll:{chat}", f"[{chat}] weather poll failed: {e}", now=now)
                continue

        if not need_fc and not snap.get("daily"):  # this poll fetched alerts + rain only: the last forecast holds
            snap = {**snap, "daily": (store.get_state(f"weather:snapshot:{chat}", {}) or {}).get("daily") or []}

        tz = chat_timezone(cfg, chat, resolved=profiles)
        quiet = chat_quiet_hours(cfg, chat, resolved=profiles)
        planner = make_timing_planner(chat_llm_cfg(cfg, chat, resolved=profiles), tz, now, quiet,
                                      morning=str(wcfg.get("morning", "06:30")),
                                      bedtime=str(wcfg.get("bedtime", "22:30")))
        scheduled = store.source_keys(chat, "weather")
        evs, next_state = evaluate_weather(chat, loc_name, snap, wcfg, prev, tz, now, planner=planner,
                                           quiet=quiet, scheduled=frozenset(scheduled))
        sync_weather_reminders(store, chat, evs, fetched_alerts="warning_error" not in snap, tz=tz, quiet=quiet,
                               now=now)
        next_state["last_poll"] = now
        if need_fc and snap.get("daily"):
            next_state["last_forecast"] = now
        store.set_state(st_key, next_state, at=now)
        save_snapshot(store, chat, snap, at=now)
        out_events.extend(ev for ev in evs if ev.get("transient"))  # rain in the next 2 h: right away

    return out_events


class WeatherPlugin(ChatAttachable, Pusher):
    id = "weather"
    name = "和风天气"
    brings = "weather_place"
    description = "官方气象预警、未来 2 小时临近降雨、次日剧烈降温与大风预警（按作息择机提醒）"
    category = "天气"
    ability = "有官方气象预警、马上要下雨、明显降温或刮大风时，主动提醒"
    supports_test = True
    defaults = {
        "poll_minutes": 20,
        "forecast_poll_minutes": 180,
        "temp_drop_threshold": 7.0,
        "rain_threshold_mm": 0.4,
        "rain_cooldown_hours": 4,
        "alert_min_severity": "Blue",
        "morning": "06:30",
        "bedtime": "22:30",
        "merge_minutes": 90,
    }
    # API Key (simple) or JWT (project + key id + Ed25519 private key file): console.qweather.com
    secrets = (
        {"key": "qweather_host", "label": "API Host", "help": "和风天气控制台 → 设置 → API Host，形如 xxxx.qweatherapi.com"},
        {"key": "qweather_api_key", "label": "API Key", "help": "和风天气控制台 → 项目管理 → 凭据 → API KEY（和下面的 JWT 二选一）"},
        {"key": "qweather_project_id", "label": "项目 ID（JWT）", "help": "用 JWT 认证时填：项目管理里的项目 ID", "advanced": True},
        {"key": "qweather_key_id", "label": "凭据 ID（JWT）", "help": "用 JWT 认证时填：凭据的 ID", "advanced": True},
        {"key": "qweather_private_key_path", "label": "私钥文件路径（JWT）", "advanced": True,
         "help": "Ed25519 私钥文件在本机的路径，如 secrets/qweather_ed25519.pem"},
        {"key": "qweather_developer_id", "label": "开发者 ID（JWT，可选）", "advanced": True, "help": ""},
    )
    # how the /agent panel shows each setting: label, help, unit, advanced (folded under 高级设置), enum {value: label}
    param_meta = {
        "alert_min_severity": {"label": "最低预警等级",
                               "enum": {"Blue": "蓝色及以上", "Yellow": "黄色及以上", "Orange": "橙色及以上", "Red": "只有红色"}},
        "temp_drop_threshold": {"label": "降温提醒阈值", "unit": "°C"},
        "rain_cooldown_hours": {"label": "降雨提醒冷却时间", "unit": "小时"},
        "morning": {"label": "起床时间", "help": "夜里的预警留到这个时间再发"},
        "bedtime": {"label": "就寝时间", "help": "在这个时间前提醒第二天的天气"},
        "rain_threshold_mm": {"label": "降雨量阈值", "unit": "毫米/5 分钟", "advanced": True, "help": "小于这个的毛毛雨不提醒"},
        "merge_minutes": {"label": "提醒合并窗口", "unit": "分钟", "advanced": True},
        "poll_minutes": {"label": "预警轮询间隔", "unit": "分钟", "advanced": True},
        "forecast_poll_minutes": {"label": "预报轮询间隔", "unit": "分钟", "advanced": True},
    }

    def secrets_ready(self) -> bool:
        return _qweather_configured()

    def lacks(self, cfg: dict, store, chat: str, profiles: dict[str, dict]) -> str:
        return "" if _location_param(place(cfg, store, chat, profiles))[0] else "还没设这里的位置，有人说一声就能设"

    def validate_config(self, wcfg: dict, pfx: str) -> None:
        for k in ("morning", "bedtime"):
            if k in wcfg:
                _check_hhmm(wcfg[k], f"{pfx}.{k}")
        for k, lo in (("poll_minutes", 1), ("forecast_poll_minutes", 1), ("temp_drop_threshold", 0),
                      ("rain_threshold_mm", 0), ("rain_cooldown_hours", 0), ("merge_minutes", 0)):
            if k in wcfg:
                schema.check_num(wcfg[k], f"{pfx}.{k}", lo=lo)
        if "alert_min_severity" in wcfg:
            valid = {"white", "blue", "yellow", "orange", "red", "白色", "蓝色", "黄色", "橙色", "红色"}
            if str(wcfg["alert_min_severity"]).strip().lower() not in valid:
                raise ValueError(f"{pfx}.alert_min_severity 无效：{wcfg['alert_min_severity']!r}（可选 Blue/Yellow/Orange/Red）")

    check = staticmethod(check_weather)

    def draft_event(self, scheduler, ev: dict, now: float) -> str:
        chat = ev["chat"]
        payload = ev.get("payload") or {}
        tz = chat_timezone(scheduler.cfg, chat, resolved=scheduler.profiles)
        cur = datetime.datetime.fromtimestamp(now, tz)
        core_ctx = scheduler.memory.memory_data(chat, now=now) if scheduler.memory else ""
        instructions = (
            "你是一个贴心的亲友微信群助手。请根据下面的实时天气突变/预警数据，发一句简短自然的提醒（1~2 句话，简体中文纯文本，不用 Markdown）。"
            "时间按现在来说（“今天上午10点起”“今晚”“明早”），别用数据里的发布日期或星期几让人自己换算。"
            "只有本群记忆或日程里有和这次天气直接相关的安排（同一天出门、接送、晒被子、阳台花草等）才顺嘴提一句；"
            "无关的日程、提醒不要捎带。别啰嗦、别像机器播报。"
        )
        user_text = (f"现在是当地时间 {cur:%Y-%m-%d %H:%M} 星期{WEEKDAYS[cur.weekday()]}。\n"
                     f"地点：{ev.get('location') or ''}\n类型：{ev.get('kind') or 'weather'}\n"
                     f"数据：{_event_data(ev.get('kind') or '', payload, now, tz)}\n\n{core_ctx}")
        return scheduler.generate(chat, instructions, user_text)

    def draft_reminders(self, scheduler, chat: str, batch: list[dict], tz, now: float) -> str:
        """One message for the due weather rows; it sees the weather messages of the last 36 h and stays silent
        when it would only repeat them."""
        cur = datetime.datetime.fromtimestamp(now, tz)
        items = []
        for r in batch:
            p = r["payload"]
            start = datetime.datetime.fromtimestamp(p["start_at"], tz) if p.get("start_at") else None
            if start is None:
                st = "已经开始"
            elif p.get("kind") in FORECAST_KINDS:  # a daily forecast knows the day, not the hour
                st = f"{day_name(start.date().isoformat(), now, tz)}，具体几点预报没说"
            else:
                st = f"{start:%m-%d %H:%M} 星期{WEEKDAYS[start.weekday()]}"
            items.append(f"- {p.get('location') or ''} 类型：{p.get('kind') or ''}；开始：{st}；"
                         f"数据：{_event_data(p.get('kind') or '', p.get('payload') or {}, now, tz)}")
        recent = [l for l in scheduler.store.list_proactive_log(chat, limit=200)
                  if l["source"] == "weather" and l["status"] in scheduler.cap_statuses
                  and l["created_at"] >= now - 36 * 3600]
        seen, lines = set(), []
        for l in sorted(recent, key=lambda l: l["created_at"]):
            if l["summary"] in seen:
                continue  # a merged message is logged once per row
            seen.add(l["summary"])
            lines.append(f"- [{datetime.datetime.fromtimestamp(l['created_at'], tz):%m-%d %H:%M}] {l['summary']}")
        core_ctx = scheduler.memory.memory_data(chat, now=now) if scheduler.memory else ""
        instructions = (
            "你是一个贴心的亲友微信群助手。下面是到点该发的天气提醒（可能有好几条，往往说的是同一场天气），"
            "请合成一条简短自然的提醒（1~3 句话，简体中文纯文本，不用 Markdown）。"
            "时间按现在来说（“今晚”“明早”“今天上午10点起”），别让人自己换算日期和星期几。"
            "先看【最近已经发过的天气消息】：同一场天气已经说过、这次没有新内容，就只输出 [不回]；"
            "如果是升级（黄色升橙色、关注升为警告）或时间、强度有明显变化，只说变化的部分。"
            "只有本群记忆或日程里有和这次天气直接相关的安排（同一天出门、接送、晒被子、阳台花草等）才顺嘴提一句；"
            "无关的日程、提醒不要捎带。别啰嗦、别像机器播报。"
        )
        user_text = (f"现在是当地时间 {cur:%Y-%m-%d %H:%M} 星期{WEEKDAYS[cur.weekday()]}。\n\n"
                     "【到点的天气提醒】\n" + "\n".join(items) + "\n\n"
                     "【最近已经发过的天气消息】\n" + ("\n".join(lines) or "（无）") + f"\n\n{core_ctx}")
        return scheduler.generate(chat, instructions, user_text)

    def test_chat(self, cfg: dict, store, chat: str, profiles: dict[str, dict]) -> dict:
        loc = place(cfg, store, chat, profiles)
        wcfg = chat_plugin_cfg(cfg, chat, "weather", resolved=profiles)
        tz = chat_timezone(cfg, chat, resolved=profiles)
        snap = fetch_weather_snapshot(loc, include_forecast=True)
        evs, _ = evaluate_weather(chat, snap["location"], snap, wcfg, {}, tz, time.time())
        save_snapshot(store, chat, snap)
        return {"ok": True, "plugin": self.id, "snapshot": snap, "matched_events": evs}


PLUGIN = WeatherPlugin()
register_attachable(PLUGIN)
register_pusher(PLUGIN)
