import datetime
import sys
import time


def log(*a):
    print(datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3], *a, file=sys.stderr, flush=True)


_LAST_LOG: dict[str, float] = {}


def log_throttled(key: str, msg: str, every: float = 3600.0, now: float | None = None):
    """Log `msg` at most once per `every` seconds for the same `key` (keeps a misconfiguration or a flaky
    feed from writing the same error every scheduler tick)."""
    now = time.time() if now is None else now
    if now - _LAST_LOG.get(key, -every) >= every:
        _LAST_LOG[key] = now
        log(msg)
