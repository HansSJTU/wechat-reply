"""Sync the bot account's Saved custom stickers and added official packs from agent-wechat into bot.db."""
import os
import time
import uuid
from urllib.parse import quote

from ... import emoji as emoji_mod
from ...core.log import log
from .client import JOB_OK, STICKER_JOB_WAIT_SECONDS, call_with_auth, wait_media_job

STICKER_REMOTE_SYNC_INTERVAL = 1800  # periodic remote reconcile (local daemon snapshots checked every 60s)


def sticker_snapshot_sig(client, account: str, on_auth_error=None):
    saved = call_with_auth(lambda: client.get(f"/accounts/{account}/custom-stickers"), on_auth_error)
    packs = call_with_auth(lambda: client.get(f"/accounts/{account}/sticker-packs", membership="added"), on_auth_error)
    pack_sig = tuple((p.get("id"), p.get("contentReadiness")) for p in (packs.get("items") or []))
    return (saved.get("revision"), pack_sig)


def _fetch_saved_sticker_bytes(client, account: str, md5: str, max_bytes: int, *, on_auth_error=None) -> bytes | None:
    """Fetch original bytes for one Saved custom sticker (using daemon cache or POST /sticker-downloads)."""
    item = call_with_auth(lambda: client.get(f"/accounts/{account}/custom-stickers/{quote(md5, safe='')}"),
                          on_auth_error)
    orig = item.get("original") or {}
    if orig.get("state") == "available" and orig.get("contentUrl"):
        return call_with_auth(lambda: client.get_bytes(orig["contentUrl"], max_bytes), on_auth_error)
    if orig.get("state") == "unavailable" and not orig.get("retryable"):
        return None
    job = call_with_auth(
        lambda: client.post(f"/accounts/{account}/sticker-downloads", {"stickerId": md5}, key=uuid.uuid4().hex),
        on_auth_error,
    )
    job = wait_media_job(client, account, job, timeout=STICKER_JOB_WAIT_SECONDS, on_auth_error=on_auth_error)
    if job.get("state") not in JOB_OK:
        return None
    res = job.get("result") if isinstance(job.get("result"), dict) else {}
    url = res.get("contentUrl")
    if not url:
        item = call_with_auth(lambda: client.get(f"/accounts/{account}/custom-stickers/{quote(md5, safe='')}"),
                              on_auth_error)
        url = (item.get("original") or {}).get("contentUrl")
    return call_with_auth(lambda: client.get_bytes(url, max_bytes), on_auth_error) if url else None


def _pick_pack_caption(item: dict) -> str:
    cmap = {str(pair[0] or "default").lower(): str(pair[1]).strip()
            for pair in (item.get("captions") or ())
            if isinstance(pair, (list, tuple)) and len(pair) == 2 and pair[1]}
    return emoji_mod.pick_caption(cmap) or (item.get("caption") or "").strip()


def _import_saved(client, account: str, store, on_auth_error) -> tuple[dict, bool, list[dict], int]:
    try:
        saved = call_with_auth(lambda: client.get(f"/accounts/{account}/custom-stickers"), on_auth_error)
        ok = True
    except Exception as e:
        log(f"emoji: agent-wechat custom-stickers failed: {type(e).__name__}: {e}")
        return {}, False, [], 0
    to_tag: list[dict] = []
    imported = 0
    for item in saved.get("items") or ():
        md5 = (item.get("id") or "").strip().lower()
        if not emoji_mod.is_real_md5(md5):
            continue
        info = {"md5": md5, "official_desc": (item.get("caption") or "").strip()}
        st = store.upsert_sticker(**info, source="wechat_fav")
        if not (emoji_mod._described(st) and st["file_len"]):
            to_tag.append(info)
        imported += 1
    return saved, ok, to_tag, imported


def _import_packs(client, account: str, store, max_bytes: int, download_packs: int, media_dir: str,
                  on_auth_error) -> tuple[dict, dict[str, str | None], bool, int, int]:
    try:
        packs = call_with_auth(lambda: client.get(f"/accounts/{account}/sticker-packs", membership="added"),
                               on_auth_error)
        complete = True
    except Exception as e:
        log(f"emoji: agent-wechat sticker-packs failed: {type(e).__name__}: {e}")
        return {}, {}, False, 0, 0
    readiness: dict[str, str | None] = {}
    imported = downloaded = 0
    for pack in packs.get("items") or ():
        pid = (pack.get("id") or "").strip()
        if not pid:
            continue
        readiness[pid] = pack.get("contentReadiness")
        pname = (pack.get("name") or "").strip()
        pack_path = f"/accounts/{account}/sticker-packs/{quote(pid, safe='')}/stickers"
        try:
            items = call_with_auth(lambda p=pack_path: client.get(p, language="zh_CN"), on_auth_error).get("items") or []
            needs_dl = (pack.get("contentReadiness") != "available"
                        or (items and all(not (it.get("original") or {}).get("contentUrl") for it in items)))
            if needs_dl:
                if downloaded < download_packs:
                    try:
                        dl = call_with_auth(
                            lambda pid=pid: client.post(f"/accounts/{account}/sticker-downloads", {"packId": pid},
                                                        key=uuid.uuid4().hex),
                            on_auth_error,
                        )
                        dl = wait_media_job(client, account, dl, timeout=STICKER_JOB_WAIT_SECONDS,
                                            on_auth_error=on_auth_error)
                        if dl.get("state") in JOB_OK:
                            downloaded += 1
                            items = call_with_auth(lambda p=pack_path: client.get(p, language="zh_CN"),
                                                   on_auth_error).get("items") or []
                        else:
                            complete = False
                    except Exception as e:
                        complete = False
                        log(f"emoji: agent-wechat pack {pid} download failed: {type(e).__name__}: {e}")
                else:
                    complete = False
            if items:
                avail = sum(1 for it in items if (it.get("original") or {}).get("state") == "available")
                readiness[pid] = "available" if avail == len(items) else ("partial" if avail > 0 else "pending")
            for it in items:
                md5 = (it.get("id") or "").strip().lower()
                if not emoji_mod.is_real_md5(md5):
                    continue
                desc = emoji_mod.format_pack_desc(pname, _pick_pack_caption(it))
                orig = it.get("original") or {}
                byte_len = int(orig.get("byteLength") or orig.get("advertisedByteLength") or 0)
                media_path = emoji_mod.cached_media_path(md5, media_dir) or ""
                etype = 2 if media_path.endswith(".gif") else (1 if media_path else 0)
                if not media_path and orig.get("state") == "available" and orig.get("contentUrl"):
                    try:
                        raw = call_with_auth(lambda url=orig["contentUrl"]: client.get_bytes(url, max_bytes),
                                             on_auth_error)
                        saved_p, saved_len, saved_type = emoji_mod.save_sticker_media(md5, raw, media_dir)
                        if saved_p:
                            media_path, etype = saved_p, saved_type
                            byte_len = byte_len or saved_len
                    except Exception as e:
                        complete = False
                        log(f"emoji: agent-wechat pack item {md5[:8]} fetch failed: {type(e).__name__}: {e}")
                elif media_path and not byte_len:
                    try:
                        byte_len = os.path.getsize(media_path)
                    except OSError:
                        pass
                store.upsert_sticker(md5=md5, source="wechat_store", file_len=byte_len, emoji_type=etype,
                                     product_id=pid, official_desc=desc, media_path=media_path)
                imported += 1
        except Exception as e:
            complete = False
            log(f"emoji: agent-wechat pack {pid} sync failed: {type(e).__name__}: {e}")
    return packs, readiness, complete, imported, downloaded


def _tag_saved(client, account: str, store, cfg, llm_cfg: dict | None, to_tag: list[dict], max_bytes: int,
               tag_limit: int, media_dir: str, skipped: set[str], max_attempts: int | None,
               on_auth_error) -> tuple[int, int]:
    from ai import usage

    attempt_cap = max(tag_limit * 3, 50) if max_attempts is None else int(max_attempts)
    tagged = done = attempts = 0
    for info in [i for i in to_tag if i["md5"] not in skipped]:
        if done >= tag_limit or (attempt_cap > 0 and attempts >= attempt_cap):
            break
        attempts += 1
        md5 = info["md5"]
        cached = emoji_mod.cached_media_path(md5, media_dir)
        if not cached:
            try:
                raw = _fetch_saved_sticker_bytes(client, account, md5, max_bytes, on_auth_error=on_auth_error)
            except Exception as e:
                log(f"emoji: agent-wechat saved {md5[:8]} fetch failed: {type(e).__name__}: {e}")
                raw = None
            if raw:
                cached, raw_len, etype = emoji_mod.save_sticker_media(md5, raw, media_dir)
                if cached:
                    store.upsert_sticker(md5=md5, source="wechat_fav", file_len=raw_len, emoji_type=etype,
                                         media_path=cached)
        elif not (store.get_sticker(md5) or {}).get("file_len"):
            try:
                sz = os.path.getsize(cached)
            except OSError:
                sz = 0
            if sz:
                store.upsert_sticker(md5=md5, source="wechat_fav", file_len=sz,
                                     emoji_type=2 if cached.endswith(".gif") else 1, media_path=cached)
        if not cached:
            skipped.add(md5)
            continue
        if llm_cfg:
            with usage.scope(feature="emoji", action="sync_tag"):
                st = emoji_mod._ensure_described(info, store, llm_cfg, cfg, source="wechat_fav", media_dir=media_dir)
                if emoji_mod._described(st):
                    tagged += 1
                    done += 1
                else:
                    skipped.add(md5)
        else:
            done += 1
    untagged = sum(
        1 for info in to_tag
        if info["md5"] not in skipped and not (
            (row := store.get_sticker(info["md5"])) and emoji_mod._described(row) and row.get("file_len")
        )
    )
    return tagged, untagged


def sync_stickers(client, account: str, store, cfg=None, llm_cfg: dict | None = None, *, tag_limit: int = 20,
                  remote_sync: bool = True, download_packs: int = 5, media_dir: str | None = None,
                  skip_ids: set[str] | None = None, max_attempts: int | None = None, out_sig: list | None = None,
                  on_auth_error=None) -> dict:
    """Import the bot account's Saved custom stickers and added official packs from agent-wechat into `store`.
    With `llm_cfg`, also downloads & vision-tags up to `tag_limit` untagged Saved favorites.
    `max_attempts=0` scans the entire Saved list without stopping early on unavailable items (CLI mode)."""
    media_dir = media_dir or emoji_mod.MEDIA_DIR
    max_bytes = int(emoji_mod.settings(cfg)["max_bytes"])

    if remote_sync:
        try:
            job = call_with_auth(
                lambda: client.post(f"/accounts/{account}/sticker-syncs", {"scope": "all"}, key=uuid.uuid4().hex),
                on_auth_error,
            )
            wait_media_job(client, account, job, timeout=STICKER_JOB_WAIT_SECONDS, on_auth_error=on_auth_error)
        except Exception as e:
            log(f"emoji: agent-wechat sticker-syncs failed (continuing with local snapshot): {type(e).__name__}: {e}")

    saved, saved_ok, to_tag, fav_imported = _import_saved(client, account, store, on_auth_error)
    packs, readiness, packs_complete, store_imported, packs_downloaded = _import_packs(
        client, account, store, max_bytes, download_packs, media_dir, on_auth_error)

    if out_sig is not None and saved_ok and packs_complete:
        pack_sig = tuple((p.get("id"), readiness.get(p.get("id"), p.get("contentReadiness")))
                         for p in (packs.get("items") or []))
        out_sig.append((saved.get("revision"), pack_sig))

    skipped = skip_ids if skip_ids is not None else set()
    tagged, untagged = _tag_saved(client, account, store, cfg, llm_cfg, to_tag, max_bytes, tag_limit, media_dir,
                                  skipped, max_attempts, on_auth_error)
    return {"fav_imported": fav_imported, "store_imported": store_imported, "tagged": tagged,
            "untagged": untagged, "packs_downloaded": packs_downloaded}


def sync_loop(client, account: str, store, closed, get_cfg, *, is_ready, on_auth_error=None):
    """Background 60s loop keeping Saved stickers and added official packs synced with bot.db."""
    from ...core.config import chat_llm_cfg

    last_remote = -STICKER_REMOTE_SYNC_INTERVAL
    last_sig = None
    had_untagged = False
    skip_ids: set[str] = set()
    while not closed.is_set():
        try:
            cfg = get_cfg()
            ecfg = emoji_mod.settings(cfg)
            if ecfg["enabled"] and ecfg["sync_emoticon_db"] and is_ready():
                now = time.monotonic()
                remote_due = (now - last_remote) >= STICKER_REMOTE_SYNC_INTERVAL
                run_sync = remote_due or had_untagged
                cur_sig = None
                if not run_sync:
                    cur_sig = sticker_snapshot_sig(client, account, on_auth_error)
                    run_sync = cur_sig != last_sig
                if run_sync:
                    if remote_due or (cur_sig is not None and cur_sig != last_sig):
                        skip_ids.clear()
                    prev_skips = len(skip_ids)
                    imported_sig: list = []
                    st = sync_stickers(client, account, store, cfg, llm_cfg=chat_llm_cfg(cfg, ""),
                                       remote_sync=remote_due, skip_ids=skip_ids, out_sig=imported_sig,
                                       on_auth_error=on_auth_error)
                    if remote_due:
                        last_remote = time.monotonic()
                    had_untagged = bool(st["untagged"] and (st["tagged"] > 0 or len(skip_ids) > prev_skips))
                    if not had_untagged and imported_sig:
                        last_sig = imported_sig[0]
                    if any(st.values()):
                        log(f"emoji: synced agent-wechat stickers ({st})")
        except Exception as e:
            log(f"emoji: agent-wechat sync failed: {type(e).__name__}: {e}")
        if closed.wait(60):
            return
