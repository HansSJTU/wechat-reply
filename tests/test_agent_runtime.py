"""Regression coverage for the Windows agent runtime and the panel key writer."""
import os
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ai import keys
from wxbot.app.main import ConfigReloader
from wxbot.transport.agent_wechat.client import token_file


class TestAgentRuntime(unittest.TestCase):
    def test_set_keys_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "keys.toml"
            with patch.object(keys, "KEYS_FILE", str(path)):
                keys.set_value("a", "one")
                keys.set_values({"a": "two", "b": "three"})
            self.assertEqual(tomllib.loads(path.read_text(encoding="utf8")), {"a": "two", "b": "three"})
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(os.name == "nt", "Windows daemon paths")
    def test_token_directory(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": "local"}, clear=True):
            self.assertEqual(Path(token_file()), Path("local/agent-wechat/api-token"))
            os.environ["AGENT_WECHAT_DATA_DIR"] = "override"
            self.assertEqual(Path(token_file()), Path("override/api-token"))

    @unittest.skipUnless(os.name == "nt", "Windows config polling")
    def test_poll_for_config_change(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text("chats = []", encoding="utf8")
            applied = threading.Event()
            reload = ConfigReloader(str(path), Mock(), lambda cfg: applied.set())
            worker = threading.Thread(target=reload._watch, daemon=True)
            worker.start()
            try:
                path.write_text('chats = ["alice"]', encoding="utf8")
                self.assertTrue(applied.wait(5))
            finally:
                reload.stop()
                worker.join(5)
            self.assertFalse(worker.is_alive())
