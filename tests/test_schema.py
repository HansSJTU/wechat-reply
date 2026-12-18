"""The config schema (wxbot/core/schema.py): tables declared by their modules, checked in one place."""
import json
import os
import tomllib
import unittest
from unittest.mock import patch

from helpers import run_ui_js, temp_store

from panel.api import config as config_api
from panel.api import shared
from wxbot.core import config, schema
from wxbot.core.paths import ROOT


class TestSchema(unittest.TestCase):
    def test_every_owner_registered_its_table(self):
        # every table config.toml documents is declared (bootstrap.load_all ran in tests/run.py), but for
        # those checked elsewhere: the models by ai/registry.py, the plugins each by its own validate_config
        with open(os.path.join(ROOT, "config.toml"), "rb") as f:
            tables = {k for k, v in tomllib.load(f).items() if isinstance(v, dict)}
        self.assertEqual(tables - set(schema.sections()) - {"models", "providers", "plugins"}, set())
        self.assertEqual(schema.defaults("emoji")["max_per_turn"], 1)  # the sticker module's own defaults

    def test_fields_ranges_and_per_chat_copies(self):
        config.validate_config({"group": {"reply_threshold": 0.5}, "chat_profiles": {"c": {"group": {"names": ["a"]}}}})
        with self.assertRaisesRegex(ValueError, "group.reply_threshold 不能大于 1"):
            config.validate_config({"group": {"reply_threshold": 2}})
        with self.assertRaisesRegex(ValueError, r"chat_profiles.c.group.names 必须是字符串数组"):
            config.validate_config({"chat_profiles": {"c": {"group": {"names": "a"}}}})
        with self.assertRaisesRegex(ValueError, r"^\[reply\] 必须是表"):
            config.validate_config({"reply": 3})

    def test_every_default_is_in_its_own_range(self):
        for path, sec in schema.sections().items():
            d = sec.defaults or {}
            for f in sec.fields:
                if f.kind == "num" and f.key in d:
                    self.assertTrue((f.lo is None or d[f.key] >= f.lo) and (f.hi is None or d[f.key] <= f.hi),
                                    f"{path}.{f.key} = {d[f.key]} outside [{f.lo}, {f.hi}]")

    def test_a_number_that_breaks_its_feature_is_refused(self):
        """Only that one: a number out of range blocks every save, so what the code clamps or reads as "none" passes."""
        config.validate_config({
            "video": {"max_duration_seconds": 0, "compress_above_mb": 0, "wait_seconds": 0, "max_frames": 0, "inline_max_mb": 0,
                      "compress_crf": 51, "compress_max_side": 0, "compress_fps": 0},
            "links": {"max_per_message": 0, "xhs": {"image_text_threshold": 0, "max_summary_chars": 0, "max_images": 0},
                      "bili": {"short_video_max_seconds": 0, "subtitle_max_chars": 0},
                      "zhihu": {"question_answers": 50}, "douban": {"topic_replies": 50}},
            "housekeeping": {"image_days": -1, "log_keep": 0}, "media": {"image_wait_seconds": 0}})
        for cfg, msg in (({"video": {"max_bytes": 0}}, "video.max_bytes 不能小于"),
                         ({"video": {"fps": 0}}, "video.fps 不能小于"),
                         ({"video": {"timeout_seconds": 0}}, "video.timeout_seconds 不能小于"),
                         ({"links": {"weibo": {"image_max_bytes": 0}}}, "links.weibo.image_max_bytes 不能小于"),
                         ({"housekeeping": {"log_max_mb": "x"}}, "housekeeping.log_max_mb 必须是有限数字"),
                         ({"media": {"fetch_timeout_seconds": 0}}, "media.fetch_timeout_seconds 不能小于 1")):
            with self.assertRaisesRegex(ValueError, msg):
                config.validate_config(cfg)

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
            with self.assertRaisesRegex(RuntimeError, "bootstrap.load_all"):
                schema.per_chat_sections()

    def test_per_chat_sections_and_dynamic_per_chat_bool_switch(self):
        pcs = schema.per_chat_sections()
        self.assertTrue({"llm", "group", "summary", "emoji", "red_packet"} <= set(pcs))
        self.assertEqual((pcs["emoji"].per_chat_bool, pcs["emoji"].per_chat_switch), (True, "send_enabled"))
        self.assertEqual((pcs["red_packet"].per_chat_bool, pcs["red_packet"].per_chat_switch), (True, "enabled"))
        self.assertFalse(pcs["llm"].per_chat_bool)

        custom = schema.Section(
            "custom_toggle",
            (schema.Field("active", "bool"), schema.Field("cooldown", "num", lo=0)),
            defaults={"active": False, "cooldown": 10.0, "tags": ["a"]},
            per_chat="custom_toggle",
            per_chat_bool=True,
            per_chat_switch="active",
        )
        with patch.dict(schema._SECTIONS, {**schema._SECTIONS, custom.path: custom}, clear=True):
            got = schema.per_chat_sections()["custom_toggle"]
            self.assertEqual((got.per_chat_bool, got.per_chat_switch), (True, "active"))
            config.validate_config({"chat_profiles": {"c1": {"custom_toggle": True}}})
            config.validate_config({"chat_profiles": {"c1": {"custom_toggle": {"active": False, "cooldown": 2.5}}}})
            with self.assertRaisesRegex(ValueError, "chat_profiles.c1.custom_toggle 必须是布尔值或表"):
                config.validate_config({"chat_profiles": {"c1": {"custom_toggle": "yes"}}})
            with self.assertRaisesRegex(ValueError, "chat_profiles.c1.custom_toggle.cooldown 不能小于 0"):
                config.validate_config({"chat_profiles": {"c1": {"custom_toggle": {"cooldown": -1}}}})

            cfg = {
                "custom_toggle": {"cooldown": 20.0},
                "chat_profiles": {
                    "c_bool": {"custom_toggle": True},
                    "c_dict": {"custom_toggle": {"cooldown": 5.0}},
                },
            }
            eff_default = config.chat_section_cfg(cfg, "c_none", "custom_toggle")
            eff_bool = config.chat_section_cfg(cfg, "c_bool", "custom_toggle")
            eff_dict = config.chat_section_cfg(cfg, "c_dict", "custom_toggle")
            self.assertEqual(eff_default, {"active": False, "cooldown": 20.0, "tags": ["a"]})
            self.assertEqual(eff_bool, {"active": True, "cooldown": 20.0, "tags": ["a"]})
            self.assertEqual(eff_dict, {"active": False, "cooldown": 5.0, "tags": ["a"]})
            eff_bool["tags"].append("mutated")
            self.assertEqual(custom.defaults["tags"], ["a"])

    def test_the_panel_reads_a_chats_flat_keys_from_the_server(self):
        """A chat's `system_prompt = …` is its llm.system_prompt: the page asks config_view (config.FLAT_KEYS)
        instead of keeping a copy of that table."""
        _, st = temp_store(self)
        with patch("panel.api.shared.chat_name_map", return_value={}), \
             patch.object(shared, "get_store", return_value=st):
            view = config_api.config_view(root=ROOT)
        self.assertEqual(view["flat_keys"], {k: ".".join(v) for k, v in config.FLAT_KEYS.items()})
        run_ui_js(self, f"""
state.config = {json.dumps(view, ensure_ascii=False)};
must(chatOwn({{system_prompt: "flat"}}, "system_prompt") === "flat");
must(chatOwn({{llm: {{system_prompt: "nested"}}}}, "system_prompt") === "nested", "the nested form counts too");
must(chatOwn({{summary: {{prompt: "s"}}}}, "summary_prompt") === "s");
""")
        self.assertEqual(config.chat_summary_cfg({"chat_profiles": {"c": {"summary_prompt": "s"}}}, "c")["prompt"], "s")

    def test_number_inputs_take_their_range_from_the_schema(self):
        """The page's number inputs are bounded as validate_config checks them, in the units they show."""
        _, st = temp_store(self)
        with patch("panel.api.shared.chat_name_map", return_value={}), \
             patch.object(shared, "get_store", return_value=st):
            view = config_api.config_view(root=ROOT)
        self.assertEqual(view["bounds"]["group.reply_threshold"], {"min": 0, "max": 1})
        run_ui_js(self, f"""
state.config = {json.dumps(view, ensure_ascii=False)};
const g = fieldMeta("group.reply_threshold", SYS_SCHEMA["group.reply_threshold"]);
must(g.min === 0 && g.max === 1 && g.step === 0.05, JSON.stringify(g));
const mb = fieldMeta("links.max_bytes");  // stored in bytes, shown in MB: 1000 bytes = 0.001 MB
must(mb.min === 0.001 && mb.unit === "MB", JSON.stringify(mb));
must(fieldMeta("housekeeping.log_max_mb", SYS_SCHEMA["housekeeping.log_max_mb"]).min === 0.1);
must(fieldMeta("memory.daily_compact_hour", SYS_SCHEMA["memory.daily_compact_hour"]).max === 23);
""")


if __name__ == "__main__":
    unittest.main()
