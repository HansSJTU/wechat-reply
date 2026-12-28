"""/agent 统计: the model calls in bot.db's `model_usage` (stt.usage), totalled by day or hour, model,
feature and chat."""
import datetime
import math
import os
import time
from collections import Counter, defaultdict
from operator import itemgetter

from ai.registry import PROVIDERS
from ai.usage import TOKENS
from wxbot import features

WEEKDAYS = "一二三四五六日"

BUILTIN_FEATURES = {  # feature: (name, what it covers)
    "reply": ("回复", "单聊回复、群聊 @ 回复与主动发言"),
    "group_judge": ("发言判断", "没人 @ 时判断要不要主动发言"),
    "summary": ("语音总结", "自动或手动总结群里的语音"),
    "memory": ("长期记忆", "情景摘要提取、按日汇总与核心事实压缩"),
    "reminder": ("提醒与纪念日", "定时提醒触发前核对与文案生成"),
    "stt": ("语音识别", "语音消息转写"),
    "links": ("链接摘要", "公众号、小红书、抖音、B站、微博、知乎、豆瓣、今日头条与腾讯新闻的摘要"),
    "files": ("文件摘要", "聊天里收到的 PDF、Office 与文本文件的简介"),
    "records": ("转发记录看图", "转发的聊天记录里的图片"),
    "video": ("视频理解", "视频号、聊天视频和各网站视频的摘要"),
    "emoji": ("表情包识别", "识别收到的表情包、同步收藏表情"),
    "red_packet": ("抢红包", "抢到红包后按人设顺口道谢"),
    "other": ("其他", "未分类模型调用"),
}

ACTION_LABELS = {
    "direct": "单聊回复", "mention": "群聊 @ 回复", "auto": "主动/自动", "manual": "手动触发",
    "judge": "发言判断", "extract": "记忆提取", "daily_rollup": "按日汇总", "compact": "事实压缩",
    "pre_check": "触发前核对", "draft": "提醒文案", "anniversary": "纪念日文案", "timing": "提醒时间规划",
    "draft_event": "即时推送文案", "draft_reminders": "定时推送文案", "test": "试运行",
    "transcribe": "语音转写",
    "article_summary": "文章摘要", "file_summary": "文件简介", "bili_subtitle": "B站字幕摘要", "bili_video": "B站短视频",
    "youtube_subtitle": "YouTube字幕摘要", "analyze": "深度分析撰写",
    "xhs_images": "小红书图文", "xhs_video": "小红书视频",
    "douyin_images": "抖音图文", "douyin_video": "抖音视频",
    "weibo_images": "微博图文", "weibo_video": "微博视频", "zhihu_images": "知乎图文", "toutiao_images": "今日头条图文",
    "tencent_images": "腾讯新闻图文", "record_images": "转发记录配图", "record_images_ask": "转发记录看图追问",
    "xhs_images_ask": "小红书看图追问", "douyin_images_ask": "抖音看图追问", "weibo_images_ask": "微博看图追问",
    "zhihu_images_ask": "知乎看图追问", "toutiao_images_ask": "今日头条看图追问", "tencent_images_ask": "腾讯新闻看图追问",
    "channels": "视频号视频", "chat_video": "聊天视频", "sticker_tag": "收到表情标注", "sync_tag": "表情库同步",
    "thank": "抢到红包道谢",
    "find_page": "找网页", "judge_change": "网页变化判断", "look_page": "读网页核对", "look_up": "到点先查",
    "soup_answer": "海龟汤答题", "soup_write": "海龟汤出题",
}  # an action not listed here (e.g. one an external STT service reports) shows under its own name

PROVIDER_LABELS = {pid: p["label"] for pid, p in PROVIDERS.items()}

API_LABELS = {"responses": "Responses", "decisions": "Decisions", "chat_completions": "Chat",
              "audio_transcriptions": "Audio STT"}


def feature_info(key: str) -> tuple[str, str]:
    """(name, description) of a "kind:feature" key."""
    kind, feature = key.split(":", 1)
    if kind == "plugin" and (plug := features.attachable(feature)):
        return plug.name or feature, plug.description
    return BUILTIN_FEATURES.get(feature, (feature, ""))


def _split(rows: list[dict], key) -> defaultdict[object, list[dict]]:
    out = defaultdict(list)
    for r in rows:
        out[key(r)].append(r)
    return out


def _pct(sorted_ms: list[int], q: float) -> int:
    """Nearest-rank percentile of an ascending list (0 when empty)."""
    return sorted_ms[max(0, math.ceil(q * len(sorted_ms)) - 1)] if sorted_ms else 0


def _totals(rows: list[dict]) -> dict:
    """calls, errors, the token counts, total_tokens and the latency of `rows`: average, P50, P95 and slowest
    over the calls that were timed."""
    c = Counter()
    for r in rows:
        c.update({k: r[k] for k in TOKENS}, calls=1, errors=not r["ok"])
    lat = sorted(r["latency_ms"] for r in rows if r["latency_ms"] > 0)
    return {"calls": c["calls"], "errors": c["errors"], **{k: c[k] for k in TOKENS},
            "total_tokens": c["input_tokens"] + c["output_tokens"],
            "timed_calls": len(lat), "avg_latency_ms": round(sum(lat) / len(lat)) if lat else 0,
            "p50_latency_ms": _pct(lat, 0.5), "p95_latency_ms": _pct(lat, 0.95), "max_latency_ms": lat[-1] if lat else 0}


def _ranked(items) -> list[dict]:
    return sorted(items, key=itemgetter("total_tokens", "calls"), reverse=True)


def _bucket(rows: list[dict], key: str, label: str, weekday: str = "") -> dict:
    """One bar of the chart: its totals, split by model, by feature and by kind."""
    kinds = _split(rows, itemgetter("kind"))
    return {"key": key, "label": label, "weekday": weekday, **_totals(rows),
            "by_model": {m: _totals(rs) for m, rs in _split(rows, itemgetter("model")).items()},
            "by_feature": {f: _totals(rs) for f, rs in _split(rows, itemgetter("fkey")).items()},
            "by_kind": {k: _totals(kinds[k]) for k in ("plugin", "builtin")}}


def _host_tz_name(now: float) -> str:
    """Readable label for the host's local timezone (IANA key when known, else tzname)."""
    if not os.environ.get("TZ"):
        _, sep, key = os.path.realpath("/etc/localtime").partition("/zoneinfo/")
        if sep and key:
            return key
    return datetime.datetime.fromtimestamp(now).astimezone().tzname() or ""


def summarize(store, *, days: int = 14, day: str = "", kind: str = "", feature: str = "", model: str = "",
              chat: str | None = None, chat_names: dict[str, str] | None = None,
              now: float | None = None, tz=None) -> dict:
    """The 统计 panel's data.

    days: 1 = today, by hour; N = the last N calendar days; 0 = all of history.
    day: a YYYY-MM-DD in range narrows the totals, breakdowns and chart (by hour) to it (daily keeps the full range).
    kind / feature ("kind:feature") / model / chat: filters; chat None = all chats, "" = background calls.
    tz: explicit tzinfo, or None to follow the host machine's local clock (DST-aware per timestamp).
    The filter choices (options) list everything in the range, unfiltered.
    """
    now = time.time() if now is None else now
    today = datetime.datetime.fromtimestamp(now, tz).date()
    start = today - datetime.timedelta(days=days - 1) if days else None
    rows = store.list_usage(datetime.datetime.combine(start, datetime.time(), tz).timestamp() if start else 0)
    for r in rows:
        t = datetime.datetime.fromtimestamp(r["at"], tz)
        r.update(day=t.date().isoformat(), hour=t.hour, time_local=f"{t:%Y-%m-%d %H:%M:%S}",
                 fkey=f"{r['kind']}:{r['feature']}")
    names = chat_names or {}
    chat_name = lambda c: names.get(c, c) if c else "全局 / 后台任务"  # noqa: E731
    features = {f: feature_info(f) for f in {r["fkey"] for r in rows}}

    match = [r for r in rows if (not kind or r["kind"] == kind) and (not feature or r["fkey"] == feature)
             and (not model or r["model"] == model) and (chat is None or r["chat"] == chat)]
    first = start or (datetime.date.fromisoformat(match[0]["day"]) if match else today)
    dates = [first + datetime.timedelta(days=i) for i in range((today - first).days + 1)]
    by_day = _split(match, itemgetter("day"))
    daily = [_bucket(by_day[d.isoformat()], d.isoformat(), f"{d.month}/{d.day}", f"周{WEEKDAYS[d.weekday()]}")
             for d in dates]
    day = day if day in {d.isoformat() for d in dates} else ""
    hour_day = day or (today.isoformat() if days == 1 else "")
    hourly = []
    if hour_day:
        by_hour = _split(by_day[hour_day], itemgetter("hour"))
        hourly = [_bucket(by_hour[h], f"{h:02d}", f"{h:02d}:00") for h in range(24)]

    rows_in = by_day[day] if day else match
    n_days = 1 if day else len(dates)
    summary = _totals(rows_in)
    summary.update(range_days=n_days, avg_calls_per_day=round(summary["calls"] / n_days, 1),
                   avg_tokens_per_day=round(summary["total_tokens"] / n_days))
    kinds = _split(rows_in, itemgetter("kind"))
    tz_label = ((getattr(tz, "key", None) or datetime.datetime.fromtimestamp(now, tz).tzname())
                if tz is not None else _host_tz_name(now))
    return {
        "range": {"days": days, "start_day": dates[0].isoformat(), "end_day": today.isoformat(), "selected_day": day,
                  "granularity": "hour" if hour_day else "day", "today": today.isoformat(),
                  "tz": tz_label},
        "summary": summary,
        "by_kind": {k: _totals(kinds[k]) for k in ("plugin", "builtin")},
        "by_model": _ranked(
            {"model": m, "provider_label": PROVIDER_LABELS.get(rs[0]["provider"], rs[0]["provider"]),
             "api_labels": sorted({API_LABELS.get(r["api"], r["api"]) for r in rs}), **_totals(rs),
             "features": _ranked({"kind": fs[0]["kind"], "label": features[f][0], **_totals(fs)}
                                 for f, fs in _split(rs, itemgetter("fkey")).items())}
            for m, rs in _split(rows_in, itemgetter("model")).items()),
        "by_feature": _ranked(
            {"key": f, "kind": rs[0]["kind"], "label": features[f][0], "description": features[f][1], **_totals(rs),
             "models": _ranked({"model": m, "action_label": ACTION_LABELS.get(a, a), **_totals(ms)}
                               for (m, a), ms in _split(rs, itemgetter("model", "action")).items())}
            for f, rs in _split(rows_in, itemgetter("fkey")).items()),
        "by_chat": _ranked({"chat": c, "name": chat_name(c), **_totals(rs)}
                           for c, rs in _split(rows_in, itemgetter("chat")).items()),
        "daily": daily,
        "hourly": hourly,
        "recent": [{"time_local": r["time_local"], "kind": r["kind"], "feature_label": features[r["fkey"]][0],
                    "action_label": ACTION_LABELS.get(r["action"], r["action"]), "model": r["model"],
                    "api_label": API_LABELS.get(r["api"], r["api"]), "chat_name": chat_name(r["chat"]),
                    **{k: r[k] for k in (*TOKENS, "latency_ms", "ok", "error")}}
                   for r in rows_in[::-1][:100]],
        "options": {
            "models": [{"model": m, "provider_label": PROVIDER_LABELS.get(rs[0]["provider"], rs[0]["provider"])}
                       for m, rs in sorted(_split(rows, itemgetter("model")).items())],
            "features": sorted(({"key": f, "kind": f.split(":")[0], "label": v[0]} for f, v in features.items()),
                               key=lambda x: (x["kind"] != "plugin", x["label"])),
            "chats": sorted(({"chat": c, "name": chat_name(c)} for c in {r["chat"] for r in rows}),
                            key=lambda x: (x["chat"] == "", x["name"])),
        },
    }
