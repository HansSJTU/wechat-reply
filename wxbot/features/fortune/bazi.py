"""Four Pillars (八字排盘) and Daily Fortune (今日运势) deterministic calculation engine."""

from __future__ import annotations

import datetime as dt

from lunar_python import EightChar, Lunar, LunarMonth, LunarYear, Solar
from lunar_python.util import LunarUtil

from .almanac import get_almanac
from .places import DEFAULT_TZ, resolve_birth_tz

_BJ_TZ = dt.timezone(dt.timedelta(hours=8))
_MIN_YEAR = 1900
_MAX_YEAR = 2100

_NO_TRUE_SOLAR_NOTE = "未做真太阳时校正"
_UNKNOWN_GENDER_NOTE = "未提供性别，暂未排大运；补充性别可排大运"
_APPROX_DAYUN_NOTE = "缺时辰，起运岁数为估算"

_GAN_LIST = tuple(LunarUtil.GAN[1:])
_ZHI_LIST = tuple(LunarUtil.ZHI[1:])
_GAN_INDEX = {g: i for i, g in enumerate(_GAN_LIST)}
_ZHI_INDEX = {z: i for i, z in enumerate(_ZHI_LIST)}
_WUXING_ORDER = ("木", "火", "土", "金", "水")

# Mirrors EightChar.__CHANG_SHENG_OFFSET (mangled private attribute in lunar_python).
_CHANG_SHENG_OFFSET = {
    "甲": 1,
    "丙": 10,
    "戊": 10,
    "庚": 7,
    "壬": 4,
    "乙": 6,
    "丁": 9,
    "己": 9,
    "辛": 0,
    "癸": 3,
}

_GENDER_ZH = {
    "male": "男",
    "female": "女",
    "unknown": "未知",
}

# Heavenly Stem Five Combinations (天干五合)
_GAN_WUHE: dict[frozenset[str], str] = {
    frozenset(("甲", "己")): "合化土",
    frozenset(("乙", "庚")): "合化金",
    frozenset(("丙", "辛")): "合化水",
    frozenset(("丁", "壬")): "合化木",
    frozenset(("戊", "癸")): "合化火",
}

# Earthly Branch interactions (地支刑冲合害)
_ZHI_LIUHE: dict[frozenset[str], str] = {
    frozenset(("子", "丑")): "合土",
    frozenset(("寅", "亥")): "合木",
    frozenset(("卯", "戌")): "合火",
    frozenset(("辰", "酉")): "合金",
    frozenset(("巳", "申")): "合水",
    frozenset(("午", "未")): "合土",
}

_ZHI_LIUCHONG: frozenset[frozenset[str]] = frozenset({
    frozenset(("子", "午")),
    frozenset(("丑", "未")),
    frozenset(("寅", "申")),
    frozenset(("卯", "酉")),
    frozenset(("辰", "戌")),
    frozenset(("巳", "亥")),
})

_ZHI_XIANGHAI: frozenset[frozenset[str]] = frozenset({
    frozenset(("子", "未")),
    frozenset(("丑", "午")),
    frozenset(("寅", "巳")),
    frozenset(("卯", "辰")),
    frozenset(("申", "亥")),
    frozenset(("酉", "戌")),
})

# (triad_tuple, element, pivot_zhi)
_ZHI_SANHE: tuple[tuple[tuple[str, str, str], str, str], ...] = (
    (("申", "子", "辰"), "水", "子"),
    (("亥", "卯", "未"), "木", "卯"),
    (("寅", "午", "戌"), "火", "午"),
    (("巳", "酉", "丑"), "金", "酉"),
)

_ZHI_ZIXING = frozenset(("辰", "午", "酉", "亥"))
_ZHI_XIANGXING_PAIRS: dict[frozenset[str], str] = {
    frozenset(("子", "卯")): "无礼之刑",
    frozenset(("寅", "巳")): "无恩之刑",
    frozenset(("巳", "申")): "无恩之刑",
    frozenset(("寅", "申")): "无恩之刑",
    frozenset(("丑", "戌")): "恃势之刑",
    frozenset(("戌", "未")): "恃势之刑",
    frozenset(("丑", "未")): "恃势之刑",
}


def _calc_dishi(day_gan: str, zhi: str) -> str:
    gan_idx = _GAN_INDEX[day_gan]
    zhi_idx = _ZHI_INDEX[zhi]
    offset = _CHANG_SHENG_OFFSET[day_gan]
    idx = (offset + (zhi_idx if gan_idx % 2 == 0 else -zhi_idx)) % 12
    return EightChar.CHANG_SHENG[idx]


def _calc_taiyuan(month_gan: str, month_zhi: str) -> str:
    return _GAN_LIST[(_GAN_INDEX[month_gan] + 1) % 10] + _ZHI_LIST[(_ZHI_INDEX[month_zhi] + 3) % 12]


def _calc_taixi(day_gan: str, day_zhi: str) -> str:
    return LunarUtil.HE_GAN_5[_GAN_INDEX[day_gan]] + LunarUtil.HE_ZHI_6[_ZHI_INDEX[day_zhi]]


def _calc_minggong(year_gan: str, month_zhi: str, time_zhi: str) -> str:
    month_idx = EightChar.MONTH_ZHI.index(month_zhi)
    time_idx = EightChar.MONTH_ZHI.index(time_zhi)
    offset = month_idx + time_idx
    offset = 26 - offset if offset >= 14 else 14 - offset
    gan_idx = (_GAN_INDEX[year_gan] + 1) * 2 + offset
    while gan_idx > 10:
        gan_idx -= 10
    return LunarUtil.GAN[gan_idx] + EightChar.MONTH_ZHI[offset]


def _calc_shengong(year_gan: str, month_zhi: str, time_zhi: str) -> str:
    month_idx = EightChar.MONTH_ZHI.index(month_zhi)
    time_idx = LunarUtil.ZHI.index(time_zhi)
    offset = month_idx + time_idx
    if offset > 12:
        offset -= 12
    gan_idx = (_GAN_INDEX[year_gan] + 1) * 2 + offset
    while gan_idx > 10:
        gan_idx -= 10
    return LunarUtil.GAN[gan_idx] + EightChar.MONTH_ZHI[offset]


def _make_eight_char(naive_dt: dt.datetime, *, late_zi_next_day: bool) -> tuple[Lunar, EightChar]:
    solar = Solar.fromYmdHms(
        naive_dt.year,
        naive_dt.month,
        naive_dt.day,
        naive_dt.hour,
        naive_dt.minute,
        naive_dt.second,
    )
    lunar = solar.getLunar()
    ec = lunar.getEightChar()
    ec.setSect(1 if late_zi_next_day else 2)
    return lunar, ec


def _build_known_pillar(label: str, key: str, gz: str, day_gan: str) -> dict:
    gan, zhi = gz[0], gz[1]
    gan_wx = LunarUtil.WU_XING_GAN[gan]
    zhi_wx = LunarUtil.WU_XING_ZHI[zhi]
    shishen_gan = "日主" if key == "day" else LunarUtil.SHI_SHEN[day_gan + gan]
    canggan = [
        {
            "gan": g,
            "wuxing": LunarUtil.WU_XING_GAN[g],
            "shishen": LunarUtil.SHI_SHEN[day_gan + g],
        }
        for g in LunarUtil.ZHI_HIDE_GAN[zhi]
    ]
    return {
        "label": label,
        "key": key,
        "known": True,
        "gz": gz,
        "gan": gan,
        "zhi": zhi,
        "gan_wuxing": gan_wx,
        "zhi_wuxing": zhi_wx,
        "wuxing": gan_wx + zhi_wx,
        "shishen_gan": shishen_gan,
        "canggan": canggan,
        "nayin": LunarUtil.NAYIN.get(gz, ""),
        "dishi": _calc_dishi(day_gan, zhi),
        "xunkong": LunarUtil.getXunKong(gz),
    }


def _build_unknown_pillar(label: str, key: str, gz_placeholder: str = "未知") -> dict:
    return {
        "label": label,
        "key": key,
        "known": False,
        "gz": gz_placeholder,
        "gan": "",
        "zhi": "",
        "gan_wuxing": "",
        "zhi_wuxing": "",
        "wuxing": "",
        "shishen_gan": "",
        "canggan": [],
        "nayin": "",
        "dishi": "",
        "xunkong": "",
    }


def _jie_on_date(d: dt.date) -> tuple[str, dt.datetime] | None:
    if not (_MIN_YEAR <= d.year <= _MAX_YEAR):
        return None
    jq = Solar.fromYmd(d.year, d.month, d.day).getLunar().getCurrentJie()
    if jq is None:
        return None
    s = jq.getSolar()
    return (
        jq.getName(),
        dt.datetime(s.getYear(), s.getMonth(), s.getDay(), s.getHour(), s.getMinute(), s.getSecond()),
    )


def _find_jie_in_bj_interval(bj_start: dt.datetime, bj_end: dt.datetime) -> tuple[str, dt.datetime] | None:
    cur = bj_start.date()
    end_d = bj_end.date()
    while cur <= end_d:
        hit = _jie_on_date(cur)
        if hit is not None:
            name, jie_dt = hit
            if bj_start <= jie_dt <= bj_end:
                return name, jie_dt
        cur += dt.timedelta(days=1)
    return None


def _find_jie_around_date(center: dt.date, radius_days: int = 1) -> tuple[str, dt.datetime] | None:
    # Prefer exact day first, then -1, then +1.
    offsets = [0] + [off for d in range(1, radius_days + 1) for off in (-d, d)]
    for off in offsets:
        hit = _jie_on_date(center + dt.timedelta(days=off))
        if hit is not None:
            return hit
    return None


def _build_jie_alternatives(jie_name: str, jie_dt: dt.datetime) -> dict:
    before_dt = jie_dt - dt.timedelta(minutes=5)
    after_dt = jie_dt + dt.timedelta(minutes=5)
    _, ec_before = _make_eight_char(before_dt, late_zi_next_day=False)
    _, ec_after = _make_eight_char(after_dt, late_zi_next_day=False)
    return {
        "jie_name": jie_name,
        "jie_bj_time": jie_dt.strftime("%Y-%m-%d %H:%M"),
        "before": {"year": ec_before.getYear(), "month": ec_before.getMonth()},
        "after": {"year": ec_after.getYear(), "month": ec_after.getMonth()},
    }


def _format_dst_delta(delta: dt.timedelta) -> str:
    total_secs = abs(int(round(delta.total_seconds())))
    if total_secs % 3600 == 0:
        return f"{total_secs // 3600}小时"
    if total_secs % 60 == 0:
        return f"{total_secs // 60}分钟"
    mins, secs = divmod(total_secs, 60)
    return f"{mins}分{secs}秒" if mins else f"{secs}秒"


def _compute_dayun(
    ec_ym: EightChar,
    gender: str,
    day_gan: str,
    target_year: int,
    *,
    approx: bool,
) -> dict:
    gender_code = 1 if gender == "male" else 0
    yun = ec_ym.getYun(gender_code)
    start_y = yun.getStartYear()
    start_m = yun.getStartMonth()
    start_d = yun.getStartDay()
    parts: list[str] = []
    if start_y:
        parts.append(f"{start_y}年")
    if start_m:
        parts.append(f"{start_m}个月")
    if start_d or not parts:
        parts.append(f"{start_d}天")
    start_detail = f"出生后{''.join(parts)}起运"

    # Skip index 0 (pre-luck 童限 slot with empty gan-zhi) and return 8 full 10-year pillars.
    raw_dayun = yun.getDaYun(9)[1:]
    items: list[dict] = []
    current_index: int | None = None
    for idx, dy in enumerate(raw_dayun):
        gz = dy.getGanZhi()
        gan, zhi = gz[0], gz[1]
        s_year = dy.getStartYear()
        e_year = dy.getEndYear()
        if s_year <= target_year <= e_year:
            current_index = idx
        items.append({
            "index": idx,
            "gz": gz,
            "gan": gan,
            "zhi": zhi,
            "shishen_gan": LunarUtil.SHI_SHEN[day_gan + gan],
            "start_age": dy.getStartAge(),
            "end_age": dy.getEndAge(),
            "start_year": s_year,
            "end_year": e_year,
        })

    first_start_age = items[0]["start_age"] if items else 1
    first_start_year = items[0]["start_year"] if items else yun.getStartSolar().getYear()
    forward = bool(yun.isForward())
    return {
        "forward": forward,
        "direction": "顺排" if forward else "逆排",
        "start_age": first_start_age,
        "start_year": first_start_year,
        "start_detail": start_detail,
        "approx": approx,
        "current_index": current_index,
        "items": items,
    }


def _validate_and_convert_birth(profile: dict) -> tuple[str, int, int, int, bool, int | None, int | None, str]:
    calendar = (profile.get("calendar") or "solar").strip().lower()
    if calendar not in ("solar", "lunar"):
        raise ValueError(f"不支持的历法类型：{calendar!r}（仅支持 solar / lunar）")

    try:
        year = int(profile["year"])
        month = int(profile["month"])
        day = int(profile["day"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("出生年月日必须为整数") from exc

    if not (_MIN_YEAR <= year <= _MAX_YEAR):
        raise ValueError(f"出生年份需在 {_MIN_YEAR}–{_MAX_YEAR} 之间：{year}")

    if "time_known" in profile:
        time_known = bool(profile["time_known"])
    else:
        time_known = profile.get("hour") is not None

    hour: int | None = None
    minute: int | None = None
    if time_known:
        try:
            hour = int(profile["hour"])
            minute = int(profile.get("minute") if profile.get("minute") is not None else 0)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("出生时分必须为整数") from exc
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"无效出生时间：{hour:02d}:{minute:02d}")

    is_leap = bool(profile.get("is_leap", False)) if calendar == "lunar" else False

    if calendar == "solar":
        try:
            dt.date(year, month, day)
        except ValueError as exc:
            raise ValueError(f"无效公历日期：{year:04d}-{month:02d}-{day:02d}") from exc
        sy, sm, sd = year, month, day
        time_part = f" {hour:02d}:{minute:02d}" if time_known and hour is not None and minute is not None else " 时辰未知"
        input_birth = f"公历 {year:04d}-{month:02d}-{day:02d}{time_part}"
    else:
        if not (1 <= month <= 12):
            raise ValueError(f"无效农历月份：{month}")
        leap_m = LunarYear.fromYear(year).getLeapMonth()
        if is_leap and leap_m != month:
            raise ValueError(f"农历{year}年没有闰{month}月")
        lunar_month_arg = -month if is_leap else month
        day_count = LunarMonth.fromYm(year, lunar_month_arg).getDayCount()
        if not (1 <= day <= day_count):
            raise ValueError(f"农历{year}年{'闰' if is_leap else ''}{month}月仅有{day_count}天，无效日期：{day}")
        hh = hour if (time_known and hour is not None) else 12
        mm = minute if (time_known and minute is not None) else 0
        lunar_in = Lunar.fromYmdHms(year, lunar_month_arg, day, hh, mm, 0)
        solar_in = lunar_in.getSolar()
        sy, sm, sd = solar_in.getYear(), solar_in.getMonth(), solar_in.getDay()
        if not (_MIN_YEAR <= sy <= _MAX_YEAR):
            raise ValueError(f"换算公历年份超出范围（{_MIN_YEAR}–{_MAX_YEAR}）：{sy}")
        leap_str = "闰" if is_leap else ""
        time_part = f" {hour:02d}:{minute:02d}" if time_known and hour is not None and minute is not None else " 时辰未知"
        input_birth = f"农历 {year}年{leap_str}{month}月{day}日{time_part}"

    return calendar, sy, sm, sd, time_known, hour, minute, input_birth


def compute_bazi(
    profile: dict,
    *,
    target_year: int | None = None,
    late_zi_next_day: bool = False,
) -> dict:
    """Compute Four Pillars (八字), Ten Gods, Five Elements, DaYun, and LiuNian.

    No true solar time correction is performed; historical DST is handled via ``ZoneInfo``.
    """
    subject_name = str(profile.get("name") or "").strip()
    gender = (profile.get("gender") or "unknown").strip().lower()
    if gender not in _GENDER_ZH:
        raise ValueError(f"不支持的性别取值：{gender!r}（仅支持 male / female / unknown）")

    if target_year is None:
        target_year = dt.datetime.now(DEFAULT_TZ).year
    else:
        target_year = int(target_year)
    if not (_MIN_YEAR <= target_year <= _MAX_YEAR):
        raise ValueError(f"目标流年年份需在 {_MIN_YEAR}–{_MAX_YEAR} 之间：{target_year}")

    calendar, sy, sm, sd, time_known, hour, minute, input_birth = _validate_and_convert_birth(profile)

    birth_place = str(profile.get("birth_place") or "").strip()
    tz, region = resolve_birth_tz(birth_place)
    place_note = ""
    if region == "cn_assumed":
        region = "cn_east8"
        place_note = f"未收录「{birth_place}」，按中国大陆时间排盘；若在海外请补充国家"
    birth_tz_str = tz.key if tz is not None else None
    is_overseas = region != "cn_east8"

    dst_adjusted = False
    dst_note = ""
    tz_note = ""
    jie_ambiguous = False
    jie_warning = ""
    jie_alternatives: dict | None = None
    notes: list[str] = [_NO_TRUE_SOLAR_NOTE, *([place_note] if place_note else [])]

    ec_ym: EightChar | None = None
    ec_dt: EightChar
    lunar_display: Lunar
    solar_str: str
    solar_birth_year = sy

    if time_known:
        assert hour is not None and minute is not None
        raw_naive = dt.datetime(sy, sm, sd, hour, minute)
        if tz is not None:
            aware_dt = dt.datetime(sy, sm, sd, hour, minute, tzinfo=tz)
            dst = aware_dt.dst() or dt.timedelta(0)
            bj_dt = aware_dt.astimezone(_BJ_TZ).replace(tzinfo=None)

            if region == "cn_east8":
                # All East-8 regions (Mainland, HK, Macau, Taiwan) compute all 4 pillars
                # on UTC+8 standard Beijing time, including historical JST (+9), Macau (+10),
                # and pre-1904 LMT periods where utcoffset() != +8h even when dst() == 0.
                local_std_dt = bj_dt
                utc_offset = aware_dt.utcoffset()
                offset_diff = (utc_offset - dt.timedelta(hours=8)) if utc_offset is not None else dt.timedelta(0)
                dst_adjusted = offset_diff != dt.timedelta(0)
                if dst_adjusted:
                    if dst != dt.timedelta(0) and offset_diff == dst:
                        dst_note = (
                            f"已扣减{_format_dst_delta(dst)}夏令时（{birth_tz_str}："
                            f"{raw_naive.strftime('%Y-%m-%d %H:%M')} → {local_std_dt.strftime('%Y-%m-%d %H:%M')}）"
                        )
                    elif dst != dt.timedelta(0):
                        verb = "扣减" if offset_diff > dt.timedelta(0) else "调增"
                        dst_note = (
                            f"已校正历史夏令时与时区偏移（{verb}{_format_dst_delta(offset_diff)}，{birth_tz_str}："
                            f"{raw_naive.strftime('%Y-%m-%d %H:%M')} → {local_std_dt.strftime('%Y-%m-%d %H:%M')}）"
                        )
                    else:
                        verb = "扣减" if offset_diff > dt.timedelta(0) else "调增"
                        dst_note = (
                            f"已校正历史非东八区时制（{verb}{_format_dst_delta(offset_diff)}，{birth_tz_str}："
                            f"{raw_naive.strftime('%Y-%m-%d %H:%M')} → {local_std_dt.strftime('%Y-%m-%d %H:%M')}）"
                        )
                    notes.append(dst_note)
                tz_note = f"东八区标准时间（{birth_tz_str}）"
                solar_str = local_std_dt.strftime("%Y-%m-%d %H:%M")
            else:
                dst_adjusted = dst != dt.timedelta(0)
                local_std_dt = raw_naive - dst
                if dst_adjusted:
                    dst_note = (
                        f"已扣减{_format_dst_delta(dst)}夏令时（{birth_tz_str}："
                        f"{raw_naive.strftime('%Y-%m-%d %H:%M')} → {local_std_dt.strftime('%Y-%m-%d %H:%M')}）"
                    )
                    notes.append(dst_note)
                tz_note = (
                    f"海外分柱（{birth_tz_str}）：年月柱及大运按北京时间 {bj_dt.strftime('%Y-%m-%d %H:%M')}，"
                    f"日时柱按当地标准时间 {local_std_dt.strftime('%Y-%m-%d %H:%M')}"
                )
                solar_str = f"{local_std_dt.strftime('%Y-%m-%d %H:%M')}（北京时间 {bj_dt.strftime('%Y-%m-%d %H:%M')}）"
                notes.append(tz_note)

            _, ec_ym = _make_eight_char(bj_dt, late_zi_next_day=late_zi_next_day)
            lunar_display, ec_dt = _make_eight_char(local_std_dt, late_zi_next_day=late_zi_next_day)
            solar_birth_year = bj_dt.year

            # Detect DST fall-back ambiguous fold hours (PEP 495: fold=0 offset > fold=1 offset;
            # spring-forward gaps have off0 < off1 and are NOT folds).
            dt_fold0 = aware_dt.replace(fold=0)
            dt_fold1 = aware_dt.replace(fold=1)
            off0 = dt_fold0.utcoffset()
            off1 = dt_fold1.utcoffset()
            if off0 is not None and off1 is not None and off0 > off1:
                bj_dt_fold1 = dt_fold1.astimezone(_BJ_TZ).replace(tzinfo=None)
                dst_fold1 = dt_fold1.dst() or dt.timedelta(0)
                local_std_fold1 = bj_dt_fold1 if region == "cn_east8" else (raw_naive - dst_fold1)
                _, ec_dt_fold1 = _make_eight_char(local_std_fold1, late_zi_next_day=late_zi_next_day)
                t0, t1 = ec_dt.getTime(), ec_dt_fold1.getTime()
                d0, d1 = ec_dt.getDay(), ec_dt_fold1.getDay()
                if d0 != d1:
                    notes.append(f"处于夏令时回拨重叠时段，日柱/时柱可能为 {d0} {t0} 或 {d1} {t1}")
                elif t0 != t1:
                    notes.append(f"处于夏令时回拨重叠时段，时柱可能为 {t0}/{t1}")
                else:
                    notes.append(f"处于夏令时回拨重叠时段（夏令时/标准时间均对应时柱 {t0}）")
        else:
            # Unknown overseas timezone with known clock time: use entered local time tentatively,
            # and check +/- 1 day around birth date for any of the 12 Jie.
            local_std_dt = raw_naive
            tz_note = "未识别出生地时区，暂按当地填报时间排盘"
            solar_str = local_std_dt.strftime("%Y-%m-%d %H:%M")
            notes.append(tz_note)

            lunar_display, ec_dt = _make_eight_char(local_std_dt, late_zi_next_day=late_zi_next_day)
            ec_ym = ec_dt

            jie_hit = _find_jie_around_date(local_std_dt.date(), radius_days=1)
            if jie_hit is not None:
                jie_name, jie_dt = jie_hit
                jie_ambiguous = True
                jie_alternatives = _build_jie_alternatives(jie_name, jie_dt)
                jie_warning = (
                    f"未知出生地时区且出生日临近交节（{jie_name}，北京时间 {jie_alternatives['jie_bj_time']}），"
                    "年柱/月柱不能确定"
                )
                notes.append(jie_warning)

        if local_std_dt.hour == 23:
            notes.append(
                "晚子时（23:00–23:59）按次日日柱计算" if late_zi_next_day else "晚子时（23:00–23:59）按当日日柱计算"
            )
    else:
        # Birth time unknown.
        birth_date = dt.date(sy, sm, sd)
        noon_local = dt.datetime(sy, sm, sd, 12, 0)
        lunar_display, ec_dt = _make_eight_char(noon_local, late_zi_next_day=False)
        solar_str = f"{sy:04d}-{sm:02d}-{sd:02d}（时辰未知）"

        if tz is not None:
            bj_start = dt.datetime(sy, sm, sd, 0, 0, 0, tzinfo=tz).astimezone(_BJ_TZ).replace(tzinfo=None)
            bj_end = dt.datetime(sy, sm, sd, 23, 59, 59, tzinfo=tz).astimezone(_BJ_TZ).replace(tzinfo=None)
            jie_hit = _find_jie_in_bj_interval(bj_start, bj_end)
            if region == "cn_east8":
                tz_note = f"东八区标准时间（{birth_tz_str}）"
            else:
                tz_note = f"海外地区（{birth_tz_str}），缺时辰按当日中午换算"
                notes.append(tz_note)
        else:
            jie_hit = _find_jie_around_date(birth_date, radius_days=1)
            tz_note = "未识别出生地时区且缺出生时辰"
            notes.append(tz_note)

        if jie_hit is not None:
            jie_name, jie_dt = jie_hit
            jie_ambiguous = True
            jie_alternatives = _build_jie_alternatives(jie_name, jie_dt)
            before_y = jie_alternatives["before"]["year"]
            after_y = jie_alternatives["after"]["year"]
            if tz is None:
                jie_warning = (
                    f"未知出生地时区且出生日临近交节（{jie_name}，北京时间 {jie_alternatives['jie_bj_time']}），"
                    "缺时辰无法确定年柱/月柱"
                )
            elif before_y != after_y:
                jie_warning = (
                    f"出生当日交{jie_name}节（北京时间 {jie_alternatives['jie_bj_time']}），"
                    "缺出生时辰无法确定年柱与月柱"
                )
            else:
                jie_warning = (
                    f"出生当日交{jie_name}节（北京时间 {jie_alternatives['jie_bj_time']}），"
                    "缺出生时辰无法确定月柱"
                )
            notes.append(jie_warning)
        else:
            if tz is not None:
                bj_noon = dt.datetime(sy, sm, sd, 12, 0, tzinfo=tz).astimezone(_BJ_TZ).replace(tzinfo=None)
                _, ec_ym = _make_eight_char(bj_noon, late_zi_next_day=False)
                solar_birth_year = bj_noon.year
            else:
                ec_ym = ec_dt

    # Assemble the 4 pillars and ALWAYS recompute Ten Gods & Twelve Life Stages from final day_gan.
    day_gz = ec_dt.getDay()
    day_gan = day_gz[0]
    day_zhi = day_gz[1]

    if jie_ambiguous and jie_alternatives is not None:
        before_y = jie_alternatives["before"]["year"]
        after_y = jie_alternatives["after"]["year"]
        before_m = jie_alternatives["before"]["month"]
        after_m = jie_alternatives["after"]["month"]
        if before_y == after_y:
            year_pillar = _build_known_pillar("年柱", "year", before_y, day_gan)
        else:
            year_pillar = _build_unknown_pillar("年柱", "year", f"{before_y}/{after_y}")
        month_pillar = _build_unknown_pillar("月柱", "month", f"{before_m}/{after_m}")
        day_pillar = _build_known_pillar("日柱", "day", day_gz, day_gan)
        if time_known:
            time_pillar = _build_known_pillar("时柱", "time", ec_dt.getTime(), day_gan)
        else:
            time_pillar = _build_unknown_pillar("时柱", "time", "未知")
    elif time_known:
        assert ec_ym is not None
        year_pillar = _build_known_pillar("年柱", "year", ec_ym.getYear(), day_gan)
        month_pillar = _build_known_pillar("月柱", "month", ec_ym.getMonth(), day_gan)
        day_pillar = _build_known_pillar("日柱", "day", day_gz, day_gan)
        time_pillar = _build_known_pillar("时柱", "time", ec_dt.getTime(), day_gan)
    else:
        assert ec_ym is not None
        year_pillar = _build_known_pillar("年柱", "year", ec_ym.getYear(), day_gan)
        month_pillar = _build_known_pillar("月柱", "month", ec_ym.getMonth(), day_gan)
        day_pillar = _build_known_pillar("日柱", "day", day_gz, day_gan)
        time_pillar = _build_unknown_pillar("时柱", "time", "未知")

    pillars = [year_pillar, month_pillar, day_pillar, time_pillar]

    # Day Master metadata
    dm_wx = LunarUtil.WU_XING_GAN[day_gan]
    dm_yinyang = "阳" if _GAN_INDEX[day_gan] % 2 == 0 else "阴"
    day_master = {
        "gan": day_gan,
        "wuxing": dm_wx,
        "yinyang": dm_yinyang,
        "label": f"{day_gan}{dm_wx}（{dm_yinyang}{dm_wx}）",
    }

    # Five Elements distribution over all known pillars
    wuxing_counts = {wx: 0 for wx in _WUXING_ORDER}
    for p in pillars:
        if p["known"]:
            wuxing_counts[p["gan_wuxing"]] += 1
            wuxing_counts[p["zhi_wuxing"]] += 1
    # what is missing can only be told from all eight characters
    wuxing_complete = all(p["known"] for p in pillars)
    wuxing_missing = [wx for wx in _WUXING_ORDER if wuxing_counts[wx] == 0] if wuxing_complete else []
    if not wuxing_complete:
        notes.append(f"五行只统计了已确定的{sum(p['known'] for p in pillars)}柱，不能据此断定缺什么")

    # Extras (recomputed cleanly from final known pillars)
    taiyuan = _calc_taiyuan(month_pillar["gan"], month_pillar["zhi"]) if month_pillar["known"] else ""
    taixi = _calc_taixi(day_gan, day_zhi)
    if year_pillar["known"] and month_pillar["known"] and time_pillar["known"]:
        minggong = _calc_minggong(year_pillar["gan"], month_pillar["zhi"], time_pillar["zhi"])
        shengong = _calc_shengong(year_pillar["gan"], month_pillar["zhi"], time_pillar["zhi"])
    else:
        minggong = ""
        shengong = ""

    if year_pillar["known"]:
        zodiac = LunarUtil.SHENGXIAO[_ZHI_INDEX[year_pillar["zhi"]] + 1]
    elif jie_alternatives is not None:
        z_before = LunarUtil.SHENGXIAO[_ZHI_INDEX[jie_alternatives["before"]["year"][1]] + 1]
        z_after = LunarUtil.SHENGXIAO[_ZHI_INDEX[jie_alternatives["after"]["year"][1]] + 1]
        zodiac = z_before if z_before == z_after else f"{z_before}/{z_after}"
    else:
        zodiac = lunar_display.getYearShengXiao()

    extras = {
        "taiyuan": taiyuan,
        "taiyuan_nayin": LunarUtil.NAYIN.get(taiyuan, "") if taiyuan else "",
        "taixi": taixi,
        "taixi_nayin": LunarUtil.NAYIN.get(taixi, ""),
        "minggong": minggong,
        "minggong_nayin": LunarUtil.NAYIN.get(minggong, "") if minggong else "",
        "shengong": shengong,
        "shengong_nayin": LunarUtil.NAYIN.get(shengong, "") if shengong else "",
        "day_xunkong": day_pillar["xunkong"],
        "zodiac": zodiac,
    }

    # Lunar display string
    lunar_base = (
        f"{lunar_display.getYearInGanZhi()}年"
        f"{lunar_display.getMonthInChinese()}月"
        f"{lunar_display.getDayInChinese()}"
    )
    lunar_str = f"{lunar_base} {time_pillar['zhi']}时" if time_known else lunar_base

    # DaYun (大运): requires gender AND non-ambiguous Jie.
    dayun: dict | None = None
    if gender == "unknown":
        notes.append(_UNKNOWN_GENDER_NOTE)
    elif not jie_ambiguous and ec_ym is not None:
        approx_flag = not time_known
        dayun = _compute_dayun(ec_ym, gender, day_gan, target_year, approx=approx_flag)
        if approx_flag:
            notes.append(_APPROX_DAYUN_NOTE)

    # LiuNian (流年) for target_year (June 1 is safely mid-year, well after 立春).
    liunian_gz = Solar.fromYmd(target_year, 6, 1).getLunar().getYearInGanZhiExact()
    liunian_gan, liunian_zhi = liunian_gz[0], liunian_gz[1]
    liunian = {
        "year": target_year,
        "gz": liunian_gz,
        "gan": liunian_gan,
        "zhi": liunian_zhi,
        "shishen_gan": LunarUtil.SHI_SHEN[day_gan + liunian_gan],
        "age": target_year - solar_birth_year + 1,
    }

    return {
        "subject_name": subject_name,
        "gender": gender,
        "gender_zh": _GENDER_ZH[gender],
        "calendar": calendar,
        "input_birth": input_birth,
        "solar_str": solar_str,
        "lunar_str": lunar_str,
        "birth_place": birth_place,
        "birth_tz": birth_tz_str,
        "is_overseas": is_overseas,
        "dst_adjusted": dst_adjusted,
        "dst_note": dst_note,
        "tz_note": tz_note,
        "place_note": place_note,
        "time_known": time_known,
        "jie_ambiguous": jie_ambiguous,
        "jie_warning": jie_warning,
        "jie_alternatives": jie_alternatives,
        "pillars": pillars,
        "day_master": day_master,
        "wuxing_counts": wuxing_counts,
        "wuxing_complete": wuxing_complete,
        "wuxing_missing": wuxing_missing,
        "extras": extras,
        "dayun": dayun,
        "liunian": liunian,
        "notes": notes,
    }


def _detect_branch_interactions(pillars: list[dict], today_zhi: str) -> list[dict]:
    interactions: list[dict] = []
    known_pillars = [p for p in pillars if p["known"]]
    natal_zhis = {p["zhi"] for p in known_pillars}

    # Check full Three Harmonies (三合局) formed by today's branch + two distinct natal branches.
    full_triads_matched: set[str] = set()
    for triad, elem, _pivot in _ZHI_SANHE:
        if today_zhi in triad:
            others = [z for z in triad if z != today_zhi]
            if all(z in natal_zhis for z in others):
                full_triads_matched.add(elem)
                day_involved = any(p["key"] == "day" and p["zhi"] in others for p in known_pillars)
                interactions.append({
                    "pillar": "日柱及原局" if day_involved else "原局",
                    "pillar_key": "day" if day_involved else "natal",
                    "natal_zhi": "".join(others),
                    "today_zhi": today_zhi,
                    "relation": "三合",
                    "detail": f"三合{elem}局（{''.join(triad)}）",
                    "is_day_pillar": day_involved,
                })

    # Per-pillar interactions (六合 / 半合 / 六冲 / 相刑 / 自刑 / 相害).
    for p in known_pillars:
        nz = p["zhi"]
        p_label = p["label"]
        p_key = p["key"]
        is_day = p_key == "day"
        prefix = "日支" if is_day else p_label
        pair = frozenset((today_zhi, nz))

        if today_zhi == nz:
            if today_zhi in _ZHI_ZIXING:
                interactions.append({
                    "pillar": p_label,
                    "pillar_key": p_key,
                    "natal_zhi": nz,
                    "today_zhi": today_zhi,
                    "relation": "自刑",
                    "detail": f"与{prefix}自刑（{today_zhi}{nz}自刑）",
                    "is_day_pillar": is_day,
                })
            continue

        if pair in _ZHI_LIUHE:
            elem_txt = _ZHI_LIUHE[pair]
            interactions.append({
                "pillar": p_label,
                "pillar_key": p_key,
                "natal_zhi": nz,
                "today_zhi": today_zhi,
                "relation": "六合",
                "detail": f"与{prefix}六合（{today_zhi}{nz}{elem_txt}）",
                "is_day_pillar": is_day,
            })

        for triad, elem, pivot in _ZHI_SANHE:
            if elem in full_triads_matched:
                continue
            if today_zhi in triad and nz in triad and pivot in (today_zhi, nz):
                interactions.append({
                    "pillar": p_label,
                    "pillar_key": p_key,
                    "natal_zhi": nz,
                    "today_zhi": today_zhi,
                    "relation": "半合",
                    "detail": f"与{prefix}半合{elem}局（{today_zhi}{nz}半合）",
                    "is_day_pillar": is_day,
                })

        if pair in _ZHI_LIUCHONG:
            interactions.append({
                "pillar": p_label,
                "pillar_key": p_key,
                "natal_zhi": nz,
                "today_zhi": today_zhi,
                "relation": "六冲",
                "detail": f"与{prefix}相冲（{today_zhi}{nz}冲）",
                "is_day_pillar": is_day,
            })

        if pair in _ZHI_XIANGXING_PAIRS:
            xing_name = _ZHI_XIANGXING_PAIRS[pair]
            interactions.append({
                "pillar": p_label,
                "pillar_key": p_key,
                "natal_zhi": nz,
                "today_zhi": today_zhi,
                "relation": "相刑",
                "detail": f"与{prefix}相刑（{today_zhi}{nz}{xing_name}）",
                "is_day_pillar": is_day,
            })

        if pair in _ZHI_XIANGHAI:
            interactions.append({
                "pillar": p_label,
                "pillar_key": p_key,
                "natal_zhi": nz,
                "today_zhi": today_zhi,
                "relation": "相害",
                "detail": f"与{prefix}相害（{today_zhi}{nz}穿害）",
                "is_day_pillar": is_day,
            })

    # Place day-branch interactions first so the primary relationship stands out.
    interactions.sort(key=lambda item: (not item["is_day_pillar"], item["pillar_key"]))
    return interactions


def compute_daily_fortune(
    profile: dict,
    date_str: str,
    *,
    late_zi_next_day: bool = False,
) -> dict:
    """Compute objective daily fortune data by intersecting Bazi chart with ``date_str``."""
    almanac = get_almanac(date_str)
    bazi = compute_bazi(profile, target_year=almanac["year"], late_zi_next_day=late_zi_next_day)

    dm_gan = bazi["day_master"]["gan"]

    # Flow year / month / day gan-zhi for target date (noon avoids late-zi boundary).
    flow_lunar = Solar.fromYmdHms(almanac["year"], almanac["month"], almanac["day"], 12, 0, 0).getLunar()
    flow_year_gz = flow_lunar.getYearInGanZhiExact()
    flow_month_gz = flow_lunar.getMonthInGanZhiExact()
    flow_day_gz = flow_lunar.getDayInGanZhiExact2()

    day_gan, day_zhi = flow_day_gz[0], flow_day_gz[1]
    today_gan_wx = LunarUtil.WU_XING_GAN[day_gan]
    today_zhi_wx = LunarUtil.WU_XING_ZHI[day_zhi]

    day_gan_shishen = LunarUtil.SHI_SHEN[dm_gan + day_gan]
    day_zhi_canggan = [
        {
            "gan": g,
            "wuxing": LunarUtil.WU_XING_GAN[g],
            "shishen": LunarUtil.SHI_SHEN[dm_gan + g],
        }
        for g in LunarUtil.ZHI_HIDE_GAN[day_zhi]
    ]
    day_zhi_main_shishen = day_zhi_canggan[0]["shishen"]

    he_key = frozenset((dm_gan, day_gan))
    day_gan_he = f"{day_gan}{dm_gan}{_GAN_WUHE[he_key]}" if he_key in _GAN_WUHE else ""

    interactions = _detect_branch_interactions(bazi["pillars"], day_zhi)
    day_interactions = [item for item in interactions if item["is_day_pillar"]]

    # Five Elements balance impact
    counts = bazi["wuxing_counts"]
    missing = list(bazi["wuxing_missing"])
    complete = bazi["wuxing_complete"]
    nonzero = [wx for wx in _WUXING_ORDER if counts[wx] > 0]
    min_nonzero = min((counts[wx] for wx in nonzero), default=0)
    max_count = max(counts.values()) if counts else 0
    weakest = missing or ([wx for wx in _WUXING_ORDER if counts[wx] == min_nonzero] if complete else [])
    strongest = [wx for wx in _WUXING_ORDER if counts[wx] == max_count and max_count > 0]

    today_wx_unique = list(dict.fromkeys((today_gan_wx, today_zhi_wx)))
    supplements_missing = [wx for wx in today_wx_unique if wx in missing]
    reinforces_weakest = [wx for wx in today_wx_unique if wx in weakest and wx not in supplements_missing]
    adds_to_strongest = [wx for wx in today_wx_unique if wx in strongest and counts[wx] >= 3]

    impact_parts: list[str] = []
    if supplements_missing:
        impact_parts.append(f"补益原局所缺五行：{'、'.join(supplements_missing)}")
    if reinforces_weakest:
        impact_parts.append(f"助益原局偏弱五行：{'、'.join(reinforces_weakest)}")
    if adds_to_strongest:
        impact_parts.append(f"加重原局偏旺五行：{'、'.join(adds_to_strongest)}")
    impact_summary = "；".join(impact_parts) or (
        "流日五行与原局气场相对平稳" if complete else "四柱未全，不判断五行缺补")

    element_impact = {
        "today_gan_wuxing": today_gan_wx,
        "today_zhi_wuxing": today_zhi_wx,
        "today_wuxing": [today_gan_wx, today_zhi_wx],
        "natal_counts": dict(counts),
        "natal_complete": complete,
        "natal_missing": missing,
        "natal_weakest": weakest,
        "natal_strongest": strongest,
        "supplements_missing": supplements_missing,
        "reinforces_weakest": reinforces_weakest,
        "adds_to_strongest": adds_to_strongest,
        "summary": impact_summary,
    }

    almanac_summary = {
        "date": almanac["date"],
        "weekday": almanac["weekday"],
        "lunar_text": almanac["lunar_text"],
        "jieqi": almanac["jieqi"],
        "zhi_xing": almanac["zhi_xing"],
        "xiu": almanac["xiu"],
        "chong": almanac["chong"],
        "yi": almanac["yi"],
        "ji": almanac["ji"],
        "positions": almanac["positions"],
    }

    pillars = bazi["pillars"]
    daily_notes = [_NO_TRUE_SOLAR_NOTE]
    if bazi["place_note"]:
        daily_notes.append(bazi["place_note"])
    if bazi["dst_note"]:
        daily_notes.append(bazi["dst_note"])
    if bazi["jie_warning"]:
        daily_notes.append(bazi["jie_warning"])

    return {
        "date": almanac["date"],
        "subject_name": bazi["subject_name"],
        "gender": bazi["gender"],
        "day_master": bazi["day_master"],
        "natal_pillars_summary": {
            "year": pillars[0]["gz"],
            "month": pillars[1]["gz"],
            "day": pillars[2]["gz"],
            "time": pillars[3]["gz"],
        },
        "flow": {
            "year_gz": flow_year_gz,
            "year_shishen": LunarUtil.SHI_SHEN[dm_gan + flow_year_gz[0]],
            "month_gz": flow_month_gz,
            "month_shishen": LunarUtil.SHI_SHEN[dm_gan + flow_month_gz[0]],
            "day_gz": flow_day_gz,
            "day_gan": day_gan,
            "day_zhi": day_zhi,
            "day_gan_wuxing": today_gan_wx,
            "day_zhi_wuxing": today_zhi_wx,
            "day_gan_shishen": day_gan_shishen,
            "day_zhi_canggan": day_zhi_canggan,
            "day_zhi_main_shishen": day_zhi_main_shishen,
            "day_nayin": LunarUtil.NAYIN.get(flow_day_gz, ""),
            "day_dishi": _calc_dishi(dm_gan, day_zhi),
            "day_gan_he": day_gan_he,
        },
        "branch_interactions": interactions,
        "day_branch_interactions": day_interactions,
        "element_impact": element_impact,
        "almanac": almanac_summary,
        "jie_ambiguous": bazi["jie_ambiguous"],
        "notes": daily_notes,
    }
