"""A macOS notification for something only the user can fix (a manual send, a QR scan): at most one per 10 min."""
import subprocess
import threading
import time

_last = 0.0
_lock = threading.Lock()


def notice(message: str) -> None:
    global _last
    with _lock:
        if time.time() - _last < 600:
            return
        _last = time.time()
    script = "on run argv\ndisplay notification (item 1 of argv) with title \"WeChat bot\"\nend run"
    try:
        subprocess.run(["osascript", "-e", script, str(message)], check=False, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):  # not macOS, or osascript hung
        pass
