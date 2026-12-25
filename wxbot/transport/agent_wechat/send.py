"""Text and sticker sending (saved / pack / prepared upload) through the agent-wechat daemon."""
import contextlib
import hashlib
import os
import time
import uuid
from urllib.parse import quote

import httpx

from ...core.log import log
from ...media import emoticons
from ...media.images import normalize_image
from ..base import NotReady, Unsupported
from .client import (JOB_OK, JOB_PENDING, JOB_TERMINAL_BAD, STICKER_JOB_WAIT_SECONDS, ApiError, TerminalSendError,
                     call_with_auth, is_not_ready, map_daemon_errors, poll_get, unwrap, wait_media_job)

SEND_WAIT_SECONDS = 20
STICKER_SEND_WAIT_SECONDS = 30
IMAGE_SEND_WAIT_SECONDS = 30
_STICKER_MIME = {"gif": "image/gif", "png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
_IMAGE_MIME = {"image/png", "image/jpeg", "image/gif", "image/webp"}

# Upstream errors (found in v3.7.0, all still in v4.2.0) emitted before network submission when a Saved / Pack sticker cannot be sent directly:
# - sticker_source_not_allowed: Saved item has empty/disallowed CDN URL (sticker_send.rs:62, lib.rs:246)
# - unsupported_media: async worker maps unsupported_sticker_send_format -> unsupported_media (media.rs:3159)
_SAVED_FALLBACK_CODES = {"custom_sticker_not_found", "sticker_source_unavailable", "sticker_source_not_allowed",
                         "unsupported_sticker_send_format", "unsupported_media", "media_integrity_failed"}
_PACK_FALLBACK_CODES = {"sticker_pack_not_added", "sticker_source_unavailable", "sticker_source_not_allowed",
                        "unsupported_sticker_send_format", "unsupported_media", "sticker_pack_item_not_found",
                        "media_integrity_failed"}
# A quote the daemon refuses before anything is sent: a *quote* code (quote_target_unavailable, unsupported_quote_type,
# ...), or this one for a recalled message (quote_send.rs). WeChat's own refusal is service_rejected: never resent.
_RECALLED = "message_recalled"
# Upstream returns HTTP 404 "not_found" when a cached preparation job row no longer exists (lib.rs:423).
_PREP_STALE_CODES = {"not_found", "sticker_preparation_expired", "sticker_preparation_not_found",
                     "sticker_preparation_not_available"}


def _post_send_admitted(client, account: str, payload: dict, key: str, *, on_auth_error=None) -> dict:
    """POST /sends once with `Idempotency-Key`; recovers admission on 5xx or read timeout via by-idempotency-key."""
    def _lookup_admitted(retries: int = 1):
        delays = (0.5, 1.0, 1.5)
        last_err = None
        for i in range(max(1, retries)):
            try:
                return client.get(f"/accounts/{account}/sends/by-idempotency-key", key=key, timeout=5.0), None
            except (ApiError, httpx.HTTPError) as le:
                last_err = le
                if i + 1 < retries:
                    time.sleep(delays[min(i, len(delays) - 1)])
        return None, last_err

    for attempt in (0, 1):
        try:
            return client.post(f"/accounts/{account}/sends", payload, key=key)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise NotReady(f"agent-wechat daemon not reachable ({e})") from e
        except (httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ReadError):
            found, _ = _lookup_admitted(retries=3)
            if found is not None:
                return found
            raise
        except ApiError as e:
            if attempt == 0 and e.status == 401 and on_auth_error and on_auth_error():
                continue
            if e.status == 501 and e.code == "unsupported_simulator_operation":
                raise Unsupported(str(e)) from e
            if is_not_ready(e) and e.status != 503:
                raise NotReady(str(e)) from e
            if e.status >= 500:
                found, lookup_err = _lookup_admitted(retries=1)
                if found is not None:
                    return found
                if isinstance(lookup_err, ApiError) and lookup_err.status == 404 and is_not_ready(e):
                    raise NotReady(str(e)) from e
            raise


def send_text(client, account: str, chat: str, text: str, *, quote=None, mentions=(), on_auth_error=None,
              idempotency_key=None) -> dict:
    """POST /sends once (its idempotency key makes a retried request return the same send), then wait for WeChat
    to accept it. Raises NotReady when nothing was submitted; TerminalSendError when the send definitively failed;
    any other error is final (never resent). quote: {"message_id", "server_id"} of the message it replies to; when
    the daemon can't quote that (recalled, not a quotable kind) nothing went out, and the text is sent without it. mentions: the members to @ (not with a quote); Unsupported when
    the daemon can't (one left the group), and nothing went out."""
    if mentions:
        if not chat.endswith("@chatroom"):  # WeCom's @im.chatroom: the daemon has no members of it
            raise Unsupported("no @ in this chat")
        try:
            return _send_text(client, account, {"threadId": chat, "text": text, "mentions": {"userIds": list(mentions)}},
                              on_auth_error, idempotency_key)
        except (ApiError, TerminalSendError) as e:
            if "mention" in e.code or getattr(e, "status", None) in (400, 422):  # or a daemon that knows no mentions
                raise Unsupported(str(e)) from e
            raise
    if quote:
        ref = {k: str(v) for k, v in (("messageId", quote.get("message_id")), ("serverId", quote.get("server_id"))) if v}
        try:
            return {**_send_text(client, account, {"threadId": chat, "text": text, "quote": ref}, on_auth_error,
                                 idempotency_key), "quoted": True}
        except (ApiError, TerminalSendError) as e:
            if "quote" not in e.code and e.code != _RECALLED:
                raise
            log(f"agent-wechat: quote reply to {chat} refused ({e}); sending it without the quote")
            idempotency_key = None  # the key is taken by the refused one
    return _send_text(client, account, {"threadId": chat, "text": text}, on_auth_error, idempotency_key)


def _send_text(client, account: str, payload: dict, on_auth_error, idempotency_key) -> dict:
    chat, key = payload["threadId"], idempotency_key or uuid.uuid4().hex
    intent = unwrap(_post_send_admitted(client, account, payload, key, on_auth_error=on_auth_error), "send")
    sid, state = intent.get("id"), intent.get("state")
    deadline = time.monotonic() + SEND_WAIT_SECONDS
    while state in ("queued", "submitting") and sid and time.monotonic() < deadline:
        time.sleep(0.3)
        try:
            intent = unwrap(client.get(f"/accounts/{account}/sends/{quote(str(sid), safe='')}"), "send")
            state = intent.get("state")
        except Exception as e:  # it was submitted: report what we know, never resend
            log(f"agent-wechat: send {sid}: status unknown ({type(e).__name__}: {e})")
            state = "unknown"
            break
    if state in ("queued", "unknown") and sid:
        # Still queued (or status poll failed while queued): cancel atomically (upstream only cancels WHERE
        # state='queued', and otherwise returns the real current SendIntent without mutating it).
        try:
            intent = unwrap(client.post(f"/accounts/{account}/sends/{quote(str(sid), safe='')}/cancel"), "send")
            state = intent.get("state") or state
            if state == "cancelled":
                raise NotReady(f"agent-wechat send {sid} stayed queued and was cancelled")
        except NotReady:
            raise
        except Exception as e:
            log(f"agent-wechat: send {sid} cancel failed ({type(e).__name__}: {e}); state stays {state}")
    code = intent.get("errorCode") or ""
    if state in ("failed", "cancelled"):  # nothing went out: an error, like any refused send (never retried)
        raise TerminalSendError(f"agent-wechat send {sid} {state}" + (f" ({code})" if code else ""), code=code)
    if state != "accepted":
        # needs_review, still submitting/queued, or unknown: it may well go out, and the daemon never resends it twice;
        # kept as uncertain (a duplicate is worse than a gap), with the state in the log to check the chat
        log(f"agent-wechat: send {sid} to {chat} is {state}" + (f" ({code})" if code else "")
            + ": status uncertain; check the chat")
    return {"client_msg_id": intent.get("clientId") or sid, "task_id": sid, "uncertain": state != "accepted",
            "local_message_id": intent.get("localMessageId"), "server_id": intent.get("serverId"),
            "detail": f"send {sid} {state}" + (f" {code}" if code else "")}


def _load_local_sticker(st: dict) -> tuple[str, str, bytes] | None:
    """Read local cached sticker bytes for upload/preparation -> `(filename, mime, bytes)` or None."""
    md5 = (st.get("md5") or "").strip().lower()
    path = (st.get("media_path") or "").strip()
    if not (path and os.path.isfile(path)):
        path = emoticons.cached_media_path(md5) or ""
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    if not raw:
        return None
    conv, kind = normalize_image(raw)
    if not conv or kind not in _STICKER_MIME:
        return None
    return f"{md5 or 'sticker'}.{kind}", _STICKER_MIME[kind], conv


def _prepare_sticker(client, account: str, fname: str, mime: str, data: bytes, *, prep_cache=None, prep_lock=None,
                     on_auth_error=None, force: bool = False) -> str:
    """Upload and prepare local sticker bytes into a reusable 24h daemon preparationId."""
    sha = hashlib.sha256(data).hexdigest()
    now = time.time()
    if prep_cache is not None:
        with (prep_lock or contextlib.nullcontext()):
            if force:
                prep_cache.pop(sha, None)
            elif (hit := prep_cache.get(sha)) and hit[1] - now > 60:
                return hit[0]
    with map_daemon_errors():
        up = call_with_auth(lambda: client.post_file(f"/accounts/{account}/uploads", fname, data, mime), on_auth_error)
    source_id = up.get("id")
    if not source_id:
        raise TerminalSendError("agent-wechat upload returned no source id")
    try:
        with map_daemon_errors():
            job = call_with_auth(
                lambda: client.post(f"/accounts/{account}/sticker-preparations", {"sourceId": source_id, "fit": True},
                                    key=uuid.uuid4().hex),
                on_auth_error,
            )
            job = wait_media_job(client, account, job, path_prefix="sticker-preparations",
                                 timeout=STICKER_JOB_WAIT_SECONDS, on_auth_error=on_auth_error)
    finally:
        try:  # preparation keeps its own output asset; best-effort cleanup of the uploaded source
            client.delete(f"/accounts/{account}/uploads/{quote(str(source_id), safe='')}")
        except Exception:
            pass
    state, code = job.get("state"), job.get("reason") or ""
    if state not in JOB_OK:
        raise TerminalSendError(f"agent-wechat sticker preparation {job.get('id')} {state}"
                                + (f" ({code})" if code else ""), code=code)
    res = job.get("result") if isinstance(job.get("result"), dict) else {}
    prep_id = res.get("id") or job.get("id")
    expires_at = float(res.get("expiresAt") or (time.time() + 3600))
    if prep_cache is not None and prep_id:
        with (prep_lock or contextlib.nullcontext()):
            if len(prep_cache) >= 64:
                prep_cache.pop(min(prep_cache, key=lambda k: prep_cache[k][1]), None)
            prep_cache[sha] = (prep_id, expires_at)
    return prep_id


class _NullTracker:
    def admitted(self, job_id):
        pass

    def finish(self, r: dict):
        pass


def _await_job(client, account: str, job: dict, kind_label: str, deadline: float, on_auth_error=None,
               on_update=None) -> tuple[dict, str]:
    """Poll an admitted media job until it leaves JOB_PENDING or `deadline` (monotonic) passes: `(job, state)`;
    "unknown" when the last poll failed while it was still pending. `on_update(job)` sees every polled state."""
    jid, state = job.get("id"), job.get("state")
    last_poll_failed = False
    job_path = f"/accounts/{account}/jobs/{quote(str(jid), safe='')}" if jid else ""
    while state in JOB_PENDING and jid and (rem := deadline - time.monotonic()) > 0:
        time.sleep(min(0.3, rem))
        try:
            jr = poll_get(client, job_path, deadline, on_auth_error)
            if jr is None:
                break
            job = unwrap(jr, "job")
            state = job.get("state")
            last_poll_failed = False
            if on_update is not None:
                on_update(job)
        except Exception as e:
            log(f"agent-wechat: {kind_label} send {jid}: poll failed ({type(e).__name__}: {e}); retrying until deadline")
            last_poll_failed = True
            if (rem := deadline - time.monotonic()) <= 0:
                break
            time.sleep(min(0.6, rem))
    if last_poll_failed and state in JOB_PENDING:
        state = "unknown"
    return job, state


def _job_outcome(job: dict, state: str, kind_label: str, chat: str) -> dict:
    """The send result of a finished (or timed-out) media job; raises TerminalSendError when nothing went out."""
    # Unlike text SendIntent, upstream cancel_media_job sets cancel_requested=1 even on running jobs
    # (wechat-store/src/media.rs:682), so an admitted media job is never cancelled on timeout: it stays uncertain.
    jid = job.get("id")
    res = job.get("result") if isinstance(job.get("result"), dict) else {}
    code = job.get("reason") or ""
    server_acc = res.get("serverAcceptance") or ""
    server_id = job.get("serverMessageId") or res.get("serverMessageId")
    local_mid = res.get("messageId") or job.get("messageId")
    if state in JOB_TERMINAL_BAD and server_acc not in ("accepted", "uncertain") and not server_id:
        raise TerminalSendError(f"agent-wechat {kind_label} send {jid} {state}"
                                + (f" ({code})" if code else ""), code=code)
    accepted = state in JOB_OK or server_acc == "accepted"
    if not accepted:
        log(f"agent-wechat: {kind_label} send {jid} to {chat} is {state}" + (f" ({code})" if code else "")
            + ": status uncertain; check the chat")
    return {"client_msg_id": jid, "new_msg_id": server_id, "local_message_id": local_mid, "server_id": server_id,
            "uncertain": not accepted, "detail": f"{kind_label} {jid} {state}" + (f" {code}" if code else "")}


def _submit_media_send(client, account: str, chat: str, kind_label: str, payload: dict, *, wait_seconds: float,
                       on_auth_error=None, idempotency_key=None, track_send=None) -> dict:
    """POST /sends once for a media job (`sticker` / `image`) and wait for completion; never resends or cancels
    after admission."""
    key = idempotency_key or uuid.uuid4().hex
    cm = track_send(kind_label, chat) if track_send is not None else contextlib.nullcontext(_NullTracker())
    with cm as tracker:
        job = unwrap(_post_send_admitted(client, account, payload, key, on_auth_error=on_auth_error), "job")
        tracker.admitted(job.get("id"))
        job, state = _await_job(client, account, job, kind_label, time.monotonic() + wait_seconds, on_auth_error)
        out = _job_outcome(job, state, kind_label, chat)
        tracker.finish(out)
        return out


def _submit_sticker_send(client, account: str, chat: str, source: dict, *, on_auth_error=None, idempotency_key=None,
                         track_send=None) -> dict:
    """POST /sends (kind='sticker') once and wait for the MediaJob; never resends or cancels after admission."""
    return _submit_media_send(client, account, chat, "sticker",
                              {"kind": "sticker", "threadId": chat, "source": source},
                              wait_seconds=STICKER_SEND_WAIT_SECONDS, on_auth_error=on_auth_error,
                              idempotency_key=idempotency_key, track_send=track_send)


def send_image(client, account: str, chat: str, data: bytes, *, mime: str = "image/png", filename: str = "image.png",
               quality: str = "standard", on_auth_error=None, idempotency_key=None, track_send=None) -> dict:
    """Upload `data` and POST /sends (`kind='image'`) once; cleans up the upload once the MediaJob is terminal."""
    if not data:
        raise ValueError("image bytes required")
    if mime not in _IMAGE_MIME:
        raise ValueError(f"unsupported image mime {mime!r}")
    if quality not in ("standard", "original"):
        raise ValueError(f"unsupported image quality {quality!r}")
    with map_daemon_errors():
        up = call_with_auth(lambda: client.post_file(f"/accounts/{account}/uploads", filename or "image.png", data, mime),
                            on_auth_error)
    source_id = up.get("id")
    if not source_id:
        raise TerminalSendError("agent-wechat upload returned no source id")
    keep_upload = True
    try:
        out = _submit_media_send(
            client, account, chat, "image",
            {"kind": "image", "threadId": chat, "sourceId": source_id, "imageQuality": quality},
            wait_seconds=IMAGE_SEND_WAIT_SECONDS, on_auth_error=on_auth_error,
            idempotency_key=idempotency_key, track_send=track_send,
        )
        keep_upload = bool(out.get("uncertain"))  # still in flight on timeout: let the worker finish reading it
        return out
    except (NotReady, TerminalSendError, Unsupported, ApiError):
        keep_upload = False
        raise
    finally:
        if not keep_upload:
            with contextlib.suppress(Exception):
                client.delete(f"/accounts/{account}/uploads/{quote(str(source_id), safe='')}")


_ITEM_OK = ("accepted", "completed", "succeeded")
_ITEM_BAD = ("failed", "cancelled", "expired", "unsupported", "skipped")


def _item_outcome(item: dict, batch_id: str, chat: str) -> dict:
    """One page's result from a `send_batch` job's `result.items[]` ({index, jobId, state, serverMessageId,
    messageId, reason}): sent, uncertain (still pending / sending at the deadline) or {"error"}."""
    idx, state, code = int(item.get("index") or 0), item.get("state") or "unknown", item.get("reason") or ""
    server_id, local_mid = item.get("serverMessageId"), item.get("messageId")
    jid = item.get("jobId") or f"{batch_id}#{idx}"
    if state in _ITEM_BAD and not server_id:
        return {"error": f"agent-wechat image {jid} {state}" + (f" ({code})" if code else "")}
    ok = state in _ITEM_OK
    if not ok:
        log(f"agent-wechat: image {jid} of batch {batch_id} to {chat} is {state}" + (f" ({code})" if code else "")
            + ": status uncertain; check the chat")
    return {"client_msg_id": jid, "new_msg_id": server_id, "local_message_id": local_mid, "server_id": server_id,
            "uncertain": not ok, "detail": f"image {jid} {state}" + (f" {code}" if code else "")}


def send_images(client, account: str, chat: str, images: list[bytes], *, mime: str = "image/png",
                quality: str = "standard", as_set: bool = False, on_auth_error=None, idempotency_key=None,
                track_send=None) -> list[dict]:
    """Upload every image and POST /sends once as `kind='media_batch'` (in order; `as_set` shows 3+ merged as one
    set, as WeChat's 合并显示 does). Returns one result per image, `{"error": ...}` for an item that did not go out."""
    if not images or not all(images):
        raise ValueError("image bytes required")
    if mime not in _IMAGE_MIME:
        raise ValueError(f"unsupported image mime {mime!r}")
    if quality not in ("standard", "original"):
        raise ValueError(f"unsupported image quality {quality!r}")
    if as_set and len(images) < 3:
        raise ValueError("a merged set needs at least three images")
    ext = mime.split("/")[-1].replace("jpeg", "jpg")
    source_ids: list[str] = []
    keep_uploads = True
    try:
        for n, data in enumerate(images, start=1):
            with map_daemon_errors():
                up = call_with_auth(lambda d=data, n=n: client.post_file(f"/accounts/{account}/uploads", f"page{n}.{ext}", d, mime),
                                    on_auth_error)
            if not up.get("id"):
                raise TerminalSendError("agent-wechat upload returned no source id")
            source_ids.append(up["id"])
        payload = {"kind": "media_batch", "threadId": chat, "asSet": bool(as_set),
                   "items": [{"kind": "image", "sourceId": sid, "imageQuality": quality} for sid in source_ids]}
        key = idempotency_key or uuid.uuid4().hex
        n = len(images)
        with contextlib.ExitStack() as stack:
            trackers = [stack.enter_context(track_send("image", chat)) if track_send is not None else _NullTracker()
                        for _ in images]
            # The daemon answers with one parent job (kind "send_batch") whose result.items[] fill in as each page
            # goes out (pending -> sending -> accepted, jobId / messageId / serverMessageId appearing on the way).
            job = unwrap(_post_send_admitted(client, account, payload, key, on_auth_error=on_auth_error), "job")
            batch_id = str(job.get("id") or "")
            admitted: set[int] = set()
            results: dict[int, dict] = {}

            def observe(j: dict) -> None:
                # register each page as soon as it is known, so its echo in the event stream is matched
                res = j.get("result") if isinstance(j.get("result"), dict) else {}
                for it in res.get("items") or ():
                    if not isinstance(it, dict) or not 0 <= (i := int(it.get("index") or 0)) < n:
                        continue
                    if it.get("jobId") and i not in admitted:
                        trackers[i].admitted(it["jobId"])
                        admitted.add(i)
                    if i not in results and (it.get("state") in _ITEM_OK or it.get("state") in _ITEM_BAD):
                        results[i] = _item_outcome(it, batch_id, chat)
                        trackers[i].finish(results[i])

            observe(job)
            deadline = time.monotonic() + IMAGE_SEND_WAIT_SECONDS + 20 * (n - 1)
            job, state = _await_job(client, account, job, "image batch", deadline, on_auth_error, on_update=observe)
            if state in JOB_TERMINAL_BAD and not results:
                code = job.get("reason") or ""
                raise TerminalSendError(f"agent-wechat image batch {batch_id} {state}" + (f" ({code})" if code else ""),
                                        code=code)
            items = {int(it.get("index") or 0): it for it in ((job.get("result") or {}).get("items") or ())
                     if isinstance(it, dict)}
            out: list[dict] = []
            uncertain = False
            for i in range(n):
                r = results.get(i) or _item_outcome(items.get(i) or {"index": i, "state": state}, batch_id, chat)
                if i not in results:
                    trackers[i].finish(r)
                uncertain = uncertain or bool(r.get("uncertain"))
                out.append(r)
        keep_uploads = uncertain  # still in flight on timeout: let the worker finish reading them
        return out
    except (NotReady, TerminalSendError, Unsupported, ApiError):
        keep_uploads = False
        raise
    finally:
        if not keep_uploads:
            for sid in source_ids:
                with contextlib.suppress(Exception):
                    client.delete(f"/accounts/{account}/uploads/{quote(str(sid), safe='')}")


def _try_pack_send(client, account: str, chat: str, pid: str, md5: str, *, local, on_auth_error=None,
                   track_send=None) -> dict | None:
    """Try sending a `wechat_store` pack sticker (acquiring bytes on demand once); None to fall back to upload."""
    src = {"kind": "pack", "packId": pid, "stickerId": md5}
    try:
        return _submit_sticker_send(client, account, chat, src, on_auth_error=on_auth_error, track_send=track_send)
    except (ApiError, TerminalSendError) as e:
        err = e
        if isinstance(e, ApiError) and e.code == "sticker_source_unavailable":
            try:
                with map_daemon_errors():
                    dl = call_with_auth(
                        lambda: client.post(f"/accounts/{account}/sticker-downloads",
                                            {"packId": pid, "stickerId": md5}, key=uuid.uuid4().hex),
                        on_auth_error,
                    )
                    dl = wait_media_job(client, account, dl, timeout=STICKER_JOB_WAIT_SECONDS,
                                        on_auth_error=on_auth_error)
                    if dl.get("state") in JOB_OK:  # inside the mapping: a 503 daemon_stopping here is NotReady
                        return _submit_sticker_send(client, account, chat, src, on_auth_error=on_auth_error,
                                                    track_send=track_send)
            except (ApiError, TerminalSendError) as e2:
                if not (local and e2.code in _PACK_FALLBACK_CODES):
                    raise
                err = e2
        if not (local and err.code in _PACK_FALLBACK_CODES):
            raise
        log(f"agent-wechat: pack sticker {md5[:8]} unavailable ({err.code}); falling back to prepared upload")
        return None


def send_sticker(client, account: str, chat: str, st: dict, *, prep_cache=None, prep_lock=None, on_auth_error=None,
                 track_send=None) -> dict:
    """Send a catalog sticker via agent-wechat (`saved`, `pack`, or uploaded `prepared` GIF)."""
    md5 = (st.get("md5") or "").strip().lower()
    src = st.get("source") or ""
    pid = (st.get("product_id") or "").strip()
    local = _load_local_sticker(st)

    if src == "wechat_fav" and md5:
        try:
            return _submit_sticker_send(client, account, chat, {"kind": "saved", "stickerId": md5},
                                        on_auth_error=on_auth_error, track_send=track_send)
        except (ApiError, TerminalSendError) as e:
            if not (local and e.code in _SAVED_FALLBACK_CODES):
                raise
            log(f"agent-wechat: saved sticker {md5[:8]} unavailable ({e.code}); falling back to prepared upload")
    elif src == "wechat_store" and pid and md5:
        res = _try_pack_send(client, account, chat, pid, md5, local=local, on_auth_error=on_auth_error,
                             track_send=track_send)
        if res is not None:
            return res

    if not local:
        raise TerminalSendError(f"sticker {md5[:8]} has no local media file to upload")
    fname, mime, raw = local
    prep_id = _prepare_sticker(client, account, fname, mime, raw, prep_cache=prep_cache, prep_lock=prep_lock,
                               on_auth_error=on_auth_error)
    try:
        return _submit_sticker_send(client, account, chat, {"kind": "prepared", "preparationId": prep_id},
                                    on_auth_error=on_auth_error, track_send=track_send)
    except ApiError as e:
        if e.code not in _PREP_STALE_CODES:
            raise
        prep_id = _prepare_sticker(client, account, fname, mime, raw, prep_cache=prep_cache, prep_lock=prep_lock,
                                   on_auth_error=on_auth_error, force=True)
        return _submit_sticker_send(client, account, chat, {"kind": "prepared", "preparationId": prep_id},
                                    on_auth_error=on_auth_error, track_send=track_send)


def inspect_red_packet(client, account: str, message_id: str, *, on_auth_error=None) -> dict:
    """Inspect a red packet's cover (`receivewxhb`) without opening it."""
    path = f"/accounts/{account}/messages/{quote(str(message_id), safe='')}/red-packet"
    with map_daemon_errors():
        raw = call_with_auth(lambda: client.get(path, timeout=15.0), on_auth_error)
    return unwrap(raw, "redPacket")


def open_red_packet(client, account: str, message_id: str, *, on_auth_error=None) -> dict:
    """Open an eligible ordinary red packet (`openwxhb` sent at most once by the daemon). One flat dict: a
    `redPacket` cover nested in the result is merged under it, so `outcome` / `detail` / `refusal` are kept."""
    path = f"/accounts/{account}/messages/{quote(str(message_id), safe='')}/red-packet/open"
    with map_daemon_errors():
        raw = call_with_auth(lambda: client.post(path, {}, timeout=20.0), on_auth_error)
    res = unwrap(raw, "result")
    if isinstance(cover := res.get("redPacket"), dict):
        res = {**cover, **{k: v for k, v in res.items() if k != "redPacket"}}
    return res
