"""Auto-open incoming ordinary / lucky-draw red packets via agent-wechat (`[red_packet]`).

Off by default (`[red_packet] enabled = false`). When turned on globally in 系统设定 → 提醒与插件, watched 开启
groups and 1:1 chats grab eligible red packets after a human-like randomized delay; each chat may override its
switch (`red_packet = true/false`) or any parameter under `[chat_profiles.<chat>.red_packet]`.

All pre-checks (switch, `when_chat_off`, freshness, quiet hours, cooldown, daily cap, random skip probability,
and any already-known sender / cover keywords) run locally before sleeping so skipped packets make zero CGI
requests to WeChat. After the delay, if cover keywords or excluded senders still need checking against the real
cover, `inspect_red_packet` checks the cover before `open_red_packet` sends `openwxhb` at most once.
"""
import datetime
import math
import os
import random
import re
import threading
import time

from ..core import lunar, schema
from ..core.config import chat_red_packet_cfg, chat_timezone, check_quiet_hours, if_set
from ..core.log import log
from ..core.paths import DATA
from ..infra import runtime
from ..transport import NotReady, Unsupported, kind
from . import Ability, register_ability

SECTION = "red_packet"
LIVE = os.path.join(DATA, "red_packet_live")  # touched on every step change: the /agent chat view's stamp
STATE_PREFIX = "red_packet:chat:"
SEEN_CAP = 100
DISTRIBUTIONS = ("lognormal", "uniform", "normal")
REPLY_MODES = ("off", "llm")
# agent-wechat's RedPacketOpenResult.refusal: why WeChat would not let this account open it
REFUSALS = {"real_name_required": "机器人账号未实名认证", "phone_required": "机器人账号未绑定手机号",
            "intercepted": "被微信风控拦截"}
_RESULT_KEYS = ("outcome", "refusal", "serviceCode", "retcode", "errorMessage", "systemMessage", "redPacketStatus")

DEFAULTS = {
    "enabled": False,
    "when_chat_off": False,
    "min_delay_seconds": 1.5,
    "max_delay_seconds": 6.0,
    "distribution": "lognormal",
    "probability": 100,
    "quiet_hours": ["01:00", "07:00"],
    "skip_words": ["专属", "勿抢", "别抢", "测试", "挂"],
    "cooldown_seconds": 0,
    "max_per_day": 0,
    "max_age_seconds": 120,
    "skip_senders": [],
    "reply_after": "off",
}

_BODY_PREFIX = re.compile(r"^\s*(?:\[Red packet\]|\[红包\]|\[微信红包\])\s*:?\s*", re.I)
_MEMBER_PAREN = re.compile(r"^(.+?)（(.+)）$")


def touch_live() -> None:
    """Move LIVE's mtime so an open /agent chat view redraws the packet's steps."""
    try:
        with open(LIVE, "a"):
            os.utime(LIVE)
    except OSError:
        pass


def clean_wishing(text: str | None) -> str:
    """Cover greeting without the daemon's `[Red packet]` summary prefix."""
    return " ".join(_BODY_PREFIX.sub("", str(text or "")).split())


def format_red_packet_text(ev: dict) -> str:
    """How an incoming red packet reads in history, memory and chat previews."""
    rp = ev.get("red_packet") if isinstance(ev.get("red_packet"), dict) else {}
    w = clean_wishing(rp.get("wishing") or ev.get("title") or ev.get("text"))
    return f"[红包] {w}" if w else "[红包]"


def chat_active(cfg: dict, chat: str, *, is_chat_on: bool, transport_kind: str = "agent-wechat",
                resolved=None) -> bool:
    """True when `chat` effectively has red-packet grabbing active under `cfg` and `is_chat_on`."""
    if transport_kind != "agent-wechat":
        return False
    rcfg = chat_red_packet_cfg(cfg, chat, resolved=resolved)
    return bool(rcfg.get("enabled")) and (bool(is_chat_on) or bool(rcfg.get("when_chat_off")))


def _lognormal_pdf(u: float) -> float:
    """Right-skewed human reaction density on u in (0, 1], peaking around ~28% of the window."""
    x = max(1e-3, u * 2.6)
    mu, sigma = -0.35, 0.55
    ln = math.log(x)
    return (1.0 / (x * sigma)) * math.exp(-((ln - mu) ** 2) / (2.0 * sigma * sigma))


def sample_delay(min_s: float, max_s: float, distribution: str = "lognormal", *, rng=random) -> float:
    """Sample one wait duration in `[min_s, max_s]` following `distribution`."""
    lo = max(0.0, float(min_s))
    hi = max(lo, float(max_s))
    if hi <= lo:
        return lo
    if distribution == "uniform":
        u = rng.random()
    elif distribution == "normal":
        u = min(1.0, max(0.0, rng.gauss(0.5, 0.18)))
    else:  # "lognormal"
        u = 0.35
        for _ in range(48):
            cand = rng.random()
            if rng.random() * 2.4 <= _lognormal_pdf(cand):
                u = cand
                break
    return lo + u * (hi - lo)


def in_quiet_hours(now_ts: float, tz, quiet_hours) -> bool:
    """True when `now_ts` falls inside `[start, end)` in `tz`; unset or `['00:00', '00:00']` = never."""
    if not isinstance(quiet_hours, (list, tuple)) or len(quiet_hours) != 2 or not all(quiet_hours):
        return False
    return lunar.in_quiet_hours(now_ts, tz, (str(quiet_hours[0]), str(quiet_hours[1])))


def matched_skip_word(wishing: str, skip_words) -> str:
    """First keyword from `skip_words` appearing in `wishing` (case-insensitive), or ''."""
    if not wishing or not skip_words:
        return ""
    low = wishing.casefold()
    for w in skip_words:
        kw = str(w or "").strip()
        if kw and kw.casefold() in low:
            return kw
    return ""


def _sender_tokens(*names: str | None) -> set[str]:
    """Normalized identities for a sender, splitting `原名（群昵称）` into both parts as well."""
    out: set[str] = set()
    for raw in names:
        s = str(raw or "").strip()
        if not s:
            continue
        out.add(s.casefold())
        if m := _MEMBER_PAREN.match(s):
            out.add(m.group(1).strip().casefold())
            out.add(m.group(2).strip().casefold())
    return {x for x in out if x}


def matched_skip_sender(sender_names: tuple[str | None, ...], skip_senders) -> str:
    """First entry in `skip_senders` matching any known ID / remark / nickname of the sender, or ''."""
    if not skip_senders:
        return ""
    tokens = _sender_tokens(*sender_names)
    if not tokens:
        return ""
    for raw in skip_senders:
        entry = str(raw or "").strip()
        if entry and entry.casefold() in tokens:
            return entry
    return ""


class RedPacketManager:
    """Schedules and opens incoming red packets asynchronously without blocking per-chat STT / LLM workers."""

    def __init__(self, get_cfg, get_profiles, store, transport, *, dry_run: bool = False,
                 on_claimed=None, on_result=None, make_steps=None, rng=random, sleep_fn=None, clock=time.time):
        self._get_cfg = get_cfg
        self._get_profiles = get_profiles
        self.store = store
        self.transport = transport
        self.dry_run = dry_run
        self._on_claimed = on_claimed or (lambda ev, **kw: None)
        self._on_result = on_result or (lambda ev, result: None)  # how it ended, for the chat view's card
        self._make_steps = make_steps or (lambda ev: runtime.NO_STEPS)
        self._rng = rng
        self._clock = clock
        self._sleep = sleep_fn or time.sleep
        self._lock = threading.Lock()
        self._inflight: set[tuple[str, str]] = set()  # scheduled, not yet ended: each holds a daily-cap slot
        self._sem = threading.BoundedSemaphore(8)

    def _state_key(self, chat: str) -> str:
        return f"{STATE_PREFIX}{chat}"

    def _load_chat_state(self, chat: str) -> dict:
        raw = self.store.get_state(self._state_key(chat))
        if not isinstance(raw, dict):
            return {"day": "", "count": 0, "last_at": 0.0, "seen": []}
        return {
            "day": str(raw.get("day") or ""),
            "count": int(raw.get("count") or 0),
            "last_at": float(raw.get("last_at") or 0.0),
            "seen": [str(x) for x in (raw.get("seen") or []) if x][-SEEN_CAP:],
        }

    def _save_chat_state(self, chat: str, st: dict) -> None:
        st["seen"] = st["seen"][-SEEN_CAP:]
        try:
            self.store.set_state(self._state_key(chat), st)
        except Exception as e:
            log(f"[{chat}] red-packet state not saved: {type(e).__name__}: {e}")

    @staticmethod
    def _remember(st: dict, mid: str) -> None:
        if mid and mid not in st["seen"]:
            st["seen"].append(mid)
            if len(st["seen"]) > SEEN_CAP:
                del st["seen"][:-SEEN_CAP]

    def consider(self, ev: dict, *, is_chat_on, stopped=lambda: False) -> bool:
        """Evaluate one incoming event; spawns a delayed open worker and returns True if scheduled. An event the
        grabber takes over (scheduled, or left alone by one of this chat's rules) gets `_rp_handled`: the chat
        worker records it but never answers it."""
        if self.dry_run or ev.get("is_self"):
            return False
        if not getattr(self.transport, "can_open_red_packets", False):
            return False
        rp = ev.get("red_packet")
        if not isinstance(rp, dict):
            return False
        chat = str(ev.get("chat") or "").strip()
        mid = str(rp.get("message_id") or ev.get("message_id") or "").strip()
        if not chat or not mid:
            return False
        if rp.get("scene") not in ("", None, "ordinary") or rp.get("status") in ("opened", "all_opened"):
            return False

        cfg, profiles = self._get_cfg(), self._get_profiles()
        on_now = is_chat_on() if callable(is_chat_on) else bool(is_chat_on)
        rcfg = chat_red_packet_cfg(cfg, chat, resolved=profiles)
        if not rcfg.get("enabled") or (not on_now and not rcfg.get("when_chat_off")):
            return False

        now = self._clock()
        msg_time = float(ev.get("time") or now)
        if now - msg_time > float(rcfg.get("max_age_seconds", 120)):
            return False
        if stopped():
            return False

        tz = chat_timezone(cfg, chat, resolved=profiles)
        known_wishing = clean_wishing(rp.get("wishing"))
        why = ""
        if in_quiet_hours(now, tz, rcfg.get("quiet_hours")):
            why = "夜间休眠"
        elif hit_sender := matched_skip_sender((ev.get("sender"), ev.get("sender_name")), rcfg.get("skip_senders")):
            why = f"跳过发送人「{hit_sender}」"
        elif hit_word := matched_skip_word(known_wishing, rcfg.get("skip_words")):
            why = f"跳过关键词「{hit_word}」"
        if why:
            return self._skip_now(ev, chat, mid, why, known_wishing)

        today = datetime.datetime.fromtimestamp(now, tz).strftime("%Y-%m-%d")
        max_per_day = int(rcfg.get("max_per_day") or 0)
        cooldown = float(rcfg.get("cooldown_seconds") or 0.0)
        prob = float(rcfg.get("probability", 100))

        with self._lock:
            st = self._load_chat_state(chat)
            if (chat, mid) in self._inflight or mid in st["seen"]:
                ev["_rp_handled"] = True  # the same packet again: already taken care of, still no reply
                return False
            day_count = st["count"] if st["day"] == today else 0
            waiting = sum(1 for c, _ in self._inflight if c == chat)  # scheduled but not opened yet
            if max_per_day > 0 and day_count + waiting >= max_per_day:
                why = "已达今日上限"
            elif cooldown > 0 and st["last_at"] > 0 and 0 <= now - st["last_at"] < cooldown:
                why = "冷却中"
            elif prob < 100.0 and self._rng.random() * 100.0 >= prob:
                self._remember(st, mid)
                self._save_chat_state(chat, st)
                why = "随机放过"
            else:
                delay = sample_delay(rcfg.get("min_delay_seconds", 1.5), rcfg.get("max_delay_seconds", 6.0),
                                     str(rcfg.get("distribution") or "lognormal"), rng=self._rng)
                if cooldown > 0:
                    st["last_at"] = now
                    self._save_chat_state(chat, st)
                self._inflight.add((chat, mid))
                ev["_rp_handled"] = True
        if why:
            return self._skip_now(ev, chat, mid, why, known_wishing)

        threading.Thread(
            target=self._worker,
            args=(ev, chat, mid, delay, known_wishing, is_chat_on, stopped),
            name=f"red-packet-{mid[:16]}",
            daemon=True,
        ).start()
        return True

    def _skip_now(self, ev: dict, chat: str, mid: str, why: str, wishing: str) -> bool:
        """Left alone before any wait (a rule of this chat's [red_packet]): the card says why, and the packet still
        gets no ordinary reply, as one being grabbed does not."""
        log(f"[{chat}] red packet {mid}: skipped ({why})")
        ev["_rp_handled"] = True
        self._on_result(ev, {"state": "skipped", "why": why, **({"wishing": wishing} if wishing else {})})
        return False

    def _mark_seen_only(self, chat: str, mid: str) -> None:
        with self._lock:
            st = self._load_chat_state(chat)
            self._remember(st, mid)
            self._save_chat_state(chat, st)

    def _record_claim(self, chat: str, mid: str, today: str, now: float) -> None:
        with self._lock:
            st = self._load_chat_state(chat)
            st["count"] = (st["count"] if st["day"] == today else 0) + 1
            st["day"] = today
            st["last_at"] = now
            self._remember(st, mid)
            self._save_chat_state(chat, st)

    def _within_daily_cap(self, chat: str, today: str, max_per_day: int) -> bool:
        if max_per_day <= 0:
            return True
        with self._lock:
            st = self._load_chat_state(chat)
            return (st["count"] if st["day"] == today else 0) < max_per_day

    def _worker(self, ev: dict, chat: str, mid: str, delay: float, known_wishing: str, is_chat_on, stopped) -> None:
        try:
            cover = {"wishing": known_wishing}  # the cover's wishing, as inspect / open find it
            with self._sem:
                result = self._open_after_delay(ev, chat, mid, delay, cover, is_chat_on, stopped)
            if cover["wishing"]:
                result = {**result, "wishing": cover["wishing"]}
            self._on_result(ev, result)
        except Exception as e:
            log(f"[{chat}] red packet {mid} worker failed: {type(e).__name__}: {e}")
        finally:
            with self._lock:
                self._inflight.discard((chat, mid))

    def _open_after_delay(self, ev: dict, chat: str, mid: str, delay: float, cover: dict,
                          is_chat_on, stopped) -> dict:
        """Wait, check again, open. How it ended: {"state": claimed | gone | skipped | failed, "yuan"?, "why"?}
        (gone: nothing left to take, as WeChat greys the packet out; skipped: left alone on purpose)."""
        steps = self._make_steps(ev)
        if delay > 0:
            steps.start("等待拆红包")
            steps.note(f"延迟 {delay:.1f}s")
            self._sleep(delay)

        if stopped():
            steps.skip("已暂停", name="拆红包")
            steps.finish()
            return {"state": "skipped", "why": "已暂停"}

        cfg, profiles = self._get_cfg(), self._get_profiles()
        on_now = is_chat_on() if callable(is_chat_on) else bool(is_chat_on)
        rcfg = chat_red_packet_cfg(cfg, chat, resolved=profiles)
        if not rcfg.get("enabled") or (not on_now and not rcfg.get("when_chat_off")):
            steps.skip("已关闭抢红包", name="拆红包")
            steps.finish()
            return {"state": "skipped", "why": "已关闭抢红包"}

        now = self._clock()
        tz = chat_timezone(cfg, chat, resolved=profiles)
        today = datetime.datetime.fromtimestamp(now, tz).strftime("%Y-%m-%d")
        if not self._within_daily_cap(chat, today, int(rcfg.get("max_per_day") or 0)):
            steps.skip("已达今日上限", name="拆红包")
            steps.finish()
            return {"state": "skipped", "why": "已达今日上限"}

        steps.start("拆红包")
        skip_words = rcfg.get("skip_words") or []
        skip_senders = rcfg.get("skip_senders") or []
        wishing = cover["wishing"]

        try:
            # Inspect the cover first only when cover-only fields (wishing / sender) are needed by filters.
            if (skip_words and not wishing) or skip_senders:
                view = self.transport.inspect_red_packet(mid)
                wishing = cover["wishing"] = clean_wishing(view.get("wishing")) or wishing
                if view.get("isSender"):
                    self._mark_seen_only(chat, mid)
                    steps.skip("自己发的红包")
                    steps.finish()
                    return {"state": "skipped", "why": "自己发的红包"}
                if hit_s := matched_skip_sender(
                    (ev.get("sender"), ev.get("sender_name"), view.get("senderUsername"), view.get("senderName")),
                    skip_senders,
                ):
                    self._mark_seen_only(chat, mid)
                    steps.skip(f"跳过发送人「{hit_s}」")
                    steps.finish()
                    log(f"[{chat}] red packet {mid}: cover sender {hit_s!r} excluded")
                    return {"state": "skipped", "why": f"跳过发送人「{hit_s}」"}
                if hit_w := matched_skip_word(wishing, skip_words):
                    self._mark_seen_only(chat, mid)
                    steps.skip(f"跳过关键词「{hit_w}」")
                    steps.finish()
                    log(f"[{chat}] red packet {mid}: cover wishing {wishing!r} matched skip_words ({hit_w!r})")
                    return {"state": "skipped", "why": f"跳过关键词「{hit_w}」"}
                if view.get("canOpen") is False:
                    self._mark_seen_only(chat, mid)
                    v_status = view.get("redPacketStatus") or ""
                    why = ("手慢了，已派完" if v_status == "all_opened"
                           else "已领过" if v_status == "opened"
                           else str(view.get("statusMessage") or "不可领取"))
                    steps.skip(why)
                    steps.finish()
                    log(f"[{chat}] red packet {mid}: not openable ({why})")
                    return {"state": "gone", "why": why}

            res = self.transport.open_red_packet(mid)
        except (NotReady, Unsupported) as e:
            steps.fail(str(e)[:80])
            steps.finish(failed=True)
            log(f"[{chat}] red packet {mid} not opened: {e}")
            return {"state": "failed", "why": str(e)[:80]}
        except Exception as e:
            self._mark_seen_only(chat, mid)
            steps.fail(f"{type(e).__name__}: {e}"[:80])
            steps.finish(failed=True)
            log(f"[{chat}] red packet {mid} open failed: {type(e).__name__}: {e}")
            return {"state": "failed", "why": f"{type(e).__name__}: {e}"[:80]}

        outcome = str(res.get("outcome") or "")
        status = str(res.get("redPacketStatus") or "")
        detail = res.get("detail") if isinstance(res.get("detail"), dict) else {}
        cents = int(detail.get("amountCents") or res.get("amountCents") or 0)
        wishing = cover["wishing"] = clean_wishing(res.get("wishing")) or wishing

        if outcome == "done" or (not outcome and cents > 0):
            self._record_claim(chat, mid, today, self._clock())
            yuan = f"{cents / 100:.2f}" if cents > 0 else ""
            steps.note(f"抢到 ¥{yuan}" if yuan else "已拆开")
            steps.finish()
            log(f"[{chat}] red packet {mid}: claimed" + (f" ¥{yuan}" if yuan else "")
                + (f" ({wishing!r})" if wishing else ""))
            self._on_claimed(ev, cents=cents, yuan=yuan, wishing=wishing,
                             reply_after=str(rcfg.get("reply_after") or "off"))
            return {"state": "claimed", **({"yuan": yuan} if yuan else {})}

        if outcome == "unknown":  # openwxhb may have gone out: it uses up a slot of the day, and is never retried
            self._record_claim(chat, mid, today, self._clock())
        else:
            self._mark_seen_only(chat, mid)
        if outcome == "settled" or status in ("all_opened", "opened"):
            why = ("手慢了，已派完" if status == "all_opened"
                   else "已领过" if status == "opened"
                   else str(res.get("statusMessage") or "已结束"))
            steps.skip(why)
            steps.finish()
            log(f"[{chat}] red packet {mid}: {why}")
            return {"state": "gone", "why": why}

        # never the cover's statusMessage here: on an unopened 拼手气 packet it is only its label ("Red Packet with
        # random amount"), not why the open failed
        refusal = str(res.get("refusal") or "")
        why = REFUSALS.get(refusal) or str(res.get("errorMessage") or res.get("systemMessage") or refusal
                                           or outcome or "未知结果")
        steps.fail(why[:80])
        steps.finish(failed=True)
        raw = {k: res[k] for k in _RESULT_KEYS if res.get(k) not in (None, "")}
        log(f"[{chat}] red packet {mid} open ended as {outcome or 'unknown'}: {why} {raw}")
        return {"state": "failed", "why": why[:80]}


# ---- schema registration ----------------------------------------------------
def _check_distribution(val, label: str) -> None:
    if val not in DISTRIBUTIONS:
        raise ValueError(f"{label} 必须是 {' / '.join(repr(x) for x in DISTRIBUTIONS)}")


def _check_reply_after(val, label: str) -> None:
    if val not in REPLY_MODES:
        raise ValueError(f"{label} 必须是 {' / '.join(repr(x) for x in REPLY_MODES)}")


def thank_prompt(tk: dict, group: bool) -> str:
    """Extra instruction for the optional brief thank-you reply after claiming a red packet."""
    who = tk.get("sender_name") or "对方"
    wish = f"（封面写着：{tk['wishing']}）" if tk.get("wishing") else ""
    return (
        f"你刚刚在{'群里' if group else '聊天中'}抢到了 {who} 发的红包，领到 {tk['yuan']} 元{wish}。"
        "顺口简短自然地道个谢或接句吉利话（几个字到一句话就行，也可配个契合的表情包或直接只发表情包），别像客服播报金额。"
    )


def _check_delay_bounds(min_s, max_s, label: str) -> None:
    if float(min_s) > float(max_s):
        raise ValueError(f"{label}: 最短延迟（{min_s}s）不能大于最长延迟（{max_s}s）")


def _check_table(tbl: dict, label: str) -> None:
    if "min_delay_seconds" in tbl and "max_delay_seconds" in tbl:
        _check_delay_bounds(tbl["min_delay_seconds"], tbl["max_delay_seconds"], label)


def _check_merged(cfg: dict) -> None:
    g = {**DEFAULTS, **((cfg.get(SECTION) if isinstance(cfg.get(SECTION), dict) else None) or {})}
    _check_delay_bounds(g["min_delay_seconds"], g["max_delay_seconds"], SECTION)
    for cid, prof in (cfg.get("chat_profiles") or {}).items():
        if isinstance(prof, dict) and isinstance(prof.get(SECTION), dict):
            rcfg = chat_red_packet_cfg(cfg, cid)
            _check_delay_bounds(rcfg["min_delay_seconds"], rcfg["max_delay_seconds"],
                                f"chat_profiles.{cid}.{SECTION}")


F = schema.Field
schema.register(schema.Section(
    SECTION,
    (
        F("enabled", "bool"),
        F("when_chat_off", "bool"),
        F("min_delay_seconds", "num", lo=0, hi=300),
        F("max_delay_seconds", "num", lo=0, hi=600),
        F("distribution", check=_check_distribution),
        F("probability", "num", lo=0, hi=100),
        F("quiet_hours", check=if_set(check_quiet_hours)),
        F("skip_words", "strlist"),
        F("cooldown_seconds", "num", lo=0, hi=86400),
        F("max_per_day", "num", lo=0, hi=10000),
        F("max_age_seconds", "num", lo=5, hi=86400),
        F("skip_senders", "strlist"),
        F("reply_after", check=_check_reply_after),
    ),
    defaults=DEFAULTS,
    check=_check_table,
    per_chat=SECTION,
    per_chat_bool=True,
    per_chat_switch="enabled",
))
schema.register_check(_check_merged)
del F


register_ability(Ability(
    SECTION, "抢红包", "看到红包自动抢（只能收，不能发红包、转账）", auto=True,
    on=lambda ctx: chat_active(ctx.cfg, ctx.chat, is_chat_on=True, transport_kind=kind(ctx.cfg), resolved=ctx.profiles)
    if kind(ctx.cfg) == "agent-wechat" else None))
