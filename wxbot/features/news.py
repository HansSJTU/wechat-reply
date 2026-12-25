"""Ultra-strict major finance & Tech/AI news plugin.

Three-stage anti-spam funnel so the group is never flooded:
  L1: Pull only high-signal items (WallstreetCN score >= 2, CLS 加红 telegraphs, curated Tech/AI RSS).
  L2: Local topic keyword match (or top-tier level A / score >= 3) + persistent seen/judged dedup.
  L3: OpenAI Decisions API (`gpt-6-luna`) gate requiring `major_breaking >= news_threshold` (default 0.90)
      AND `not_duplicate >= 0.80` against the last 24h sent news, plus a hard daily cap (`max_per_day`)
      and at most `max_judge_per_poll` judge calls per chat per poll.
"""
import calendar
import hashlib
import re
import time
import urllib.parse

import feedparser
import httpx

from ai import usage

from ..core import schema
from ..core.config import chat_llm_cfg, chat_quiet_hours, chat_timezone
from ..core.log import log
from ..core.lunar import day_start, in_quiet_hours
from ..core.store import Store
from ..infra import llm
from . import (JUDGE_META, ChatAttachable, Pusher, chat_plugin_cfg, check_judge_model, judge_cfg, register_attachable,
               register_pusher)

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
HTML_TAG = re.compile(r"<[^>]+>")
WS = re.compile(r"\s+")

WSCN_URL = "https://api-one-wscn.awtmt.com/apiv1/content/lives"
# the old /nodeapi/updateTelegraphList is gone; the roll list needs sign = md5(sha1(sorted query))
CLS_URL = "https://www.cls.cn/v1/roll/get_roll_list"

NEWS_PREDICATES = {
    "major_breaking": (
        "这是一条真正重大、具有广泛影响的突发要闻（如重大央行/宏观政策决议、顶级科技/AI巨头重磅发布、"
        "重要公司业绩暴雷/重大并购、重大地缘或行业转折），值得专门发到亲友微信群让大家知道；"
        "而不是日常市场评论、常规分析师观点、小幅行情播报、常规小更新、传闻或旧闻。"
    ),
    "not_duplicate": "这条候选新闻和【过去24小时已推送新闻】说的不是同一件事（不是不同媒体对同一事件的重复报道）。",
}


def _clean_text(s: str) -> str:
    return WS.sub(" ", HTML_TAG.sub(" ", s or "")).strip()


def _item_hash(title: str, body: str = "") -> str:
    key = re.sub(r"[\W_]+", "", (title or body)[:80].lower())
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def fetch_wallstreetcn(limit: int = 30, timeout: float = 12.0) -> list[dict]:
    """WallstreetCN live flashes: keep only editorially important items (`score >= 2`)."""
    r = httpx.get(WSCN_URL, params={"channel": "global-channel", "limit": limit}, headers=UA, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"WSCN HTTP {r.status_code}")
    items = (r.json().get("data") or {}).get("items") or []
    out = []
    for it in items:
        score = int(it.get("score") or 1)
        if score < 2:
            continue
        title = _clean_text(it.get("title") or "")
        body = _clean_text(it.get("content_text") or it.get("content") or "")
        if not (title or body):
            continue
        out.append({
            "source_name": "华尔街见闻",
            "title": title or body[:60],
            "body": body[:400],
            "url": it.get("uri") or "",
            "published_at": float(it.get("display_time") or time.time()),
            "top_tier": score >= 3,
            "hash": _item_hash(title, body),
        })
    return out


def cls_sign(params: dict) -> str:
    """CLS web API signature: md5(sha1(urlencoded query sorted by key))."""
    query = urllib.parse.urlencode(sorted((k, str(v)) for k, v in params.items()))
    return hashlib.md5(hashlib.sha1(query.encode("utf-8")).hexdigest().encode("utf-8")).hexdigest()


def fetch_cls(limit: int = 30, timeout: float = 12.0) -> list[dict]:
    """CLS (财联社) 加红 telegraphs (category=red); level A counts as top tier."""
    params = {"app": "CailianpressWeb", "category": "red", "os": "web", "rn": str(limit), "sv": "7.7.5"}
    params["sign"] = cls_sign(params)
    r = httpx.get(CLS_URL, params=params, headers={**UA, "Referer": "https://www.cls.cn/telegraph"}, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"CLS HTTP {r.status_code}")
    data = r.json()
    if data.get("errno") not in (None, 0):
        raise RuntimeError(f"CLS errno {data.get('errno')}: {data.get('msg') or ''}")
    items = (data.get("data") or {}).get("roll_data") or []
    out = []
    for it in items:
        level = str(it.get("level") or "").upper()
        title = _clean_text(it.get("title") or "")
        body = _clean_text(it.get("content") or it.get("brief") or "")
        if not (title or body):
            continue
        out.append({
            "source_name": "财联社电报",
            "title": title or body[:60],
            "body": body[:400],
            "url": it.get("shareurl") or "",
            "published_at": float(it.get("ctime") or time.time()),
            "top_tier": level == "A",
            "hash": _item_hash(title, body),
        })
    return out


def parse_rss_xml(xml_text: str, source_name: str = "RSS") -> list[dict]:
    """The newest 20 items of an RSS / Atom / RDF feed (feedparser never expands DTD entities)."""
    feed = feedparser.parse(xml_text)
    name = (feed.feed.get("title") or source_name).strip()
    out = []
    for e in feed.entries[:20]:
        title = _clean_text(e.get("title"))
        body = _clean_text(e.get("summary") or (e.get("content") or [{}])[0].get("value"))
        when = e.get("published_parsed") or e.get("updated_parsed")
        if title:
            out.append({"source_name": name, "title": title, "body": body[:400], "url": e.get("link", ""),
                        "published_at": calendar.timegm(when) if when else time.time(),
                        "top_tier": False, "hash": _item_hash(title, body)})
    return out


def fetch_rss(url: str, timeout: float = 12.0) -> list[dict]:
    r = httpx.get(url, headers=UA, timeout=timeout, follow_redirects=True)
    if r.status_code != 200:
        raise RuntimeError(f"RSS HTTP {r.status_code} ({url})")
    items = parse_rss_xml(r.text, source_name=url)
    for it in items:
        it["origins"] = [url]
    return items


def fetch_all_news(rss_urls: list[str], max_age_hours: float = 6.0, now: float | None = None) -> list[dict]:
    """Fetch high-signal items from WallstreetCN, CLS, and configured RSS feeds."""
    now = time.time() if now is None else now
    cutoff = now - max_age_hours * 3600.0
    raw: list[dict] = []
    for name, fn in (("wallstreetcn", fetch_wallstreetcn), ("cls", fetch_cls)):
        try:
            for it in fn():
                it["origins"] = ["public"]
                raw.append(it)
        except Exception as e:
            log(f"news {name} fetch failed: {e}")
    for u in rss_urls:
        u = (u or "").strip()
        if not u:
            continue
        try:
            raw.extend(fetch_rss(u))
        except Exception as e:
            log(f"news rss {u} failed: {e}")
    by_hash: dict[str, dict] = {}
    fresh: list[dict] = []
    for it in sorted(raw, key=lambda x: x["published_at"], reverse=True):
        if it["published_at"] < cutoff:
            continue
        h = it["hash"]
        if h in by_hash:
            prev_origins = by_hash[h]["origins"]
            for o in it["origins"]:
                if o not in prev_origins:
                    prev_origins.append(o)
            continue
        by_hash[h] = it
        fresh.append(it)
    return fresh


def _chat_news_filters(store, chat: str, ncfg: dict) -> tuple[list[str], list[str]]:
    """(keywords, RSS feeds): the chat's switched-on watch_items, and with them the feeds every chat reads (rss_urls)."""
    keys = [i["item_key"] for i in store.list_watch_items(chat, watcher="news", enabled_only=True)]
    feeds = [k for k in keys if k.startswith(("http://", "https://"))]
    return [k for k in keys if k not in feeds], list(dict.fromkeys([*ncfg["rss_urls"], *feeds]))


def _matches_chat(item: dict, topics: list[str]) -> bool:
    if not topics:
        return True  # no keyword restriction: rely on L1 high-signal + L3 strict gate
    hay = f"{item['title']} {item['body']}".lower()
    if any(t.lower() in hay for t in topics):
        return True
    return bool(item.get("top_tier"))  # mega-breaking level A / score 3 macro flashes still reach L3


def check_news(cfg, store, profiles: dict[str, dict], is_chat_on, now: float | None = None,
               force: bool = False, sent_statuses: tuple[str, ...] = ("sent",), **_) -> list[dict]:
    """Run the 3-stage major-news funnel across all news-enabled chats.
    sent_statuses: which proactive_log statuses count toward the daily cap (the scheduler adds
    'dry_run' in dry-run mode, so dry runs never eat into the live budget)."""
    now = time.time() if now is None else now

    due_chats: list[tuple[str, dict, list[str], list[str], float]] = []
    all_rss: set[str] = set()

    for chat in profiles:
        ncfg = chat_plugin_cfg(cfg, chat, "news", resolved=profiles)
        if not ncfg.get("enabled"):
            continue
        if not force and not is_chat_on(chat):
            continue
        poll_sec = float(ncfg.get("poll_minutes", 30)) * 60.0
        st_key = f"news:last_poll:{chat}"
        if not force and (now - float(store.get_state(st_key, 0.0) or 0.0)) < poll_sec:
            continue
        tz = chat_timezone(cfg, chat, resolved=profiles)
        quiet = chat_quiet_hours(cfg, chat, resolved=profiles)
        if not force and in_quiet_hours(now, tz, quiet):
            continue  # news alerts never bypass quiet hours; save Decisions API calls and judge fresh items at wake
        today = day_start(now, tz)
        if not force and store.proactive_count_since(chat, "news", today, statuses=sent_statuses) >= int(ncfg["max_per_day"]):
            store.set_state(st_key, now, at=now)
            continue
        topics, rss = _chat_news_filters(store, chat, ncfg)
        all_rss.update(rss)
        due_chats.append((chat, ncfg, topics, rss, today))

    if not due_chats:
        return []

    max_age = max(float(ncfg.get("max_age_hours", 6.0)) for _, ncfg, _, _, _ in due_chats)
    items = fetch_all_news(sorted(all_rss), max_age_hours=max_age, now=now)
    # a pick the scheduler held back (min gap after another push, daily cap) is offered again on later polls;
    # it leaves the queue once it went out or was dropped for good (quiet hours, LLM backed out) or got stale
    settled = (*Store.DEDUP_STATUSES, *sent_statuses, "skipped_quiet", "cancelled_by_llm")

    out_events: list[dict] = []
    for chat, ncfg, topics, chat_rss, today in due_chats:
        max_per_day, threshold = int(ncfg["max_per_day"]), float(ncfg["news_threshold"])
        store.set_state(f"news:last_poll:{chat}", now, at=now)
        allowed_origins = {"public", *chat_rss}
        chat_cutoff = now - float(ncfg.get("max_age_hours", 6.0)) * 3600.0
        judged_key = f"news:judged:{chat}"
        judged: list[str] = list(store.get_state(judged_key, []) or [])
        judged_set = set(judged)
        picks_key = f"news:picks:{chat}"
        queued = [ev for ev in (store.get_state(picks_key, []) or [])
                  if isinstance(ev, dict) and ev.get("dedup_key")
                  and float((ev.get("payload") or {}).get("published_at") or 0) >= chat_cutoff
                  and not store.has_proactive_dedup(chat, "news", ev["dedup_key"],
                                                    since=now - float(ev.get("dedup_window_hours", 48)) * 3600.0,
                                                    statuses=settled)]
        sent_today = store.proactive_count_since(chat, "news", today, statuses=sent_statuses)
        remaining = max(0, max_per_day - sent_today) if not force else max_per_day
        if remaining <= 0:
            store.set_state(picks_key, queued, at=now)
            continue
        max_judge = max(1, int(ncfg.get("max_judge_per_poll", 8)))

        # Recent 24h sent news summaries for cross-outlet deduplication
        recent_logs = [r["summary"] for r in store.list_proactive_log(chat, limit=20)
                       if r["source"] == "news" and r["status"] in (*sent_statuses, "uncertain", "skipped_no_seed")
                       and r["created_at"] >= now - 86400]
        recent_logs += [(ev.get("payload") or {}).get("title") or "" for ev in queued]
        recent_text = "\n".join(f"- {s}" for s in recent_logs if s) or "（无）"
        topics_text = "、".join(topics) if topics else "重大宏观财经、股市、科技与AI"

        offered = queued[:remaining]
        out_events.extend(offered)
        picked, judged_n = len(offered), 0
        for it in items:  # newest first: when the per-poll cap cuts, older items wait for the next poll
            if picked >= remaining or judged_n >= max_judge:
                break
            if it["published_at"] < chat_cutoff:
                continue
            if not any(o in allowed_origins for o in it["origins"]):
                continue
            if it["hash"] in judged_set or not _matches_chat(it, topics):
                continue

            instructions = (
                f"你是一个非常克制的亲友微信群助手。群里只关心真正重磅的突发消息（关注方向：{topics_text}），"
                f"绝大多数快讯都不应该发，以免刷屏。"
            )
            user_text = (
                f"【过去24小时已推送新闻】\n{recent_text}\n\n"
                f"【候选快讯】\n来源：{it['source_name']}\n标题：{it['title']}\n摘要：{it['body']}"
            )
            judged_n += 1
            try:
                with usage.scope(action="judge", chat=chat):
                    probs = llm.decide_predicates(instructions, user_text, NEWS_PREDICATES,
                                                  cfg=judge_cfg(chat_llm_cfg(cfg, chat, resolved=profiles), ncfg))
            except Exception as e:  # not marked as judged: the next poll tries again
                log(f"[{chat}] news judge failed: {e}")
                continue
            judged.append(it["hash"])
            judged_set.add(it["hash"])
            p_major = probs.get("major_breaking", 0.0)
            p_nodup = probs.get("not_duplicate", 0.0)
            if p_major >= threshold and p_nodup >= 0.80:
                queued.append({
                    "chat": chat,
                    "source": "news",
                    "dedup_key": f"news:{it['hash']}",
                    "dedup_window_hours": 48,
                    "payload": {
                        **it,
                        "p_major": round(p_major, 3),
                        "p_nodup": round(p_nodup, 3),
                    },
                })
                out_events.append(queued[-1])
                picked += 1
                recent_text += f"\n- {it['title']}"
            else:
                log(f"[{chat}] news filtered (major={p_major:.2f}, nodup={p_nodup:.2f}): {it['title'][:50]}")

        store.set_state(judged_key, judged[-300:], at=now)
        store.set_state(picks_key, queued, at=now)
    return out_events


class NewsPlugin(ChatAttachable, Pusher):
    id = "news"
    name = "重大新闻"
    description = "华尔街见闻 / 财联社加红电报 + 精选 RSS，严格 AI 门控只推送真正重磅突发"
    category = "资讯"
    ability = "有真正重大的新闻时，主动发过来"
    supports_watch_items = True
    defaults = {
        "poll_minutes": 30,
        "max_age_hours": 6.0,
        "max_judge_per_poll": 8,
        "max_per_day": 2,
        "news_threshold": 0.90,
        "rss_urls": ["https://openai.com/news/rss.xml"],
        "judge_model": "",
    }
    global_only = ("rss_urls", "judge_model")  # a chat's own feeds are in its list
    # how the /agent panel shows each setting: label, help, unit, advanced (folded under 高级设置), enum {value: label}
    param_meta = {
        "max_per_day": {"label": "每日推送上限", "unit": "条"},
        "judge_model": JUDGE_META,
        "news_threshold": {"label": "推送阈值", "help": "判断模型会给出「够重大」的概率（0～1），达到这个数才推送。越高推得越少",
                           "min": 0, "max": 1, "step": 0.01, "card": "model"},
        "rss_urls": {"label": "RSS 订阅源", "help": "开了重大新闻的会话都看这些，输入 RSS / Atom 链接后回车添加；只给某个会话看的，加在它自己的插件页", "advanced": True},
        "max_age_hours": {"label": "新闻时效", "unit": "小时", "advanced": True},
        "poll_minutes": {"label": "新闻轮询间隔", "unit": "分钟", "advanced": True},
        "max_judge_per_poll": {"label": "单次评估上限", "unit": "条", "advanced": True},
    }

    def validate_config(self, ncfg: dict, pfx: str) -> None:
        check_judge_model(ncfg, pfx)
        if "rss_urls" in ncfg:
            schema.check_str_list(ncfg["rss_urls"], f"{pfx}.rss_urls")
        if "news_threshold" in ncfg:
            schema.check_num(ncfg["news_threshold"], f"{pfx}.news_threshold", lo=0, hi=1)
        for k, lo in (("poll_minutes", 1), ("max_age_hours", 0.1), ("max_judge_per_poll", 1), ("max_per_day", 0)):
            if k in ncfg:
                schema.check_num(ncfg[k], f"{pfx}.{k}", lo=lo)

    check = staticmethod(check_news)

    def draft_event(self, scheduler, ev: dict, now: float) -> str:
        chat = ev["chat"]
        payload = ev.get("payload") or {}
        instructions = (
            "你是一个非常克制的亲友微信群助手。下面是一条刚通过严格筛选的重大突发新闻。"
            "请用 1~2 句简短清晰的简体中文（不用 Markdown）概括核心事实和为什么重要，像真人顺手在群里分享一条重磅消息。"
            "如果你判断其实不够重要或不值得打扰群聊，只输出 [不回]。"
        )
        user_text = (f"来源：{payload.get('source_name', '')}\n"
                     f"标题：{payload.get('title', '')}\n"
                     f"内容：{payload.get('body', '')}")
        return scheduler.generate(chat, instructions, user_text)


PLUGIN = NewsPlugin()
register_attachable(PLUGIN)
register_pusher(PLUGIN)
