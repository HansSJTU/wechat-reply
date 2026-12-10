#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["cryptography", "zstandard", "httpx", "frida==17.26.3", "trafilatura", "pypdf", "lunar_python", "cronsim", "feedparser", "PyJWT", "tomlkit", "holidays", "segno"]
# ///
"""Run the offline unit test suite: `uv run tests/run.py [-v] [pattern]`."""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# Tests never write into the live bot's data/ (decision log, media, voice records): modules take their paths from
# wxbot.paths.DATA when they are imported, so point it at a throwaway directory before any test module loads.
_DATA = tempfile.TemporaryDirectory(prefix="wxbot-test-data-")
from wxbot.core import paths  # noqa: E402

paths.DATA = _DATA.name
from wxbot import bootstrap  # noqa: E402

bootstrap.load_all()  # as monitor.py and the panel do: the readers' User-Agents etc.


def main():
    args = sys.argv[1:]
    verbosity = 2 if "-v" in args else 1
    patterns = [a for a in args if a != "-v"]
    loader = unittest.TestLoader()
    if patterns:
        suite = unittest.TestSuite(loader.loadTestsFromName(p) for p in patterns)
    else:
        suite = loader.discover(os.path.dirname(os.path.abspath(__file__)), pattern="test_*.py")
    res = unittest.TextTestRunner(verbosity=verbosity).run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)


if __name__ == "__main__":
    main()
