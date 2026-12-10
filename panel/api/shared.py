"""What every /agent API module uses: the panel's bot.db Store, chat names, resolved profiles, and
waiting for the running bot to pick up a config edit."""
import copy
import os
import time

from panel import chat_view
from wxbot.core.config import load_config
from wxbot.core.log import log
from wxbot.core.paths import DATA
from wxbot.core.store import CONFIG_APPLIED_KEY, PROFILE_IDS_KEY, Store

_STORE: Store | None = None


_STORE_PATH: str | None = None


def get_store(db_path: str | None = None) -> Store:
    global _STORE, _STORE_PATH
    p = db_path or os.path.join(DATA, "bot.db")
    if _STORE is None or _STORE_PATH != p:
        _STORE = Store(p)
        _STORE_PATH = p
    return _STORE


def chat_name_map(cfg: dict | None = None) -> dict[str, dict]:
    """The chats of messages.jsonl by id. A config.local.toml with a syntax error (or a bad bot.db) leaves it
    empty rather than failing the request: config_view shows that error so it can be fixed in the panel."""
    try:
        return {c["chat"]: c for c in chat_view.chats(cfg)}
    except Exception as e:
        log(f"panel: chat list unavailable: {type(e).__name__}: {e}")
        return {}


def _resolve_profiles_for_ui(cfg: dict, known_chats: dict[str, dict], bot_names: dict[str, str],
                             st: Store) -> dict[str, dict]:
    return chat_view.resolve_profiles(cfg, known_chats, bot_names, st.get_state(PROFILE_IDS_KEY, {}) or {})


def request_context(cfg: dict | None, db_path: str | None):
    """(config, store, resolved profiles, known chats, chat names the bot saved) for one request."""
    cfg = cfg or load_config()
    st = get_store(db_path)
    known = chat_name_map(cfg)
    bot_names = st.get_state("chat_names", {}) or {}
    return cfg, st, _resolve_profiles_for_ui(cfg, known, bot_names, st), known, bot_names


def strip_per_chat(data: dict) -> dict:
    """Keep only shared/system settings (drop [chat_profiles])."""
    return {k: copy.deepcopy(v) for k, v in (data or {}).items() if k != "chat_profiles"}


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # alive, but someone else's (the bot's pid reused)
        pass
    return True


def wait_for_bot_sync(st: Store, target_mtime: float, timeout: float = 1.5) -> dict:
    """If a live hot-reload-capable bot process is running, wait briefly for it to report the new mtime."""
    applied = st.get_state(CONFIG_APPLIED_KEY)
    if not applied or not pid_alive(applied["pid"]):
        return {"bot_running": False, "applied_live": False, "reload_error": "", "sync_pending": False}
    deadline = time.monotonic() + timeout
    cur = applied
    while True:
        lm = cur.get("local_mtime") or 0.0
        if lm + 1e-3 >= target_mtime:
            ok = bool(cur.get("ok"))
            return {"bot_running": True, "applied_live": ok,
                    "reload_error": "" if ok else str(cur.get("error") or ""), "sync_pending": False}
        if time.monotonic() >= deadline:
            return {"bot_running": True, "applied_live": False, "reload_error": "", "sync_pending": True}
        time.sleep(0.08)
        cur = st.get_state(CONFIG_APPLIED_KEY)
