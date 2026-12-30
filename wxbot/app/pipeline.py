"""Per-chat reply pipeline: queue -> understand -> debounce -> LLM -> send.

One worker thread per chat keeps that chat in order without blocking the others. Everything is
driven by incoming messages; the only waits are the debounce window and bounded API calls.

Each watched chat is switched on or off (persisted in data/bot.db): in a 1:1 chat by sending 开启 / 关闭,
in a group by "@<me> 开启" / "@<me> 关闭". Before the first switch, chats listed under `chats` / `mention`
start on and `listen` ones off.
  on   voices are transcribed ([stt] provider: built-in gpt-transcribe or an external HTTP STT service);
       results go into the conversation and, with the steps, to the message's row in bot.db's events.
       1:1 chats are answered every time.
       Groups: an @ of this account (or a quoted reply to it) is always answered; with [group] auto the bot
       may also speak up unasked, but sparingly (see _judge).
       While something people asked for is under way (features.Session: a game), it answers the messages meant for it.
  off  nothing leaves the machine: no cloud STT, no LLM, no reply; messages are only recorded. With
       [stt] offline, the local STT service listens for a spoken 开启.

A message is in bot.db's inbox before the transport moves on from it, and leaves it when its turn is over: answered,
or only recorded. So a restart or a crash loses none: resume() puts what is left back in the chats' queues. A reply
that was already going out is not written again (it may have arrived).
"""
import contextlib
import datetime
import os
import queue
import re
import threading
import time
import uuid

import ai
from ai import usage

from .. import features
from ..core.config import (chat_emoji_cfg, chat_group_cfg, chat_llm_cfg, chat_members, chat_models_cfg, chat_stt_terms,
                           chat_summary_cfg, chat_timezone, resolve_chat_profiles, switch_words)
from ..core.log import log
from ..core.paths import HOME
from ..features import deep_analysis, files, links, records, red_packet
from ..infra import llm, net, reply_steps, runtime
from ..infra.net import card_url
from ..media import emoticons, stt, videos
from ..readers import channels
from . import prompts
from .delivery import Delivery, server_id
from .understand import MENTION, command, format_file, media_quote_note, spot_offline, understand, voice_waiting

# what the reply model is told about why it is speaking up unasked (the Decisions API gives no reason text)
AUTO_HINT = {"bot": "有人没 @ 你但在跟你说话，回应他。",
             "question": "新消息里有个对大家提的问题，还没人回答：能答准就答；答不全就说你知道的、给个看法，"
                         "或者接住提问人的情绪。",
             "share": "有人在分享生活、照片，还没人接话：接一句具体的——说出照片里的东西、接个梗，或问一句相关的；别泛泛夸“真好看”。",
             "chat": "群里在聊生活日常、吐槽、开玩笑或发表情包斗图，顺嘴插一句自然接地气的话（搭个话、接个梗、共情一句，或配个合适的表情包）；别说教、别客套。",
             "topic": "群里在聊{topics}这类话题，插一句有料的：最新的数字、来龙去脉，或者有依据的看法，"
                      "拿不准的先联网查准；别附和、别说教。",
             "other": ""}
# after a Session answered some of the new messages: the rest are a turn of their own
REST_HINT = ("刚才这几条新消息里，有的你已经回过了（就是你最后说的那条），别再回；只回还没回的，也就是最后那几条。"
             "它们要是只是随口感叹、没说完的半句，不用你回，就只输出 [不回]。")
TYPING_REFRESH_SECONDS = 5.0  # WeChat drops 正在输入… on its own after a while
MAX_RESUMES = 3  # a message still unfinished after this many restarts may be what stops the bot: let it go
# what the pipeline found out about an event that a restart needs again, besides the transport's own fields
INBOX_KEPT = ("_event", "_row_id", "_text", "_heard", "_rp_handled")
FOLLOW_UP_SECONDS = 120  # a group message this soon after the bot's reply to its sender is a follow-up: no wait


def _refs(ev) -> dict:
    """What a later turn may need of a message beyond its text: the server ID of the message it quotes (to reach it
    past the reply's window), the handle of a 视频号 or chat video (for deep analysis to fetch it again), and of the
    pictures in a forwarded chat record."""
    out = {"record": ev["record"]} if ev.get("record") else {}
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


class Pipeline:
    def __init__(self, cfg, store, transport, dry_run=False, memory=None, profiles=None):
        self.cfg, self.store, self.transport, self.dry_run = cfg, store, transport, dry_run
        self.memory = memory  # MemoryManager; main.py sets it and `profiles` once the contacts are read
        self.profiles = profiles if profiles is not None else resolve_chat_profiles(cfg)
        self.summarized = {}  # chat -> time of the last summary made (also covers dry runs and held sends)
        self.workers = {}
        self.lock = threading.Lock()
        self.activation_seed_at = 0.0  # when the first manual send after an attach (the seed) was captured
        self.delivery = Delivery(self.store, self.transport, lambda: self.r, self._stopped, self._memorize,
                                 dry_run=self.dry_run)
        self.red_packets = red_packet.RedPacketManager(
            lambda: self.cfg, lambda: self.profiles, self.store, self.transport, dry_run=self.dry_run,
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
        self._queue(ev["chat"])  # before a red packet is grabbed: the thank-you goes through it
        if not ev.get("is_self") and (ev.get("red_packet") or ev.get("app_type") == 2001):
            ev.setdefault("red_packet", {"message_id": ev.get("message_id") or ev.get("local_id"),
                                         "wishing": ev.get("title") or ""})
            self.red_packets.consider(
                ev,
                is_chat_on=lambda c=ev["chat"], r=ev.get("reply"): self.store.is_on(c, r),
                stopped=self._stopped,
            )
        if self._keep(ev):
            self._enqueue(ev)

    def _queue(self, chat) -> queue.Queue:
        """The chat's queue; its worker starts with the first message."""
        with self.lock:
            w = self.workers.get(chat)
            if w is None:
                w = self.workers[chat] = queue.Queue()
                threading.Thread(target=self._chat_loop, args=(chat, w), name=f"chat-{chat}", daemon=True).start()
        return w

    def _enqueue(self, ev):
        if ev.get("type") == "voice" and not ev.get("_resumed") and self._on(ev["chat"], ev):
            voice_waiting(ev)  # until understand() takes it up, the chat view shows it waiting its turn
        self._queue(ev["chat"]).put(ev)

    # ---- the inbox: messages whose turn is not over (Store.inbox_add) --------
    @staticmethod
    def _kept(ev, **more) -> dict:
        """What the inbox keeps of an event (copied first: a red packet's worker may be adding to it)."""
        return {**{k: v for k, v in ev.copy().items() if not k.startswith("_") or k in INBOX_KEPT}, **more}

    def _keep(self, ev) -> bool:
        """Put a new message in the inbox. False: it is there already (the transport gave it twice)."""
        if self.dry_run:  # a dry run beside the real bot must not touch what that one has to do
            return True
        try:
            ev["_inbox"] = self.store.inbox_add(self.store.event_key(ev) or uuid.uuid4().hex, ev["chat"], self._kept(ev))
        except Exception as e:  # answer it all the same; only a restart would lose it
            log(f"[{ev['chat']}] inbox: message {ev.get('local_id')} not kept: {type(e).__name__}: {e}")
            return True
        return ev["_inbox"] is not None

    @staticmethod
    def _turn(events) -> tuple:
        """The inbox rows of these messages."""
        return tuple(ev["_inbox"] for ev in events if ev.get("_inbox"))

    def resume(self):
        """Once at start, before the transport gives anything new: put back what the last stop left unfinished, in
        order. Messages too old to answer (max_age_seconds) are recorded, as any backlog is."""
        if self.dry_run:
            return
        back = 0
        for row in self.store.inbox_take():
            ev, chat = row["event"], row["chat"]
            why = ("unreadable" if ev is None else "chat no longer watched" if chat not in self.transport.mode
                   else "its reply was already going out" if row["state"] == "sending"
                   else f"unfinished after {row['resumed']} restarts" if row["resumed"] >= MAX_RESUMES else "")
            if why:
                log(f"[{chat}] not resumed: {why}")
                self.delivery.settle((row["id"],), dropped=True)
                continue
            # _resumed: it is in the history already
            self._enqueue({**ev, "_inbox": row["id"], **({"_resumed": True} if ev.get("_row_id") else {})})
            back += 1
        if back:
            log(f"resuming {back} message(s) the last stop left unfinished")

    def close(self):
        """The bot is stopping: nothing more goes out, and what is unfinished stays in the inbox."""
        self.delivery.closing.set()

    def on_ready(self, first, at):
        """The transport can send now (local: a send context was captured from a manual send; `first`: the
        activation send after WeChat started, which is kept out of the history). Sends what was held."""
        if first:
            self.activation_seed_at = at
        threading.Thread(target=self.delivery.flush_pending, name="flush", daemon=True).start()

    def _on(self, chat, ev):
        return self.store.is_on(chat, ev.get("reply"))

    def _stopped(self):
        """`touch data/STOP` pauses every reply."""
        return os.path.exists(os.path.join(HOME, self.r.get("stop_file", "data/STOP")))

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
            lambda url, s, video_path=None: self.store.add_brief(
                row_id, s, about="" if len(urls) == 1 else f"{url[:40]}…", video_path=video_path),
            chat=chat, local_id=ev.get("local_id"), allow_video=not self.dry_run and fresh,
            steps=self._steps(row_id, ev),
            article=(lambda: self.transport.read_article(ev["message_id"])) if c_url and ev.get("message_id") else None,
        )
        return done if fresh else None

    def _steps(self, row_id, ev):
        """The steps of one background reading of a message (runtime.Steps). Those of all its readings are kept in its
        meta as `progress`, for the /agent chat view's chain."""
        def save(progress):
            try:
                self.store.append_text(row_id, "", progress=progress)
            except Exception as e:  # bookkeeping must not break the reading
                log(f"progress of msg {row_id} not saved: {type(e).__name__}: {e}")
        return ev.setdefault("_progress", runtime.SharedSteps(save)).steps()

    def _describe_channel(self, chat, row_id, ev):
        """Channels (视频号) short video in a 开启 message: download, decrypt, and summarize in the
        background, then append 简介 to bot.db (history and memory). Returns a completion Event, or None."""
        finder = ev.get("finder")
        if not finder or self.dry_run or not self._fresh(ev):
            return None
        return channels.describe(
            self.transport.finder_downloader(finder), chat, ev.get("local_id"), finder, chat_models_cfg(self.cfg, chat, resolved=self.profiles),
            lambda s, path: self.store.add_brief(row_id, s, video_path=path),
            steps=self._steps(row_id, ev),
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
                self.store.replace_text(row_id, prefix + head + media_quote_note(ev))
            self.store.add_brief(row_id, s, video_path=path)

        return videos.describe_video(self.transport.video_downloader(video), chat, ev.get("local_id"), video,
                                     chat_models_cfg(self.cfg, chat, resolved=self.profiles), on_done,
                                     steps=self._steps(row_id, ev))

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
            updated = {**file_req, **{k: res[k] for k in ("pages", "slides", "sheets", "path", "size") if res.get(k)}}
            ev["file"] = updated
            ev["_text"] = disp = format_file(updated, summary=summary)
            brief = " ".join((summary or "").split())
            self.store.replace_text(row_id, prefix + disp, file=updated, briefs=[brief] if brief else None)

        done = files.describe(
            file_req, lcfg, mcfg, on_done,
            chat=chat, local_id=ev.get("local_id"), steps=self._steps(row_id, ev),
        )
        return done if fresh else None

    def _describe_record(self, chat, row_id, ev):
        """The pictures of a forwarded chat record in a 开启 message: read together in the background, their 简介
        appended to bot.db. Returns a completion Event, or None."""
        if not ev.get("record") or self.dry_run or not self._fresh(ev):
            return None
        return records.describe(
            ev["record"], ev.get("title") or "", chat_llm_cfg(self.cfg, chat, resolved=self.profiles), self.cfg,
            lambda s: self.store.add_brief(row_id, s), chat=chat, steps=self._steps(row_id, ev))

    @staticmethod
    def _addressed(ev):
        return bool(ev.get("mentions_me") or ev.get("quotes_me"))

    def _to_bot(self, events) -> bool:
        """Whether one of these messages is said to the bot: any in a 1:1 chat."""
        return any(not ev.get("is_group") or self._addressed(ev) for ev in events)

    def _session(self, chat, events):
        """What is under way in the chat (features.Session, or None), and which of these messages it takes. A bare
        "@小满" counts for what its sender says beside it."""
        called = {ev.get("sender") for ev in events if ev.get("mentions_me") and ev.get("type") == "text"
                  and not MENTION.sub("", ev.get("text") or "").strip()}
        return (None, []) if self.dry_run else features.session_on(
            self.cfg, self.store, chat, self.profiles, events,
            lambda ev: self._to_bot([ev]) or ev.get("sender") in called)

    @staticmethod
    def _to(events):
        """Whom a group reply to these messages answers, if they are one sender's: their next message is a follow-up
        (_follows_bot)."""
        senders = {ev.get("sender") for ev in events}
        return senders.pop() if events[-1].get("is_group") and len(senders) == 1 else None

    def _group_wait(self, chat, batch):
        """An unprompted group turn waits `wait_seconds` after the last message instead of the debounce:
        people get the first chance to answer each other, and what they say lands in the same batch.
        No wait for someone answering the bot's reply to them (a follow-up): the judge still decides.
        Nor while a Session is on, except for [reply] max_per_minute: it answers what came meanwhile together, since a
        guess left out would never be answered."""
        ev = batch[-1]
        g = chat_group_cfg(self.cfg, chat, resolved=self.profiles)
        if self._on(chat, ev) and self._session(chat, batch)[0]:
            wait = self.store.reply_wait(chat, int(self.r.get("max_per_minute", 6)), time.time())
            return max(wait, float(self.r.get("debounce_seconds", 2))) if wait > 0 else 0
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
            if first.get("is_self") or first.get("_rp_handled"):
                self._record_only(chat, first)
                last = last if first.get("is_self") else first
                continue
            batch = [first]
            thanks = []
            self._take(chat, batch[0], self._ingest)
            while not self._parse_command(batch[-1]):  # a burst gets one reply; commands take effect right away
                try:
                    debounce = float(self.r.get("debounce_seconds", 2))
                    ev = q.get(timeout=self._group_wait(chat, batch) or debounce)
                except queue.Empty:
                    break
                if ev.get("_kind") == "red_packet_thank":
                    thanks.append(ev)
                    continue
                if ev.get("is_self") or ev.get("_rp_handled"):
                    self._record_only(chat, ev)
                    continue
                batch.append(ev)
                self._take(chat, ev, self._ingest)
            last = batch[-1]
            try:
                self._respond(chat, batch)
            except Exception as e:
                log(f"[{chat}] reply failed: {type(e).__name__}: {e}")
            self.delivery.settle(self._turn(batch))
            for tk in thanks:
                try:
                    self._thank_red_packet(chat, tk)
                except Exception as e:
                    log(f"[{chat}] red packet thank failed: {type(e).__name__}: {e}")

    def _take(self, chat, ev, ingest):
        """Record one message. One that can't be (bot.db busy) must not take the chat's worker down with it: it is left
        out of this turn, and stays in the inbox for the next start."""
        try:
            ingest(chat, ev)
        except Exception as e:
            log(f"[{chat}] message {ev.get('local_id')} not recorded: {type(e).__name__}: {e}")
            ev["_skip"] = True
            ev.pop("_inbox", None)

    def _record_only(self, chat, ev):
        """A message that never gets a reply: sent by hand from the bot's account, or a red packet the grabber took
        over."""
        self._take(chat, ev, self._ingest_self if ev.get("is_self") else self._ingest)
        self.delivery.settle(self._turn([ev]))

    def _add(self, chat, ev, role, text, image, at, is_on, **meta) -> int:
        """Write a message to the history, long-term memory and its inbox row at once: a restart must neither miss it
        nor record it twice."""
        with self.store.transaction():
            row_id = self.store.add(chat, role, text, image, at=at, **meta)
            self._memorize(chat, row_id, at, role, text, is_on=is_on)
            if ev.get("_event"):
                self.store.event_recorded(ev["_event"], row_id)
            if ev.get("_inbox"):
                self.store.inbox_update(ev["_inbox"], self._kept(ev, _row_id=row_id))
        return row_id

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
                              self._stt_terms(chat), on_heard=lambda rec: self._keep_heard(ev, rec))
            if not on and ev["type"] == "voice" and ev.get("voice_path"):
                ev["_heard"] = spot_offline(ev, self.cfg)
            return seen
        except Exception as e:
            log(f"[{chat}] understand {ev.get('local_id')} failed: {type(e).__name__}: {e}")
            return f"[{ev['type']}]", None

    def _keep_heard(self, ev, rec):
        try:
            if ev.get("_event"):
                self.store.event_heard(ev["_event"], rec)
        except Exception as e:  # bookkeeping must not cost the transcription
            log(f"[{ev['chat']}] stt {ev.get('local_id')} not kept: {type(e).__name__}: {e}")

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
        `quoted`, which the chat view shows (the event was kept before this)."""
        q = ev.get("quote") or {}
        if not q.get("server_id") or not (text := self.store.said(chat, q["server_id"])):
            return {}
        ev["quote"] = {k: v for k, v in q.items() if k != "server_id"} | {"text": text}
        return {"quoted": text}

    def _ingest_self(self, chat, ev):
        """Manual message sent from the dedicated bot account: record into history & memory while 开启,
        never trigger a reply loop. The activation send is skipped."""
        if ev.get("_resumed") or self._activation_send(chat, ev) or not self._on(chat, ev):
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
        row_id = self._add(chat, ev, "assistant", text, image, at, True, local_id=ev.get("local_id"),
                           type=ev.get("type"), manual=True, **server_id(ev), **quoted, **({"file": fmeta} if fmeta else {}),
                           **_refs(ev))
        log(f"[{chat}] (self) -> {text[:80]!r}")
        self._describe_links(chat, row_id, seen[0], ev)
        self._describe_file(chat, row_id, ev)
        self._describe_record(chat, row_id, ev)
        self._describe_channel(chat, row_id, ev)
        self._describe_video(chat, row_id, ev)
        self._describe_emoji(chat, row_id, ev)

    def _ingest(self, chat, ev):
        on = self._on(chat, ev)
        if ev.get("_resumed"):  # recorded before a restart: at most what it shares is still to be read
            if self.store.briefs(ev["_row_id"]):
                ev["_video_ok"] = ev.get("type") == "video"
            elif on:
                self._read_shared(chat, ev)
            return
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
        text = self._prefix(ev) + text  # who said it, for the LLM
        quoted = {**named, **(self._look_up_quote(chat, ev) if on else {})}
        text += media_quote_note(ev)
        at = self._at(chat, ev) if on else ev["time"]
        fmeta = ({**ev["file"], "time": ev.get("time"), "chat": chat, "local_id": ev.get("local_id")}
                 if isinstance(ev.get("file"), dict) else None)
        rid = self._add(chat, ev, "user", text, image, at, on, local_id=ev["local_id"], type=ev["type"],
                        **server_id(ev), **quoted, **({"file": fmeta} if fmeta else {}), **_refs(ev))
        with ev.setdefault("_rp_lock", threading.Lock()):  # what a red packet's worker saved before the row
            ev["_row_id"] = rid
            rp_suf, rp_meta = ev.pop("_rp_pending_suffix", ""), ev.pop("_rp_pending_meta", {})
        if rp_suf or rp_meta:
            self.store.append_text(rid, rp_suf, **rp_meta)
            red_packet.touch_live()
        log(f"[{chat}] <- {text[:80]!r}" + (" +image" if image else ""))
        if on:  # 关闭 chats stay offline: nothing is fetched for them
            self._read_shared(chat, ev)

    @staticmethod
    def _prefix(ev) -> str:
        """Who said it, in front of a group message's line in the history."""
        return f"{ev.get('sender_name') or ev.get('sender')}：" if ev.get("is_group") else ""

    def _read_shared(self, chat, ev):
        """Read what a recorded message shares (link, file, video, sticker, chat record) in the background; _respond waits for it."""
        rid, prefix = ev["_row_id"], self._prefix(ev)
        d_link = self._describe_links(chat, rid, ev["_text"], ev)
        d_file = self._describe_file(chat, rid, ev, prefix=prefix)
        d_media = (self._describe_record(chat, rid, ev)
                   or self._describe_channel(chat, rid, ev)
                   or self._describe_video(chat, rid, ev, prefix=prefix)
                   or self._describe_emoji(chat, rid, ev, prefix=prefix))
        if done := [d for d in (d_media, d_link, d_file) if d is not None]:
            ev["_media_done"] = done  # wait for in-flight video / sticker / link / file summary before replying

    def _respond(self, chat, batch):
        live = [ev for ev in batch if not ev.get("_skip")]
        if not live:
            return
        session, mine = self._session(chat, live)
        if self._command(chat, live, fresh=self._fresh(live[-1])):
            self._forget(mine)  # sent along with the command: nobody looks whether they were moves
            return
        if not self._on(chat, live[-1]):  # 关闭: record only, no LLM
            return
        group = live[-1].get("is_group", False)
        profiles = self.profiles
        gcfg = chat_group_cfg(self.cfg, chat, resolved=profiles) if group else {}
        addressed = self._to_bot(live)
        if not addressed and not session and not gcfg.get("auto"):
            return  # group: recorded as context; answered only when this account is @-mentioned
        if self._stopped():  # paused: don't hold this chat's worker for a video summary first
            log(f"[{chat}] stop file present; not replying")
            return
        # wait briefly for any in-flight video / sticker / link summary when we are about to
        # reply or judge, so history() already includes its enriched text. Before the backlog / rate checks
        # below, so they see the time we actually reply at.
        waits = [d for ev in live for d in ev.get("_media_done") or ()]
        if waits and (addressed or not session and any(self._eligible(ev) or ev.get("type") in ("video", "emoji") for ev in live)):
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
        if self.store.replies_since(chat, now - 60) >= (limit := int(self.r.get("max_per_minute", 6))):
            if not session:
                log(f"[{chat}] rate limit reached; not replying")
                return
            if self.delivery.closing.wait(self.store.reply_wait(chat, limit, now)):  # a push came in between
                return
            now = time.time()
        # context starts at the last 开启: nothing said while the chat was off reaches the LLM
        since = max(now - float(self.r.get("history_hours", 12)) * 3600, self.store.history_floor(chat))
        history = self._with_quoted(chat, self.store.history(chat, since), since)
        lcfg = chat_llm_cfg(self.cfg, chat, resolved=profiles)
        tz = chat_timezone(self.cfg, chat, resolved=profiles)
        answered = False
        if session:
            ctx = self._context(chat, lcfg, profiles, history, live=mine, group=group, addressed=addressed, now=now, tz=tz)
            taken = self._session_turn(session, ctx)
            if taken:
                live = [ev for ev in live if not any(ev is t for t in taken)]
                if not live:
                    return
                answered, addressed = True, self._to_bot(live)
            # talk among themselves meanwhile is let be; only when it names the bot is the judge asked, as at any time
            if not addressed and not (gcfg.get("auto") and any(
                    n in (ev.get("_text") or "") for n in (*(gcfg.get("names") or ()), *ctx.bot_names) if n for ev in live)):
                return
        if answered:  # a second message: it waits for [reply] max_per_minute, and sees the first
            if wait := self.store.reply_wait(chat, limit, time.time()):
                if self.delivery.closing.wait(wait):
                    return
            now, rest = time.time(), {ev.get("_row_id") for ev in live}
            history = sorted(self._with_quoted(chat, self.store.history(chat, since), since),
                             key=lambda h: h.get("id") in rest)  # what is still to be answered last
        to = self._to(live)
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
        if answered:
            extra = (extra + "\n" if extra else "") + REST_HINT
        members = self._members(chat)
        if group and members:
            extra = llm.MEMBERS_HEAD + "\n" + members + ("\n" + extra if extra else "")
        reply_cfg = lcfg
        if not auto and (effort := str(self.r.get("think_effort", "high") or "")) and _asks_to_think(live):
            reply_cfg = _thinking_cfg(lcfg, effort)  # asked to think: this turn only, same model
            eff = reply_cfg["models"]["reply"].get("effort") or effort
            log(f"[{chat}] deep think: reasoning effort {eff} for this reply")
        providers = ([self.memory] if self.memory else []) + features.reply_features()
        sent = self._run_turn(
            chat, lcfg, profiles, history, live=live, group=group, addressed=addressed, auto=auto, now=now, tz=tz,
            to=to, extra=extra, providers=providers, reply_cfg=reply_cfg,
            usage_kw={"feature": "reply", "action": "auto" if auto else ("mention" if group else "direct"), "chat": chat},
            typing=True, get_quote=(lambda: self._quote_for(chat, live, addressed, gcfg)) if group else None,
            log_llm=True, turn=self._turn(live),
        )
        if not sent and auto:
            self._record(chat, live, None, "reply model backed out")

    def _forget(self, events):
        """Keep these messages out of long-term memory."""
        self.store.drop_memory_raw([ev["_row_id"] for ev in events if ev.get("_row_id")])

    def _session_turn(self, session, ctx) -> list[dict]:
        """Let what is under way answer the new messages. Returns those it took."""
        chat, live, t = ctx.chat, ctx.live_batch, time.time()
        try:
            with self._typing(chat, ctx.is_group):
                r = session.take(ctx)
        except Exception as e:
            r, error = None, f"{type(e).__name__}: {e}"
        else:
            error = r.error if r else ""
        if error:
            log(f"[{chat}] {session.id} failed: {error}")
            self._record(chat, live, None, None, error=error)
        # what it could not tell apart is kept out of memory too: it may have been a move
        self._forget(live if error else r.taken if r else ())
        if r is None:
            return []
        now = time.time()
        log(f"[{chat}] {session.id} {now - t:.1f}s -> {r.text[:80]!r}")
        self.delivery.deliver(chat, r.text, memorize=r.remember, to=self._to(r.taken), on_sent=r.on_sent,
                              turn=self._turn(r.taken), session=True, quote=self._quote(r.quote) if r.quote else None,
                              progress={"state": "done", "at": now, "steps": [{**r.step, "start": t, "end": now, "state": "ok"}]})
        return r.taken

    def _context(self, chat, lcfg, profiles, history, *, live=(), group=False, addressed=True, auto=None, now=0.0, tz=None,
                 to=None) -> features.TurnContext:
        """What a turn's features are told of it."""
        contacts = getattr(self.transport, "contacts", None)
        my_names_fn = getattr(self.transport, "my_names", None)
        bot_names = tuple(my_names_fn()) if callable(my_names_fn) else ()

        def _member_names(uid: str) -> tuple[str, ...]:
            if not contacts or not uid:
                return ()
            if hasattr(contacts, "member_aliases"):
                return contacts.member_aliases(chat, uid)
            if hasattr(contacts, "member_name"):
                nm = contacts.member_name(chat, uid)
                return (nm,) if nm and nm != uid else ()
            nm = contacts.name(uid)
            return (nm,) if nm and nm != uid else ()

        return features.TurnContext(
            cfg=self.cfg, lcfg=lcfg, chat=chat, profiles=profiles, history=history, live_batch=list(live),
            is_group=group, addressed=addressed, unprompted=bool(auto), to_bot=auto == "bot", now=now, tz=tz,
            dry_run=self.dry_run,
            store=self.store, can_send_images=self.transport.can_send_images,
            can_send_stickers=self.transport.can_send_stickers,
            can_quote=group and self.transport.can_quote and chat_group_cfg(self.cfg, chat, resolved=profiles).get("quote_reply", True),
            media_downloader=self._media_downloader,
            delivery=features.DeliveryHooks(
                deliver_images=self.delivery.deliver_images,
                deliver_text=self.delivery.deliver,
                is_stopped=self._stopped,
                is_chat_on=lambda c: self.store.is_on(c, self.transport.mode.get(c)),
            ),
            reply_to=to,
            member_names=_member_names if contacts is not None else None,
            group_members=(lambda: contacts.members(chat)) if hasattr(contacts, "members") else None,
            bot_names=bot_names,
        )

    def _run_turn(self, chat, lcfg, profiles, history, *, live=(), group=False, addressed=True, auto=None, now=0.0,
                  tz=None, to=None, extra=None, providers=(), extra_contribs=(), reply_cfg=None, usage_kw=None,
                  typing=False, get_quote=None, log_llm=False, turn=()) -> bool:
        """Run one reply-model turn through the TurnContext/TurnContribution protocol and deliver its outcome.
        Returns whether the model had something to say (it may have been dropped: Delivery.blocked)."""
        ctx = self._context(chat, lcfg, profiles, history, live=live, group=group, addressed=addressed, auto=auto, now=now,
                            tz=tz, to=to)
        # the 正在回复 bubble and the chain of tool calls in the chat view (wxbot/infra/reply_steps.py)
        steps = reply_steps.ReplySteps(chat)
        contribs = list(extra_contribs) + [p.prepare_turn(ctx) for p in providers]
        assembled = features.assemble_turn(contribs, base_guide=extra, wrap_handlers=steps.wrap)
        reply_kw = {"tz": tz, "context": assembled.context or None, "silent": prompts.SILENT,
                    **({"tools": assembled.specs, "tool_handlers": assembled.handlers} if assembled.specs else {}),
                    **({"max_tool_rounds": assembled.tool_rounds} if assembled.tool_rounds else {})}
        try:
            t = time.monotonic()
            with usage.scope(**(usage_kw or {})), (self._typing(chat, group) if typing else contextlib.nullcontext()):
                raw_text = prompts.reply(reply_cfg or lcfg, history, group=group, extra=assembled.guide or None,
                                         trace=steps, **reply_kw)
                declined = raw_text == prompts.SILENT
                outcome = features.finish_turn(contribs, features.TurnOutcome(text="" if declined else raw_text), declined)
            if log_llm:
                log(f"[{chat}] llm {time.monotonic() - t:.1f}s -> {outcome.text[:80]!r}"
                    + (f" +{len(outcome.images)} image(s)" if outcome.images else "")
                    + (f" +{len(outcome.after_send)} task(s)" if outcome.after_send else "")
                    + (f" +{len(outcome.stickers)} sticker(s)" if outcome.stickers else "")
                    + (f" (unprompted, {auto})" if auto else ""))
            sent = bool(outcome.text or outcome.images or outcome.stickers)
            if why := self.delivery.blocked(chat):  # STOP or 关闭 while the model was writing: no task starts either
                log(f"[{chat}] reply dropped: {why}")
                return sent
            if sent:
                quote = get_quote() if (outcome.text and get_quote) else None
                self.delivery.deliver(chat, outcome.text, auto=auto, images=outcome.images, stickers=outcome.stickers,
                                      to=to, progress=steps.progress(), quote=quote,
                                      on_sent=outcome.on_delivered or None, turn=turn)
            for cb in outcome.after_send:
                cb()
            return sent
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
        return self._quote(target)

    @staticmethod
    def _quote(target) -> dict:
        """deliver()'s `quote` of a message."""
        # a quote reply's own words, without the line for what it quotes in turn
        text = " ".join(((target.get("text") if target.get("quote") else "") or target.get("_text") or "").split())
        who = target.get("sender_name") or ""
        return {"message_id": target["message_id"], "server_id": target["server_id"],
                "sender": "" if who == target.get("sender") else who, "text": text if len(text) <= 100 else text[:100] + "…"}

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
                w.put({"_kind": "red_packet_thank", "chat": chat, "is_group": ev.get("is_group", False),
                       "sender": ev.get("sender") or "", "sender_name": ev.get("sender_name") or ev.get("sender") or "",
                       "yuan": yuan, "wishing": wishing, "time": time.time(), "reply": ev.get("reply")})

    def _thank_red_packet(self, chat: str, tk: dict):
        """Optional brief in-character thank-you after claiming a red packet (`reply_after = 'llm'`)."""
        if not self._on(chat, tk) or self._stopped():
            return
        now = time.time()
        if self.store.replies_since(chat, now - 60) >= int(self.r.get("max_per_minute", 6)):
            return
        profiles, group = self.profiles, bool(tk.get("is_group"))
        since = max(now - float(self.r.get("history_hours", 12)) * 3600, self.store.history_floor(chat))
        history = self.store.history(chat, since)
        lcfg, tz = chat_llm_cfg(self.cfg, chat, resolved=profiles), chat_timezone(self.cfg, chat, resolved=profiles)
        extra = red_packet.thank_prompt(tk, group)
        if group and (members := self._members(chat)):
            extra = llm.MEMBERS_HEAD + "\n" + members + "\n" + extra
        to = tk.get("sender") if group and tk.get("sender") else None
        extra_contribs = [features.TurnContribution(context=self.memory.memory_data(chat, now=now))] if self.memory else []
        providers = [ef] if (ef := features.reply_feature("emoji")) else []
        self._run_turn(chat, lcfg, profiles, history, group=group, now=now, tz=tz, to=to, extra=extra,
                       providers=providers, extra_contribs=extra_contribs,
                       usage_kw={"feature": "red_packet", "action": "thank", "chat": chat})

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

    def _summarize(self, chat, now, manual=False, turn=()):
        """Post a summary of the group chat since the last one (mostly transcribed voices). turn: of who asked."""
        profiles = self.profiles
        scfg = chat_summary_cfg(self.cfg, chat, resolved=profiles)
        gcfg = chat_group_cfg(self.cfg, chat, resolved=profiles)
        lcfg = chat_llm_cfg(self.cfg, chat, resolved=profiles)
        since = self._summary_since(chat, now, scfg)
        rows = self.store.history(chat, since)
        said = [h for h in rows if h["role"] == "user"]
        if len(said) < (2 if manual else 1):  # manual: the request itself is one of them
            if manual:
                self.delivery.deliver(chat, "上次总结之后还没有新的聊天，暂时没什么可总结的。", turn=turn)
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
        self.delivery.deliver(chat, head + "\n" + text, turn=turn, summary=voices, upto=upto)

    # ---- unprompted group turns --------------------------------------------
    @staticmethod
    def _eligible(ev):
        """Could this message, on its own, be worth an unprompted word? Free filter before the judge."""
        if ev.get("at_others"):
            return False
        kind, text = ev.get("type"), ev.get("_text") or ""  # what understand() made of it, no "name：" prefix
        if kind == "text":
            return bool(text.strip())
        if kind == "voice":  # transcribed only: "[语音] …", not "[语音]" / "[语音，无法识别]"
            return text.startswith("[语音] ") and bool(text[len("[语音] "):].strip())
        return (kind == "image" or (kind == "video" and bool(ev.get("_video_ok")))
                or (kind == "emoji" and bool(ev.get("_emoji_ok"))))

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
        """Keep the judge's verdict with the burst's last message, for the chat view and for tuning. error: the judge
        itself failed (no verdict)."""
        rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "ids": [ev.get("local_id") for ev in live],
               "verdict": verdict, "skipped": skipped, **({"error": error} if error else {})}
        try:
            if live[-1].get("_event"):
                self.store.event_decided(live[-1]["_event"], rec)
        except Exception as e:
            log(f"[{chat}] could not record decision: {type(e).__name__}: {e}")

    def _parse_command(self, ev):
        """Return 'on' / 'off' / 'summary' if `ev` is a control command, else None."""
        if ev.get("_skip"):
            return None
        chat, profiles = ev.get("chat") or "", self.profiles
        names = chat_group_cfg(self.cfg, chat, resolved=profiles).get("names") or []
        summary_words = chat_summary_cfg(self.cfg, chat, resolved=profiles).get("words", ["总结", "总结一下"])
        on_words, off_words = switch_words(self.cfg)
        heard = ev.get("_heard") or ev.get("_text") or ""  # a voice: "[语音] <what was heard>"
        return command(ev, heard[len("[语音] "):] if heard.startswith("[语音] ") else None,
                       on_words, off_words, names, summary_words)

    def _summary_targets_content(self, chat, live, ev) -> bool:
        return deep_analysis.summary_targets_content(
            self.cfg, chat, live, ev, resolved=self.profiles, can_send=self.transport.can_send_images,
            store=self.store,
            summary_since=lambda: self._summary_since(chat, ev["time"], chat_summary_cfg(self.cfg, chat, resolved=self.profiles)),
        )

    def _command(self, chat, live, fresh):
        """开启 / 关闭: a whole text message in a 1:1 chat, "@<me> 开启" in a group, or the same said in a voice
        ("小助手 开启"; while off, heard only with [stt] offline — see spot_offline). Persistent (survives a
        restart); the confirmation is a fixed text, not the LLM. Returns True when the batch's last
        command was handled."""
        g = chat_group_cfg(self.cfg, chat, resolved=self.profiles)
        names = g.get("names") or []
        cmd = next(((k, ev) for ev in reversed(live) if (k := self._parse_command(ev))), None)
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
                self.delivery.deliver(chat, "现在是关闭状态，语音没有转成文字，没法总结。" + self._reopen_hint(True, names),
                                      memorize=False, allow_off=True, turn=self._turn(live))
            elif self.store.replies_since(chat, time.time() - 60) < int(self.r.get("max_per_minute", 6)):
                self._summarize(chat, time.time(), manual=True, turn=self._turn(live))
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
            self.delivery.deliver(chat, ack, at=max(time.time(), ev["time"] + 0.6) if on else None,
                                  memorize=on, allow_off=not on, turn=self._turn(live))
        return True

    def _reopen_hint(self, group, names) -> str:
        """How a 关闭 chat is switched back on. A spoken 开启 only counts when [stt] offline hears 关闭 chats."""
        spoken = stt.settings(self.cfg)["offline"]
        if group:
            return "@我 说「开启」" + (f"，或者发语音说「{names[0] if names else '我的名字'} 开启」" if spoken else "") + "。"
        return "发「开启」（文字或语音）再打开。" if spoken else "发「开启」再打开。"

    def deliver_proactive(self, chat, text, source="proactive", **meta) -> str:
        return self.delivery.deliver_proactive(chat, text, source=source, **meta)
