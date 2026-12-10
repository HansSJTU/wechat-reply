"""The config schema (wxbot/core/schema.py): tables declared by their modules, checked in one place."""
import unittest
from unittest.mock import patch

from wxbot.core import config, schema


class TestSchema(unittest.TestCase):
    def test_every_owner_registered_its_table(self):
        # the tables config.toml documents are all declared (bootstrap.load_all ran in tests/run.py)
        for path in ("reply", "llm", "group", "summary", "proactive", "stt", "emoji", "files", "memory",
                     "amap", "google_maps", "wechat"):
            self.assertIn(path, schema.sections(), path)
        self.assertEqual(schema.defaults("emoji")["max_per_turn"], 1)  # the sticker module's own defaults

    def test_fields_ranges_and_per_chat_copies(self):
        config.validate_config({"group": {"reply_threshold": 0.5}, "chat_profiles": {"c": {"group": {"names": ["a"]}}}})
        with self.assertRaisesRegex(ValueError, "group.reply_threshold 不能大于 1"):
            config.validate_config({"group": {"reply_threshold": 2}})
        with self.assertRaisesRegex(ValueError, r"chat_profiles.c.group.names 必须是字符串数组"):
            config.validate_config({"chat_profiles": {"c": {"group": {"names": "a"}}}})
        with self.assertRaisesRegex(ValueError, r"^\[reply\] 必须是表"):
            config.validate_config({"reply": 3})

    def test_a_chat_may_switch_a_table_with_a_bool(self):
        config.validate_config({"chat_profiles": {"c": {"emoji": False}}})
        config.validate_config({"chat_profiles": {"c": {"emoji": {"max_per_turn": 2}}}})
        with self.assertRaisesRegex(ValueError, "chat_profiles.c.emoji 必须是布尔值或表"):
            config.validate_config({"chat_profiles": {"c": {"emoji": "yes"}}})
        with self.assertRaisesRegex(ValueError, "chat_profiles.c.emoji.max_per_turn 不能小于 1"):
            config.validate_config({"chat_profiles": {"c": {"emoji": {"max_per_turn": 0}}}})

    def test_owners_checks_run(self):
        with self.assertRaisesRegex(ValueError, "wechat.transport 必须是"):
            config.validate_config({"wechat": {"transport": "pigeon"}})
        with self.assertRaisesRegex(ValueError, r"\[plugins.weather\] 必须是表"):
            config.validate_config({"plugins": {"weather": 1}})

    def test_refuses_to_check_before_bootstrap(self):
        # a check that skipped the tables nobody had registered yet would pass a broken config
        with patch.object(schema, "_loaded", False):
            with self.assertRaisesRegex(RuntimeError, "bootstrap.load_all"):
                config.validate_config({})
            with self.assertRaisesRegex(RuntimeError, "bootstrap.load_all"):
                schema.defaults("emoji")


if __name__ == "__main__":
    unittest.main()
