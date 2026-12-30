"""Outbound delivery for replies, images, image sets, stickers, and proactive messages, with NotReady hold/retry."""
import contextlib
import os
import threading
import time

from ..core.config import is_group_chat
from ..core.log import log
from ..core.notify import notice
from ..features import people, svg
from ..infra import webrender
from ..media import emoticons
from ..media import svg as svg_media
from ..transport import NotReady, Unsupported


def server_id(d: dict) -> dict:
    """WeChat's ID of a message, kept with it: a photo or sticker sent as a reply names what it answers by this."""
    return {"server_id": str(d["server_id"])} if d.get("server_id") else {}


class Delivery:
    MAX_SET = 9  # WeChat sends (and merges) at most nine pictures at a time

    def __init__(self, store, transport, get_reply_cfg, is_stopped, memorize, *, dry_run: bool = False):
        self.store = store
        self.transport = transport
        self.get_reply_cfg = get_reply_cfg
        self.is_stopped = is_stopped
        self.memorize = memorize
        self.dry_run = dry_run
        self.pending = {}  # chat -> (created, text, meta): replies held until a send context exists
        self.pending_moves = {}  # the same, of a Session: neither takes the other's place
        self.lock = threading.Lock()
        self.closing = threading.Event()  # the bot is stopping: nothing more goes out, the inbox stays as it is

    @staticmethod
    def _run_callbacks(chat, callbacks, label: str = "on_sent") -> None:
        if callbacks is None:
            return
        cbs = [callbacks] if callable(callbacks) else list(callbacks)
        for cb in cbs:
            if not callable(cb):
                continue
            try:
                cb()
            except Exception as e:
                log(f"[{chat}] {label} callback failed: {type(e).__name__}: {e}")

    def blocked(self, chat, allow_off=False) -> str:
        """Why nothing may go out to `chat` right now ("" when it may): the bot is stopping, a STOP file, a chat no
        longer watched or switched 关闭. Asked at the moment of sending: writing a reply takes seconds to minutes, and any of these can
        change meanwhile. allow_off: the bot's own word about being off."""
        if self.closing.is_set():
            return "the bot is stopping"
        if self.is_stopped():
            return "stop file present"
        mode = self.transport.mode.get(chat)
        if mode is None:
            return "chat no longer watched"
        if not allow_off and not self.store.is_on(chat, mode):
            return "chat switched off"
        return ""

    # ---- the turn a reply ends: the inbox rows of the messages it answers (Store.inbox_add) ----
    def _mark(self, turn, state: str) -> None:
        if turn:
            try:
                self.store.inbox_mark(turn, state)
            except Exception as e:  # bookkeeping must not cost the reply
                log(f"inbox: {len(turn)} message(s) not marked {state}: {type(e).__name__}: {e}")

    def settle(self, turn, dropped: bool = False) -> None:
        """These messages' turn is over: a restart leaves them alone. Not while their reply is held (unless it was
        dropped), nor once the bot is stopping: what it had not finished is for the next start."""
        if turn and not self.closing.is_set():
            try:
                self.store.inbox_done(turn, held=dropped)
            except Exception as e:
                log(f"inbox: {len(turn)} message(s) not cleared: {type(e).__name__}: {e}")

    def _hold(self, chat, created, text, meta) -> None:
        """Keep a reply until the transport can send: the newest one per chat. The one it replaces hands over its
        turn, so a restart meanwhile answers all of these messages together."""
        new = (created, text, meta)
        pending = self.pending_moves if meta.get("session") else self.pending
        with self.lock:
            cur = pending.get(chat)
            keep, other = (new, cur) if cur is None or created >= cur[0] else (cur, new)
            if other:
                keep[2]["turn"] = (*other[2].get("turn", ()), *keep[2].get("turn", ()))
            pending[chat] = keep
        self._mark(meta.get("turn"), "held")

    def deliver(self, chat, text, auto=None, at=None, memorize=True, stickers=None, images=None,
                held_at=None, allow_off=False, quote=None, on_sent=None, turn=(), session=False, **meta):
        """Dropped when `blocked`; a reply whose text is out is finished, with its pictures and stickers.
        memorize=False: a reply sent while the chat is 关闭 (the off confirmation, "现在是关闭状态…"),
        kept in the history but out of long-term memory, like everything else said while off. A text: what memory
        keeps in place of the reply's words.
        quote: the message the text replies to (_quote_for). session: a Session's answer.
        on_sent: called once the reply has reached the chat: its text, or for a reply of pictures alone the first
        picture, or the words sent in its place.
        turn: the inbox rows of the messages it answers. From here on a restart does not answer them again, unless
        the reply is held (nothing went out)."""
        if why := self.blocked(chat, allow_off):
            log(f"[{chat}] not sent: {why}")
            return
        self._mark(turn, "sending")
        if not text:
            if images:
                self.deliver_images(chat, images, auto=auto, memorize=memorize, stickers=stickers,
                                    held_at=held_at, allow_off=allow_off, on_sent=on_sent, turn=turn, **meta)
            elif stickers:
                self.deliver_stickers(chat, stickers, auto=auto, memorize=memorize, to=meta.get("to"),
                                      progress=meta.get("progress"))
            return
        if self.dry_run:
            log(f"[{chat}] (dry run) would send {text!r}")
            self.deliver_images(chat, images or (), auto=auto, memorize=memorize, to=meta.get("to"), paired=True)
            self.deliver_stickers(chat, stickers or (), auto=auto, memorize=memorize, to=meta.get("to"))
            return
        try:
            r = self.transport.send_text(chat, text, **({"quote": quote} if quote else {}))
        except NotReady as e:
            self._hold(chat, held_at if held_at is not None else time.time(), text,
                       {"auto": auto, "at": at, "memorize": memorize, "stickers": stickers, "images": images,
                        "allow_off": allow_off, "quote": quote, "on_sent": on_sent, "turn": turn, "session": session, **meta})
            log(f"[{chat}] held: {e}")
            notice(self.transport.held_notice)
            return
        except Exception as e:  # ambiguous: never retry, a duplicate is worse than a gap
            log(f"[{chat}] send failed, not retried: {type(e).__name__}: {e}")
            return
        uncertain = bool(r.get("uncertain"))
        self._record_sent(chat, text, r, at, memorize=False if uncertain else memorize, auto=auto or None,
                          **({"uncertain": True} if uncertain else {}),
                          quote={k: quote[k] for k in ("sender", "text")} if quote and r.get("quoted") else None, **meta)
        self._run_callbacks(chat, on_sent)
        log(f"[{chat}] -> {'uncertain' if uncertain else 'sent'} ({r.get('detail')})")
        if images:  # with the text uncertain too: a picture is no duplicate, and the reply is little without it
            self.deliver_images(chat, images, auto=auto, memorize=memorize, to=meta.get("to"), paired=True,
                                held_at=held_at, allow_off=allow_off)
        if stickers and not uncertain:
            self.deliver_stickers(chat, stickers, auto=auto, memorize=memorize, to=meta.get("to"))

    def deliver_images(self, chat, images, auto=None, memorize=True, stickers=None, to=None, progress=None,
                       paired=False, held_at=None, allow_off=False, on_sent=None, turn=(), **_extra) -> int:
        """Send rendered images (SVG drawings or deep-analysis long reports); each is saved under data/media/
        and recorded in bot.db. Images marked `in_set` (the pages of one long report) go out in one batch,
        merged as one set from three on, where the transport can. When the transport can't send now, this image
        and the rest are held. on_sent, turn: as in deliver(), for pictures without a text; both are over with the
        first picture that went out (turn: or may have)."""
        images = list(images)
        if len(images) > 1 and all(getattr(i, "in_set", False) for i in images) and not self.dry_run:
            done = self.deliver_image_set(chat, images, auto=auto, memorize=memorize, to=to, progress=progress,
                                          paired=paired, held_at=held_at, allow_off=allow_off, on_sent=on_sent,
                                          turn=turn)
            if done is not None:
                if stickers:
                    self.deliver_stickers(chat, stickers, auto=auto, memorize=memorize, to=to)
                return done
        sent_count = 0
        for idx, img in enumerate(images):
            is_report = bool(getattr(img, "deep_analysis", False))
            save_prefix = getattr(img, "save_prefix", None)
            log_tag = getattr(img, "log_tag", None)
            desc = getattr(img, "history_text", "") or svg.image_desc(img.title)
            tag = log_tag or ("report image" if is_report else "svg image")
            if self.dry_run:
                log(f"[{chat}] (dry run) would send {tag} {img.width}x{img.height} ({desc[:80]})")
                sent_count += 1
                continue
            try:
                if getattr(img, "ephemeral", False):  # shows someone's data that must not stay on disk
                    path = None
                elif save_prefix:
                    path = webrender.save_png(img.png, prefix=save_prefix)
                elif is_report:
                    path = webrender.save_png(img.png, prefix="report")
                else:
                    path = svg_media.save_svg_png(img.png)
            except OSError as e:
                log(f"[{chat}] save {tag} failed: {type(e).__name__}: {e}")
                on_sent, turn = self._send_instead(chat, img, auto=auto, memorize=memorize, to=to, on_sent=on_sent), ()
                continue
            name = os.path.basename(path) if path else f"{save_prefix or 'image'}.png"
            try:
                r = self.transport.send_image(chat, img.png, mime="image/png", filename=name)
            except NotReady as e:
                self._unlink(path)
                self._hold_images(chat, images[idx:], e, auto=auto, memorize=memorize, stickers=stickers, to=to,
                                  progress=progress, paired=paired or idx > 0, held_at=held_at, allow_off=allow_off,
                                  on_sent=on_sent, turn=turn)
                return sent_count + 1
            except Unsupported as e:
                self._unlink(path)
                log(f"[{chat}] {tag} not sent: {e}")
                self._send_instead(chat, img, auto=auto, memorize=memorize, to=to, on_sent=on_sent)
                return sent_count
            except Exception as e:  # never retried, like a failed text
                if not is_report:
                    self._unlink(path)
                kept = f" (kept {name})" if is_report else ""
                log(f"[{chat}] send {tag} failed{kept}: {type(e).__name__}: {e}")
                on_sent, turn = self._send_instead(chat, img, auto=auto, memorize=memorize, to=to, on_sent=on_sent), ()
                continue
            self._record_image(chat, img, path, r, auto=auto, memorize=memorize, to=to, progress=progress,
                               paired=paired or idx > 0)
            self._run_callbacks(chat, on_sent)
            progress, on_sent, turn = None, None, ()
            sent_count += 1
        if stickers:
            self.deliver_stickers(chat, stickers, auto=auto, memorize=memorize, to=to, progress=progress)
        return sent_count

    @staticmethod
    def _unlink(path) -> None:
        if path:
            with contextlib.suppress(OSError):
                os.unlink(path)

    def _send_instead(self, chat, img, *, auto, memorize, to, on_sent):
        """A picture that carried words the text reply leaves out did not go out: send those words, which then
        counts as the reply (on_sent). Returns the on_sent still to be called."""
        text = getattr(img, "fallback_text", "")
        if not text:
            return on_sent
        self.deliver(chat, text, auto=auto, memorize=memorize, on_sent=on_sent, **({"to": to} if to else {}))
        return None

    def _hold_images(self, chat, images, err, *, held_at=None, **meta):
        """Keep images for the next ready moment (NotReady: nothing went out)."""
        self._hold(chat, held_at if held_at is not None else time.time(), "", {**meta, "images": list(images)})
        log(f"[{chat}] held {len(images)} image(s): {err}")
        notice(self.transport.held_notice)

    def deliver_image_set(self, chat, images, *, auto, memorize, to, progress, paired, held_at, allow_off,
                          on_sent=None, turn=()):
        """The pages of one long report in batch sends of at most MAX_SET, evenly sized (10 pages → 5 + 5), each
        merged as one set from three pages on. Returns how many were sent, or None when the transport has no batch
        send (the caller then sends them one by one)."""
        n_sets = -(-len(images) // self.MAX_SET)
        size = -(-len(images) // n_sets)
        sets = [images[i:i + size] for i in range(0, len(images), size)]
        sent = 0
        for k, chunk in enumerate(sets):
            try:
                paths = [webrender.save_png(img.png, prefix="report") for img in chunk]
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
                                  paired=paired or sent > 0, held_at=held_at, allow_off=allow_off, on_sent=on_sent,
                                  turn=turn)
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
            turn = ()  # submitted: whatever each page's result says, never again
            for img, path, r in zip(chunk, paths, results):
                idx = images.index(img)
                if not isinstance(r, dict) or r.get("error"):
                    log(f"[{chat}] report page {idx + 1}/{len(images)} not sent (kept {os.path.basename(path)}): "
                        f"{(r or {}).get('error') if isinstance(r, dict) else r}")
                    continue
                self._record_image(chat, img, path, r, auto=auto, memorize=memorize, to=to, progress=progress,
                                   paired=paired or idx > 0)
                self._run_callbacks(chat, on_sent)
                progress = on_sent = None
                sent += 1
        return sent

    def _record_image(self, chat, img, path, r, *, auto, memorize, to, progress, paired):
        is_report = bool(getattr(img, "deep_analysis", False))
        desc = getattr(img, "history_text", "") or svg.image_desc(img.title)
        tag = getattr(img, "log_tag", None) or ("report image" if is_report else "svg image")
        at = time.time()
        uncertain = bool(r.get("uncertain"))
        row_id = self.store.add(
            chat, "assistant", desc, path, at=at, type="image",
            client_msg_id=r["client_msg_id"], new_msg_id=r.get("new_msg_id"),
            width=img.width, height=img.height,
            **({"svg": img.svg} if getattr(img, "svg", "") and len(img.svg) <= 32000 else {}),
            **({"deep_analysis": True} if is_report else {}),
            **({"unsaved": True} if getattr(img, "ephemeral", False) else {}),
            **(getattr(img, "record_meta", None) or {}),
            **({"paired": True} if paired else {}),
            **({"auto": auto} if auto else {}),
            **({"to": to} if to else {}),
            **({"progress": progress} if progress else {}),
            **({"uncertain": True} if uncertain else {}),
        )
        if callable(cb := getattr(img, "on_sent", None)):
            try:
                cb()
            except Exception as e:
                log(f"[{chat}] {tag} on_sent callback failed: {type(e).__name__}: {e}")
        self.memorize(chat, row_id, at, "assistant", desc, is_on=memorize and not uncertain)
        log(f"[{chat}] -> {tag} {img.width}x{img.height} {'uncertain' if uncertain else 'sent'} "
            f"({r.get('detail') or r.get('new_msg_id') or r['client_msg_id']})")

    def deliver_stickers(self, chat, stickers, auto=None, memorize=True, to=None, progress=None):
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
            self.memorize(chat, row_id, at, "assistant", desc, is_on=memorize and not uncertain)
            log(f"[{chat}] -> sticker {st['md5'][:8]} {'uncertain' if uncertain else 'sent'} "
                f"({r.get('new_msg_id') or r['client_msg_id']})")

    def _record_sent(self, chat, text, r, at=None, memorize=True, **meta):
        """Keep a sent message (r: send_text's result) in the history, and in long-term memory as deliver()'s
        `memorize` says. Meta that is None is left out."""
        at = at or time.time()
        row_id = self.store.add(chat, "assistant", text, at=at, client_msg_id=r["client_msg_id"],
                                task_id=r.get("task_id"), **server_id(r), **{k: v for k, v in meta.items() if v is not None})
        self.memorize(chat, row_id, at, "assistant", memorize if isinstance(memorize, str) else text, is_on=bool(memorize))

    def deliver_proactive(self, chat, text, source="proactive", **meta) -> str:
        """Send a proactive reminder / watcher alert. If the transport cannot send now (NotReady: no send seed,
        daemon down), drop immediately without queueing or retrying later. mentions: whom it is for in a group
        (features/people.py), @-ed where the transport can, else named in front of the text."""
        ikey, whom = meta.pop("idempotency_key", None), meta.pop("mentions", None) or []
        at = [p for p in whom if p["id"]] if self.transport.can_mention and is_group_chat(chat) else []

        def naming(some) -> str:
            return "、".join(people.called(p) for p in some) + "，" + text if some else text

        def send(body, suffix="", **kw):
            if ikey and self.transport.supports_idempotency_key:
                kw["idempotency_key"] = ikey + suffix
            return self.transport.send_text(chat, body, **kw)

        if self.dry_run:
            log(f"[{chat}] (dry run, {source}) would send {naming(whom)!r}")
            return "dry_run"
        try:
            try:
                body = naming([p for p in whom if p not in at])
                r = send(body, **({"mentions": [p["id"] for p in at]} if at else {}))
                text = "".join(f"@{people.called(p)} " for p in at) + body
            except Unsupported as e:
                if not at:
                    raise
                log(f"[{chat}] proactive ({source}): can't @ ({e}); naming them instead")
                body = naming(whom)
                r = send(body, "-named")  # the refused one has taken the key
                text = body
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

    def flush_pending(self):
        ttl = float(self.get_reply_cfg().get("pending_ttl_seconds", 300))
        with self.lock:
            items, self.pending, self.pending_moves = [*self.pending_moves.items(), *self.pending.items()], {}, {}
        for chat, (created, text, meta) in items:
            if time.time() - created > ttl:
                log(f"[{chat}] dropped a held reply ({time.time() - created:.0f}s old)")
                self.settle(meta.get("turn"), dropped=True)
                continue
            if why := self.blocked(chat, meta.get("allow_off", False)):
                log(f"[{chat}] dropped a held reply ({why})")
                self.settle(meta.get("turn"), dropped=True)
                continue
            self.deliver(chat, text, held_at=created, **meta)
            self.settle(meta.get("turn"))  # unless it is held again
