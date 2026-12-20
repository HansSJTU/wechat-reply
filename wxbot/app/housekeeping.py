"""Keep data/ bounded: rotate the launchd logs and expire old media ([housekeeping] in config.toml).

launchd opens data/<name>.out / .log once and hands them to the process as stdout / stderr, so
nothing outside the process can rotate them. Here the process itself moves a log that grew past
`log_max_mb` to .1 (… .`log_keep`) and points its descriptor at a fresh file.

data/media holds the images, videos, stickers, and voice clips saved by the bot; old files expire by
[housekeeping] *_days (0 = keep forever).
"""
import os
import stat
import sys
import threading
import time

from ..core import schema
from ..core.log import log
from ..core.paths import DATA

MEDIA = os.path.join(DATA, "media")
DAY = 86400.0

schema.register(schema.Section("housekeeping", (
    schema.Field("log_max_mb", "num", lo=0.1),
    # log_keep is at least 1 whatever it says, and days below 0 keep forever as 0 does: any number will do
    *(schema.Field(k, "num") for k in ("log_keep", "image_days", "video_days", "emoji_days", "voice_days")))))


def _fd_path(fd):
    try:
        import fcntl
        return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
    except (ImportError, AttributeError, OSError):  # F_GETPATH is macOS-only; Linux exposes /proc/self/fd
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            return None
        if not target.startswith("/") or target.endswith(" (deleted)"):
            return None
        return target


def _shift(path, keep):
    for i in range(keep - 1, 0, -1):
        if os.path.exists(f"{path}.{i}"):
            os.replace(f"{path}.{i}", f"{path}.{i + 1}")
    os.replace(path, f"{path}.1")


def rotate_std_logs(max_bytes, keep=3, fds=(1, 2)):
    """Rotate each regular file behind `fds` that is at least `max_bytes`. Returns the rotated paths."""
    keep = max(1, int(keep))
    groups = {}  # stdout and stderr may share one file
    for fd in fds:
        try:
            st = os.fstat(fd)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_size >= max_bytes:
            groups.setdefault((st.st_dev, st.st_ino), []).append(fd)
    rotated = []
    for (dev, ino), group in groups.items():
        path = _fd_path(group[0])
        try:
            if not path or (os.stat(path).st_dev, os.stat(path).st_ino) != (dev, ino):
                continue  # renamed or replaced meanwhile: not ours to move
        except FileNotFoundError:
            continue
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except (AttributeError, OSError, ValueError):
                pass
        _shift(path, keep)
        new = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            for fd in group:
                os.dup2(new, fd)
        finally:
            os.close(new)
        rotated.append(path)
    return rotated


def clean_media(media_dir=MEDIA, image_days=120, voice_days=30, now=None, video_days=30,
                emoji_days=0):
    """Delete images older than `image_days`, videos (.mp4) older than `video_days`, cached stickers
    (`emoji_*`) older than `emoji_days` (0 or less: keep for the sticker catalog), and voice clips older
    than `voice_days` (0 or less: keep), plus .silk / .pcm / .part scraps a crash left mid-work.
    Returns the number of files removed."""
    now = time.time() if now is None else now
    removed = 0
    try:
        entries = list(os.scandir(media_dir))
    except FileNotFoundError:
        return 0
    for e in entries:
        name = e.name
        if name.endswith((".silk", ".pcm", ".part")):
            days = 1
        elif name.endswith("_voice.wav"):
            days = voice_days
        elif name.endswith(".mp4"):
            days = video_days
        elif name.startswith("emoji_"):
            days = emoji_days
        else:
            days = image_days
        try:
            if not days or days <= 0 or not e.is_file() or now - e.stat().st_mtime < days * DAY:
                continue
            os.unlink(e.path)
            removed += 1
        except FileNotFoundError:
            continue
    return removed


def start(get_cfg, media=True, interval=600.0, on_tick=None):
    """Background thread: check the logs every `interval` seconds; expire media at start and then daily;
    run `on_tick()` each round when given. Returns a `wake()` callable that runs the next round early.
    get_cfg() gives the current config each round, so [housekeeping] edits apply without a restart. A setting it
    can't use (a bot starts with a config that fails validation) costs that job only: `on_tick` still runs."""
    wake = threading.Event()

    def loop():
        last_media, h = 0.0, {}
        while True:
            wake.clear()
            try:
                h = get_cfg().get("housekeeping") or {}
            except (ValueError, OSError) as e:  # config.local.toml broken or mid-replace: keep the last good settings
                log(f"housekeeping: config not readable, keeping the previous settings: {e}")
            try:
                max_bytes = int(float(h.get("log_max_mb", 5)) * (1 << 20))
                for p in rotate_std_logs(max_bytes, int(h.get("log_keep", 3))):
                    log(f"housekeeping: rotated {os.path.basename(p)}")
            except Exception as e:
                log(f"housekeeping: log rotation failed: {type(e).__name__}: {e}")
            if media and time.time() - last_media >= DAY:
                last_media = time.time()
                try:
                    n = clean_media(image_days=float(h.get("image_days", 120)),
                                    voice_days=float(h.get("voice_days", 30)),
                                    video_days=float(h.get("video_days", 30)),
                                    emoji_days=float(h.get("emoji_days", 0)))
                    if n:
                        log(f"housekeeping: removed {n} old file(s) from data/media")
                except Exception as e:
                    log(f"housekeeping: media cleanup failed: {type(e).__name__}: {e}")
            if on_tick is not None:
                try:
                    on_tick()
                except Exception as e:
                    log(f"housekeeping: tick hook failed: {type(e).__name__}: {e}")
            wake.wait(interval)

    threading.Thread(target=loop, name="housekeeping", daemon=True).start()
    return wake.set
