"""Shared test helpers: isolated Store, panel store cleanup, keys.toml isolation, and Node UI runner."""
import os
import shutil
import subprocess
import tempfile
from unittest.mock import patch

from wxbot.core.store import Store

JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"0" * 64
MP4_BYTES = b"\x00\x00\x00\x1cftypisom" + b"0" * 1024


def temp_store(case) -> tuple[str, Store]:
    """Create a temporary directory and SQLite `Store`, both cleaned up automatically on `case`."""
    td = tempfile.TemporaryDirectory()
    st = Store(os.path.join(td.name, "bot.db"))
    case.addCleanup(td.cleanup)
    case.addCleanup(st.db.close)
    return td.name, st


def close_panel_store():
    """Close and reset `panel.agent_panel`'s cached SQLite handle."""
    from panel import agent_panel

    if agent_panel._STORE is not None:
        agent_panel._STORE.db.close()
        agent_panel._STORE = None
    agent_panel._STORE_PATH = None


def isolate_keys(case, *env_vars: str, initial: str | None = None) -> tuple[str, str]:
    """Point `ai.keys` at a fresh temp `keys.toml` and clear `env_vars`, restored on `case` cleanup."""
    from ai import keys

    td = tempfile.TemporaryDirectory()
    case.addCleanup(td.cleanup)
    kf = os.path.join(td.name, "keys.toml")
    if initial is not None:
        with open(kf, "w", encoding="utf-8") as f:
            f.write(initial)
    patches = [
        patch.object(keys, "SECRETS", td.name),
        patch.object(keys, "KEYS_FILE", kf),
        patch.object(keys, "_file_cache", None),
        patch.object(keys, "_file_sig", None),
        patch.dict(os.environ, {k: "" for k in env_vars}, clear=False),
    ]
    for p in patches:
        p.start()
        case.addCleanup(p.stop)
    return td.name, kf


def run_ui_js(case, script: str, *, preamble: str = "") -> str:
    """Execute `script` against the panel's bundled `ui_js()` in Node with minimal DOM stubs."""
    node = shutil.which("node")
    if not node:
        case.skipTest("node not installed")
    from panel.server import ui_js

    harness = (
        "global.document = { querySelector: () => null, querySelectorAll: () => [], addEventListener() {} };\n"
        "global.window = { matchMedia: () => ({ matches: false, addEventListener() {} }) };\n"
        "global.localStorage = { getItem: () => null, setItem() {} };\n"
        "const must = (ok, msg) => { if (!ok) throw new Error(msg || 'assertion failed'); };\n"
        f"{preamble}\n"
        f"{ui_js()}\n"
        f"{script}\n"
    )
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "ui.js")
        with open(path, "w", encoding="utf-8") as f:
            f.write(harness)
        r = subprocess.run([node, path], capture_output=True, text=True)
    case.assertEqual(r.returncode, 0, r.stderr or r.stdout)
    return r.stdout
