"""Media asset polling, downloads, audio/video helpers, and attachment caching for agent-wechat."""
import hashlib
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import wave
from urllib.parse import quote

import httpx

from ...core.log import log
from ...infra import runtime
from ...media import emoticons
from ...media.videos import settings as video_settings
from ..base import ensure_media_dir, save_chat_image, silk_to_wav, voice_wav_path
from .client import ApiError

VARIANTS = ("original", "best", "normal", "standard", "encoded")  # full copies, best first; then "thumbnail"


def _is_terminal_asset(a: dict) -> bool:
    state = a.get("state")
    return state in ("expired", "unsupported") or (state in ("failed", "cancelled") and not a.get("retryable"))


def _asset_size(a: dict) -> int:
    return int(a.get("byteLength") or a.get("advertisedByteLength") or 0)


def _safe_cache_filename(mid: str, filename: str) -> str:
    """Bounded on-disk filename (< 160 bytes) for a received file attachment, keeping its extension."""
    base = os.path.basename(filename or "file").replace("\x00", "") or "file"
    stem, ext = os.path.splitext(base)
    ext = re.sub(r"[^\w.-]", "", ext)[:16]
    tag = hashlib.md5(str(mid).encode()).hexdigest()[:12]
    # Keep stem short in UTF-8 bytes so prepending tag + temp suffix never hits NAME_MAX (255 bytes).
    clean_stem = re.sub(r"[/\\:\x00-\x1f]", "_", stem).strip(".") or "file"
    while len(clean_stem.encode("utf-8")) > 80:
        clean_stem = clean_stem[:-1]
    return f"{tag}_{clean_stem}{ext}"


def _message_path(account: str, mid: str, item: str = "") -> str:
    """A message, or one item of the chat record it forwards: a record's attachments belong to its items."""
    return f"/accounts/{account}/messages/{quote(mid, safe='')}" + (f"/items/{quote(item, safe='')}" if item else "")


def list_assets(client, account: str, mid: str, *, item: str = "", timeout=None) -> list[dict]:
    r = client.get(f"{_message_path(account, mid, item)}/media", timeout=timeout)
    return (r.get("items") if isinstance(r, dict) else r) or []


def _rank_assets(assets: list[dict], quality: str, bad_urls: set[str], max_bytes: int, prev_thumb):
    """Split message media into ordered full variants, viable non-terminal candidates, and ready thumbnail."""
    order = (quality, *VARIANTS) if quality in VARIANTS else VARIANTS
    full = sorted((a for a in assets if a.get("variant") != "thumbnail"),
                  key=lambda a: order.index(a["variant"]) if a.get("variant") in order else 9)
    thumb = next((a for a in assets if a.get("variant") == "thumbnail" and a.get("state") == "available"), prev_thumb)
    viable = [a for a in full if not _is_terminal_asset(a) and a.get("contentUrl") not in bad_urls]
    if max_bytes and any(_asset_size(a) <= max_bytes for a in viable):  # a smaller copy that fits beats a bigger one
        viable = [a for a in viable if _asset_size(a) <= max_bytes]
    return full, viable, thumb


def _start_transfer(client, account: str, mid: str, kind: str, full: list[dict], viable: list[dict], quality: str,
                    requested: set[str], requested_generic: bool, thumb_inflight: bool, rem: float,
                    item: str = "") -> tuple[bool, bool]:
    """Start at most one media-transfer for the highest-priority unrequested asset. Returns `(requested_generic, abort)`."""
    target = next((a for a in viable if a.get("id") and a["id"] not in requested
                   and (a.get("state") != "pending" or not a.get("jobId"))), None)
    need_generic = not target and not requested_generic and (
        not full or (bool(viable) and all(not a.get("id") for a in viable)
                     and any(a.get("state") != "pending" or not a.get("jobId") for a in viable)))
    if not (target or need_generic) or rem <= 0:
        return requested_generic, False
    if target:
        # Upstream rejects assetId paired with a different specific quality (media.rs:1367).
        tv = target.get("variant")
        tq = tv if tv in ("original", "normal", "standard", "encoded") else "best"
        body = {"messageId": mid, "assetId": target["id"], "quality": tq}
    else:
        body = {"messageId": mid, "quality": quality}
    try:
        client.post(f"{_message_path(account, mid, item)}/media-transfers", body, timeout=rem)
    except ApiError as e:
        log(f"agent-wechat: {kind} of {mid}: download not started ({e})")
        if not viable and not thumb_inflight and 400 <= e.status < 500 and e.status != 409:
            return requested_generic, True  # nothing to wait for
    if target:
        requested.add(target["id"])
    else:
        requested_generic = True
    return requested_generic, False


def download_asset(client, account: str, mid: str, kind: str, timeout: float, *, max_bytes: int = 0,
                   quality: str = "best", thumbnail_ok: bool = False, allow_transfer: bool = True, item: str = ""):
    """(bytes, asset) of a message's attachment (item: of that item of a forwarded chat record), waiting up to `timeout` for the daemon to have it; with
    thumbnail_ok, its thumbnail when no full copy arrives in time. (None, None) when there is none."""
    budget = max(0.0, float(timeout))
    if budget <= 0:
        return None, None
    deadline = time.monotonic() + budget
    thumb_reserve = min(2.0, budget * 0.2) if (thumbnail_ok and budget >= 1.0) else 0.0
    poll_deadline = deadline - thumb_reserve
    requested: set[str] = set()
    requested_generic = False
    bad_urls: set[str] = set()
    last_too_big: runtime.TooBig | None = None
    thumb = None
    while (rem := poll_deadline - time.monotonic()) > 0:
        assets = [a for a in list_assets(client, account, mid, item=item, timeout=rem) if a.get("kind") == kind]
        full, viable, thumb = _rank_assets(assets, quality, bad_urls, max_bytes, thumb)
        for ready in [a for a in viable if a.get("state") == "available" and a.get("contentUrl")]:
            if max_bytes and _asset_size(ready) > max_bytes:
                last_too_big = runtime.TooBig(_asset_size(ready), max_bytes)
                bad_urls.add(ready["contentUrl"])
                continue
            if (rem := poll_deadline - time.monotonic()) <= 0:
                break
            try:
                return client.get_bytes(ready["contentUrl"], max_bytes, timeout=rem, deadline=poll_deadline), ready
            except runtime.TooBig as tb:
                last_too_big = tb
                bad_urls.add(ready["contentUrl"])
            except (ApiError, httpx.HTTPError) as e:
                log(f"agent-wechat: {kind} of {mid} ({ready.get('variant')}): fetch failed ({e})")
                bad_urls.add(ready["contentUrl"])
        viable = [a for a in viable if a.get("contentUrl") not in bad_urls]
        thumb_inflight = thumbnail_ok and thumb is None and any(
            a.get("variant") == "thumbnail" and a.get("state") == "pending" for a in assets)
        if full and not viable:
            if last_too_big is not None and not thumbnail_ok:
                raise last_too_big
            if not thumb_inflight:
                break
        if max_bytes and viable and min(_asset_size(a) for a in viable) > max_bytes:
            raise runtime.TooBig(min(_asset_size(a) for a in viable), max_bytes)
        if allow_transfer and (viable or not full) and (rem := poll_deadline - time.monotonic()) > 0:
            requested_generic, abort = _start_transfer(
                client, account, mid, kind, full, viable, quality, requested, requested_generic, thumb_inflight, rem,
                item)
            if abort:
                break
        full_inflight = any(a.get("state") == "pending" and a.get("jobId") for a in viable)
        if not allow_transfer and not full_inflight and not thumb_inflight:
            break  # not asking for a transfer and no daemon download (full or thumbnail) is in flight
        if (rem := poll_deadline - time.monotonic()) <= 0:
            break
        time.sleep(min(0.5, rem))
    if thumbnail_ok and thumb and thumb.get("contentUrl") and (rem := deadline - time.monotonic()) > 0:
        try:
            return client.get_bytes(thumb["contentUrl"], max_bytes, timeout=rem, deadline=deadline), thumb
        except (ApiError, httpx.HTTPError) as e:
            log(f"agent-wechat: {kind} of {mid} thumbnail fetch failed ({e})")
    if last_too_big is not None:
        raise last_too_big
    return None, None


def fetch_image(download, ev: dict, cfg: dict, *, fresh_on: bool) -> dict:
    media = cfg.get("media", {})
    # 关闭, own, old, or [media] fetch_full=false: use whatever the daemon has already, never start a full download
    want_full = fresh_on and bool(media.get("fetch_full", True))
    wait = float(media.get("fetch_timeout_seconds", 10)) if want_full else 1.0
    try:
        img, asset = download(ev["message_id"], "image", wait, thumbnail_ok=True, allow_transfer=want_full)
    except Exception as e:
        return {"image_error": f"{type(e).__name__}: {e}"}
    if not img:
        return {"image_error": "file not downloaded yet"}
    origin = "thumbnail" if asset.get("variant") == "thumbnail" else "agent-wechat"
    return save_chat_image(img, f"{ev['local_id']}_img", origin)


def fetch_record_image(download, mid: str, item: str, cfg: dict, max_bytes: int, timeout: float) -> bytes | None:
    """One picture of a forwarded chat record. Never its thumbnail: a few KB, on which no text can be read."""
    full = bool(cfg.get("media", {}).get("fetch_full", True))
    return download(mid, "image", timeout, max_bytes=max_bytes, allow_transfer=full, item=item)[0]


def fetch_voice(download, ev: dict) -> dict:
    try:
        data, asset = download(ev["message_id"], "voice", 20.0)
    except Exception as e:
        return {"voice_error": f"{type(e).__name__}: {e}"}
    if not data:
        return {"voice_error": "voice data not found"}
    wav = voice_wav_path(ev["chat"], ev["local_id"])
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        runtime.atomic_write(wav, data)
    elif b"#!SILK" in data[:10]:  # WeChat's raw voice (the local transport's format)
        try:
            silk_to_wav(data, wav)
        except Exception as e:
            log(f"agent-wechat: SILK decode failed: {type(e).__name__}: {e}")
            return {"voice_error": "could not decode the SILK voice"}
    elif not _to_wav(data, wav):
        return {"voice_error": f"could not convert {asset.get('contentType') or 'audio'} to WAV (ffmpeg)"}
    try:
        with wave.open(wav) as w:
            ms = int(w.getnframes() * 1000 / (w.getframerate() or 1))
    except (wave.Error, OSError):
        ms = None
    return {"voice_ms": ms, "voice_path": wav}


def fetch_incoming_sticker(download, ev: dict, cfg: dict, *, fresh_on: bool) -> dict:
    """Cache an incoming sticker as `data/media/emoji_<md5>.<ext>` for 开启 chats."""
    empty = {"md5": "", "file_len": 0}
    ecfg = emoticons.settings(cfg)
    if not (fresh_on and ecfg["enabled"]):
        return empty
    try:
        data, _ = download(ev["message_id"], "sticker", 10.0, max_bytes=int(ecfg["max_bytes"]))
    except Exception as e:
        log(f"agent-wechat: sticker {ev['message_id']}: {type(e).__name__}: {e}")
        return empty
    if not data:
        return empty
    md5 = hashlib.md5(data).hexdigest()
    path, raw_len, _ = emoticons.save_sticker_media(md5, data, overwrite=False)
    return {"md5": md5, "file_len": raw_len if path else 0}


def fetch_file_info(client, account: str, mid: str, body: str) -> dict:
    name, size, sha = body.strip(), 0, ""
    try:
        f = next((a for a in list_assets(client, account, mid) if a.get("kind") == "file"), None)
    except Exception as e:
        log(f"agent-wechat: file {mid}: {type(e).__name__}: {e}")
        f = None
    if f:
        name = f.get("filename") or name
        size = int(f.get("advertisedByteLength") or f.get("byteLength") or 0)
        sha = (f.get("sha256") or "").strip().lower()
    info = {"name": name, "size": size, "ext": os.path.splitext(name)[1].lstrip(".").lower(), "md5": "",
            "message_id": mid}
    if sha:
        info["sha256"] = sha
    return info


def fetch_file(download, file_info: dict, max_bytes: int, timeout: float) -> str | None:
    """The daemon's copy of a received file, saved under data/media (expired by [housekeeping])."""
    mid = file_info.get("message_id")
    if not mid:
        return None
    out = os.path.join(ensure_media_dir(), _safe_cache_filename(mid, file_info.get("name") or "file"))
    if os.path.isfile(out):  # reuse already-cached copy on later read_file tool calls
        try:
            return out if (not max_bytes or os.path.getsize(out) <= max_bytes) else None
        except OSError:
            pass
    try:
        data, _ = download(mid, "file", max(float(timeout), 0.5), max_bytes=max_bytes)
    except runtime.TooBig:
        return None
    except Exception as e:
        log(f"agent-wechat: file {mid}: {type(e).__name__}: {e}")
        return None
    if data is None:
        return None
    runtime.atomic_write(out, data)
    return out


def make_video_downloader(download, quality: str):
    def fetch(item, out_path, cfg):

        s = video_settings(cfg)
        dur_f, max_dur = float(item.get("duration") or 0), int(s["max_duration_seconds"])
        if max_dur > 0 and dur_f > max_dur:
            raise runtime.TooLong(math.ceil(dur_f), max_dur)
        data, asset = download(item["message_id"], "video", max(float(s["download_timeout_seconds"]), 1.0),
                               max_bytes=int(s["max_bytes"]), quality=quality)
        if not data or not runtime.is_mp4(data):
            raise RuntimeError("video not fetched or invalid MP4")
        parent = os.path.dirname(os.path.abspath(out_path))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".vid_", suffix=".mp4")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            probed = _probe_duration(tmp) if (dur_f <= 0 or max_dur > 0) else 0.0
            effective = max(dur_f, probed)
            if max_dur > 0:
                if effective <= 0:
                    raise runtime.Skipped("无法检测视频时长，跳过")
                if effective > max_dur:
                    raise runtime.TooLong(math.ceil(effective), max_dur)
            dur_f = effective
            os.replace(tmp, out_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        sha = ((asset or {}).get("sha256") or "").strip().lower() or hashlib.sha256(data).hexdigest()
        return {"path": out_path, "size": len(data), "duration": int(round(dur_f)) if dur_f > 0 else 0,
                "origin": "agent-wechat", "sha256": sha}
    return fetch


def _to_wav(data: bytes, out: str) -> bool:
    """Any audio the daemon serves -> 24 kHz mono WAV for speech-to-text, via ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(out), suffix=".audio", delete=False) as f:
        f.write(data)
        src = f.name
    try:
        r = subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", src, "-ac", "1", "-ar", "24000",
                            out], capture_output=True, timeout=60)
        return r.returncode == 0 and os.path.exists(out)
    except (OSError, subprocess.SubprocessError) as e:
        log(f"agent-wechat: ffmpeg voice conversion failed: {type(e).__name__}: {e}")
        return False
    finally:
        try:
            os.remove(src)
        except OSError:
            pass


def _probe_duration(path: str) -> float:
    """Exact video duration in seconds via ffprobe, or 0.0 if unavailable / unreadable."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1", path],
                           capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            return 0.0
        val = float((r.stdout or "").strip())
        return val if val > 0 else 0.0
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0.0
