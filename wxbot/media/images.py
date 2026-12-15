"""Image sniffing and WeChat's HEVC "wxgf" container, shared by every transport and the sticker catalog."""
import base64
import re
import shutil
import subprocess
import time

from ai import usage

from ..core.log import log
from ..infra import llm, net, runtime

IMAGE_MAGICS = {
    b"\xff\xd8\xff": "jpg",
    b"\x89PNG": "png",
    b"GIF8": "gif",
    b"wxgf": "wxgf",
}
MIME = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}


def image_kind(head: bytes):
    """"jpg" / "png" / "gif" / "wxgf" / "webp" from the first 12 bytes, else None (also how a decrypted
    WeChat image is told from garbage, so a RIFF that is not WEBP, e.g. a WAV, is none)."""
    for magic, kind in IMAGE_MAGICS.items():
        if head.startswith(magic):
            return kind
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def image_mime(data: bytes) -> str | None:
    """MIME type of a web image (jpg / png / gif / webp), else None."""
    return MIME.get(image_kind(data) or "")


def normalize_image(data: bytes) -> tuple[bytes | None, str | None]:
    """Sniff image format and convert WeChat's `wxgf` container to JPEG.
    Returns `(bytes, kind)`; bytes is None when a `wxgf` image could not be decoded."""
    kind = image_kind(data)
    if kind == "wxgf":
        return wxgf_to_jpeg(data), "jpg"
    return data, kind


def wxgf_to_jpeg(data: bytes) -> bytes | None:
    """WeChat's own HEVC image container ("wxgf") -> JPEG via ffmpeg, or None.

    After the header come one or two raw HEVC streams, each starting at a VPS NAL unit; with
    two, the small one is the alpha mask and the larger one the picture.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not data.startswith(b"wxgf") or len(data) < 8:
        return None
    vps = [m.start() for m in re.finditer(rb"\x00\x00\x00\x01\x40\x01", data[data[4]:])]
    if not vps:
        return None
    bounds = list(zip(vps, vps[1:] + [len(data) - data[4]]))
    s, e = max(bounds, key=lambda b: b[1] - b[0])
    try:
        r = subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-f", "hevc", "-i", "-",
                            "-frames:v", "1", "-q:v", "2", "-f", "image2", "-c:v", "mjpeg", "-"],
                           input=data[data[4]:][s:e], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 and r.stdout.startswith(b"\xff\xd8") else None


# ---- 简介 of a post's images / video -----------------------------------------------
def summary_length(cap: int, n_images: int) -> str:
    """The length the vision prompt asks for, e.g. "120-280": 280 字 per started batch of 6 images, at most 70%
    of the `max_summary_chars` cut (0 = none), so a long post's 简介 is not cut mid-sentence. The defaults
    (cap 400, up to 6 images) give the original 120-280."""
    top = 280 * max(1, -(-n_images // 6))
    if cap > 0:
        top = min(top, int(cap * 0.7))
    return f"{min(120, top)}-{top}"


def summarize_images(llm_cfg, s: dict, *, site, key, urls, head, post, prompt, ua, headers=None) -> str:
    """Download up to `<site>_max_images` of `urls` and write a 简介 of `head` (the post's text lines) plus
    the images with the vision LLM. s: the readers' settings (sites.settings: timeout, cache and the
    [links.<site>] image limits). post: what the post is called (原笔记 / 原博). Cached in MEDIA under `key`."""
    timeout = float(s["timeout_seconds"])
    mine, hit = runtime.MEDIA.claim(key, float(s["cache_minutes"]) * 60,
                            timeout + float(llm_cfg.get("timeout_seconds", 60)) + 10)
    if mine is None:
        return (hit or {}).get("summary", "")
    result = None
    try:
        t0 = time.monotonic()
        parts = []
        for u in urls[:max(1, int(s[site]["max_images"]))]:
            try:
                raw, _ = net.get_bytes(u, max_bytes=int(s[site]["image_max_bytes"]), timeout=timeout, ua=ua,
                                       headers={**(headers or {}), "Accept": "image/jpeg,image/png,image/webp,*/*;q=0.5"})
            except Exception as e:
                log(f"{site}: image download skipped ({u[:60]}): {type(e).__name__}: {e}")
                continue
            if mime := image_mime(raw):
                parts.append({"type": "input_image", "image_url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"})
        if not parts:
            return ""
        dl_s = time.monotonic() - t0
        text = "\n".join([*head, f"附图：{len(parts)} 张（{post}共 {len(urls)} 张）"])
        inp = [{"role": "user", "content": [{"type": "input_text", "text": text}, *parts]}]
        t1 = time.monotonic()
        limit = int(s[site]["max_summary_chars"])
        prompt = prompt.replace("{length}", summary_length(limit, len(parts)))
        with usage.scope(action=f"{site}_images"):
            out = llm.complete(llm_cfg, "link_summary", prompt, inp)
        summary = " ".join(llm._clean(out).split())
        if limit > 0:
            summary = summary[:limit]
        if summary:
            log(f"{site}: images {key} ({len(parts)}/{len(urls)} imgs, dl {dl_s:.1f}s, "
                f"ai {time.monotonic() - t1:.1f}s): {summary[:60]}")
            result = {"kind": "image", "summary": summary, "path": None}
        return summary
    finally:
        runtime.MEDIA.finish(key, mine, result)
