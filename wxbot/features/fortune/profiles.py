"""Birth profile validation, actor identity resolution, and privacy-isolated CRUD for the fortune plugin."""
import datetime
import hashlib
import json
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from lunar_python import Lunar, LunarMonth, LunarYear, Solar

WATCHER = "fortune"
NO_PROFILE_MSG = "没有可用的生辰"
AMBIGUOUS_PROFILE_MSG = "本会话有多个同名的可查档案，请提供更具体的区分或直接报生辰"
UNRESOLVED_MENTION_MSG = "没认出 @ 的是哪一位，请一次只 @ 一个人，或直接说档案上的姓名"
AMBIGUOUS_ACTOR_MSG = "当前同时有多位成员发言，无法确认是谁在提问，请单独 @ 我再发一次。"

MIN_YEAR = 1900
MAX_YEAR = 2100
MAX_NAME_LEN = 32
MAX_PLACE_LEN = 64

VALID_CALENDARS = frozenset({"solar", "lunar"})
VALID_GENDERS = frozenset({"male", "female", "unknown"})
VALID_SOURCES = frozenset({"panel", "chat"})
SELF_PRONOUNS = frozenset({"我", "本人", "自己", "我自己"})

_DATE_RE = re.compile(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})\s*$")
_TIME_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")
_MEMBER_LABEL_RE = re.compile(r"^(.+)（([^（）]+)）$")
_AT = r"(?<![a-z0-9._%+-])[@＠]"
_PICKED_AT_RE = re.compile(_AT + "([^@＠\u2005]{1,64})\u2005")  # WeChat ends a mention picked from its list with U+2005
_LOOSE_AT_RE = re.compile(_AT + r"\s*([^\s@＠,，。.!！?？:：;；、)）\]】\"'」』~～]+)")
_EVERYONE = frozenset({"所有人", "all"})
_ALIAS_BUDGET_SECONDS = 6.0  # for asking the transport what members are called, in one lookup


@dataclass(frozen=True)
class Actor:
    """Resolved questioner identity for the current reply turn."""
    sender_id: str
    sender_name: str = ""


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _collapse_ws(val: Any) -> str:
    if val is None:
        return ""
    return " ".join(str(val).split())


def _coerce_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        lo = val.strip().lower()
        if lo in ("1", "true", "yes", "on"):
            return True
        if lo in ("0", "false", "no", "off", ""):
            return False
    return bool(val)


def _parse_int(val: Any, label: str) -> int:
    if isinstance(val, bool):
        raise ValueError(f"{label} 必须是整数")
    if isinstance(val, int):
        return val
    if isinstance(val, str) and re.fullmatch(r"\s*[+-]?\d+\s*", val):
        return int(val.strip())
    raise ValueError(f"{label} 必须是整数：{val!r}")


def _is_addressed_ev(ev: dict) -> bool:
    return bool(ev.get("mentions_me") or ev.get("quotes_me"))


def _latest_sender_name(events: list[dict]) -> str:
    for ev in reversed(events):
        name = _clean_str(ev.get("sender_name"))
        if name:
            return name
    return ""


def _unique_actor(events: list[dict]) -> Actor | None:
    if not events:
        return None
    senders = {_clean_str(ev.get("sender")) for ev in events}
    if len(senders) != 1 or "" in senders:
        return None
    sid = next(iter(senders))
    return Actor(sender_id=sid, sender_name=_latest_sender_name(events))


def resolve_actor(ctx: Any) -> Actor | None:
    """Resolve the single unambiguous questioner for a reply turn, or None if ambiguous/missing."""
    live_batch = getattr(ctx, "live_batch", None) or ()
    incoming = [ev for ev in live_batch if isinstance(ev, dict) and not ev.get("is_self")]

    if not getattr(ctx, "is_group", False):
        chat = _clean_str(getattr(ctx, "chat", ""))
        if not chat:
            return None
        return Actor(sender_id=chat, sender_name=_latest_sender_name(incoming))

    addressed = [ev for ev in incoming if _is_addressed_ev(ev)]
    if addressed:
        return _unique_actor(addressed)

    if incoming:
        return _unique_actor(incoming)

    return None


def normalize_name(name: str) -> str:
    """Canonical lowercase whitespace-collapsed name for key generation and exact matching."""
    return _collapse_ws(name).lower()


def parse_birth_date(date_str: str) -> tuple[int, int, int]:
    """Parse 'YYYY-MM-DD' into (year, month, day) with year in 1900..2100."""
    if not isinstance(date_str, str):
        raise ValueError(f"出生日期格式无效：{date_str!r}（请使用 YYYY-MM-DD）")
    m = _DATE_RE.match(date_str)
    if not m:
        raise ValueError(f"出生日期格式无效：{date_str!r}（请使用 YYYY-MM-DD）")
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (MIN_YEAR <= year <= MAX_YEAR):
        raise ValueError(f"出生年份须在 {MIN_YEAR}–{MAX_YEAR} 之间：{year}")
    if not (1 <= month <= 12):
        raise ValueError(f"出生月份超出范围：{month}")
    if not (1 <= day <= 31):
        raise ValueError(f"出生日期超出范围：{day}")
    return year, month, day


def parse_birth_time(time_str: str | None) -> tuple[bool, int | None, int | None]:
    """Parse 'HH:MM' -> (True, hour, minute), or None/blank -> (False, None, None)."""
    if time_str is None:
        return False, None, None
    if not isinstance(time_str, str):
        raise ValueError(f"出生时间格式无效：{time_str!r}（请使用 HH:MM）")
    s = time_str.strip()
    if not s:
        return False, None, None
    m = _TIME_RE.match(s)
    if not m:
        raise ValueError(f"出生时间格式无效：{time_str!r}（请使用 HH:MM）")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"出生时间超出范围：{time_str!r}（应为 00:00–23:59）")
    return True, hh, mm


def validate_birth_date(calendar: str, year: int, month: int, day: int, is_leap: bool = False) -> None:
    """Validate a solar or lunar birth date (including real lunar leap months and month lengths)."""
    if calendar not in VALID_CALENDARS:
        raise ValueError(f"历法无效：{calendar!r}（仅支持 solar 或 lunar）")
    year = _parse_int(year, "出生年份")
    month = _parse_int(month, "出生月份")
    day = _parse_int(day, "出生日期")
    if not (MIN_YEAR <= year <= MAX_YEAR):
        raise ValueError(f"出生年份须在 {MIN_YEAR}–{MAX_YEAR} 之间：{year}")
    if not (1 <= month <= 12):
        raise ValueError(f"出生月份超出范围：{month}")

    if calendar == "solar":
        try:
            datetime.date(year, month, day)
        except ValueError:
            raise ValueError(f"公历日期无效：{year:04d}-{month:02d}-{day:02d}") from None
        return

    leap_month = LunarYear.fromYear(year).getLeapMonth()
    if is_leap and leap_month != month:
        if leap_month == 0:
            raise ValueError(f"农历 {year} 年没有闰月")
        raise ValueError(f"农历 {year} 年没有闰{month}月（该年闰{leap_month}月）")

    lunar_month = LunarMonth.fromYm(year, -month if is_leap else month)
    if lunar_month is None:
        raise ValueError(f"农历月份无效：{year}年{'闰' if is_leap else ''}{month}月")
    max_day = lunar_month.getDayCount()
    if not (1 <= day <= max_day):
        raise ValueError(
            f"农历 {year}年{'闰' if is_leap else ''}{month}月只有 {max_day} 天，日期 {day} 无效"
        )


def _extract_birth_fields(params: dict) -> dict[str, Any]:
    """Validate and normalize the core birth fields shared by saved profiles and temporary inputs."""
    raw_cal = _clean_str(params.get("calendar")).lower()
    if raw_cal not in VALID_CALENDARS:
        raise ValueError("历法必须为 solar（公历）或 lunar（农历）")

    if params.get("birth_date") not in (None, ""):
        year, month, day = parse_birth_date(params["birth_date"])
    else:
        if any(params.get(k) is None for k in ("year", "month", "day")):
            raise ValueError("缺少出生年月日")
        year = _parse_int(params["year"], "出生年份")
        month = _parse_int(params["month"], "出生月份")
        day = _parse_int(params["day"], "出生日期")

    is_leap = _coerce_bool(params.get("is_leap"), default=False) if raw_cal == "lunar" else False
    validate_birth_date(raw_cal, year, month, day, is_leap=is_leap)

    has_time_known = "time_known" in params and params["time_known"] is not None
    explicit_time_known = _coerce_bool(params.get("time_known"), default=False) if has_time_known else None

    if explicit_time_known is False:
        time_known, hour, minute = False, None, None
    elif "birth_time" in params and (params["birth_time"] not in (None, "") or (
        params.get("hour") is None and params.get("minute") is None
    )):
        time_known, hour, minute = parse_birth_time(params["birth_time"])
        if explicit_time_known is True and not time_known:
            raise ValueError("已标记知晓时辰，请提供出生时间（HH:MM）")
    elif params.get("hour") is not None or params.get("minute") is not None:
        if params.get("hour") is None or params.get("minute") is None:
            raise ValueError("出生时间须同时提供小时和分钟")
        hour = _parse_int(params["hour"], "出生小时")
        minute = _parse_int(params["minute"], "出生分钟")
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"出生时间超出范围：{hour:02d}:{minute:02d}（应为 00:00–23:59）")
        time_known = True
    elif explicit_time_known is True:
        raise ValueError("已标记知晓时辰，请提供出生时间（HH:MM）")
    else:
        time_known, hour, minute = False, None, None

    raw_gender = params.get("gender")
    if raw_gender is None or _clean_str(raw_gender) == "":
        gender = "unknown"
    else:
        gender = _clean_str(raw_gender).lower()
        if gender not in VALID_GENDERS:
            raise ValueError(f"性别无效：{raw_gender!r}（仅支持 male、female 或 unknown）")

    birth_place = _collapse_ws(params.get("birth_place"))
    if len(birth_place) > MAX_PLACE_LEN:
        raise ValueError(f"出生地不能超过 {MAX_PLACE_LEN} 个字符")

    return {
        "calendar": raw_cal,
        "year": year,
        "month": month,
        "day": day,
        "is_leap": is_leap,
        "hour": hour,
        "minute": minute,
        "time_known": time_known,
        "gender": gender,
        "birth_place": birth_place,
    }


def build_temp_profile(
    *,
    name: str = "",
    calendar: str,
    birth_date: str,
    birth_time: str | None = None,
    is_leap: bool = False,
    gender: str | None = None,
    birth_place: str | None = None,
) -> dict[str, Any]:
    """Validate and build a transient (non-persisted) birth profile dict for one-off calculations."""
    clean_name = _collapse_ws(name)
    if len(clean_name) > MAX_NAME_LEN:
        raise ValueError(f"姓名不能超过 {MAX_NAME_LEN} 个字符")
    fields = _extract_birth_fields({
        "calendar": calendar,
        "birth_date": birth_date,
        "birth_time": birth_time,
        "is_leap": is_leap,
        "gender": gender,
        "birth_place": birth_place,
    })
    return {"name": clean_name or "临时生辰", **fields}


def normalize_watch_item(item_key: str, label: str, params: dict) -> tuple[str, str, dict[str, Any]]:
    """Validate and canonicalize a fortune watch_items entry -> (item_key, label, clean_params)."""
    if not isinstance(params, dict):
        raise ValueError("档案参数必须是字典")

    raw_name = params.get("name") if params.get("name") not in (None, "") else label
    name = _collapse_ws(raw_name)
    if not name:
        raise ValueError("姓名不能为空")
    if len(name) > MAX_NAME_LEN:
        raise ValueError(f"姓名不能超过 {MAX_NAME_LEN} 个字符")

    if "sender_id" in params:
        sender_id = _clean_str(params.get("sender_id"))
    elif isinstance(item_key, str) and item_key.strip().startswith("sender:"):
        sender_id = item_key.strip()[len("sender:"):].strip()
    else:
        sender_id = ""

    allow_lookup = _coerce_bool(params.get("allow_lookup"), default=False)

    raw_source = _clean_str(params.get("source")) or "panel"
    if raw_source not in VALID_SOURCES:
        raise ValueError(f"来源标记无效：{raw_source!r}（仅支持 panel 或 chat）")

    birth_fields = _extract_birth_fields(params)
    clean_params: dict[str, Any] = {
        "name": name,
        "sender_id": sender_id,
        "allow_lookup": allow_lookup,
        **birth_fields,
        "source": raw_source,
    }
    norm_key = f"sender:{sender_id}" if sender_id else f"name:{normalize_name(name)}"
    return norm_key, name, clean_params


def birth_fingerprint(profile: dict, *, late_zi_next_day: bool = False) -> str:
    """Canonical SHA-256[:16] over all birth parameters and the late-zi setting."""
    cal = _clean_str(profile.get("calendar") or "solar").lower()
    year = int(profile["year"])
    month = int(profile["month"])
    day = int(profile["day"])
    is_leap = bool(profile.get("is_leap", False)) if cal == "lunar" else False
    time_known = bool(profile.get("time_known", False))
    hour = int(profile["hour"]) if (time_known and profile.get("hour") is not None) else None
    minute = int(profile["minute"]) if (time_known and profile.get("minute") is not None) else None
    if hour is None or minute is None:
        time_known = False
        hour = None
        minute = None
    gender = _clean_str(profile.get("gender") or "unknown").lower() or "unknown"
    place = _collapse_ws(profile.get("birth_place")).lower()
    canonical = [
        cal,
        year,
        month,
        day,
        is_leap,
        time_known,
        hour,
        minute,
        gender,
        place,
        bool(late_zi_next_day),
    ]
    raw = json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


_BIRTH_WORD_RE = re.compile(r"生日|出生|生辰|八字|四柱|日主|命盘")
_BIRTH_TIME = (r"(?:\s*(?:凌晨|早上|上午|中午|下午|晚上)?\s*(?:\d{1,2}(?:[:：]\d{2}|[点时](?:\d{1,2}分?|半)?)"
               r"|[子丑寅卯辰巳午未申酉戌亥]时))?")
_BIRTH_GONE = "（出生日期已按本人要求删除）"


def birth_redactor(birth: dict | None, names: Iterable[str]) -> tuple[Callable[[str], str], Callable[[dict], bool]]:
    """(redact, drop_fact) for Store.scrub_memory: what long-term memory may hold of a member's birth. `birth`: their
    profile's fields, matched as a full date in either calendar, and without its year only next to one of `names`."""
    people = {f for n in names for f in _expand_alias_forms(n)}
    full = partial = None
    if birth and birth.get("year"):
        y, m, d = (int(birth[k]) for k in ("year", "month", "day"))
        lunar = (Lunar.fromYmd(y, -m if birth.get("is_leap") else m, d) if birth.get("calendar") == "lunar"
                 else Solar.fromYmd(y, m, d).getLunar())
        solar, lm = lunar.getSolar(), abs(lunar.getMonth())
        spoken = {lunar.getMonthInChinese().removeprefix("闰"), *{11: ("冬", "十一"), 12: ("腊", "十二")}.get(lm, ())}
        in_words = rf"闰?(?:{'|'.join(sorted(spoken))})月{lunar.getDayInChinese()}"
        fulls, partials = [], [in_words]
        for yy, mm, dd in {(solar.getYear(), solar.getMonth(), solar.getDay()), (lunar.getYear(), lm, lunar.getDay())}:
            year = rf"(?<!\d)(?:{yy}|{yy % 100:02d})\s*年\s*(?:农历|阴历)?\s*闰?"
            fulls += [rf"(?<!\d){yy}\s*[-/.]\s*0?{mm}\s*[-/.]\s*0?{dd}(?!\d)", rf"(?<!\d){yy}{mm:02d}{dd:02d}(?!\d)",
                      rf"{year}0?{mm}\s*月\s*0?{dd}(?!\d)\s*[日号]?", year + in_words]
            partials.append(rf"(?<!\d)0?{mm}\s*月\s*0?{dd}(?!\d)\s*[日号]?")
        full = re.compile(f"(?:{'|'.join(fulls)}){_BIRTH_TIME}")
        partial = re.compile(f"(?:{'|'.join(partials)}){_BIRTH_TIME}")

    def redact(text: str) -> str:
        if full is None or not text:
            return text
        out = full.sub(_BIRTH_GONE, text)
        if _BIRTH_WORD_RE.search(text) and any(len(p) > 1 and p in normalize_name(text) for p in people):
            out = partial.sub(_BIRTH_GONE, out)
        return out

    def drop_fact(fact: dict) -> bool:
        content = fact.get("content") or ""
        theirs = bool(people.intersection(_expand_alias_forms(fact.get("subject") or "")))
        return redact(content) != content or (theirs and _BIRTH_WORD_RE.search(content) is not None)

    return redact, drop_fact


def saved_subject_key(item_id: int) -> str:
    """The subject key of the saved profile in `watch_items` row `item_id`."""
    return f"profile:{item_id}"


def same_birth(given: dict, saved: dict) -> bool:
    """Whether a birth typed in is the saved one: the same day, and nothing given that the profile has otherwise."""
    def day(p):
        lunar = p.get("calendar") == "lunar"
        return lunar, p.get("year"), p.get("month"), p.get("day"), lunar and bool(p.get("is_leap"))

    def clock(p):
        return (p.get("hour"), p.get("minute")) if p.get("time_known") else None

    place, saved_place = (_collapse_ws(p.get("birth_place")).lower() for p in (given, saved))
    return (day(given) == day(saved) and clock(given) in (None, clock(saved))
            and (given.get("gender") or "unknown") in ("unknown", saved.get("gender"))
            and (place in saved_place or bool(saved_place) and saved_place in place))


def subject_key_for_profile(profile: dict | None, actor_id: str, *, temp_label: str = "") -> str:
    """Whose chart a record or card is about: a saved profile by its row id (the same whoever asks), or a one-off
    birth by who asked and the name they gave."""
    if isinstance(profile, dict) and profile.get("id") is not None:
        return saved_subject_key(profile["id"])
    label_norm = normalize_name(temp_label or (profile.get("name") if isinstance(profile, dict) else "") or "")
    return f"temp:{actor_id}:{label_norm}"


def _row_to_profile(row: dict) -> dict[str, Any]:
    params = row.get("params") if isinstance(row.get("params"), dict) else {}
    prof: dict[str, Any] = dict(params)
    if not prof.get("name") and row.get("label"):
        prof["name"] = _collapse_ws(row["label"])
    prof["allow_lookup"] = _coerce_bool(prof.get("allow_lookup"), default=False)
    prof["id"] = row["id"]
    prof["item_key"] = row["item_key"]
    return prof


def get_self_profile(store: Any, chat: str, actor_id: str) -> dict[str, Any] | None:
    """Return the caller's own enabled birth profile strictly by item_key == 'sender:<actor_id>'."""
    chat_s = _clean_str(chat)
    aid = _clean_str(actor_id)
    if not chat_s or not aid or store is None:
        return None
    target_key = f"sender:{aid}"
    for row in store.list_watch_items(chat_s, watcher=WATCHER, enabled_only=True):
        if row.get("item_key") == target_key:
            return _row_to_profile(row)
    return None


def self_row(store: Any, chat: str, actor_id: str) -> dict | None:
    """The caller's own `watch_items` row, switched off or not."""
    key = f"sender:{_clean_str(actor_id)}"
    return next((r for r in store.list_watch_items(_clean_str(chat), watcher=WATCHER) if r["item_key"] == key), None)


def _strip_who_at(who: str) -> str:
    """Strip leading '@'/'＠' prefix from a lookup query without collapsing it to an empty self-pronoun."""
    return _collapse_ws(who).lstrip("@＠").strip()


def _text_mentions_name(text: str, name_norm: str) -> bool:
    """True when `text` contains an `@<name>` mention at a clean boundary (case/whitespace normalized)."""
    if not text or not name_norm:
        return False
    text_norm = _collapse_ws(text).lower()
    pat = rf"(?<![a-z0-9._%+-])(?:@|＠)\s*{re.escape(name_norm)}(?=$|[\s,，.。!！?？:：;；、)）\]】\"'」』~～@＠])"
    return re.search(pat, text_norm) is not None


def _expand_alias_forms(raw: str, *, exclude_norm: str = "") -> list[str]:
    """Normalized display-name forms for a member alias, expanding `原名（群昵称）` into its parts too."""
    s = _collapse_ws(raw)
    if not s:
        return []
    forms = [s]
    m = _MEMBER_LABEL_RE.match(s)
    if m:
        forms.extend((m.group(1), m.group(2)))
    out: list[str] = []
    for item in forms:
        norm = normalize_name(item)
        if norm and norm != exclude_norm and norm not in out:
            out.append(norm)
    return out


def _mentioned_members(ev: dict, who_forms: list[str], claimed: Callable[[str], set[str]],
                       bots: set[str]) -> list[str] | None:
    """The members the `@who` in `ev` stands for. None: `who` is not @-mentioned there (or only typed by hand);
    []: it is, but which of the mentioned members it means can't be told."""
    ids = list(dict.fromkeys(_clean_str(u) for u in ev.get("mentioned_ids") or () if _clean_str(u)))
    text = str(ev.get("text") or "")
    said = [f for f in who_forms if _text_mentions_name(text, f)]
    if not ids or not said:
        return None
    for form in dict.fromkeys((who_forms[0], *said)):
        if direct := [u for u in ids if form in claimed(u)]:
            return direct

    # a name the bot doesn't know (the sender's own remark): whoever is left once every known name is taken out
    norm = re.sub(r"[^\S\u2005]+", " ", text).lower()
    picked = {normalize_name(m) for m in _PICKED_AT_RE.findall(norm)} - bots
    # the bot under a name it doesn't know either
    spare = int(bool(ev.get("mentions_me")) and not any(_text_mentions_name(text, b) for b in bots - _EVERYONE))
    known = set().union(*(claimed(u) for u in ids))
    if len(picked) >= len(ids) + spare:  # every mention is accounted for: any other @ was typed by hand
        if not picked.intersection(said):
            return None
        names = picked
    else:
        rest = _PICKED_AT_RE.sub(" ", norm)
        for name in sorted(known | bots | set(said), key=len, reverse=True):
            rest = re.sub(rf"{_AT}\s*{re.escape(name)}(?![^\s,，.。!！?？:：;；、)）\]】\"'」』~～@＠])", " ", rest)
        names = picked | set(said[:1]) | {normalize_name(m) for m in _LOOSE_AT_RE.findall(rest)}
    left = [u for u in ids if not any(_text_mentions_name(text, a) for a in claimed(u))]
    return left if len(left) == 1 and len(names - known) <= 1 + spare else []


def fit_name(name: str) -> str:
    """A member's display name as a profile's name when they gave none: `原名（群昵称）` too long for one is cut to 原名."""
    s = _collapse_ws(name)
    if len(s) > MAX_NAME_LEN and (m := _MEMBER_LABEL_RE.match(s)):
        s = m.group(1).strip()
    return s[:MAX_NAME_LEN].strip()


def _profile_sender_id(prof: dict[str, Any]) -> str:
    sid = _clean_str(prof.get("sender_id"))
    if sid:
        return sid
    key = _clean_str(prof.get("item_key"))
    if key.startswith("sender:"):
        return key[len("sender:"):].strip()
    return ""


def lookup_profile(
    store: Any,
    chat: str,
    actor_id: str,
    who: str | None,
    *,
    events: Iterable[dict] = (),
    member_names: Callable[[str], Iterable[str]] | None = None,
    bot_names: Iterable[str] = (),
) -> tuple[dict[str, Any] | None, str]:
    """Look up a birth profile in `chat` with strict privacy isolation and zero existence leakage.

    Matches by explicit WeChat @-mention (`ev["mentioned_ids"]`), saved profile name, or the bound member's
    WeChat nickname / group nickname / remark. Profiles of other users with `allow_lookup != True` are discarded
    up front so they never affect any resolution path.
    """
    chat_s = _clean_str(chat)
    aid = _clean_str(actor_id)
    who_raw = normalize_name(who or "")

    event_list = [ev for ev in (events or ()) if isinstance(ev, dict) and not ev.get("is_self")]
    actor_events = [ev for ev in event_list if _clean_str(ev.get("sender")) in ("", aid)]
    # 自己 / 本人 may also be the nickname of someone @-mentioned
    self_word = who_raw in SELF_PRONOUNS
    if not who_raw or (self_word and not any(
            ev.get("mentioned_ids") and _text_mentions_name(str(ev.get("text") or ""), who_raw) for ev in actor_events)):
        return get_self_profile(store, chat_s, aid), ""

    who_norm = normalize_name(_strip_who_at(who or ""))
    if not who_norm or not chat_s or not aid or store is None:
        return None, NO_PROFILE_MSG

    self_key = f"sender:{aid}"
    rows = store.list_watch_items(chat_s, watcher=WATCHER, enabled_only=True)
    self_prof: dict[str, Any] | None = None
    allowed_others: list[dict[str, Any]] = []
    for row in rows:
        prof = _row_to_profile(row)
        if row.get("item_key") == self_key:
            self_prof = prof
        elif prof["allow_lookup"] is True:
            allowed_others.append(prof)

    accessible_by_sid: dict[str, dict[str, Any]] = {}
    if self_prof is not None:
        accessible_by_sid[aid] = self_prof
    for prof in allowed_others:
        if sid := _profile_sender_id(prof):
            accessible_by_sid[sid] = prof

    event_aliases: dict[str, list[str]] = {}
    for ev in event_list:
        esid = _clean_str(ev.get("sender"))
        ename = _clean_str(ev.get("sender_name"))
        if esid and ename:
            event_aliases.setdefault(esid, []).append(ename)
        quote = ev.get("quote")
        if isinstance(quote, dict):
            qsid = _clean_str(quote.get("sender_id"))
            qname = _clean_str(quote.get("sender"))
            if qsid and qname:
                event_aliases.setdefault(qsid, []).append(qname)

    alias_cache: dict[str, set[str]] = {}
    alias_deadline = time.monotonic() + _ALIAS_BUDGET_SECONDS

    def _aliases_for(sid: str) -> set[str]:
        sid_s = _clean_str(sid)
        if not sid_s:
            return set()
        cached = alias_cache.get(sid_s)
        if cached is not None:
            return cached
        exclude = normalize_name(sid_s)
        found: set[str] = set()
        if member_names is not None and time.monotonic() < alias_deadline:
            try:
                raw_names = member_names(sid_s) or ()
            except Exception:
                raw_names = ()
            for nm in raw_names:
                found.update(_expand_alias_forms(str(nm or ""), exclude_norm=exclude))
        for nm in event_aliases.get(sid_s, ()):
            found.update(_expand_alias_forms(nm, exclude_norm=exclude))
        alias_cache[sid_s] = found
        return found

    def _claimed_names(sid: str) -> set[str]:
        names = set(_aliases_for(sid))
        if sid in accessible_by_sid:
            pn = normalize_name(accessible_by_sid[sid].get("name") or "")
            if pn:
                names.add(pn)
        return names

    # 1. Explicit WeChat @-mention targeting from the actor's messages in this turn.
    bot_names_norm = {normalize_name(n) for n in (bot_names or ()) if normalize_name(n)}
    explicit_target_sids: list[str] = []
    unresolved = False
    if who_norm not in bot_names_norm:
        who_forms = _expand_alias_forms(who_norm)
        for ev in actor_events:
            found = _mentioned_members(ev, who_forms, _claimed_names, bot_names_norm | _EVERYONE)
            unresolved = unresolved or found == []
            explicit_target_sids += [u for u in found or () if u not in explicit_target_sids]

    if self_word and not explicit_target_sids:
        return self_prof, ""

    if explicit_target_sids or unresolved:
        bound_hits: list[dict[str, Any]] = []
        seen_ids: set[Any] = set()
        for u in explicit_target_sids:
            prof = accessible_by_sid.get(u)
            if prof is not None and prof["id"] not in seen_ids:
                seen_ids.add(prof["id"])
                bound_hits.append(prof)
        if len(bound_hits) == 1:
            return bound_hits[0], ""
        if len(bound_hits) > 1:
            return None, AMBIGUOUS_PROFILE_MSG
        # No bound accessible profile for the @-mentioned member: never cross-match a different bound member,
        # but still allow matching an unbound allow_lookup=True profile of the same name.
        unbound_hits = [
            p for p in allowed_others
            if not _profile_sender_id(p) and normalize_name(p.get("name") or "") == who_norm
        ]
        if len(unbound_hits) == 1:
            return unbound_hits[0], ""
        if len(unbound_hits) > 1:
            return None, AMBIGUOUS_PROFILE_MSG
        return None, NO_PROFILE_MSG if explicit_target_sids else UNRESOLVED_MENTION_MSG

    # 2. Exact profile name match (self first, then allow_lookup=True others).
    if self_prof is not None and normalize_name(self_prof.get("name") or "") == who_norm:
        return self_prof, ""

    name_matches = [p for p in allowed_others if normalize_name(p.get("name") or "") == who_norm]
    if len(name_matches) == 1:
        return name_matches[0], ""
    if len(name_matches) > 1:
        return None, AMBIGUOUS_PROFILE_MSG

    # 3. Bound member WeChat display name / group nickname / remark match (self first, then allow_lookup=True others).
    if self_prof is not None and who_norm in _aliases_for(aid):
        return self_prof, ""

    alias_matches = [
        p for p in allowed_others
        if (sid := _profile_sender_id(p)) and who_norm in _aliases_for(sid)
    ]
    if len(alias_matches) == 1:
        return alias_matches[0], ""
    if len(alias_matches) > 1:
        return None, AMBIGUOUS_PROFILE_MSG

    return None, NO_PROFILE_MSG


def save_self_profile(
    store: Any,
    chat: str,
    actor_id: str,
    params: dict,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Create or update the caller's own birth profile, preserving existing allow_lookup and enabled flags."""
    chat_s = _clean_str(chat)
    aid = _clean_str(actor_id)
    if not chat_s or not aid:
        raise ValueError("缺少会话或提问人身份")
    if not isinstance(params, dict):
        raise ValueError("档案参数必须是字典")

    self_key = f"sender:{aid}"
    existing = next(
        (
            r
            for r in store.list_watch_items(chat_s, watcher=WATCHER, enabled_only=False)
            if r.get("item_key") == self_key
        ),
        None,
    )
    existing_params = existing.get("params") if (existing and isinstance(existing.get("params"), dict)) else {}
    preserved_allow_lookup = _coerce_bool(existing_params.get("allow_lookup"), default=False)
    preserved_enabled = bool(existing["enabled"]) if existing is not None else True

    merged = dict(params)
    if not _collapse_ws(merged.get("name")) and existing_params.get("name"):
        merged["name"] = existing_params["name"]
    merged["sender_id"] = aid
    merged["allow_lookup"] = preserved_allow_lookup
    merged["source"] = "chat"

    norm_key, label, clean_params = normalize_watch_item(
        self_key, label=str(merged.get("name") or ""), params=merged
    )
    if not dry_run:
        wid = store.upsert_watch_item(
            chat_s, WATCHER, norm_key, label=label, params=clean_params, enabled=preserved_enabled
        )
    else:
        wid = existing["id"] if existing else None

    return {**clean_params, "id": wid, "item_key": norm_key, "enabled": preserved_enabled}


def delete_self_profile(store: Any, chat: str, actor_id: str, *, dry_run: bool = False) -> bool:
    """Delete only the caller's own birth profile (sender:<actor_id>) in `chat`."""
    chat_s = _clean_str(chat)
    aid = _clean_str(actor_id)
    if not chat_s or not aid or store is None:
        return False
    self_key = f"sender:{aid}"
    existing = next(
        (
            r
            for r in store.list_watch_items(chat_s, watcher=WATCHER, enabled_only=False)
            if r.get("item_key") == self_key
        ),
        None,
    )
    if existing is None:
        return False
    if dry_run:
        return True
    return bool(store.delete_watch_item(existing["id"]))
