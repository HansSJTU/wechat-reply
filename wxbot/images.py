"""Image sniffing and WeChat's HEVC "wxgf" container, shared by every transport and the sticker catalog."""
import re
import shutil
import subprocess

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
