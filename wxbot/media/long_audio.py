"""L2: Long-form speech audio extraction & adaptive chunked STT for subtitle-less videos (Bilibili, YouTube).

When a speech/lecture video has no available subtitles during deep analysis:
  1. Download audio-only via `yt-dlp` (with Bilibili cookies via a private temporary Netscape jar when present).
  2. Probe duration via `ffprobe` and pick a chunk ceiling tailored to the actually configured `[stt]` provider
     (e.g. DeepSeek ASR's 120s/8 MiB cap vs OpenAI / Gemini / Volcengine / local HTTP STT).
  3. If the entire audio fits within the ceiling, transcribe in one shot; otherwise run `ffmpeg silencedetect` to
     split on natural speaker pauses near the target chunk duration instead of slicing mid-sentence.
  4. Transcribe 16 kHz mono 16-bit WAV chunks concurrently with bounded workers and return a `[mm:ss]` transcript.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

import ai
from ai import keys

from ..core import paths
from ..core.log import log
from ..infra import net, runtime
from . import stt

# Conservative per-chunk duration ceilings (seconds) for 16 kHz mono 16-bit PCM WAV (~1.92 MB / min):
#   deepseek : hard cap 120 s & 8 MiB (ai/audio.py) -> 105 s (~3.36 MB)
#   gemini   : inline base64 WAV cap ~14 MiB        -> 330 s (~10.56 MB)
#   openai   : 25 MiB multipart cap (~13 min WAV)   -> 540 s (~17.28 MB)
#   volc     : flash recognition handles long clips -> 600 s (good balance for concurrency & latency)
#   http     : user's local/remote STT service      -> 480 s (good balance for concurrency & timeout)
PROVIDER_CHUNK_SECONDS = {
    "deepseek": 105.0,
    "gemini": 330.0,
    "openai": 540.0,
    "volc": 600.0,
    "http": 480.0,
}
DEFAULT_CHUNK_SECONDS = 300.0
MIN_CHUNK_SECONDS = 30.0
MAX_AUDIO_BYTES = 250_000_000  # 250 MB safety cap for audio-only stream download
MAX_WORKERS = 3
CACHE_TTL_SECONDS = 6 * 3600
DISK_CACHE_TTL_SECONDS = 7 * 86400
DISK_CACHE_MAX_FILES = 128
CACHE_DIR = os.path.join(paths.DATA, "transcripts")

_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9]+(?:\.[0-9]+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)(?:\s*\|\s*silence_duration:\s*([0-9]+(?:\.[0-9]+)?))?")
_TRANSCRIPT_CACHE = runtime.Cache()


class LongAudioError(RuntimeError):
    """Readable error for audio download / slicing / STT failure."""


def format_ts(seconds: float) -> str:
    """Format seconds as `mm:ss` or `h:mm:ss`."""
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    return f"{hours}:{mins:02d}:{secs:02d}" if hours > 0 else f"{mins:02d}:{secs:02d}"


def chunk_seconds_for(cfg: dict | None) -> tuple[float, str]:
    """Adaptive per-chunk duration limit `(seconds, provider_tag)` matched to the configured `[stt]` provider."""
    s = stt.settings(cfg)
    if s.get("provider") == "http" and (s.get("url") or "").strip():
        return PROVIDER_CHUNK_SECONDS["http"], "http"
    try:
        m = ai.resolve(cfg, "stt")
        dialect = (m.options.get("transcribe") or m.provider or "").strip().lower()
    except Exception:
        dialect = ""
    return PROVIDER_CHUNK_SECONDS.get(dialect, DEFAULT_CHUNK_SECONDS), (dialect or "default")


def _write_netscape_cookies(cookie_header: str, domain: str, path: str) -> None:
    """Write a raw `k=v; k2=v2` Cookie header into a mode-0600 Netscape cookie jar for `yt-dlp`."""
    dom = "." + domain.lstrip(".")
    lines = ["# Netscape HTTP Cookie File"]
    for part in (cookie_header or "").split(";"):
        p = part.strip()
        if "=" not in p:
            continue
        name, val = p.split("=", 1)
        name, val = name.strip(), val.strip()
        if not name or "\n" in name or "\r" in name or "\n" in val or "\r" in val:
            continue
        lines.append(f"{dom}\tTRUE\t/\tTRUE\t0\t{name}\t{val}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise


def probe_duration(path: str) -> float:
    """Return media duration in seconds via `ffprobe` (0.0 if unknown)."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if r.returncode == 0:
            val = float((r.stdout or "").strip().splitlines()[0])
            return val if val > 0 else 0.0
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        pass
    return 0.0


def detect_silences(path: str, *, noise_db: int = -32, min_dur: float = 0.45,
                    timeout: float = 90.0) -> list[tuple[float, float]]:
    """Return `[(midpoint_sec, silence_duration_sec), ...]` detected by `ffmpeg silencedetect`."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return []
    cmd = [
        ffmpeg, "-nostdin", "-hide_banner", "-i", path,
        "-vn", "-af", f"silencedetect=noise={noise_db}dB:d={min_dur}",
        "-f", "null", "-",
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    silences: list[tuple[float, float]] = []
    cur_start: float | None = None
    for line in (r.stderr or "").splitlines():
        if m := _SILENCE_START_RE.search(line):
            cur_start = float(m.group(1))
        elif m := _SILENCE_END_RE.search(line):
            end = float(m.group(1))
            dur = float(m.group(2)) if m.group(2) else (end - cur_start if cur_start is not None else min_dur)
            start = cur_start if cur_start is not None else max(0.0, end - dur)
            silences.append(((start + end) * 0.5, max(0.0, dur)))
            cur_start = None
    return silences


def plan_splits(duration: float, max_chunk_s: float,
                silences: list[tuple[float, float]] | None = None) -> list[tuple[float, float]]:
    """Plan `[(start_s, end_s), ...]` covering `[0, duration]` with every chunk <= `max_chunk_s`.

    Prefers splitting on silence midpoints inside `[pos + 0.65 * cap, pos + cap]`, favoring longer pauses near
    ~90% of the cap so sentences are not cut mid-word.
    """
    dur = max(0.0, float(duration))
    cap = max(MIN_CHUNK_SECONDS, float(max_chunk_s))
    if dur <= 0:
        return []
    if dur <= cap + 1e-6:
        return [(0.0, dur)]

    pts = sorted((t, d) for t, d in (silences or ()) if 0.0 < t < dur)
    segments: list[tuple[float, float]] = []
    pos = 0.0
    while pos < dur - 0.5:
        rem = dur - pos
        if rem <= cap + 1e-6:
            segments.append((pos, dur))
            break
        lo = pos + cap * 0.65
        hi = pos + cap
        ideal = pos + cap * 0.90
        cands = [(t, d) for t, d in pts if lo <= t <= hi]
        if cands:
            # Prefer proximity to ideal (~90% cap) with a bonus for clearer/longer pauses
            best_t = max(cands, key=lambda td: min(td[1], 2.0) * 6.0 - abs(td[0] - ideal))[0]
            cut = best_t
        else:
            cut = hi
        if cut <= pos + 1.0:
            cut = min(dur, pos + cap)
        segments.append((pos, cut))
        pos = cut
    return segments


def _extract_wav_segment(src: str, dst: str, start_s: float, end_s: float, timeout: float = 60.0) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise LongAudioError("本机未找到 ffmpeg，无法抽取音频进行语音转写")
    dur = max(0.2, end_s - start_s)
    cmd = [
        ffmpeg, "-y", "-nostdin", "-loglevel", "error",
        "-ss", f"{start_s:.3f}", "-t", f"{dur:.3f}", "-i", src,
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        dst,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if r.returncode != 0 or not os.path.isfile(dst) or os.path.getsize(dst) <= 44:
        err = " ".join((r.stderr or "").split())[:180]
        raise LongAudioError(f"ffmpeg 切分音频失败：{err or f'exit {r.returncode}'}")


def download_audio(url: str, out_dir: str, *, max_minutes: float = 90.0, timeout: float = 180.0,
                   cookie_header: str = "", cookie_domain: str = "", referer: str = "") -> tuple[str, float]:
    """Download audio-only stream via `yt-dlp` into `out_dir`. Returns `(audio_path, duration_seconds)`."""
    if not net.readable(url):
        raise LongAudioError("不是可下载的公开音视频链接")
    net.public_host(url)
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        raise LongAudioError("本机未找到 yt-dlp，无法下载无字幕视频的音轨进行转写")

    template = os.path.join(out_dir, "audio.%(ext)s")
    cmd = [
        ytdlp,
        "--no-playlist", "--no-exec", "--no-warnings", "--no-progress",
        "--max-filesize", f"{MAX_AUDIO_BYTES}",
        "-f", "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
        "-o", template,
    ]
    if max_minutes > 0:
        cmd.extend(["--match-filter", f"duration <= {int(max_minutes * 60)}"])
    if referer:
        cmd.extend(["--add-header", f"Referer:{referer}"])
    jar_path = ""
    if cookie_header and cookie_domain:
        jar_path = os.path.join(out_dir, "cookies.txt")
        _write_netscape_cookies(cookie_header, cookie_domain, jar_path)
        cmd.extend(["--cookies", jar_path])
    cmd.append(url)

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise LongAudioError(f"下载音频超时（超过 {int(timeout)} 秒）") from None
    finally:
        if jar_path:
            with contextlib.suppress(OSError):
                os.unlink(jar_path)

    files = [
        os.path.join(out_dir, f) for f in os.listdir(out_dir)
        if f.startswith("audio.") and not f.endswith((".part", ".ytdl"))
    ]
    if not files:
        detail = " ".join((r.stderr or r.stdout or "").split())
        if "does not pass filter" in detail.lower() or "duration" in detail.lower():
            raise LongAudioError(f"视频时长超过音轨转写上限（{int(max_minutes)} 分钟）")
        raise LongAudioError(f"下载音轨失败：{detail[:180] or f'exit {r.returncode}'}")

    audio_path = max(files, key=lambda p: os.path.getsize(p))
    dur = probe_duration(audio_path)
    if max_minutes > 0 and dur > max_minutes * 60 + 5:
        raise LongAudioError(f"视频时长 {int(dur // 60)} 分钟，超过音轨转写上限（{int(max_minutes)} 分钟）")
    return audio_path, dur


def _stt_cfg_for_long_chunk(cfg: dict | None, chunk_s: float) -> dict:
    """Copy `cfg` with `[stt].timeout_seconds` high enough for a multi-minute chunk."""
    base = dict(cfg or {})
    s = dict(stt.settings(base))
    min_timeout = max(90.0, chunk_s * 0.45)
    s["timeout_seconds"] = max(float(s.get("timeout_seconds") or 60), min_timeout)
    if not s.get("prompt") or s["prompt"].startswith("微信语音"):
        s["prompt"] = "演讲或视频音轨。请准确转写，保留专业术语并加标点。"
    base["stt"] = s
    return base


def _file_tag(path: str) -> str:
    """A short content hash of `path` (12 hex)."""
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()[:12]


def transcribe_audio_file(audio_path: str, cfg: dict | None, *, duration: float = 0.0,
                          terms=(), steps=runtime.NO_STEPS) -> tuple[str, float, int]:
    """Slice `audio_path` adaptively for `[stt]` and transcribe it -> `(transcript, duration_s, chunks)`."""
    if not shutil.which("ffmpeg"):
        raise LongAudioError("本机未找到 ffmpeg，无法进行长音频转写")
    dur = float(duration) if duration and duration > 0 else probe_duration(audio_path)
    if dur <= 0:
        raise LongAudioError("无法识别音频时长")

    cap_s, provider_tag = chunk_seconds_for(cfg)
    silences = detect_silences(audio_path) if dur > cap_s else []
    segments = plan_splits(dur, cap_s, silences)
    if not segments:
        raise LongAudioError("音频为空")

    long_cfg = _stt_cfg_for_long_chunk(cfg, max(e - s for s, e in segments))
    steps.start(f"语音转写（{len(segments)} 段）" if len(segments) > 1 else "语音转写")
    steps.note(f"STT={provider_tag}，片长上限 {int(cap_s)}s")

    # Each chunk's file name is its key at the [stt] service (an HTTP STT may keep clips by it and answer a known key
    # with the clip it already has), so it names this very audio: a hash of the file and the slice's time range.
    # "chunk_000.wav" for every recording once got a 视频号 the first minutes of an earlier talk.
    tag = _file_tag(audio_path)
    with tempfile.TemporaryDirectory(prefix="wxbot_stt_chunks_") as td:
        wav_jobs: list[tuple[int, float, str]] = []
        for idx, (s0, s1) in enumerate(segments):
            wav_path = os.path.join(td, f"long_{tag}_{int(s0 * 1000)}-{int(s1 * 1000)}.wav")
            _extract_wav_segment(audio_path, wav_path, s0, s1)
            wav_jobs.append((idx, s0, wav_path))

        def run_one(job: tuple[int, float, str]) -> tuple[int, float, str, str]:
            idx, s0, wav_path = job
            res = stt.transcribe(wav_path, long_cfg, terms=terms)  # its key at the service: the file name
            return idx, s0, (res.text or "").strip(), res.error

        results: list[tuple[int, float, str, str]] = []
        workers = min(MAX_WORKERS, len(wav_jobs))
        if workers <= 1:
            results = [run_one(j) for j in wav_jobs]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="long-stt") as pool:
                results = list(pool.map(run_one, wav_jobs))

    results.sort(key=lambda x: x[0])
    lines: list[str] = []
    errors: list[str] = []
    for _, s0, text, err in results:
        if text:
            lines.append(f"[{format_ts(s0)}] {text}")
        elif err:
            errors.append(err)
    if not lines:
        raise LongAudioError(f"音轨转写失败：{errors[0][:160] if errors else '未识别出语音内容'}")
    if errors:
        steps.note(f"其中 {len(errors)}/{len(results)} 段转写失败，已保留其余内容")
    return "\n".join(lines), dur, len(segments)


def _disk_cache_path(key: str) -> str:
    return os.path.join(CACHE_DIR, f"{key}.json")


def _read_disk_cache(key: str) -> dict | None:
    path = _disk_cache_path(key)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    saved_at = float(raw.get("saved_at") or 0)
    transcript = str(raw.get("transcript") or "").strip()
    if not transcript or (DISK_CACHE_TTL_SECONDS > 0 and time.time() - saved_at > DISK_CACHE_TTL_SECONDS):
        with contextlib.suppress(OSError):
            os.unlink(path)
        return None
    return {
        "transcript": transcript,
        "duration": int(raw.get("duration") or 0),
        "chunks": int(raw.get("chunks") or 1),
    }


def _write_disk_cache(key: str, url: str, entry: dict) -> None:
    payload = {
        "url": url,
        "saved_at": round(time.time(), 1),
        "duration": int(entry.get("duration") or 0),
        "chunks": int(entry.get("chunks") or 1),
        "transcript": str(entry.get("transcript") or ""),
    }
    try:
        runtime.atomic_write(_disk_cache_path(key), json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        files = [
            os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR)
            if f.endswith(".json") and not f.startswith(".")
        ]
        if len(files) > DISK_CACHE_MAX_FILES:
            files.sort(key=lambda p: os.path.getmtime(p))
            for old in files[: len(files) - DISK_CACHE_MAX_FILES]:
                with contextlib.suppress(OSError):
                    os.unlink(old)
    except OSError as e:
        log(f"long_audio: disk cache write skipped: {type(e).__name__}: {e}")


def _cache_key(source: str) -> str:
    return hashlib.sha1((source or "").strip().encode("utf-8")).hexdigest()[:20]


def forget_transcript(source: str) -> None:
    """Drop `source`'s cached transcript (it turned out to be of something else)."""
    key = _cache_key(source)
    _TRANSCRIPT_CACHE.drop(key)
    with contextlib.suppress(OSError):
        os.unlink(_disk_cache_path(key))


def cached_transcript(source: str, produce, *, steps=runtime.NO_STEPS) -> dict:
    """The transcript of `source` (a canonical URL, or "media:<id>" for a chat video) from the memory or disk cache
    (`data/transcripts/`), else `produce()` -> `{transcript, duration, chunks}`, cached. Returns it with `cached`.
    Re-runs and bot restarts reuse a transcript without downloading or running STT again."""
    key = _cache_key(source)
    mine, hit = _TRANSCRIPT_CACHE.claim(key, CACHE_TTL_SECONDS, 600.0, take_over=True)
    if hit is not None:
        steps.start("复用转写缓存")
        steps.note(f"已缓存 {len(hit.get('transcript') or '')} 字")
        return {**hit, "cached": True}
    result = None
    try:
        disk_hit = _read_disk_cache(key)
        if disk_hit is not None:
            result = disk_hit
            steps.start("复用转写缓存")
            steps.note(f"本地缓存 {len(disk_hit['transcript'])} 字")
            log(f"long_audio: {source[:70]} -> disk cache hit ({len(disk_hit['transcript'])} chars)")
            return {**disk_hit, "cached": True}
        result = produce()
        _write_disk_cache(key, source, result)
        return {**result, "cached": False}
    finally:
        _TRANSCRIPT_CACHE.finish(key, mine, result)


def transcribe_video_url(url: str, cfg: dict | None, *, duration_hint: float = 0.0,
                         max_minutes: float = 90.0, terms=(), steps=runtime.NO_STEPS) -> dict:
    """Download a video's audio track via `yt-dlp` and transcribe it adaptively with `[stt]` (cached per URL).

    Returns `{transcript, duration, chunks, cached}`.
    """
    if max_minutes > 0 and duration_hint and duration_hint > max_minutes * 60 + 5:
        raise LongAudioError(f"视频时长 {int(duration_hint // 60)} 分钟，超过音轨转写上限（{int(max_minutes)} 分钟）")

    def produce() -> dict:
        host = (urlsplit(url).hostname or "").lower()
        cookie_header, cookie_domain, referer = "", "", ""
        if host == "bilibili.com" or host.endswith(".bilibili.com") or host in ("b23.tv", "acg.tv"):
            cookie_header = (keys.get("bilibili_cookie") or "").strip()
            cookie_domain = "bilibili.com"
            referer = "https://www.bilibili.com/"

        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="wxbot_long_audio_") as td:
            steps.start("下载音轨")
            audio_path, dur = download_audio(
                url, td, max_minutes=max_minutes,
                cookie_header=cookie_header, cookie_domain=cookie_domain, referer=referer,
            )
            dl_s = time.monotonic() - t0
            t1 = time.monotonic()
            transcript, dur, chunks = transcribe_audio_file(
                audio_path, cfg, duration=dur or duration_hint, terms=terms, steps=steps,
            )
            stt_s = time.monotonic() - t1
            log(f"long_audio: {url[:70]} -> {len(transcript)} chars ({int(dur)}s, {chunks} chunk(s), "
                f"dl {dl_s:.1f}s, stt {stt_s:.1f}s)")
            return {"transcript": transcript, "duration": int(dur), "chunks": chunks}

    return cached_transcript(url, produce, steps=steps)


def transcribe_media_file(path: str, cfg: dict | None, *, duration: float = 0.0, max_minutes: float = 90.0,
                          label: str = "", terms=(), steps=runtime.NO_STEPS) -> dict:
    """Transcribe a local video or audio file's speech (a 视频号 or chat video already on disk) -> `{transcript,
    duration, chunks}`; ffmpeg reads the audio track straight from the MP4."""
    dur = float(duration) if duration and duration > 0 else probe_duration(path)
    if max_minutes > 0 and dur > max_minutes * 60 + 5:
        raise LongAudioError(f"视频时长 {int(dur // 60)} 分钟，超过音轨转写上限（{int(max_minutes)} 分钟）")
    t0 = time.monotonic()
    transcript, dur, chunks = transcribe_audio_file(path, cfg, duration=dur, terms=terms, steps=steps)
    log(f"long_audio: {label or os.path.basename(path)} -> {len(transcript)} chars ({int(dur)}s, {chunks} chunk(s), "
        f"stt {time.monotonic() - t0:.1f}s)")
    return {"transcript": transcript, "duration": int(dur), "chunks": chunks}
