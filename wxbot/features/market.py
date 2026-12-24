"""A-share / HK / US market anomaly plugin (Tencent primary, Yahoo Finance fallback, zero API keys).

Polls only during the target market's trading hours; triggers on step thresholds (e.g. +-4% stocks,
+-2% indices) or user-configured price targets.
"""
import datetime
import json
import math
import re
import time
from zoneinfo import ZoneInfo

import httpx

from ..core import schema
from ..core.log import log
from ..infra import reply_steps
from . import (Ability, ChatAttachable, Pusher, TurnContext, TurnContribution, chat_plugin_cfg, register_attachable,
               register_pusher, register_reply_feature)

TZ_CN = ZoneInfo("Asia/Shanghai")
TZ_HK = ZoneInfo("Asia/Hong_Kong")
TZ_US = ZoneInfo("America/New_York")

INDEX_SYMBOLS = {
    "sh000001", "sz399001", "sz399006", "sh000300", "sh000688",
    "hkHSI", "hkHSTECH", "us.DJI", "us.IXIC", "us.INX", "^GSPC", "^IXIC", "^DJI", "^HSI",
}
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}


def normalize_symbol(raw: str) -> tuple[str, str]:
    """Return (market_code 'A'|'HK'|'US', canonical_symbol)."""
    s = (raw or "").strip()
    if not s:
        return "US", ""
    lo = s.lower()
    if re.fullmatch(r"(sh|sz)\d{6}", lo):
        return "A", lo
    if re.fullmatch(r"\d{6}\.(ss|sz)", lo):
        code, suf = lo.split(".")
        return "A", ("sh" if suf == "ss" else "sz") + code
    if re.fullmatch(r"\d{6}", s):
        return "A", ("sh" if s.startswith(("5", "6", "9")) else "sz") + s
    # A market prefix counts only before digits ("HK00700") or in Tencent's own form with a lowercase prefix
    # ("hkHSI", "usNVDA", "us.DJI"): "USO", "USB" and "HKD" are plain US tickers, not usO / usB / hkD.
    m = re.fullmatch(r"hk[.:]?(\d{1,5})", lo) or re.fullmatch(r"(\d{1,5})(?:\.hk)?", lo)
    if m:
        return "HK", "hk" + m.group(1).zfill(5)
    m = re.fullmatch(r"hk([A-Z][A-Z0-9]*)", s)
    if m:
        return "HK", "hk" + m.group(1)
    if s.startswith("^"):
        return ("HK", s.upper()) if s.upper() == "^HSI" else ("US", s.upper())
    m = re.fullmatch(r"us(\.?[A-Z][A-Z0-9.\-]*)", s)
    if m:
        return "US", "us" + m.group(1)
    m = re.fullmatch(r"([a-z][a-z0-9.\-]*)\.us", lo)
    if m:
        return "US", "us" + m.group(1).upper()
    return "US", "us" + s.upper()


def is_index(symbol: str) -> bool:
    return symbol in INDEX_SYMBOLS or symbol.startswith("^") or symbol.startswith("us.")


def is_market_open(market: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    if market == "A":
        dt = datetime.datetime.fromtimestamp(now, TZ_CN)
        if dt.weekday() >= 5:
            return False
        hm = dt.hour * 60 + dt.minute
        return (9 * 60 + 25 <= hm <= 11 * 60 + 35) or (12 * 60 + 55 <= hm <= 15 * 60 + 5)
    if market == "HK":
        dt = datetime.datetime.fromtimestamp(now, TZ_HK)
        if dt.weekday() >= 5:
            return False
        hm = dt.hour * 60 + dt.minute
        return (9 * 60 + 30 <= hm <= 12 * 60 + 5) or (12 * 60 + 55 <= hm <= 16 * 60 + 10)
    if market == "US":
        dt = datetime.datetime.fromtimestamp(now, TZ_US)
        if dt.weekday() >= 5:
            return False
        hm = dt.hour * 60 + dt.minute
        return 9 * 60 + 30 <= hm <= 16 * 60 + 10
    return False


def trade_day_for(market: str, now: float) -> str:
    tz = {"A": TZ_CN, "HK": TZ_HK, "US": TZ_US}.get(market, TZ_CN)
    return datetime.datetime.fromtimestamp(now, tz).strftime("%Y-%m-%d")


def _to_yahoo(symbol: str) -> str:
    if symbol.startswith("^"):
        return symbol
    if symbol.startswith("sh"):
        return symbol[2:] + ".SS"
    if symbol.startswith("sz"):
        return symbol[2:] + ".SZ"
    if symbol.startswith("hk"):
        rest = symbol[2:]
        return "^HSI" if rest.upper() == "HSI" else rest.lstrip("0").zfill(4) + ".HK"
    if symbol.startswith("us."):
        return {"us.INX": "^GSPC", "us.IXIC": "^IXIC", "us.DJI": "^DJI"}.get(symbol, symbol[3:])
    if symbol.startswith("us"):
        return symbol[2:]
    return symbol


def fetch_tencent_quotes(symbols: list[str], timeout: float = 10.0) -> dict[str, dict]:
    """Batch-fetch quotes from Tencent Finance (`qt.gtimg.cn`)."""
    req = [s for s in symbols if not s.startswith("^")]
    if not req:
        return {}
    url = "https://qt.gtimg.cn/q=" + ",".join(req)
    r = httpx.get(url, headers=UA, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"Tencent quote HTTP {r.status_code}")
    text = r.content.decode("gbk", "replace")
    out: dict[str, dict] = {}
    for line in text.splitlines():
        m = re.match(r'\s*v_([^=]+)="([^"]*)"', line)
        if not m:
            continue
        sym, body = m.group(1), m.group(2)
        parts = body.split("~")
        if len(parts) < 33:
            continue
        try:
            price = float(parts[3])
            prev = float(parts[4])
        except ValueError:
            continue
        if price <= 0 or prev <= 0:
            continue
        # computed from price / previous close (fields 3 and 4 are the same for A, HK and US quotes);
        # the ready-made percent field sits at different positions per market
        pct = (price - prev) / prev * 100.0
        ts = re.sub(r"\D", "", parts[30])  # quote time in the market's own zone: 20261123150003, 2026/11/23 16:08:..
        out[sym] = {
            "symbol": sym,
            "name": parts[1].strip() or sym,
            "price": price,
            "prev_close": prev,
            "change_pct": round(pct, 2),
            "day": f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if len(ts) >= 8 else None,
            "source": "tencent",
        }
    return out


def fetch_yahoo_quote(symbol: str, timeout: float = 10.0) -> dict | None:
    ys = _to_yahoo(symbol)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ys}"
    r = httpx.get(url, headers=UA, params={"range": "1d", "interval": "5m"}, timeout=timeout)
    if r.status_code != 200:
        return None
    res = (r.json().get("chart") or {}).get("result") or []
    if not res:
        return None
    meta = res[0].get("meta") or {}
    price = meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    if not price or not prev:
        return None
    pct = (float(price) - float(prev)) / float(prev) * 100.0
    t = meta.get("regularMarketTime")
    day = (datetime.datetime.fromtimestamp(t, ZoneInfo(meta.get("exchangeTimezoneName") or "UTC")).strftime("%Y-%m-%d")
           if t else None)
    return {
        "symbol": symbol,
        "name": meta.get("shortName") or meta.get("symbol") or symbol,
        "price": float(price),
        "prev_close": float(prev),
        "change_pct": round(pct, 2),
        "day": day,
        "source": "yahoo",
    }


def fetch_quotes(symbols: list[str]) -> dict[str, dict]:
    """Fetch quotes via Tencent primary, falling back to Yahoo Finance for any missing symbols."""
    quotes: dict[str, dict] = {}
    if not symbols:
        return quotes
    try:
        quotes.update(fetch_tencent_quotes(symbols))
    except Exception as e:
        log(f"market tencent batch failed: {e}")
    missing = [s for s in symbols if s not in quotes]
    for s in missing:
        try:
            q = fetch_yahoo_quote(s)
            if q:
                quotes[s] = q
        except Exception as e:
            log(f"market yahoo {s} failed: {e}")
    return quotes


def _chat_watch_specs(store, chat: str, mcfg: dict) -> list[dict]:
    """The chat's watch_items (added in the panel or by manage_watchlist) over the symbols listed in its config; a
    switched-off item also switches off the same symbol from the config, which a chat cannot take out itself."""
    specs: dict[str, dict] = {}
    for sym in mcfg.get("symbols") or []:
        mkt, norm = normalize_symbol(str(sym))
        if norm:
            specs[norm] = {"symbol": norm, "market": mkt, "label": "", "params": {}}
    for item in store.list_watch_items(chat, watcher="market") if store is not None else ():
        mkt, norm = normalize_symbol(item["item_key"])
        if norm and not item["enabled"]:
            specs.pop(norm, None)
        elif norm:
            specs[norm] = {"symbol": norm, "market": mkt, "label": item["label"], "params": item["params"]}
    return list(specs.values())


def evaluate_quote(chat: str, spec: dict, quote: dict, mcfg: dict, trade_day: str) -> list[dict]:
    """Pure anomaly evaluation: step-level % move + optional target_above / target_below."""
    sym = spec["symbol"]
    name = spec["label"] or quote["name"] or sym
    params = spec.get("params") or {}
    default_th = float(mcfg.get("index_change_pct", 2.0) if is_index(sym) else mcfg.get("default_change_pct", 4.0))
    th = float(params.get("change_pct") or default_th)
    pct = float(quote["change_pct"])
    price = float(quote["price"])

    def event(key, trigger, **extra):
        return {"chat": chat, "source": "market", "dedup_key": f"market:{sym}:{trade_day}:{key}",
                "dedup_window_hours": 20,
                "payload": {"symbol": sym, "name": name, "price": price, "prev_close": quote["prev_close"],
                            "change_pct": pct, **extra, "trigger": trigger}}

    events: list[dict] = []
    if th > 0 and abs(pct) >= th:
        step = max(1, int(abs(pct) // th))
        events.append(event(f"{'up' if pct > 0 else 'down'}:{step}", f"{'大涨' if pct > 0 else '大跌'} {pct:+.2f}%",
                            threshold_pct=th))
    above, below = params.get("target_above"), params.get("target_below")
    if above not in (None, "") and price >= float(above):
        events.append(event(f"above:{above}", f"突破目标价 {above}（现价 {price}）"))
    if below not in (None, "") and price <= float(below):
        events.append(event(f"below:{below}", f"跌破目标价 {below}（现价 {price}）"))
    return events


def check_market(cfg, store, profiles: dict[str, dict], is_chat_on, now: float | None = None,
                 force: bool = False, **_) -> list[dict]:
    """Poll active-market quotes for all market-enabled chats and return anomaly events."""
    now = time.time() if now is None else now
    per_chat_specs: dict[str, tuple[dict, list[dict]]] = {}
    needed_symbols: set[str] = set()

    for chat in profiles:
        mcfg = chat_plugin_cfg(cfg, chat, "market", resolved=profiles)
        if not mcfg.get("enabled"):
            continue
        if not force and not is_chat_on(chat):
            continue
        poll_sec = float(mcfg.get("poll_minutes", 5)) * 60.0
        st_key = f"market:last_poll:{chat}"
        if not force and (now - float(store.get_state(st_key, 0.0) or 0.0)) < poll_sec:
            continue
        specs = _chat_watch_specs(store, chat, mcfg)
        active_specs = [s for s in specs if force or is_market_open(s["market"], now)]
        if not active_specs:
            continue
        per_chat_specs[chat] = (mcfg, active_specs)
        for s in active_specs:
            needed_symbols.add(s["symbol"])

    if not needed_symbols:
        return []

    quotes = fetch_quotes(sorted(needed_symbols))
    out_events: list[dict] = []
    for chat, (mcfg, active_specs) in per_chat_specs.items():
        store.set_state(f"market:last_poll:{chat}", now, at=now)
        snap = {}
        for s in active_specs:
            q = quotes.get(s["symbol"])
            if not q:
                continue
            snap[s["symbol"]] = {**q, "label": s["label"] or q["name"]}
            tday = trade_day_for(s["market"], now)
            if q.get("day") not in (None, tday):
                continue  # a holiday, or not traded yet today: the quote is the last session's move
            out_events.extend(evaluate_quote(chat, s, q, mcfg, tday))
        if snap:
            prev_snap = store.get_state(f"market:snapshot:{chat}", {}) or {}
            prev_snap.update(snap)
            store.set_state(f"market:snapshot:{chat}", prev_snap, at=now)
    return out_events


class MarketPlugin(ChatAttachable, Pusher):
    id = "market"
    name = "股市异动"
    description = "A股 / 港股 / 美股盘中行情监控，达到阶梯涨跌幅或目标价时联网查明原因提醒"
    category = "财经"
    ability = "自选的股票和指数大涨大跌、到目标价时，主动说一声并查原因"
    supports_watch_items = True
    supports_test = True
    defaults = {
        "poll_minutes": 5,
        "default_change_pct": 4.0,
        "index_change_pct": 2.0,
        "max_per_day": 3,
    }
    chat_extra_defaults = {"symbols": []}
    # how the /agent panel shows each setting: label, help, unit, advanced (folded under 高级设置), enum {value: label}
    param_meta = {
        "symbols": {"label": "自选股", "help": "输入代码后回车添加，如 VOO、sh600519、hk00700"},
        "default_change_pct": {"label": "个股异动阈值", "unit": "%", "help": "涨跌超过这个幅度时提醒"},
        "index_change_pct": {"label": "指数异动阈值", "unit": "%", "help": "涨跌超过这个幅度时提醒"},
        "max_per_day": {"label": "每日推送上限", "unit": "条"},
        "poll_minutes": {"label": "行情轮询间隔", "unit": "分钟", "advanced": True},
    }

    def lacks(self, cfg: dict, store, chat: str, profiles: dict[str, dict]) -> str:
        return "" if _chat_watch_specs(store, chat, chat_plugin_cfg(cfg, chat, self.id, resolved=profiles)) else "还没加自选股，有人说一声就能加"

    def validate_config(self, mcfg: dict, pfx: str) -> None:
        if "symbols" in mcfg:
            schema.check_str_list(mcfg["symbols"], f"{pfx}.symbols")
        for k, lo in (("poll_minutes", 1), ("default_change_pct", 0), ("index_change_pct", 0), ("max_per_day", 0)):
            if k in mcfg:
                schema.check_num(mcfg[k], f"{pfx}.{k}", lo=lo)

    check = staticmethod(check_market)

    def draft_event(self, scheduler, ev: dict, now: float) -> str:
        chat = ev["chat"]
        payload = ev.get("payload") or {}
        instructions = (
            "你是一个关注财经的亲友微信群助手。下面的股票/指数刚出现显著异动。"
            "先联网搜索最新消息查明异动原因，再用 1~2 句简短自然的简体中文（不用 Markdown）告诉大家涨跌情况和主要原因。"
            "如果查不到明确原因就实说暂未见明确催化，别编造。"
        )
        return scheduler.generate(chat, instructions, f"异动数据：{json.dumps(payload, ensure_ascii=False)}",
                                   web_search=True)

    def normalize_watch_item(self, item_key: str, label: str, params: dict) -> tuple[str, str, dict]:
        _, norm = normalize_symbol(item_key)
        if not norm:
            raise ValueError("股票代码无效")
        return norm, label, params

    def test_chat(self, cfg: dict, store, chat: str, profiles: dict[str, dict]) -> dict:
        now = time.time()
        mcfg = chat_plugin_cfg(cfg, chat, "market", resolved=profiles)
        specs = _chat_watch_specs(store, chat, mcfg)
        if not specs:
            raise ValueError("该会话尚未添加任何自选标的（请在下方添加或配置 symbols）")
        quotes = fetch_quotes(sorted({s["symbol"] for s in specs}))
        snap = {}
        matched = []
        for s in specs:
            q = quotes.get(s["symbol"])
            if not q:
                continue
            snap[s["symbol"]] = {**q, "label": s["label"] or q["name"]}
            tday = trade_day_for(s["market"], now)
            matched.extend(evaluate_quote(chat, s, q, mcfg, tday))
        if snap:
            prev_snap = store.get_state(f"market:snapshot:{chat}", {}) or {}
            prev_snap.update(snap)
            store.set_state(f"market:snapshot:{chat}", prev_snap, at=now)
        return {"ok": True, "plugin": self.id, "quotes": snap, "matched_events": matched}


PLUGIN = MarketPlugin()
register_attachable(PLUGIN)
register_pusher(PLUGIN)


# ---- manage_watchlist: the same watch_items as the panel's, changed by whoever asks in the chat ----
WATCH_MAX = 30  # per chat
_RULES = {"change_pct": 100.0, "target_above": None, "target_below": None}  # a watch item's params -> the most it may be

WATCH_SPEC = {
    "type": "function", "name": "manage_watchlist", "strict": True,
    "description": "有人明确要求盯着、不再盯某只股票或指数，或改它的提醒条件时调用。一次改一只。",
    "parameters": {
        "type": "object", "additionalProperties": False,
        "required": ["action", "symbol", "change_pct", "target_above", "target_below"],
        "properties": {
            "action": {"type": "string", "enum": ["set", "remove"], "description": "set 加上，或改已有的提醒条件；remove 不再盯"},
            "symbol": {"type": "string", "description": "代码：A股 sh600519 / sz000001，港股 hk00700，美股 NVDA，指数 sh000001、^GSPC"},
            "change_pct": {"type": ["number", "null"], "description": "涨或跌超过百分之几就提醒，如 5；没说传 null，改回默认传 0"},
            "target_above": {"type": ["number", "null"], "description": "涨到这个价就提醒；没说传 null，取消传 0"},
            "target_below": {"type": ["number", "null"], "description": "跌到这个价就提醒；没说传 null，取消传 0"},
        },
    },
}


def _rule_text(params: dict) -> str:
    return "，".join([f"涨跌 {params['change_pct']:g}%" if params.get("change_pct") else "默认幅度",
                     *([f"涨到 {params['target_above']:g}"] if params.get("target_above") else []),
                     *([f"跌到 {params['target_below']:g}"] if params.get("target_below") else [])])


def change_watchlist(store, chat: str, mcfg: dict, action: str, symbol: str, **rules) -> dict:
    """manage_watchlist's work. A new symbol must have a quote: the model writes codes from memory."""
    _, sym = normalize_symbol(symbol)
    if not sym:
        return {"ok": False, "error": "要给出股票代码"}
    specs = {s["symbol"]: s for s in _chat_watch_specs(store, chat, mcfg)}
    row = next((i for i in store.list_watch_items(chat, watcher="market") if normalize_symbol(i["item_key"])[1] == sym), None)
    if action == "remove":
        if sym not in specs:
            return {"ok": False, "error": f"自选股里没有 {sym}"}
        name = specs[sym]["label"] or sym
        if sym in {normalize_symbol(str(s))[1] for s in mcfg.get("symbols") or []}:
            store.upsert_watch_item(chat, "market", row["item_key"] if row else sym, label=specs[sym]["label"],
                                    params=specs[sym]["params"], enabled=False)
        else:
            store.delete_watch_item(row["id"])
        return {"ok": True, "removed": name, "symbol": sym}
    if action != "set":
        raise ValueError(f"unknown action {action}")
    params = dict(specs[sym]["params"] or {}) if sym in specs else {}
    for k, v in rules.items():
        if v is None:
            continue
        v, most = float(v), _RULES[k]
        if not math.isfinite(v) or v < 0 or (most and v > most):
            return {"ok": False, "error": f"没有改：{k} 不对（{v:g}）"}
        if v:
            params[k] = v
        else:
            params.pop(k, None)
    above, below = params.get("target_above"), params.get("target_below")
    if above and below and above <= below:  # one of them is always true: it would go off at once, every day
        return {"ok": False, "error": f"没有改：涨到 {above:g} 提醒、跌到 {below:g} 提醒，上面的价要比下面的高；不要的那个传 0"}
    label = specs[sym]["label"] if sym in specs else ""
    if sym not in specs and len(specs) >= WATCH_MAX:
        return {"ok": False, "error": f"自选股最多 {WATCH_MAX} 只，要先去掉几只"}
    quote = fetch_quotes([sym]).get(sym)
    if quote is None and sym not in specs:
        return {"ok": False, "error": f"查不到 {sym} 的行情，没有加；核对代码再试"}
    label = label or (quote or {}).get("name") or ""
    store.upsert_watch_item(chat, "market", row["item_key"] if row else sym, label=label, params=params)
    return {"ok": True, "name": label or sym, "symbol": sym, "rule": _rule_text(params),
            **({"price": quote["price"], "today_pct": quote["change_pct"]} if quote else {})}


def _watch_on(ctx: TurnContext) -> bool | None:
    """Where stock alerts are on; elsewhere there is nothing to say (股市异动 is already listed as off)."""
    return (chat_plugin_cfg(ctx.cfg, ctx.chat, "market", resolved=ctx.profiles)["enabled"]
            and ctx.store is not None and not ctx.dry_run) or None


class _WatchlistFeature:
    id = "watchlist"
    order = 62
    abilities = (Ability("watchlist", "加减自选股", "加减这里盯着的股票和指数，改提醒的涨跌幅、目标价", asked=True, on=_watch_on,
                         tools=("manage_watchlist",)),)

    def prepare_turn(self, ctx: TurnContext) -> TurnContribution:
        if not ctx.asked or not _watch_on(ctx):
            return TurnContribution()
        mcfg = chat_plugin_cfg(ctx.cfg, ctx.chat, "market", resolved=ctx.profiles)

        def manage_watchlist(action: str, symbol: str, change_pct=None, target_above=None, target_below=None):
            res = change_watchlist(ctx.store, ctx.chat, mcfg, action, symbol, change_pct=change_pct,
                                   target_above=target_above, target_below=target_below)
            log(f"[{ctx.chat}] watch list, asked in the chat: {action} {symbol} -> {res.get('symbol') or res.get('error')}")
            return res

        specs = _chat_watch_specs(ctx.store, ctx.chat, mcfg)
        rows = [f"- {s['label'] or s['symbol']}（{s['symbol']}）：{_rule_text(s['params'] or {})}" for s in specs]
        return TurnContribution(
            specs=[WATCH_SPEC],
            handlers={"manage_watchlist": reply_steps.label(
                manage_watchlist, lambda a: {"name": f"{'不再盯' if a.get('action') == 'remove' else '盯着'} {reply_steps.short(a.get('symbol'))}"},
                lambda res: res.get("name") or res.get("removed") or res.get("error") or "")},
            guide="有人要你盯着、不再盯某只股票，或改提醒条件，就调用 manage_watchlist，成功了再确认。返回的 name 不是对方说的那只，"
                  "就把它去掉、换个代码重来，别将错就错。没说幅度就用默认："
                  f"个股 {float(mcfg['default_change_pct']):g}%，指数 {float(mcfg['index_change_pct']):g}%。",
            context="【这里盯着的股票】\n" + "\n".join(rows) if rows else "",
        )


register_reply_feature(_WatchlistFeature())
