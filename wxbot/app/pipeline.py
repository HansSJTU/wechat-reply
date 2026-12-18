"""Per-chat reply pipeline: queue -> understand -> debounce -> LLM -> send.

One worker thread per chat keeps that chat in order without blocking the others. Everything is
driven by incoming messages; the only waits are the debounce window and bounded API calls.

Each watched chat is switched on or off (persisted in data/bot.db): in a 1:1 chat by sending 开启 / 关闭,
in a group by "@<me> 开启" / "@<me> 关闭". Before the first switch, chats listed under `chats` / `mention`
start on and `listen` ones off.
  on   voices are transcribed ([stt] provider: built-in gpt-transcribe or an external HTTP STT service);
       results go to data/voice_stt.jsonl and into the conversation. 1:1 chats are answered every time.
       Groups: an @ of this account (or a quoted reply to it) is always answered; with [group] auto the bot
       may also speak up unasked, but sparingly (see _judge).
  off  nothing leaves the machine: no cloud STT, no LLM, no reply; messages are only recorded. With
       [stt] offline, the local STT service listens for a spoken 开启.
"""
import contextlib
import datetime
import json
import os
import queue
import re
import threading
import time

import ai
from ai import usage

from .. import features
from ..core.config import (chat_emoji_cfg, chat_group_cfg, chat_llm_cfg, chat_members, chat_models_cfg, chat_stt_terms,
                           chat_summary_cfg, chat_timezone, resolve_chat_profiles, switch_words)
from ..core.log import log
from ..core.notify import notice
from ..core.paths import DATA, ROOT
from ..features import deep_analysis, emoji, files, links, red_packet, svg
from ..infra import llm, net, reply_steps, runtime, webrender
from ..media import emoticons, stt, videos
from ..media import svg as svg_media
from ..readers import channels
from ..transport import NotReady, Unsupported
from . import prompts
from .understand import card_url, command, format_file, media_quote_note, spot_offline, understand, voice_waiting

# what the reply model is told about why it is speaking up unasked (the Decisions API gives no reason text)
AUTO_HINT = {"bot": "有人没 @ 你但在跟你说话，回应他。",
             "question": "新消息里有个对大家提的问题，还没人回答：能答准就答；答不全就说你知道的、给个看法，"
                         "或者接住提问人的情绪。",
             "share": "有人在分享生活、照片，还没人接话：接一句具体的——说出照片里的东西、接个梗，或问一句相关的；别泛泛夸“真好看”。",
             "chat": "群里在聊生活日常、吐槽、开玩笑或发表情包斗图，顺嘴插一句自然接地气的话（搭个话、接个梗、共情一句，或配个合适的表情包）；别说教、别客套。",
             "topic": "群里在聊{topics}这类话题，插一句有料的：最新的数字、来龙去脉，或者有依据的看法，"
                      "拿不准的先联网查准；别附和、别说教。",
             "other": ""}
DECISIONS = os.path.join(DATA, "group_decisions.jsonl")  # every unprompted-turn verdict, for tuning
_DECISIONS_LOCK = threading.Lock()
TYPING_REFRESH_SECONDS = 5.0  # WeChat drops 正在输入… on its own after a while
FOLLOW_UP_SECONDS = 120  # a group message this soon after the bot's reply to its sender is a follow-up: no wait


def _refs(ev) -> dict:
    """What a later turn may need of a message beyond its text: the server ID of the message it quotes (to reach it
    past the reply's window), and the handle of a 视频号 or chat video (for deep analysis to fetch it again)."""
    out = {}
    if (ref := (ev.get("quote") or {}).get("ref")):
        out["quote_ref"] = str(ref)
    for kind in ("finder", "video"):
        h = ev.get(kind)
        if not (isinstance(h, dict) and h.get("message_id")):
            continue
        if kind == "finder" and h.get("media_type", 4) != 4:
            continue  # a 视频号 post of pictures or a live: nothing to download and transcribe
        out["media"] = {"kind": kind, **{k: v for k, v in h.items() if isinstance(v, (str, int, float, bool))}}
    return out


# a message that explicitly asks the bot to think harder ("深度思考一下再改"): its reply runs at [reply] think_effort
_THINK_VERBS = (
    r"想|思考|分析|推(?:理|导|算|敲)|算|查|检查|核对|研究|琢磨|考虑|考量|对比|比较|复盘|审(?:查|核|视|题)"
    r"|画|重新?画|改|写|答|回答|规划|看(?:看|一下|清)"
)
THINK_RE = re.compile(
    rf"深度(?:思考|推理)|深入(?:思考|推理|分析|研究)|深思|深挖"
    rf"|(?:认真|仔细)[地的]?(?:{_THINK_VERBS}|做)"
    rf"|好好[地的]?(?:{_THINK_VERBS})"
    rf"|重新(?:想|思考|分析|推(?:理|导|算|敲)|算|核对|检查|审(?:查|核|视|题)|规划|整理|梳理)|重(?:想|算)"
    rf"|多(?:想想|思考)|细细?想|慢慢想|想(?:清楚|明白|透)|三思"
    rf"|动动?脑(?:子|筋)|开动脑筋|别(?:敷衍|糊弄)|严谨(?:一点|点|些)"
    rf"|\b(?:think\s+(?:harder|deeply|carefully|thoroughly|(?:it\s+)?through|step\s+by\s+step)"
    rf"|deep(?:ly)?\s+think(?:ing)?|ultra\s*think|reason\s+(?:carefully|deeply|harder|through))\b",
    re.I,
)
THINK_TIMEOUT = 240  # seconds: a high-effort answer with tools takes far longer than a chat line


_EFFORT_RANK = {"": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5}


def _asks_to_think(live) -> bool:
    """Whether one of this batch's messages (its own words, not what it quotes) asks for deep thinking."""
    return any(THINK_RE.search((ev.get("_text") if ev.get("type") == "voice" else ev.get("text")) or "")
               for ev in live if not ev.get("is_self"))


def _thinking_cfg(lcfg: dict, effort: str) -> dict:
    """`lcfg` with the reply role's reasoning effort raised to at least `effort` (switching `thinking` back on if
    it was explicitly off, otherwise `ai.registry.effort_dropped` drops the effort) and room for the longer answer."""
    models = {**(lcfg.get("models") or {})}
    role = {**(models.get("reply") or {})}
    try:
        cur = ai.resolve(lcfg, "reply")
        cur_effort, cur_thinking = str(cur.params.get("effort") or ""), cur.params.get("thinking")
    except ValueError:
        cur_effort, cur_thinking = str(role.get("effort") or ""), role.get("thinking")
    if _EFFORT_RANK.get(effort, 0) > _EFFORT_RANK.get(cur_effort, 0):
        role["effort"] = effort
    if cur_thinking is False:
        role["thinking"] = True
    role["timeout_seconds"] = max(float(role.get("timeout_seconds") or 0), float(lcfg.get("timeout_seconds") or 0),
                                  THINK_TIMEOUT)
    models["reply"] = role
    return {**lcfg, "models": models}


def _server_id(d: dict) -> dict:
    """WeChat's ID of a message, kept with it: a photo or sticker sent as a reply names what it answers by this."""
    return {"server_id": str(d["server_id"])} if d.get("server_id") else {}


class Pipeline:
    def __init__(self, cfg, store, transport, dry_run=False, memory=None, profiles=None):
        self.cfg, self.store, self.transport, self.dry_run = cfg, store, transport, dry_run
        self.memory = memory  # MemoryManager; main.py sets it and `profiles` once the contacts are read
        self.profiles = profiles if profiles is not None else resolve_chat_profiles(cfg)
        self.summarized = {}  # chat -> time of the last summary made (also covers dry runs and held sends)
        self.workers = {}
        self.pending = {}  # chat -> (created, text, meta): replies held until a send context exists
        self.lock = threading.Lock()
        self.activation_seed_at = 0.0  # when the first manual send after an attach (the seed) was captured
        self.red_packets = red_packet.RedPacketManager(
            lambda: self.cfg,
            lambda: self.profiles,
            self.store,
            self.transport,
            dry_run=self.dry_run,
            on_claimed=self._on_red_packet_claimed,
            on_result=lambda ev, result: self._red_packet_save(ev, red_packet=result),
            make_steps=lambda ev: runtime.Steps(lambda progress: self._red_packet_save(ev, progress=progress)),
        )

    @property
    def r(self):
        return self.cfg.get("reply") or {}

    def reload_config(self, cfg, profiles):
        with self.lock:
            self.cfg = cfg
            self.profiles = profiles

    # ---- inputs ------------------------------------------------------------
    def on_message(self, ev):
        """From the source worker thread, for every message in a watched chat."""
        with self.lock:
            w = self.workers.get(ev["chat"])
            if w is None:
                w = self.workers[ev["chat"]] = queue.Queue()
                threading.Thread(target=self._chat_loop, args=(ev["chat"], w), name=f"chat-{ev['chat']}",
                                 daemon=True).start()
        if ev.get("type") == "voice" and self._on(ev["chat"], ev):
            voice_waiting(ev)  # until understand() takes it up, the chat view shows it waiting its turn
        if not ev.get("is_self") and (ev.get("red_packet") or ev.get("app_type") == 2001):
            ev.setdefault("red_packet", {"message_id": ev.get("message_id") or ev.get("local_id"),
                                         "wishing": ev.get("title") or ""})
            self.red_packets.consider(
                ev,
                is_chat_on=lambda c=ev["chat"], r=ev.get("reply"): self.store.is_on(c, r),
                stopped=self._stopped,
            )
        w.put(ev)

    def on_ready(self, first, at):
        """The transport can send now (local: a send context was captured from a manual send; `first`: the
        activation send after WeChat started, which is kept out of the history). Sends what was held."""
        if first:
            self.activation_seed_at = at
        threading.Thread(target=self._flush_pending, name="flush", daemon=True).start()

    def _on(self, chat, ev):
        return self.store.is_on(chat, ev.get("reply"))

    def _stopped(self):
        """`touch data/STOP` pauses every reply."""
        return os.path.exists(os.path.join(ROOT, self.r.get("stop_file", "data/STOP")))

    def _fresh(self, ev):
        """Recent enough to act on: not backlog from before a restart."""
        return time.time() - ev["time"] <= float(self.r.get("max_age_seconds", 600))

    def _memorize(self, chat, row_id, at, role, text, is_on):
        """Index into long-term memory; never let an add-on error kill the per-chat worker."""
        if not self.memory or self.dry_run:
            return
        try:
            self.memory.on_message(chat, row_id, at, role, text, is_on=is_on)
        except Exception as e:
            log(f"[{chat}] memory index failed (msg {row_id}): {type(e).__name__}: {e}")

    def _describe_links(self, chat, row_id, text, ev):
        """Links in a 开启 message: read them in the background and append each article's 简介 to the
        message in bot.db (history and memory), so later replies and memory know what it said.
        Returns a completion Event for media-capable links (小红书, 抖音, 哔哩哔哩, 微博, 知乎, 今日头条, 腾讯新闻;
        not t.cn short links) so _respond waits briefly for subtitle / video / image summaries (matching 视频号)."""
        c_url = card_url(ev)
        urls = ([c_url] if net.readable(c_url) else []) if c_url else links.find_urls(text)
        if not urls:
            return None
        lcfg = chat_llm_cfg(self.cfg, chat, resolved=self.profiles)
        fresh = self._fresh(ev)
        done = links.describe(
            urls, lcfg, chat_models_cfg(self.cfg, chat, resolved=self.profiles),
            lambda url, s, video_path=None: self.store.append_text(
                row_id,
                f"\n简介：{s}" if len(urls) == 1 else f"\n简介（{url[:40]}…）：{s}",
                video_path=video_path,
            ),
            chat=chat, local_id=ev.get("local_id"), allow_video=not self.dry_run and fresh,
            steps=self._steps(row_id),
            article=(lambda: self.transport.read_article(ev["message_id"])) if c_url and ev.get("message_id") else None,
        )
        return done if fresh else None

    def _steps(self, row_id):
        """The steps of a message's background reading (runtime.Steps), kept in its meta as `progress` for the
        /agent chat view's chain."""
        def save(progress):
            try:
                self.store.append_text(row_id, "", progress=progress)
            except Exception as e:  # bookkeeping must not break the reading
                log(f"progress of msg {row_id} not saved: {type(e).__name__}: {e}")
        return runtime.Steps(save)

    def _describe_channel(self, chat, row_id, ev):
        """Channels (视频号) short video in a 开启 message: download, decrypt, and summarize in the
        background, then append 简介 to bot.db (history and memory). Returns a completion Event, or None."""
        finder = ev.get("finder")
        if not finder or self.dry_run or not self._fresh(ev):
            return None
        return channels.describe(
            self.transport.finder_downloader(finder), chat, ev.get("local_id"), finder, chat_models_cfg(self.cfg, chat, resolved=self.profiles),
            lambda s, path: self.store.append_text(row_id, f"\n简介：{s}", video_path=path),
            steps=self._steps(row_id),
        )

    def _describe_video(self, chat, row_id, ev, prefix: str = ""):
        """User-sent chat video (base == 43) in a 开启 message: download via WeChat-debug (or read local
        copy), summarize with the [video] model in the background, and append 简介 to bot.db."""
        video = ev.get("video")
        if not video or self.dry_run or not self._fresh(ev):
            return None
        had_dur = bool(int(video.get("duration") or 0))

        def on_done(s, path):
            ev["_video_ok"] = True
            dur = int(video.get("duration") or 0)
            if not had_dur and dur > 0:
                head = f"[视频（{dur}秒）]"
                ev["_text"] = head
                self.store.replace_text(row_id, prefix + f"{head}{media_quote_note(ev)}\n简介：{s}", video_path=path)
            else:
                self.store.append_text(row_id, f"\n简介：{s}", video_path=path)

        return videos.describe_video(self.transport.video_downloader(video), chat, ev.get("local_id"), video,
                                     chat_models_cfg(self.cfg, chat, resolved=self.profiles), on_done,
                                     steps=self._steps(row_id))

    def _describe_emoji(self, chat, row_id, ev, prefix: str = ""):
        """WeChat sticker (base == 47) in a 开启 message: download, vision-tag (cached by MD5),
        update bot.db + memory text with the recognized description, and catalog it for sending."""
        if ev.get("type") != "emoji" or not self._fresh(ev):
            return None
        ecfg = chat_emoji_cfg(self.cfg, chat, resolved=self.profiles)
        if not self.transport.can_send_stickers:  # transports without sticker sending don't catalog received stickers
            ecfg = {**ecfg, "collect_received": False}
        lcfg = chat_llm_cfg(self.cfg, chat, resolved=self.profiles)

        def on_done(st):
            ev["_text"] = disp = emoticons.display_text(st)
            ev["_emoji_ok"] = ecfg["auto_judge"] and disp != "[表情]"
            self.store.replace_text(row_id, prefix + disp + media_quote_note(ev), emoji_md5=st["md5"], emoji_path=st["media_path"] or None)

        return emoticons.describe_incoming(ev, self.store, lcfg, {**self.cfg, "emoji": ecfg}, on_done)

    def _describe_file(self, chat, row_id, ev, prefix: str = ""):
        """File attachment (base == 49, app_type == 6) in a 开启 message: locate WeChat's local copy,
        extract text, write a short 简介, and update bot.db + memory text with page/sheet counts and 简介."""
        finfo = ev.get("file")
        if not isinstance(finfo, dict) or not (finfo.get("name") or "").strip():
            return None
        lcfg = chat_llm_cfg(self.cfg, chat, resolved=self.profiles)
        mcfg = chat_models_cfg(self.cfg, chat, resolved=self.profiles)
        fresh = self._fresh(ev)
        file_req = {**finfo, "time": ev.get("time"), "chat": chat, "local_id": ev.get("local_id")}

        def on_done(res, summary):
            updated = {**file_req}
            for k in ("pages", "slides", "sheets", "path", "size"):
                if res.get(k):
                    updated[k] = res[k]
            ev["file"] = updated
            disp = format_file(updated, summary=summary)
            ev["_text"] = disp
            self.store.replace_text(row_id, prefix + disp, file=updated)

        done = files.describe(
            file_req, lcfg, mcfg, on_done,
            chat=chat, local_id=ev.get("local_id"), steps=self._steps(row_id),
        )
        return done if fresh else None

    @staticmethod
    def _addressed(ev):
        return bool(ev.get("mentions_me") or ev.get("quotes_me"))

    def _group_wait(self, chat, batch):
        """An unprompted group turn waits `wait_seconds` after the last message instead of the debounce:
        people get the first chance to answer each other, and what they say lands in the same batch.
        No wait for someone answering the bot's reply to them (a follow-up): the judge still decides."""
        ev = batch[-1]
        g = chat_group_cfg(self.cfg, chat, resolved=self.profiles)
        if (not ev.get("is_group") or not g.get("auto") or any(self._addressed(e) for e in batch)
                or not self._fresh(ev) or not self._on(chat, ev) or self._follows_bot(chat, batch)):
            return 0
        return float(g.get("wait_seconds", 20))

    def _follows_bot(self, chat, batch):
        """The batch is one sender's, right after the bot's reply to that sender (FOLLOW_UP_SECONDS),
        with nobody in between: they are answering the bot, so there is nothing for others to answer first."""
        senders = {e.get("sender") for e in batch}
        rows = [e["_row_id"] for e in batch if e.get("_row_id")]
        if len(senders) != 1 or None in senders or not rows:
            return False
        prev = self.store.previous(chat, rows[0])
        if not (prev and prev["role"] == "assistant" and prev["meta"].get("to") == batch[0]["sender"]
                and not prev["meta"].get("uncertain")):
            return False
        # sent after the reply, not just recorded after it: a message that waited in the queue while the reply was
        # written lands in the history behind it. Whole seconds: WeChat's times are, the bot's own are not.
        return 0 <= int(batch[0]["time"]) - int(prev["time"]) <= FOLLOW_UP_SECONDS

    # ---- per-chat worker ---------------------------------------------------
    def _chat_loop(self, chat, q):
        last = None  # newest event of this chat: is it a group, is it on
        while True:
            # idle: the pending voice summary, if any, is due [summary] wait_seconds after the newest voice
            try:
                due = self._summary_deadline(chat, last)
            except Exception as e:  # the add-on must never take the chat's replies down with it
                log(f"[{chat}] summary check failed: {type(e).__name__}: {e}")
                due = None
            try:
                first = q.get(timeout=None if due is None else max(0.0, due - time.time()))
            except queue.Empty:
                try:
                    self._auto_summary(chat, last)
                except Exception as e:
                    log(f"[{chat}] summary failed: {type(e).__name__}: {e}")
                    self.summarized[chat] = time.time()
                continue
            if first.get("_kind") == "red_packet_thank":
                try:
                    self._thank_red_packet(chat, first)
                except Exception as e:
                    log(f"[{chat}] red packet thank failed: {type(e).__name__}: {e}")
                continue
            if first.get("is_self"):
                self._ingest_self(chat, first)
                continue
            if first.get("_rp_handled"):  # a red packet the grabber took over: recorded, never part of a reply burst
                self._ingest(chat, first)
                last = first
                continue
            batch = [first]
            thanks = []
            self._ingest(chat, batch[0])
            while not self._parse_command(batch[-1]):  # a burst gets one reply; commands take effect right away
                try:
                    debounce = float(self.r.get("debounce_seconds", 2))
                    ev = q.get(timeout=self._group_wait(chat, batch) or debounce)
                except queue.Empty:
                    break
                if ev.get("_kind") == "red_packet_thank":
                    thanks.append(ev)
                    continue
                if ev.get("is_self"):
                    self._ingest_self(chat, ev)
                    continue
                if ev.get("_rp_handled"):
                    self._ingest(chat, ev)
                    continue
                batch.append(ev)
                self._ingest(chat, ev)
            last = batch[-1]
            try:
                self._respond(chat, batch)
            except Exception as e:
                log(f"[{chat}] reply failed: {type(e).__name__}: {e}")
            for tk in thanks:
                try:
                    self._thank_red_packet(chat, tk)
                except Exception as e:
                    log(f"[{chat}] red packet thank failed: {type(e).__name__}: {e}")

    def _activation_send(self, chat, ev) -> bool:
        """Whether `ev` (a manual send) is the activation send after a WeChat launch (the seed): whatever was
        typed to arm the sender, not something the bot said."""
        if ev.get("type") != "text":
            return False
        if not self.dry_run:
            self.transport.settle_ready(0.15)
        if not self.activation_seed_at:
            return False
        lag = self.activation_seed_at - ev["time"]
        if -1.5 <= lag <= 2.5:  # WeChat create_time has 1s resolution at submit time
            self.activation_seed_at = 0.0
            log(f"[{chat}] (self) activation send not recorded: {(ev.get('text') or '')[:40]!r}")
            return True
        if lag < -2.5:  # the seed was sent earlier in an unwatched chat (e.g. filehelper)
            self.activation_seed_at = 0.0
        return False

    def _see(self, chat, ev, on):
        """understand() that never raises: (text, image_path), or None for events to ignore. 关闭: no cloud STT;
        with [stt] offline the local service listens for a spoken 开启 (spot_offline)."""
        try:
            seen = understand(ev, chat_models_cfg(self.cfg, chat, resolved=self.profiles) if on else None,
                              self._stt_terms(chat))
            if not on and ev["type"] == "voice" and ev.get("voice_path"):
                ev["_heard"] = spot_offline(ev, self.cfg)
            return seen
        except Exception as e:
            log(f"[{chat}] understand {ev.get('local_id')} failed: {type(e).__name__}: {e}")
            return f"[{ev['type']}]", None

    def _at(self, chat, ev):
        """A message's time for the history: one that arrived right after 开启 within the same WeChat integer
        second moves onto the floor, so it is not cut off."""
        floor = self.store.history_floor(chat)
        return floor if floor - 1.0 < ev["time"] < floor else ev["time"]

    def _media_downloader(self, kind, handle):
        """The transport's downloader of a 视频号 ("finder") or chat video ("video") for deep analysis, or None."""
        get = getattr(self.transport, "finder_downloader" if kind == "finder" else "video_downloader", None)
        return get(handle) if get else None

    MAX_QUOTED = 3  # older messages pulled into one reply's history because they are quoted

    def _with_quoted(self, chat, history, since):
        """`history` with the messages its rows quote that were said before `since` (outside the window), put first:
        a reply to "深度分析一下" quoting yesterday's 视频号 sees that card, its 简介, its link or file, and its video."""
        have = {h.get("server_id") for h in history if h.get("server_id")}
        refs = []
        for h in reversed(history):  # the newest quotes first
            if (ref := h.get("quote_ref")) and ref not in have and ref not in refs:
                refs.append(ref)
        if not (refs := refs[:self.MAX_QUOTED]):
            return history
        old = self.store.quoted_rows(chat, refs, since)
        return [{**r, "quoted_old": True} for r in old] + history

    BARE_QUOTES = ("[图片]", "[表情]", "[视频]", "[语音]", "[文件]", "[消息]", "[链接]", "[链接/文件]")

    def _name_bare_quote(self, chat, ev) -> dict:
        """A reply that quotes a picture (or sticker, video…) gets only "[图片]" from WeChat: which one is meant is
        lost — the bot's drawing six days ago reads like tonight's report. Before the message's line is written,
        name it from our history by the quoted message's server ID ("[图片] 自行车车架改装…" style). A 开启 sets the
        floor: what was said while 关闭 stays out. Returns the row's `quoted`, which the chat view shows."""
        q = ev.get("quote") or {}
        cur = (q.get("text") or "").strip()
        if (q.get("server_id") or not q.get("ref") or cur not in self.BARE_QUOTES
                or not (text := self.store.said(chat, q["ref"])) or text == cur):
            return {}
        q["text"] = text
        return {"quoted": text}

    def _look_up_quote(self, chat, ev) -> dict:
        """What a photo, voice, video or sticker answers, when the transport found it nowhere: by now the messages
        before this one are in the history, transcribed, and a 开启 among them has set the floor. Returns the row's
        `quoted`, which the chat view shows (messages.jsonl was written before this)."""
        q = ev.get("quote") or {}
        if not q.get("server_id") or not (text := self.store.said(chat, q["server_id"])):
            return {}
        ev["quote"] = {k: v for k, v in q.items() if k != "server_id"} | {"text": text}
        return {"quoted": text}

    def _ingest_self(self, chat, ev):
        """Manual message sent from the dedicated bot account: record into history & memory while 开启,
        never trigger a reply loop. The activation send is skipped."""
        if self._activation_send(chat, ev) or not self._on(chat, ev):
            return
        named = self._name_bare_quote(chat, ev)
        seen = self._see(chat, ev, on=True)
        if seen is None or not seen[0].strip():
            return
        text, image = seen
        at = self._at(chat, ev)
        fmeta = ({**ev["file"], "time": ev.get("time"), "chat": chat, "local_id": ev.get("local_id")}
                 if isinstance(ev.get("file"), dict) else None)
        quoted = {**named, **self._look_up_quote(chat, ev)}
        text += media_quote_note(ev)  # not read for links: the quoted message's own are its own
        row_id = self.store.add(chat, "assistant", text, image, at=at, local_id=ev.get("local_id"),
                                type=ev.get("type"), manual=True, **_server_id(ev), **quoted, **({"file": fmeta} if fmeta else {}),
                                **_refs(ev))
        self._memorize(chat, row_id, at, "assistant", text, is_on=True)
        log(f"[{chat}] (self) -> {text[:80]!r}")
        self._describe_links(chat, row_id, seen[0], ev)
        self._describe_file(chat, row_id, ev)
        self._describe_channel(chat, row_id, ev)
        self._describe_video(chat, row_id, ev)
        self._describe_emoji(chat, row_id, ev)

    def _ingest(self, chat, ev):
        on = self._on(chat, ev)
        named = self._name_bare_quote(chat, ev) if on else {}  # before _see writes the "（引用 …）" line
        seen = self._see(chat, ev, on)
        if seen is None:
            ev["_skip"] = True
            return
        text, image = seen
        ev["_text"] = text
        g = chat_group_cfg(self.cfg, chat, resolved=self.profiles)
        if ev.get("is_group") and ev["type"] == "voice" and any(n in text for n in g.get("names") or []):
            ev["mentions_me"] = True  # nobody can @ in a voice: saying the bot's name counts as one
        prefix = f"{ev.get('sender_name') or ev.get('sender')}：" if ev.get("is_group") else ""
        if ev.get("is_group"):  # who said it, for the LLM
            text = prefix + text
        quoted = {**named, **(self._look_up_quote(chat, ev) if on else {})}
        text += media_quote_note(ev)
        at = self._at(chat, ev) if on else ev["time"]
        fmeta = ({**ev["file"], "time": ev.get("time"), "chat": chat, "local_id": ev.get("local_id")}
                 if isinstance(ev.get("file"), dict) else None)
        rid = self.store.add(chat, "user", text, image, at=at, local_id=ev["local_id"], type=ev["type"],
                             **_server_id(ev), **quoted, **({"file": fmeta} if fmeta else {}), **_refs(ev))
        self._memorize(chat, rid, at, "user", text, is_on=on)
        with ev.setdefault("_rp_lock", threading.Lock()):  # what a red packet's worker saved before the row
            ev["_row_id"] = rid
            rp_suf, rp_meta = ev.pop("_rp_pending_suffix", ""), ev.pop("_rp_pending_meta", {})
        if rp_suf or rp_meta:
            self.store.append_text(rid, rp_suf, **rp_meta)
            red_packet.touch_live()
        log(f"[{chat}] <- {text[:80]!r}" + (" +image" if image else ""))
        if on:  # 关闭 chats stay offline: nothing is fetched for them
            d_link = self._describe_links(chat, ev["_row_id"], seen[0], ev)
            d_file = self._describe_file(chat, ev["_row_id"], ev, prefix=prefix)
            d_media = (self._describe_channel(chat, ev["_row_id"], ev)
                       or self._describe_video(chat, ev["_row_id"], ev, prefix=prefix)
                       or self._describe_emoji(chat, ev["_row_id"], ev, prefix=prefix))
            if done := [d for d in (d_media, d_link, d_file) if d is not None]:
                ev["_media_done"] = done  # wait for in-flight video / sticker / link / file summary before replying

    def _respond(self, chat, batch):
        live = [ev for ev in batch if not ev.get("_skip")]
        if not live:
            return
        if self._command(chat, live, fresh=self._fresh(live[-1])):
            return
        if not self._on(chat, live[-1]):  # 关闭: record only, no LLM
            return
        group = live[-1].get("is_group", False)
        profiles = self.profiles
        gcfg = chat_group_cfg(self.cfg, chat, resolved=profiles) if group else {}
        addressed = not group or any(self._addressed(ev) for ev in live)
        if not addressed and not gcfg.get("auto"):
            return  # group: recorded as context; answered only when this account is @-mentioned
        if self._stopped():  # paused: don't hold this chat's worker for a video summary first
            log(f"[{chat}] stop file present; not replying")
            return
        # wait briefly for any in-flight video / sticker / link summary when we are about to
        # reply or judge, so history() already includes its enriched text. Before the backlog / rate checks
        # below, so they see the time we actually reply at.
        waits = [d for ev in live for d in ev.get("_media_done") or ()]
        if waits and (addressed or any(self._eligible(ev) or ev.get("type") in ("video", "emoji") for ev in live)):
            only_emoji = all(ev.get("type") == "emoji" for ev in live if ev.get("_media_done"))
            only_file = all(ev.get("file") for ev in live if ev.get("_media_done"))
            wait_s = (float(chat_emoji_cfg(self.cfg, chat, resolved=profiles).get("wait_seconds", 12)) if only_emoji
                      else float(files.settings(self.cfg).get("reply_wait_seconds", 20)) if only_file
                      else float(videos.settings(self.cfg).get("wait_seconds", 30)))
            deadline = time.monotonic() + wait_s
            for done in waits:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                done.wait(rem)
        now = time.time()
        if not self._fresh(live[-1]):
            log(f"[{chat}] newest message is {now - live[-1]['time']:.0f}s old (backlog); not replying")
            return
        if self._stopped():  # again: it may have been created during the wait
            log(f"[{chat}] stop file present; not replying")
            return
        if self.store.replies_since(chat, now - 60) >= int(self.r.get("max_per_minute", 6)):
            log(f"[{chat}] rate limit reached; not replying")
            return
        # context starts at the last 开启: nothing said while the chat was off reaches the LLM
        since = max(now - float(self.r.get("history_hours", 12)) * 3600, self.store.history_floor(chat))
        history = self._with_quoted(chat, self.store.history(chat, since), since)
        lcfg = chat_llm_cfg(self.cfg, chat, resolved=profiles)
        extra, auto = None, None
        if group and addressed:
            extra = gcfg.get("mention_prompt")
        elif group:
            d = self._judge(chat, live, history, now)
            if not d:
                return
            auto = d["rule"]  # the way it speaks up by: llm.WAYS, or with judge_api = responses the kind
            hint = AUTO_HINT.get(auto, "").replace("{topics}", prompts.topics(gcfg))
            extra = gcfg.get("auto_prompt", "").replace("{reason}", hint + (
                f"（{d['reason']}）" if d["api"] == "responses" else ""))  # decisions' reason is only numbers
        members = self._members(chat)
        if group and members:
            extra = llm.MEMBERS_HEAD + "\n" + members + ("\n" + extra if extra else "")
        reply_kw = {"tz": chat_timezone(self.cfg, chat, resolved=profiles)}
        guides, tools, handlers = [extra], [], {}
        # the 正在回复 bubble and the chain of tool calls in the chat view (wxbot/reply_steps.py)
        steps = reply_steps.ReplySteps(chat)

        def offer(specs, fns, guide, shown=True):  # tools the reply model may call this time, and how to use them
            guides.append(guide)  # shown: each call is a step in the chat view; internal ones (memory, stickers) aren't
            tools.extend(specs)
            handlers.update(steps.wrap(fns) if shown else fns)

        if self.memory:  # each part is empty unless the chat has memory / proactive on
            allow_write = ((not group) or addressed) and not self.dry_run
            offer(*self.memory.build_tools(chat, allow_write_reminders=allow_write, now=now),
                  self.memory.tool_instructions(chat, now=now, allow_write_reminders=allow_write), shown=False)
            reply_kw["context"] = self.memory.memory_data(chat, now=now)
        spec, read_link = links.tool([u for h in history for u in links.find_urls(h["text"])], self.cfg, lcfg)
        if spec:  # someone shared a link in the window: the model may open it
            offer([spec], {"read_link": read_link}, links.INSTRUCTIONS)
        fspec, read_file = files.tool([h["file"] for h in history if h.get("file")], self.cfg)
        if fspec:  # someone sent a file in the window: the model may read it
            offer([fspec], {"read_file": read_file}, files.INSTRUCTIONS)
        for tp in features.tool_providers():  # 高德 / Google 地图, the chat's skills: whatever the chat has on
            t_specs, t_handlers, t_guide = tp.tools(self.cfg, chat, resolved=profiles)
            offer(t_specs, t_handlers, t_guide)
            if t_specs and tp.tool_rounds:  # opening a skill takes a tool round of its own
                reply_kw["max_tool_rounds"] = max(reply_kw.get("max_tool_rounds", 0), tp.tool_rounds)
        svg_on = svg.enabled(self.cfg, chat, resolved=profiles, can_send=self.transport.can_send_images)
        s_tools, s_handlers, s_guide, s_ctx, planned_svgs = svg.build_tools(
            self.cfg, chat, resolved=profiles, can_send=self.transport.can_send_images, history=history)
        if s_tools:
            offer(s_tools, s_handlers, s_guide)
            reply_kw["silent"] = prompts.SILENT  # an empty answer may still be a drawing; [不回] is not
        da_tools, da_handlers, da_guide, planned_analyses = deep_analysis.build_tools(
            self.cfg, chat, resolved=profiles, can_send=self.transport.can_send_images,
            history=history, unprompted=bool(auto), media_downloader=self._media_downloader, live_batch=live,
            tz=reply_kw["tz"])
        if da_tools:
            offer(da_tools, da_handlers, da_guide)
        e_tools, e_handlers, e_guide, e_ctx, planned = emoji.build_tools(
            chat, self.store, self._emoji_cfg(chat, profiles), live_batch=live, now=now)
        offer(e_tools, e_handlers, e_guide, shown=False)
        reply_kw["context"] = "\n\n".join(p for p in (reply_kw.get("context"), s_ctx, e_ctx) if p) or None
        extra = "\n\n".join(g for g in guides if g) or None
        try:
            if tools:
                reply_kw.update(tools=tools, tool_handlers=handlers)
            t = time.monotonic()
            reply_action = "auto" if auto else ("mention" if group else "direct")
            reply_cfg = lcfg
            if not auto and (effort := str(self.r.get("think_effort", "high") or "")) and _asks_to_think(live):
                reply_cfg = _thinking_cfg(lcfg, effort)  # asked to think: this turn only, same model
                eff = reply_cfg["models"]["reply"].get("effort") or effort
                log(f"[{chat}] deep think: reasoning effort {eff} for this reply")
            with usage.scope(feature="reply", action=reply_action, chat=chat), self._typing(chat, group):
                text = prompts.reply(reply_cfg, history, group=group, extra=extra, trace=steps, **reply_kw)
                if declined := text == prompts.SILENT:
                    text = ""
                analyses = [] if (declined or auto) else list(planned_analyses)
                if analyses and not text:
                    text = deep_analysis.confirmation(analyses[0])
                stickers = planned if text else []  # [不回] cancels the planned stickers and drawings too
                if svg_on and (text or (planned_svgs and not auto and not declined)):
                    text, images = svg.finish_reply(text or svg.IMAGE_ONLY, planned_svgs, cfg=self.cfg, chat=chat,
                                                    history=history, unprompted=bool(auto))
                else:
                    images = []
            log(f"[{chat}] llm {time.monotonic() - t:.1f}s -> {text[:80]!r}"
                + (f" +{len(images)} image(s)" if images else "")
                + (f" +{len(analyses)} deep_analysis" if analyses else "")
                + (f" +{len(stickers)} sticker(s)" if stickers else "") + (f" (unprompted, {auto})" if auto else ""))
            text = emoji.clean_reply(text)
            # whom a group reply answers (one sender's batch): their next message is a follow-up (_follows_bot)
            to = senders.pop() if group and len(senders := {ev.get("sender") for ev in live}) == 1 else None
            if text:
                self._deliver(chat, text, auto=auto, images=images, stickers=stickers, to=to, progress=steps.progress(),
                              quote=self._quote_for(chat, live, addressed, gcfg) if group else None)
            elif images:
                self._deliver_images(chat, images, auto=auto, stickers=stickers, to=to, progress=steps.progress())
            elif stickers:
                self._deliver_stickers(chat, stickers, auto=auto, to=to, progress=steps.progress())
            elif auto:
                self._record(chat, live, None, "reply model backed out")
            for req in analyses:
                self._launch_deep_analysis(req, lcfg, to=to, tz=reply_kw["tz"])
        finally:
            steps.close()

    @contextlib.contextmanager
    def _typing(self, chat, group):
        """正在输入… in a 1:1 chat while the model writes ([reply] typing); WeChat has none for groups."""
        if group or self.dry_run or not self.r.get("typing", True):
            yield
            return
        done = threading.Event()

        def show():
            shown = False
            while not done.is_set() and self.transport.set_typing(chat, True):  # False: this chat has none
                shown = True
                done.wait(TYPING_REFRESH_SECONDS)
            if shown:
                self.transport.set_typing(chat, False)
        threading.Thread(target=show, name="typing", daemon=True).start()
        try:
            yield
        finally:
            done.set()

    def _quote_for(self, chat, live, addressed, gcfg):
        """The message a group reply should quote ([group] quote_reply): the one it answers, when something got in
        between, so it's clear who the reply is for: somebody else's message, or the bot's last one, sent after it (it
        came while the bot was still writing that). None: nothing did, or the reply answers several people."""
        if not (self.transport.can_quote and gcfg.get("quote_reply", True)):
            return None
        at = [i for i, ev in enumerate(live) if not addressed or self._addressed(ev)]
        if len({live[i].get("sender") for i in at}) != 1:
            return None
        target = live[at[-1]]
        if not (target.get("message_id") and target.get("server_id")):  # daemons before 4.9 need both
            return None
        with self.lock:
            w = self.workers.get(chat)
        waiting = []
        if w is not None:
            with w.mutex:  # came in while the model was writing
                waiting = [ev for ev in w.queue if not (ev.get("_kind") or ev.get("is_self") or ev.get("type") == "system")]
        if (all(ev.get("sender") == target.get("sender") for ev in live[at[-1] + 1:] + waiting)
                and not self.store.bot_spoke_after(chat, target["time"])):
            return None
        # a quote reply's own words, without the line for what it quotes in turn
        text = " ".join(((target.get("text") if target.get("quote") else "") or target.get("_text") or "").split())
        who = target.get("sender_name") or ""
        return {"message_id": target["message_id"], "server_id": target["server_id"],
                "sender": "" if who == target.get("sender") else who, "text": text if len(text) <= 100 else text[:100] + "…"}

    def _emoji_cfg(self, chat, profiles):
        """The chat's [emoji] settings; sending is off where the transport cannot send stickers."""
        ecfg = chat_emoji_cfg(self.cfg, chat, resolved=profiles)
        return ecfg if self.transport.can_send_stickers else {**ecfg, "send_enabled": False}

    def _stt_terms(self, chat):
        """Names the speech step should write this chat's way: the bot's [group] names (in 1:1 chats too; with
        no note: "机器人的名字" made deepseek write 机器人 in place of the name), then chat-specific terms."""
        return chat_stt_terms(self.cfg, chat, resolved=self.profiles)

    def _members(self, chat):
        """Who is who in this group (names as the messages show them)."""
        return chat_members(self.cfg, chat, resolved=self.profiles)

    # ---- red packet claiming & optional thank-you --------------------------
    def _red_packet_save(self, ev, suffix="", **meta):
        """Append `suffix` and merge `meta` (progress, red_packet) into the packet's bot.db row; held on the event
        until _ingest has written that row (the worker can get there first)."""
        with ev.setdefault("_rp_lock", threading.Lock()):
            rid = ev.get("_row_id")
            if rid is None:
                ev["_rp_pending_suffix"] = ev.get("_rp_pending_suffix", "") + suffix
                ev.setdefault("_rp_pending_meta", {}).update(meta)
                return
        try:
            self.store.append_text(rid, suffix, **meta)
        except Exception as e:  # bookkeeping must not break the grab
            log(f"[{ev['chat']}] red packet msg {rid} not updated: {type(e).__name__}: {e}")
        red_packet.touch_live()

    def _on_red_packet_claimed(self, ev, *, cents: int, yuan: str, wishing: str, reply_after: str):
        chat = ev["chat"]
        self._red_packet_save(ev, f"（已抢到 ¥{yuan}）" if yuan else "（已拆开红包）")
        if reply_after == "llm" and cents > 0 and not self.dry_run:
            with self.lock:
                w = self.workers.get(chat)
            if w is not None:
                w.put({
                    "_kind": "red_packet_thank",
                    "chat": chat,
                    "is_group": ev.get("is_group", False),
                    "sender": ev.get("sender") or "",
                    "sender_name": ev.get("sender_name") or ev.get("sender") or "",
                    "yuan": yuan,
                    "wishing": wishing,
                    "time": time.time(),
                    "reply": ev.get("reply"),
                })

    def _thank_red_packet(self, chat: str, tk: dict):
        """Optional brief in-character thank-you after claiming a red packet (`reply_after = 'llm'`)."""
        if not self._on(chat, tk) or self._stopped():
            return
        now = time.time()
        if self.store.replies_since(chat, now - 60) >= int(self.r.get("max_per_minute", 6)):
            return
        profiles = self.profiles
        group = bool(tk.get("is_group"))
        since = max(now - float(self.r.get("history_hours", 12)) * 3600, self.store.history_floor(chat))
        history = self.store.history(chat, since)
        lcfg = chat_llm_cfg(self.cfg, chat, resolved=profiles)
        who = tk.get("sender_name") or "对方"
        wish = f"（封面写着：{tk['wishing']}）" if tk.get("wishing") else ""
        extra = (
            f"你刚刚在{'群里' if group else '聊天中'}抢到了 {who} 发的红包，领到 {tk['yuan']} 元{wish}。"
            "顺口简短自然地道个谢或接句吉利话（几个字到一句话就行，也可配个契合的表情包或直接只发表情包），别像客服播报金额。"
        )
        members = self._members(chat)
        if group and members:
            extra = llm.MEMBERS_HEAD + "\n" + members + "\n" + extra
        reply_kw = {"tz": chat_timezone(self.cfg, chat, resolved=profiles)}
        steps = reply_steps.ReplySteps(chat)
        e_tools, e_handlers, e_guide, e_ctx, planned = emoji.build_tools(
            chat, self.store, self._emoji_cfg(chat, profiles), now=now)
        if e_tools:
            reply_kw.update(tools=e_tools, tool_handlers=e_handlers)
        if e_guide:
            extra = extra + "\n\n" + e_guide
        if self.memory:
            mem_ctx = self.memory.memory_data(chat, now=now)
            reply_kw["context"] = "\n\n".join(p for p in (mem_ctx, e_ctx) if p) or None
        elif e_ctx:
            reply_kw["context"] = e_ctx
        try:
            with usage.scope(feature="red_packet", action="thank", chat=chat):
                text = prompts.reply(lcfg, history, group=group, extra=extra, trace=steps, **reply_kw)
            if text == prompts.SILENT:
                text = ""
            stickers = planned if text else []
            text = emoji.clean_reply(text)
            to = tk.get("sender") if group and tk.get("sender") else None
            if text:
                self._deliver(chat, text, stickers=stickers, to=to, progress=steps.progress())
            elif stickers:
                self._deliver_stickers(chat, stickers, to=to, progress=steps.progress())
        finally:
            steps.close()

    # ---- voice chat summaries ----------------------------------------------
    def _summary_since(self, chat, now, scfg):
        """A summary covers what came after the last one, the last 开启, and at most [summary] max_hours."""
        return max(now - float(scfg.get("max_hours", 12)) * 3600, self.store.history_floor(chat),
                   self.store.last_summary(chat), self.summarized.get(chat, 0.0))

    def _summary_deadline(self, chat, ev):
        """[summary] auto, group 开启, at least `min_voices` transcribed voices since the last summary: the
        summary is due `wait_seconds` after the newest voice (texts in between don't push it back).
        None when nothing is pending, including voices too old to still be worth it (backlog after downtime)."""
        s = chat_summary_cfg(self.cfg, chat, resolved=self.profiles)
        if not ev or not ev.get("is_group") or not s.get("auto", True) or not self._on(chat, ev):
            return None
        n, newest = self.store.voices(chat, self._summary_since(chat, time.time(), s))
        if n < int(s.get("min_voices", 5)):
            return None
        due = newest + float(s.get("wait_seconds", 600))
        return None if time.time() - due > float(self.r.get("max_age_seconds", 600)) else due

    def _auto_summary(self, chat, ev):
        """The summary timer went off: post it unless the bot is paused. A skipped one is not retried."""
        now = time.time()
        if self._summary_deadline(chat, ev) is None:  # switched off meanwhile, or a manual one covered it
            return
        stop = self._stopped()
        busy = self.store.replies_since(chat, now - 60) >= int(self.r.get("max_per_minute", 6))
        if stop or busy:
            log(f"[{chat}] summary skipped: {'stop file present' if stop else 'rate limit reached'}")
            self.summarized[chat] = now
            return
        self._summarize(chat, now)

    def _summarize(self, chat, now, manual=False):
        """Post a summary of the group chat since the last one (mostly transcribed voices)."""
        profiles = self.profiles
        scfg = chat_summary_cfg(self.cfg, chat, resolved=profiles)
        gcfg = chat_group_cfg(self.cfg, chat, resolved=profiles)
        lcfg = chat_llm_cfg(self.cfg, chat, resolved=profiles)
        since = self._summary_since(chat, now, scfg)
        rows = self.store.history(chat, since)
        said = [h for h in rows if h["role"] == "user"]
        if len(said) < (2 if manual else 1):  # manual: the request itself is one of them
            if manual:
                self._deliver(chat, "上次总结之后还没有新的聊天，暂时没什么可总结的。")
            return
        voices, _ = self.store.voices(chat, since)
        me = (gcfg.get("names") or ["机器人"])[0]
        tz = chat_timezone(self.cfg, chat, resolved=profiles)  # the group's clock, not the host's
        hm = lambda t: datetime.datetime.fromtimestamp(t, tz).strftime("%H:%M")
        transcript = "\n".join(f"[{hm(h['time'])}] " + (f"{me}（机器人）：" if h["role"] == "assistant" else "")
                               + h["text"] for h in rows)
        # the next summary starts after the newest line covered here (not at send time: voices that land while
        # the LLM writes belong to the next one); set even if the LLM or the send fails, so no retry storm
        upto = max(h["time"] for h in rows) + 0.001  # history() is inclusive
        self.summarized[chat] = upto
        t = time.monotonic()
        try:
            with usage.scope(feature="summary", action="manual" if manual else "auto", chat=chat):
                text = prompts.summarize(lcfg, scfg, transcript, self._members(chat), tz=tz)
        except Exception as e:
            log(f"[{chat}] summary failed: {type(e).__name__}: {e}")
            return
        log(f"[{chat}] summary of {len(said)} messages ({voices} voices) {time.monotonic() - t:.1f}s "
            f"-> {text[:80]!r}" + (" (asked)" if manual else ""))
        if not text:
            return
        if self.memory and not self.dry_run:
            self.memory.record_voice_summary(chat, said[0]["time"], said[-1]["time"], text)
        head = (f"【聊天总结】{hm(said[0]['time'])}–{hm(said[-1]['time'])}，"
                + (f"{voices} 条语音" if voices else f"{len(said)} 条消息"))
        self._deliver(chat, head + "\n" + text, summary=voices, upto=upto)

    # ---- unprompted group turns --------------------------------------------
    @staticmethod
    def _eligible(ev):
        """Could this message, on its own, be worth an unprompted word? Free filter before the judge."""
        kind, text = ev.get("type"), ev.get("_text") or ""  # what understand() made of it, no "name：" prefix
        if ev.get("at_others"):
            return False
        if kind == "text":
            return bool(text.strip())
        if kind == "voice":  # transcribed only: "[语音] …", not "[语音]" / "[语音，无法识别]"
            return text.startswith("[语音] ") and bool(text[len("[语音] "):].strip())
        if kind == "image":
            return True
        if kind == "video":
            return bool(ev.get("_video_ok"))
        if kind == "emoji":
            return bool(ev.get("_emoji_ok"))
        return False  # unrecognized emoji, links, files, unseen video, quoted replies to someone else, …

    def _judge(self, chat, live, history, now):
        """Nobody @-ed the bot: speak up only if (1) some new message isn't noise or aimed at someone else
        (free), (2) the judge model says so, and (3) the cooldowns allow it (a message aimed at the bot
        skips them). Returns the verdict or None."""
        g = chat_group_cfg(self.cfg, chat, resolved=self.profiles)
        l = chat_llm_cfg(self.cfg, chat, resolved=self.profiles)
        if not any(self._eligible(ev) for ev in live):
            return None
        t = time.monotonic()
        try:
            live_ids = {ev.get("_row_id") for ev in live if ev.get("_row_id") is not None}
            images = [h["image_path"] for h in history if h.get("id") in live_ids and h.get("image_path")]
            voice = all(ev.get("type") == "voice" for ev in live if self._eligible(ev))
            with usage.scope(feature="group_judge", action="judge", chat=chat):
                tz = chat_timezone(self.cfg, chat, resolved=self.profiles)
                d = prompts.judge(l, g, self._transcript(history, live, g, tz), images, self._members(chat), voice, tz=tz)
        except Exception as e:
            log(f"[{chat}] judge failed: {type(e).__name__}: {e}")
            self._record(chat, live, None, None, error=f"{type(e).__name__}: {e}")  # the chat view shows it red
            return None
        log(f"[{chat}] judge {time.monotonic() - t:.1f}s: to={d['to']} kind={d['kind']} "
            f"reply={d['reply']} — {d['reason'][:80]}")
        why = None
        if not d["reply"]:
            why = "judge: no"
        elif d["rule"] != "bot":  # answering a message aimed at the bot is not cutting in: no cooldown
            cool, share_cool = (float(g.get("cooldown_minutes", 0)) * 60,
                                float(g.get("share_cooldown_minutes", 0)) * 60)
            recent = self.store.auto_replies(chat, now - max(cool, share_cool))
            last = [t for t, rule in recent if rule != "bot"]
            shares = [t for t, rule in recent if rule == "share"]
            if last and now - last[-1] < cool:
                why = f"cooldown: spoke up unasked {(now - last[-1]) / 60:.0f} min ago"
            elif d["rule"] == "share" and shares and now - shares[-1] < share_cool:
                why = f"share cooldown: {(now - shares[-1]) / 60:.0f} min ago"
        self._record(chat, live, d, why)
        if why and d["reply"]:
            log(f"[{chat}] unprompted: {why}")
        return None if why else d

    def _transcript(self, history, live, g, tz):
        """Plain text for the judge: the last `judge_context` lines, earlier ones and the new burst apart.
        g: the chat's [group] config; tz: the chat's timezone for the [HH:MM] stamps."""
        me = (g.get("names") or ["机器人"])[0]
        live_ids = {ev.get("_row_id") for ev in live if ev.get("_row_id") is not None}
        rows = history[-int(g.get("judge_context", 30)):]
        def line(h):
            who = f"{me}（就是你）：" if h["role"] == "assistant" else ""
            return f"[{datetime.datetime.fromtimestamp(h['time'], tz):%H:%M}] {who}{h['text']}"
        old = [line(h) for h in rows if h.get("id") not in live_ids]
        new = [line(h) for h in rows if h.get("id") in live_ids]
        return ("之前的群聊：\n" + ("\n".join(old) or "（无）") + "\n\n新消息：\n" + "\n".join(new))

    def _record(self, chat, live, verdict, skipped, error=None):
        """error: the judge itself failed (no verdict); recorded so the chat view can show it."""
        rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "chat": chat, "ids": [ev.get("local_id") for ev in live],
               "new": [ev.get("_text") for ev in live], "verdict": verdict, "skipped": skipped}
        if error:
            rec["error"] = error
        try:
            with _DECISIONS_LOCK:
                with open(DECISIONS, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            log(f"[{chat}] could not record decision: {e}")

    def _parse_command(self, ev):
        """Return 'on' / 'off' / 'summary' if `ev` is a control command, else None."""
        if ev.get("_skip"):
            return None
        chat = ev.get("chat") or ""
        profiles = self.profiles
        g = chat_group_cfg(self.cfg, chat, resolved=profiles)
        s = chat_summary_cfg(self.cfg, chat, resolved=profiles)
        on_words, off_words = switch_words(self.cfg)
        names = g.get("names") or []
        summary_words = s.get("words", ["总结", "总结一下"])
        heard = ev.get("_heard") or ev.get("_text") or ""  # a voice: "[语音] <what was heard>"
        return command(ev, heard[len("[语音] "):] if heard.startswith("[语音] ") else None, on_words, off_words,
                       names, summary_words)

    def _summary_targets_content(self, chat, live, ev) -> bool:
        """True when a group '@bot 总结' clearly refers to a shared link / file / video / 视频号 rather than voice chat."""
        if not deep_analysis.enabled(self.cfg, chat, resolved=self.profiles, can_send=self.transport.can_send_images):
            return False
        qtxt = str((ev.get("quote") or {}).get("text") or "")
        if any(k in qtxt for k in ("[链接]", "[文件]", "[视频]", "[视频（", "[视频号", "http://", "https://")):
            return True
        for item in live:
            if item is ev:
                continue
            if (card_url(item) or item.get("file") or item.get("finder") or item.get("video")
                    or links.find_urls(item.get("_text") or "")):
                return True
        # No un-summarized voices, and a link, file or video arrived right before this message (within 5 min)
        scfg = chat_summary_cfg(self.cfg, chat, resolved=self.profiles)
        since_sum = self._summary_since(chat, ev["time"], scfg)
        voices, _ = self.store.voices(chat, since_sum)
        if voices > 0:
            return False
        recent = self.store.history(chat, max(ev["time"] - 300, self.store.history_floor(chat)))
        live_ids = {x.get("_row_id") for x in live if x.get("_row_id") is not None}
        for h in reversed(recent):
            if h.get("id") in live_ids or h.get("role") != "user":
                continue
            if h.get("file") or h.get("media") or links.find_urls(h.get("text") or ""):
                return True
            break
        return False

    def _launch_deep_analysis(self, req: deep_analysis.AnalysisRequest, lcfg: dict, *, to=None, tz=None):
        """Run a queued deep analysis in the background and deliver ONLY the resulting long image."""
        chat = req.chat
        if not deep_analysis.try_acquire_chat(chat):
            log(f"[{chat}] deep_analysis skipped: another job is already active")
            return

        def worker():
            since = round(time.time(), 3)
            deep_analysis.set_live(chat, {
                "since": since,
                "at": since,
                "label": "正在深度分析…",
                "steps": [{"name": "准备深度分析", "start": since, "state": "run"}],
            })
            try:
                try:
                    outcome = deep_analysis.run_analysis(req, self.cfg, lcfg, tz=tz, live=True)
                except deep_analysis.AnalysisError as e:
                    log(f"[{chat}] deep_analysis error: {e}")
                    if not self._stopped() and self.store.is_on(chat, self.transport.mode.get(chat)):
                        self._deliver(chat, f"深度分析没能完成：{e}", to=to, memorize=False)
                    return
                except Exception as e:
                    log(f"[{chat}] deep_analysis crashed: {type(e).__name__}: {e}")
                    if not self._stopped() and self.store.is_on(chat, self.transport.mode.get(chat)):
                        self._deliver(chat, "深度分析出了点意外，没能生成长图，稍后再试一次。", to=to, memorize=False)
                    return

                if self._stopped():
                    log(f"[{chat}] deep_analysis finished while STOP present; not sending")
                    return
                if not self.store.is_on(chat, self.transport.mode.get(chat)):
                    log(f"[{chat}] deep_analysis finished after chat switched off; not sending")
                    return

                n_pages = len(outcome.images)

                class _ReportImg:
                    def __init__(self, img, page: int):
                        self.png = img.png
                        self.width = img.width
                        self.height = img.height
                        self.title = outcome.title
                        self.svg = ""
                        self.history_text = (outcome.history_text if page == 1
                                             else f"[图片] 【深度分析】{outcome.title}（第 {page}/{n_pages} 张）")
                        self.deep_analysis = True
                        self.in_set = n_pages > 1

                # Deliver ONLY the image(s) (no extra text message); history_text is recorded in bot.db for follow-ups.
                pages = [_ReportImg(img, n) for n, img in enumerate(outcome.images, start=1)]
                sent_n = self._deliver_images(chat, pages, to=to, progress=outcome.progress)
                if sent_n == 0 and not self._stopped() and self.store.is_on(chat, self.transport.mode.get(chat)):
                    self._deliver(chat, "深度分析长图生成好了，但微信发送图片失败，请稍后重试。", to=to, memorize=False)
            finally:
                deep_analysis.set_live(chat, None)
                deep_analysis.release_chat(chat)

        threading.Thread(target=worker, name=f"deep-analysis-{chat}", daemon=True).start()

    def _command(self, chat, live, fresh):
        """开启 / 关闭: a whole text message in a 1:1 chat, "@<me> 开启" in a group, or the same said in a voice
        ("小助手 开启"; while off, heard only with [stt] offline — see spot_offline). Persistent (survives a
        restart); the confirmation is a fixed text, not the LLM. Returns True when the batch's last
        command was handled."""
        cmd = None
        g = chat_group_cfg(self.cfg, chat, resolved=self.profiles)
        names = g.get("names") or []
        for ev in live:
            kind = self._parse_command(ev)
            if kind:
                cmd = (kind, ev)
        if not cmd:
            return False
        kind, ev = cmd
        if kind == "summary":
            if self._summary_targets_content(chat, live, ev):
                return False
            log(f"[{chat}] summary asked by {ev.get('sender_name') or ev.get('sender')}")
            if not fresh or self._stopped():
                return True
            if not self._on(chat, ev):
                self._deliver(chat, "现在是关闭状态，语音没有转成文字，没法总结。" + self._reopen_hint(True, names),
                              memorize=False, allow_off=True)
            elif self.store.replies_since(chat, time.time() - 60) < int(self.r.get("max_per_minute", 6)):
                self._summarize(chat, time.time(), manual=True)
            return True
        on, group = kind == "on", ev.get("is_group")
        self.store.set_enabled(chat, on, ev["time"])
        if on:  # the LLM's context starts here: nothing from while it was off; WeChat times are whole
            # seconds, the confirmation below is stored with a later float time
            self.store.set_history_floor(chat, ev["time"] + 0.5)
        log(f"[{chat}] switched {'on' if on else 'off'} by {ev.get('sender_name') or ev.get('sender')}")
        if on:
            ack = ((("好的，已开启：语音会自动转成文字，@我就回复；没 @ 我的时候，只在确实帮得上忙时才插一句。"
                     if g.get("auto") else "好的，已开启：语音会自动转成文字，@我就回复。")) if group else
                   "好的，已开启：语音会自动转成文字，每条消息我都会回。发「关闭」可以关掉。")
        else:
            listen = "语音只在本机听有没有「开启」" if stt.settings(self.cfg)["offline"] else "也不再转写语音"
            ack = f"好的，已关闭：不再回复，{listen}。" + ("想打开就 " if group else "") + self._reopen_hint(group, names)
        if fresh and not self._stopped():
            self._deliver(chat, ack, at=max(time.time(), ev["time"] + 0.6) if on else None,
                          memorize=on, allow_off=not on)
        return True

    def _reopen_hint(self, group, names) -> str:
        """How a 关闭 chat is switched back on. A spoken 开启 only counts when [stt] offline hears 关闭 chats."""
        spoken = stt.settings(self.cfg)["offline"]
        if group:
            return "@我 说「开启」" + (f"，或者发语音说「{names[0] if names else '我的名字'} 开启」" if spoken else "") + "。"
        return "发「开启」（文字或语音）再打开。" if spoken else "发「开启」再打开。"

    # ---- sending -----------------------------------------------------------
    def _deliver(self, chat, text, auto=None, at=None, memorize=True, stickers=None, images=None,
                 held_at=None, allow_off=False, quote=None, **meta):
        """memorize=False: a reply sent while the chat is 关闭 (the off confirmation, "现在是关闭状态…"),
        kept in the history but out of long-term memory, like everything else said while off.
        quote: the message the text replies to (_quote_for)."""
        if not text:
            if images:
                self._deliver_images(chat, images, auto=auto, memorize=memorize, stickers=stickers,
                                     held_at=held_at, allow_off=allow_off, **meta)
            elif stickers:
                self._deliver_stickers(chat, stickers, auto=auto, memorize=memorize, to=meta.get("to"),
                                       progress=meta.get("progress"))
            return
        if self.dry_run:
            log(f"[{chat}] (dry run) would send {text!r}")
            self._deliver_images(chat, images or (), auto=auto, memorize=memorize, to=meta.get("to"), paired=True)
            self._deliver_stickers(chat, stickers or (), auto=auto, memorize=memorize, to=meta.get("to"))
            return
        try:
            r = self.transport.send_text(chat, text, **({"quote": quote} if quote else {}))
        except NotReady as e:
            created = held_at if held_at is not None else time.time()
            with self.lock:
                cur = self.pending.get(chat)
                if cur is None or created >= cur[0]:
                    self.pending[chat] = (created, text,
                                          {"auto": auto, "at": at, "memorize": memorize, "stickers": stickers,
                                           "images": images, "allow_off": allow_off, "quote": quote, **meta})
            log(f"[{chat}] held: {e}")
            notice(self.transport.held_notice)
            return
        except Exception as e:  # ambiguous: never retry, a duplicate is worse than a gap
            log(f"[{chat}] send failed, not retried: {type(e).__name__}: {e}")
            return
        uncertain = bool(r.get("uncertain"))
        self._record_sent(chat, text, r, at, memorize=memorize and not uncertain, auto=auto or None,
                          **({"uncertain": True} if uncertain else {}),
                          quote={k: quote[k] for k in ("sender", "text")} if quote and r.get("quoted") else None, **meta)
        log(f"[{chat}] -> {'uncertain' if uncertain else 'sent'} ({r.get('detail')})")
        if images:  # with the text uncertain too: a picture is no duplicate, and the reply is little without it
            self._deliver_images(chat, images, auto=auto, memorize=memorize, to=meta.get("to"), paired=True,
                                 held_at=held_at, allow_off=allow_off)
        if stickers and not uncertain:
            self._deliver_stickers(chat, stickers, auto=auto, memorize=memorize, to=meta.get("to"))

    def _deliver_images(self, chat, images, auto=None, memorize=True, stickers=None, to=None, progress=None,
                        paired=False, held_at=None, allow_off=False, **_extra) -> int:
        """Send rendered images (SVG drawings or deep-analysis long reports); each is saved under data/media/
        and recorded in bot.db. Images marked `in_set` (the pages of one long report) go out in one batch,
        merged as one set from three on, where the transport can. When the transport can't send now, this image
        and the rest are held."""
        images = list(images)
        if len(images) > 1 and all(getattr(i, "in_set", False) for i in images) and not self.dry_run:
            done = self._deliver_image_set(chat, images, auto=auto, memorize=memorize, to=to, progress=progress,
                                           paired=paired, held_at=held_at, allow_off=allow_off)
            if done is not None:
                if stickers:
                    self._deliver_stickers(chat, stickers, auto=auto, memorize=memorize, to=to)
                return done
        sent_count = 0
        for idx, img in enumerate(images):
            is_report = bool(getattr(img, "deep_analysis", False))
            desc = getattr(img, "history_text", "") or svg.image_desc(img.title)
            tag = "report image" if is_report else "svg image"
            if self.dry_run:
                log(f"[{chat}] (dry run) would send {tag} {img.width}x{img.height} ({desc[:80]})")
                sent_count += 1
                continue
            try:
                path = webrender.save_report_png(img.png) if is_report else svg_media.save_svg_png(img.png)
            except OSError as e:
                log(f"[{chat}] save {tag} failed: {type(e).__name__}: {e}")
                continue
            try:
                r = self.transport.send_image(chat, img.png, mime="image/png", filename=os.path.basename(path))
            except NotReady as e:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                self._hold_images(chat, images[idx:], e, auto=auto, memorize=memorize, stickers=stickers, to=to,
                                  progress=progress, paired=paired or idx > 0, held_at=held_at, allow_off=allow_off)
                return sent_count + 1
            except Unsupported as e:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                log(f"[{chat}] {tag} not sent: {e}")
                return sent_count
            except Exception as e:  # never retried, like a failed text
                if not is_report:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                kept = f" (kept {os.path.basename(path)})" if is_report else ""
                log(f"[{chat}] send {tag} failed{kept}: {type(e).__name__}: {e}")
                continue
            self._record_image(chat, img, path, r, auto=auto, memorize=memorize, to=to, progress=progress,
                               paired=paired or idx > 0)
            progress = None
            sent_count += 1
        if stickers:
            self._deliver_stickers(chat, stickers, auto=auto, memorize=memorize, to=to, progress=progress)
        return sent_count

    def _hold_images(self, chat, images, err, *, held_at=None, **meta):
        """Keep images for the next ready moment (NotReady: nothing went out)."""
        created = held_at if held_at is not None else time.time()
        with self.lock:
            cur = self.pending.get(chat)
            if cur is None or created >= cur[0]:
                self.pending[chat] = (created, "", {**meta, "images": list(images)})
        log(f"[{chat}] held {len(images)} image(s): {err}")
        notice(self.transport.held_notice)

    MAX_SET = 9  # WeChat sends (and merges) at most nine pictures at a time

    def _deliver_image_set(self, chat, images, *, auto, memorize, to, progress, paired, held_at, allow_off):
        """The pages of one long report in batch sends of at most MAX_SET, evenly sized (10 pages → 5 + 5), each
        merged as one set from three pages on. Returns how many were sent, or None when the transport has no batch
        send (the caller then sends them one by one)."""
        n_sets = -(-len(images) // self.MAX_SET)
        size = -(-len(images) // n_sets)
        sets = [images[i:i + size] for i in range(0, len(images), size)]
        sent = 0
        for k, chunk in enumerate(sets):
            try:
                paths = [webrender.save_report_png(img.png) for img in chunk]
            except OSError as e:
                log(f"[{chat}] save report pages failed: {type(e).__name__}: {e}")
                return sent
            try:
                results = self.transport.send_images(chat, [img.png for img in chunk], mime="image/png",
                                                     as_set=len(chunk) >= 3)
            except NotReady as e:
                for p in paths:
                    with contextlib.suppress(OSError):
                        os.unlink(p)
                rest = [img for c in sets[k:] for img in c]
                self._hold_images(chat, rest, e, auto=auto, memorize=memorize, to=to, progress=progress,
                                  paired=paired or sent > 0, held_at=held_at, allow_off=allow_off)
                return sent + len(rest)
            except Unsupported as e:
                for p in paths:
                    with contextlib.suppress(OSError):
                        os.unlink(p)
                if k == 0:
                    log(f"[{chat}] report pages not sent as one set ({e}); sending them one by one")
                    return None
                log(f"[{chat}] report pages {sent + 1}… not sent: {e}")
                return sent
            except Exception as e:  # never retried, like a failed text
                log(f"[{chat}] send report pages failed (kept {len(paths)} file(s)): {type(e).__name__}: {e}")
                return sent
            for img, path, r in zip(chunk, paths, results):
                idx = images.index(img)
                if not isinstance(r, dict) or r.get("error"):
                    log(f"[{chat}] report page {idx + 1}/{len(images)} not sent (kept {os.path.basename(path)}): "
                        f"{(r or {}).get('error') if isinstance(r, dict) else r}")
                    continue
                self._record_image(chat, img, path, r, auto=auto, memorize=memorize, to=to, progress=progress,
                                   paired=paired or idx > 0)
                progress = None
                sent += 1
        return sent

    def _record_image(self, chat, img, path, r, *, auto, memorize, to, progress, paired):
        is_report = bool(getattr(img, "deep_analysis", False))
        desc = getattr(img, "history_text", "") or svg.image_desc(img.title)
        tag = "report image" if is_report else "svg image"
        at = time.time()
        uncertain = bool(r.get("uncertain"))
        row_id = self.store.add(
            chat, "assistant", desc, path, at=at, type="image",
            client_msg_id=r["client_msg_id"], new_msg_id=r.get("new_msg_id"),
            width=img.width, height=img.height,
            **({"svg": img.svg} if getattr(img, "svg", "") and len(img.svg) <= 32000 else {}),
            **({"deep_analysis": True} if is_report else {}),
            **({"paired": True} if paired else {}),
            **({"auto": auto} if auto else {}),
            **({"to": to} if to else {}),
            **({"progress": progress} if progress else {}),
            **({"uncertain": True} if uncertain else {}),
        )
        self._memorize(chat, row_id, at, "assistant", desc, is_on=memorize and not uncertain)
        log(f"[{chat}] -> {tag} {img.width}x{img.height} {'uncertain' if uncertain else 'sent'} "
            f"({r.get('detail') or r.get('new_msg_id') or r['client_msg_id']})")

    def _deliver_stickers(self, chat, stickers, auto=None, memorize=True, to=None, progress=None):
        """Send stickers (type 47, seedless CGI 175); each is kept in the history as "[表情包] …". `progress`
        (the reply's chain, wxbot/reply_steps.py) goes on the first one sent."""
        for st in stickers:
            desc = emoticons.display_text(st)
            if self.dry_run:
                log(f"[{chat}] (dry run) would send sticker {st['md5'][:8]} ({desc})")
                continue
            try:
                r = self.transport.send_emoji(chat, st)
            except Unsupported as e:
                log(f"[{chat}] sticker {st['md5'][:8]} not sent: {e}")
                return
            except Exception as e:  # never retried, like a failed text
                log(f"[{chat}] send sticker {st['md5'][:8]} failed: {type(e).__name__}: {e}")
                continue
            at = time.time()
            uncertain = bool(r.get("uncertain"))
            self.store.record_sticker_sent(st["md5"], at)
            row_id = self.store.add(chat, "assistant", desc, at=at, type="emoji", emoji_md5=st["md5"],
                                    emoji_path=st["media_path"] or None, client_msg_id=r["client_msg_id"],
                                    new_msg_id=r.get("new_msg_id"), **({"auto": auto} if auto else {}),
                                    **({"to": to} if to else {}),
                                    **({"progress": progress} if progress else {}),
                                    **({"uncertain": True} if uncertain else {}))
            progress = None
            self._memorize(chat, row_id, at, "assistant", desc, is_on=memorize and not uncertain)
            log(f"[{chat}] -> sticker {st['md5'][:8]} {'uncertain' if uncertain else 'sent'} "
                f"({r.get('new_msg_id') or r['client_msg_id']})")

    def _record_sent(self, chat, text, r, at=None, memorize=True, **meta):
        """Keep a sent message (r: send_text's result) in the history, and in long-term memory unless
        memorize=False. Meta that is None is left out."""
        at = at or time.time()
        row_id = self.store.add(chat, "assistant", text, at=at, client_msg_id=r["client_msg_id"],
                                task_id=r.get("task_id"), **_server_id(r), **{k: v for k, v in meta.items() if v is not None})
        self._memorize(chat, row_id, at, "assistant", text, is_on=memorize)

    def deliver_proactive(self, chat, text, source="proactive", **meta) -> str:
        """Send a proactive reminder / watcher alert. If the transport cannot send now (NotReady: no send seed,
        daemon down), drop immediately without queueing or retrying later."""
        ikey = meta.pop("idempotency_key", None)
        if self.dry_run:
            log(f"[{chat}] (dry run, {source}) would send {text!r}")
            return "dry_run"
        try:
            if ikey and self.transport.supports_idempotency_key:
                r = self.transport.send_text(chat, text, idempotency_key=ikey)
            else:
                r = self.transport.send_text(chat, text)
        except NotReady as e:
            log(f"[{chat}] proactive ({source}) skipped (cannot send now, not retried): {e}")
            return "skipped_no_seed"
        except Exception as e:
            log(f"[{chat}] proactive ({source}) send failed: {type(e).__name__}: {e}")
            return "error"
        uncertain = bool(r.get("uncertain"))
        log(f"[{chat}] -> proactive ({source}) {'uncertain' if uncertain else 'sent'} ({r.get('detail')})")
        # it went out (or may have): a failure from here on must not make the caller treat it as unsent and send it again
        try:
            self._record_sent(chat, text, r, memorize=not uncertain, proactive=source,
                              **({"uncertain": True} if uncertain else {}), **meta)
        except Exception as e:
            log(f"[{chat}] proactive ({source}) sent but not recorded: {type(e).__name__}: {e}")
        return "uncertain" if uncertain else "sent"

    def _flush_pending(self):
        ttl = float(self.r.get("pending_ttl_seconds", 300))
        with self.lock:
            items, self.pending = self.pending, {}
        for chat, (created, text, meta) in items.items():
            if time.time() - created > ttl:
                log(f"[{chat}] dropped a held reply ({time.time() - created:.0f}s old)")
                continue
            if self._stopped():
                log(f"[{chat}] dropped a held reply (stop file present)")
                continue
            chat_mode = self.transport.mode.get(chat)
            if chat_mode is None:
                log(f"[{chat}] dropped a held reply (chat no longer watched)")
                continue
            if not meta.get("allow_off") and not self.store.is_on(chat, chat_mode):
                log(f"[{chat}] dropped a held reply (chat switched off)")
                continue
            self._deliver(chat, text, held_at=created, **meta)
