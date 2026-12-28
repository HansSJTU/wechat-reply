"""The WeChat pictures /agent shows people and groups with. The first time one is asked for, it is fetched in the
background through the bot's transport and kept in data/avatars; the page shows initials meanwhile and asks again
(panel/ui/avatars.js). One at a time, so that a long list never turns into a burst of requests to WeChat."""
import hashlib
import os
import re
import threading
import time

from wxbot import transport
from wxbot.core.config import load_config
from wxbot.core.log import log_throttled
from wxbot.core.paths import DATA
from wxbot.media.images import image_mime

DIR = os.path.join(DATA, "avatars")
DAY = 86400.0
REFRESH = 7 * DAY  # one this old is still shown, and fetched again
EXPIRE = 90 * DAY  # one nobody has looked at for so long is deleted
RETRY = 600.0      # after a failed fetch, or for someone without a picture
MAX_QUEUE = 500
_ID = re.compile(r"[\w@.-]{1,128}", re.ASCII)

_lock = threading.Lock()
_queue: dict[str, None] = {}  # waiting, in order; the first is being fetched
_failed: dict[str, float] = {}  # not asked for again until (monotonic)
_running = False


def _path(user: str) -> str:
    return os.path.join(DIR, hashlib.sha256(user.encode()).hexdigest()[:32])


def _age(path: str) -> float | None:
    try:
        return time.time() - os.stat(path).st_mtime
    except OSError:
        return None


def get(user: str) -> tuple[bytes | None, str]:
    """(picture, its MIME type) of a person or group by WeChat ID, or (None, "") without one (see waiting)."""
    if not _ID.fullmatch(user):
        return None, ""
    path = _path(user)
    age = _age(path)
    if age is None or age > REFRESH:
        _want(user)
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None, ""
    return data, image_mime(data) or "application/octet-stream"


def waiting(user: str) -> bool:
    """Whether its picture is still to be fetched."""
    with _lock:
        return user in _queue


def _want(user: str):
    global _running
    with _lock:
        if user in _queue or len(_queue) >= MAX_QUEUE or _failed.get(user, 0.0) > time.monotonic():
            return
        _queue[user] = None
        if not _running:
            _running = True
            threading.Thread(target=_work, name="avatars", daemon=True).start()


def _work():
    """Fetch what is queued, then end. The transport is asked anew each run: its settings may have changed."""
    global _running
    _expire()
    fetch = None
    while True:
        with _lock:
            user = next(iter(_queue), None)
            if user is None:
                _running = False
                return
        ok = False
        try:
            fetch = fetch or transport.avatars(load_config())
            path = _path(user)
            data = fetch(user, fresh=os.path.exists(path))
            if data and image_mime(data):
                os.makedirs(DIR, exist_ok=True)
                with open(path + ".part", "wb") as f:
                    f.write(data)
                os.replace(path + ".part", path)
                ok = True
        except (Exception, SystemExit) as e:  # SystemExit: the transports' setup errors (no account, no keys)
            log_throttled("panel:avatar", f"panel: avatar not fetched ({type(e).__name__}: {e})", every=300)
        with _lock:
            _queue.pop(user, None)
            _failed.pop(user, None)
            if not ok:
                _failed[user] = time.monotonic() + RETRY


def _expire():
    try:
        paths = [e.path for e in os.scandir(DIR)]
    except OSError:  # not there yet, or not readable
        return
    for p in paths:
        if (_age(p) or 0) > EXPIRE:
            try:
                os.remove(p)
            except OSError:
                pass
