"""Channels (视频号) and chat-video downloads through WeChat-debug (the local transport).

A shared Channels card (`app_type == 51`, `<finderFeed>`) carries `objectId` and `objectNonceId`, while its
embedded media URL lacks CDN auth tokens (HTTP 400 directly). Just like macOS WeChat 4.2.0.12 itself, we:
  1. Call `/cgi-bin/micromsg-bin/h5auth` (CGI 5805) via WeChat-debug's Frida agent (seedless) to obtain an
     `h5_auth_token` (~2.5 h TTL, cached in memory);
  2. Call `/cgi-bin/micromsg-bin/transfer/h5exttransfer` (CGI 6673) wrapping `pc_findergetcommentdetail`
     (cmd 5259) with plain JSON to get the signed CDN video URL, `decode_key`, and available bitrates;
  3. Download the smallest H.264 stream (e.g. `xWT113` 576p, ~2-4 MB) via HTTP, Isaac64-decrypt its first
     131,072 bytes when `decode_key` is set, and save the playable MP4 under `data/media/`.
A video sent in a chat is read from WeChat's own copy when it has one, else fetched with StartDownloadMedia.
The summary is `wxbot/media/videos.py`'s.
"""
import json
import os
import struct
import threading
import time

from ...core.pb import field as _field
from ...core.pb import parse as _parse_pb
from ...core.pb import signed32 as _signed32
from ...infra import net, runtime
from ...media.videos import settings
from ..base import Refused
from .sender import _base_request

H5AUTH_CGI = 5805
H5AUTH_URI = "/cgi-bin/micromsg-bin/h5auth"
H5AUTH_VERSION = 0xE1001000
H5TRANSFER_CGI = 6673
H5TRANSFER_URI = "/cgi-bin/micromsg-bin/transfer/h5exttransfer"
FEED_DETAIL_CMD = 5259
FEED_DETAIL_URI = "/cgi-bin/micromsg-bin/pc_findergetcommentdetail"
FEED_REFERER_URL = "https://channels.weixin.qq.com/web/pages/feed"

# Standard NIST P-256 uncompressed generator point G (65 bytes, nid=415)
_P256_PUB = bytes.fromhex(
    "046b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296"
    "4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5"
)
_MASK64 = (1 << 64) - 1
_ENC_PREFIX_LEN = 131072
_TIMEOUT_RETS = {-262, -264}

_auth_lock = threading.Lock()
_auth_token = ""
_auth_expires = 0.0


# ---- Isaac64 video decryption ------------------------------------------------
def isaac64_keystream(seed: int, nbytes: int = _ENC_PREFIX_LEN) -> bytes:
    """WeChat Channels Isaac64 keystream (64-bit big-endian words, seeded with decode_key)."""
    mm = [0] * 256
    randrsl = [0] * 256
    randrsl[0] = seed & _MASK64
    a = b = c = d = e = f = g = h = 0x9E3779B97F4A7C13
    aa = bb = cc = 0

    def mix():
        nonlocal a, b, c, d, e, f, g, h
        a = (a - e) & _MASK64; f ^= (h >> 9);            h = (h + a) & _MASK64
        b = (b - f) & _MASK64; g ^= (a << 9) & _MASK64;  a = (a + b) & _MASK64
        c = (c - g) & _MASK64; h ^= (b >> 23);           b = (b + c) & _MASK64
        d = (d - h) & _MASK64; a ^= (c << 15) & _MASK64; c = (c + d) & _MASK64
        e = (e - a) & _MASK64; b ^= (d >> 14);           d = (d + e) & _MASK64
        f = (f - b) & _MASK64; c ^= (e << 20) & _MASK64; e = (e + f) & _MASK64
        g = (g - c) & _MASK64; d ^= (f >> 17);           f = (f + g) & _MASK64
        h = (h - d) & _MASK64; e ^= (g << 14) & _MASK64; g = (g + h) & _MASK64

    def step():
        nonlocal aa, bb, cc
        cc = (cc + 1) & _MASK64
        bb = (bb + cc) & _MASK64
        for i in range(256):
            x = mm[i]
            m = i & 3
            if m == 0:
                aa = ~(aa ^ ((aa << 21) & _MASK64)) & _MASK64
            elif m == 1:
                aa ^= (aa >> 5)
            elif m == 2:
                aa ^= ((aa << 12) & _MASK64)
            else:
                aa ^= (aa >> 33)
            aa = (mm[(i + 128) & 255] + aa) & _MASK64
            y = (mm[(x >> 3) & 255] + aa + bb) & _MASK64
            mm[i] = y
            bb = (mm[(y >> 11) & 255] + x) & _MASK64
            randrsl[i] = bb

    for _ in range(4):
        mix()
    for src in (randrsl, mm):
        for i in range(0, 256, 8):
            a = (a + src[i]) & _MASK64;     b = (b + src[i + 1]) & _MASK64
            c = (c + src[i + 2]) & _MASK64; d = (d + src[i + 3]) & _MASK64
            e = (e + src[i + 4]) & _MASK64; f = (f + src[i + 5]) & _MASK64
            g = (g + src[i + 6]) & _MASK64; h = (h + src[i + 7]) & _MASK64
            mix()
            mm[i:i + 8] = [a, b, c, d, e, f, g, h]

    out = bytearray()
    nwords = (nbytes + 7) // 8
    idx = 0
    while len(out) < nwords * 8:
        if idx == 0:
            step()
            idx = 256
        idx -= 1
        out.extend(struct.pack(">Q", randrsl[idx]))
    return bytes(out[:nbytes])


def decrypt_video(data: bytes, decode_key) -> bytes:
    """XOR-decrypt the first 131,072 bytes of a Channels video when `decode_key` is non-empty."""
    if not data or not decode_key or str(decode_key).strip() in ("", "0"):
        return data
    seed = int(str(decode_key).strip())
    n = min(len(data), _ENC_PREFIX_LEN)
    ks = isaac64_keystream(seed, n)
    head = (int.from_bytes(data[:n], "big") ^ int.from_bytes(ks, "big")).to_bytes(n, "big")
    return head + data[n:]


# ---- WeChat native CGI (5805 h5auth + 6673 h5exttransfer) --------------------
def _get_h5_token(sender, uin: int, force: bool = False, timeout: float = 15.0) -> str:
    global _auth_token, _auth_expires
    now = time.time()
    with _auth_lock:
        if not force and _auth_token and now < _auth_expires - 300:
            return _auth_token
        ecdh = _field(1, 415) + _field(2, _field(1, len(_P256_PUB)) + _field(2, _P256_PUB))
        req = _field(1, _base_request(uin)) + _field(2, H5AUTH_VERSION) + _field(6, ecdh)
        raw = sender.call_cgi(H5AUTH_CGI, H5AUTH_URI, req, timeout=timeout)
        fields = _parse_pb(raw)
        base_ret = None
        token = ""
        expires = 0
        for fn, wt, val in fields:
            if fn == 1 and wt == 2:
                for bfn, bwt, bval in _parse_pb(val):
                    if bfn == 1 and bwt == 0:
                        base_ret = _signed32(bval)
            elif fn == 2 and wt == 2:
                token = val.decode("utf-8", "replace")
            elif fn == 3 and wt == 0:
                expires = int(val)
        if base_ret not in (0, None) or not token:
            raise RuntimeError(f"h5auth failed: ret={base_ret}, token_len={len(token)}")
        _auth_token = token
        _auth_expires = float(expires) if expires > now + 60 else now + 3600.0
        return _auth_token


def _extract_media(obj: dict) -> dict | None:
    """Mirror WeChat's FeedObjectHandler.getMediaObject: attachment video or object_desc.media[0]."""
    atts = ((obj.get("attachment_list") or {}).get("attachments")) or []
    if atts and atts[0].get("type") == 1:
        medias = ((((atts[0].get("video") or {}).get("video") or {}).get("desc") or {}).get("media")) or []
        if medias:
            return medias[0]
    medias = ((obj.get("object_desc") or {}).get("media")) or []
    return medias[0] if medias else None


def _pick_video_urls(media: dict) -> list[str]:
    """Candidate download URLs in preference order: smallest H.264 spec first, then default stream."""
    base_url = (media.get("url") or "").strip()
    if not base_url:
        return []
    token = (media.get("url_token") or "").strip()
    if token and "token=" not in base_url:
        sep = "" if token.startswith("&") else ("&" if "?" in base_url else "?")
        full = base_url + sep + token
    else:
        full = base_url
    specs = [s for s in (media.get("spec") or []) if s.get("file_format")]
    h264 = [s for s in specs if (s.get("coding_format") or "").lower() == "h264"]
    chosen = sorted(h264 or specs, key=lambda s: (int(s.get("bit_rate") or 10**9),
                                                  int(s.get("width") or 0) * int(s.get("height") or 0)))
    urls = []
    if chosen:
        fmt = chosen[0]["file_format"]
        # wxapp.tc.qq.com rejects X-snsvideoflag with HTTP 400; finder.video.qq.com serves all spec flags
        spec_base = full.replace("wxapp.tc.qq.com", "finder.video.qq.com")
        if spec_base.startswith("http://"):
            spec_base = "https://" + spec_base[len("http://"):]
        sep = "&" if "?" in spec_base else "?"
        urls.append(f"{spec_base}{sep}X-snsvideoflag={fmt}")
    if full not in urls:
        urls.append(full)
    return urls


def fetch_detail(sender, object_id: str, nonce_id: str, timeout: float = 15.0) -> dict:
    """Query pc_findergetcommentdetail (cmd 5259 via h5exttransfer 6673) for one video."""
    uin = sender.uin()
    base_req = _base_request(uin)
    body = json.dumps({
        "direction": 2,
        "finder_basereq": {
            "ctx_info": {"client_report_buff": '{"entranceId":"1002"}'},
            "expt_flag": 1,
            "request_id": f"{int(time.time() * 1000)}000001",
            "scene": 140,
        },
        "identity_scene": 2,
        "last_buffer": "",
        "need_object": 1,
        "object_nonce_id": nonce_id,
        "objectid": str(object_id),
        "platform_scene": 2,
        "pull_scene": 6,
        "scene": 146,
        "tolang": "en",
    }, separators=(",", ":"))
    jsapi = _field(1, FEED_DETAIL_URI) + _field(2, body) + _field(3, FEED_DETAIL_CMD)

    for attempt in range(2):
        token = _get_h5_token(sender, uin, force=(attempt == 1), timeout=timeout)
        req = (
            _field(1, base_req)
            + _field(2, jsapi)
            + _field(3, token)
            + _field(5, FEED_REFERER_URL)
            + _field(6, 400)
            + _field(7, "finderLive")
            + _field(10, 0)
        )
        raw = sender.call_cgi(H5TRANSFER_CGI, H5TRANSFER_URI, req, timeout=timeout)
        base_ret, base_msg = None, ""
        js_ret, js_msg, resp_json = None, "", ""
        for fn, wt, val in _parse_pb(raw):
            if fn == 1 and wt == 2:
                for bfn, bwt, bval in _parse_pb(val):
                    if bfn == 1 and bwt == 0:
                        base_ret = _signed32(bval)
                    elif bfn == 2 and bwt == 2:
                        base_msg = bval.decode("utf-8", "replace")
            elif fn == 2 and wt == 2:
                for sfn, swt, sval in _parse_pb(val):
                    if sfn == 1 and swt == 0:
                        js_ret = _signed32(sval)
                    elif sfn == 2 and swt == 2:
                        js_msg = sval.decode("utf-8", "replace")
                    elif sfn == 3 and swt == 2:
                        resp_json = sval.decode("utf-8", "replace")
        expired = (base_ret in _TIMEOUT_RETS or js_ret in _TIMEOUT_RETS
                   or "timeout" in base_msg.lower() or "timeout" in js_msg.lower())
        if expired and attempt == 0:
            continue
        if base_ret not in (0, None) or js_ret not in (0, None) or not resp_json:
            raise RuntimeError(f"h5exttransfer failed: base_ret={base_ret} js_ret={js_ret} msg={js_msg or base_msg}")
        data = json.loads(resp_json)
        ret = (data.get("BaseResponse") or {}).get("Ret")
        if ret != 0:
            raise RuntimeError(f"pc_findergetcommentdetail Ret={ret}")
        return data
    raise RuntimeError("h5exttransfer failed after token refresh")


def download(sender, finder: dict, out_path: str, cfg=None) -> dict:
    """Fetch detail, download the compact H.264 MP4, Isaac64-decrypt, and save to `out_path`.
    Returns `{path, size, duration, media_type}`."""
    s = settings(cfg)
    max_dur = int(s["max_duration_seconds"])
    hint_dur = int(finder.get("duration") or 0)
    if max_dur > 0 and hint_dur > max_dur:
        raise runtime.TooLong(hint_dur, max_dur)
    hint_mtype = int(finder.get("media_type") or 0)
    if hint_mtype and hint_mtype != 4:
        raise RuntimeError(f"not a video post (media_type={hint_mtype})")

    detail = fetch_detail(sender, finder["object_id"], finder["nonce_id"], timeout=15.0)
    obj = detail.get("object") or {}
    media = _extract_media(obj)
    if not media:
        raise RuntimeError("no media in finder object")
    mtype = int(media.get("media_type") or finder.get("media_type") or 0)
    if mtype and mtype != 4:
        raise RuntimeError(f"not a video media (media_type={mtype})")
    dur = int(media.get("video_play_len") or hint_dur or 0)
    if max_dur > 0 and dur > max_dur:
        raise runtime.TooLong(dur, max_dur)

    urls = _pick_video_urls(media)
    if not urls:
        raise RuntimeError("empty video URL")
    raw = None
    last_err = None
    for u in urls:
        try:
            raw, _ = net.get_bytes(u, int(s["max_bytes"]), float(s["download_timeout_seconds"]))
            break
        except runtime.TooBig:  # the other URLs are mirrors of the same file
            raise
        except Exception as e:
            last_err = e
    if raw is None:
        raise RuntimeError(f"download failed: {last_err}")

    mp4 = decrypt_video(raw, media.get("decode_key"))
    if not runtime.is_mp4(mp4):
        raise RuntimeError(f"decrypted file is not a valid MP4 (head={mp4[:12].hex()})")
    runtime.atomic_write(out_path, mp4)
    return {"path": out_path, "size": len(mp4), "duration": dur, "media_type": mtype}


# ---- User-sent chat videos (base == 43, <videomsg>) --------------------------
def _local_video(video: dict) -> str | None:
    """Existing playable local MP4 WeChat already wrote for this message (if any)."""
    lp = (video or {}).get("local_path") or ""
    if not lp:
        return None
    candidates = [lp]
    if lp.endswith(".mp4"):
        candidates.append(lp[:-4] + "_raw.mp4")
    for p in candidates:
        try:
            if os.path.getsize(p) >= 16:
                with open(p, "rb") as f:
                    head = f.read(12)
                if head[4:8] == b"ftyp":
                    return p
        except OSError:
            continue
    return None


def download_chat_video(sender, video: dict, out_path: str, cfg=None) -> dict:
    """Read a user-sent chat video locally if already downloaded, else fetch via WeChat-debug
    StartDownloadMedia (fileType=4), verify MP4, and save to `out_path`."""
    s = settings(cfg)
    max_dur = int(s["max_duration_seconds"])
    max_bytes = int(s["max_bytes"])
    dur = int(video.get("duration") or 0)
    if max_dur > 0 and dur > max_dur:
        raise runtime.TooLong(dur, max_dur)

    local = _local_video(video)
    if local:
        runtime.check_size(os.path.getsize(local), max_bytes)
        with open(local, "rb") as f:
            mp4 = f.read()
        runtime.atomic_write(out_path, mp4)
        return {"path": out_path, "size": len(mp4), "duration": dur, "origin": "local"}

    cdn_url = (video.get("cdn_url") or "").strip().lower()
    aes_key = (video.get("aes_key") or "").strip().lower()
    expected = int(video.get("length") or 0)
    if not (cdn_url and aes_key):
        cdn_url = (video.get("raw_cdn_url") or "").strip().lower()
        aes_key = (video.get("raw_aes_key") or "").strip().lower()
        expected = int(video.get("raw_length") or 0)
    if not (cdn_url and aes_key):
        raise RuntimeError("no video CDN url or aes_key")
    runtime.check_size(expected, max_bytes)
    if sender is None:
        raise RuntimeError("no WeChat-debug sender for CDN video download")

    # Wait briefly for WeChat's own thumbnail download to finish so it doesn't return -20003.
    lp = video.get("local_path") or ""
    if lp.endswith(".mp4") and os.path.isdir(os.path.dirname(lp)):
        thumb = lp[:-4] + "_thumb.jpg"
        end_thumb = time.monotonic() + 3.0
        while not os.path.exists(thumb) and time.monotonic() < end_thumb:
            time.sleep(0.1)

    timeout = float(s["download_timeout_seconds"])
    deadline = time.monotonic() + timeout
    mp4 = None
    while True:
        local = _local_video(video)
        if local:
            runtime.check_size(os.path.getsize(local), max_bytes)
            with open(local, "rb") as f:
                mp4 = f.read()
            runtime.atomic_write(out_path, mp4)
            return {"path": out_path, "size": len(mp4), "duration": dur, "origin": "local"}
        try:
            mp4 = sender.download_video(
                video.get("me") or "", cdn_url, aes_key,
                expected_size=expected, timeout=max(2.0, deadline - time.monotonic()),
                max_bytes=max_bytes,
            )
            break
        except Refused:
            if time.monotonic() + 1.0 >= deadline:
                raise
            time.sleep(1.0)
    if not runtime.is_mp4(mp4 or b""):
        raise RuntimeError("video not fetched or invalid MP4")
    runtime.atomic_write(out_path, mp4)
    return {"path": out_path, "size": len(mp4), "duration": dur, "origin": "cdn"}
