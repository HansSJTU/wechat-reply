#!/usr/bin/env -S uv run
"""Run the offline unit test suite: `uv run tests/run.py [-v] [pattern]`."""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# Tests never write into the live bot's data/ (decision log, media, voice records): modules take their paths from
# wxbot.core.paths.DATA when they are imported, so point it at a throwaway directory before any test module loads.
_DATA = tempfile.TemporaryDirectory(prefix="wxbot-test-data-")
from wxbot.core import paths  # noqa: E402

paths.DATA = _DATA.name
from wxbot.app import bootstrap  # noqa: E402
from wxbot.core.config import local_config_path  # noqa: E402

bootstrap.load_all()  # as monitor.py and the panel do: the readers' User-Agents etc.


# ...nor into the live bot's config: the bot hot-reloads config.local.toml, so a test that writes it by mistake (a
# handler left unpatched) would change what the running bot does. Fail the run if either file changed.
_CONFIGS = list(dict.fromkeys([
    os.path.abspath(os.path.join(ROOT, "config.toml")),
    os.path.abspath(os.path.join(ROOT, "config.local.toml")),
    os.path.abspath(local_config_path()),
]))


def _snapshot() -> dict:
    out = {}
    for p in _CONFIGS:
        try:
            with open(p, "rb") as f:
                out[p] = f.read()
        except FileNotFoundError:
            out[p] = None
    return out


def main():
    args = sys.argv[1:]
    verbosity = 2 if "-v" in args else 1
    patterns = [a for a in args if a != "-v"]
    loader = unittest.TestLoader()
    if patterns:
        suite = unittest.TestSuite(loader.loadTestsFromName(p) for p in patterns)
    else:
        suite = loader.discover(os.path.dirname(os.path.abspath(__file__)), pattern="test_*.py")
    before = _snapshot()
    res = unittest.TextTestRunner(verbosity=verbosity).run(suite)
    touched = [os.path.relpath(p, ROOT) for p, v in _snapshot().items() if v != before[p]]
    if touched:
        print(f"FAILED: the tests changed {', '.join(touched)} (the live bot reads it)", file=sys.stderr)
    sys.exit(0 if res.wasSuccessful() and not touched else 1)


if __name__ == "__main__":
    main()
