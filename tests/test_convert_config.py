"""scripts/convert_config_tables.py: an older config.local.toml moved to the per-site tables, once, keeping the
owner's comments; what it can't move (old video model keys) stays where the bot names its new home."""
import os
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import tomlkit

from wxbot.core import config
from wxbot.core.paths import ROOT
from wxbot.readers import sites

sys.path.insert(0, os.path.join(ROOT, "scripts"))
import convert_config_tables as conv  # noqa: E402

OLD = """# my settings
[links]
max_chars = 4000
xhs_images = false  # 太费钱
bili_enabled = true # B站

[channels]
enabled = false  # 视频先关
finder_enabled = false
"""


class TestConvertConfig(unittest.TestCase):
    def test_it_knows_every_site(self):
        self.assertEqual(set(conv.SITES), set(sites.SITE_DEFAULTS) - {"finder"})

    def test_keys_move_with_their_comments_and_the_result_validates(self):
        doc = tomlkit.parse(OLD)
        moved, left = conv.convert(doc)
        self.assertEqual(left, [])
        self.assertIn("links.xhs_images -> links.xhs.images", moved)
        text = tomlkit.dumps(doc)
        for comment in ("# my settings", "# 太费钱", "# B站", "# 视频先关"):
            self.assertIn(comment, text)
        cfg = tomllib.loads(text)
        self.assertEqual(cfg["links"], {"max_chars": 4000, "xhs": {"images": False}, "bili": {"enabled": True},
                                        "finder": {"enabled": False}})
        self.assertEqual(cfg["video"], {"enabled": False})
        self.assertNotIn("channels", cfg)
        config.validate_config(cfg)
        self.assertEqual(conv.convert(tomlkit.parse(text)), ([], []))  # a converted file is left alone

    def test_an_empty_channels_table_is_removed(self):
        doc = tomlkit.parse("[channels]\n# enabled = false\n")
        self.assertEqual(conv.convert(doc), (["channels (empty) removed"], []))
        cfg = tomllib.loads(tomlkit.dumps(doc))
        self.assertEqual(cfg, {})
        config.validate_config(cfg)

    def test_old_video_model_keys_stay_where_the_bot_names_their_home(self):
        doc = tomlkit.parse('[channels]\nenabled = true\nprovider = "ark"\nmodel = "doubao"\n')
        moved, left = conv.convert(doc)
        self.assertEqual(moved, ["channels.enabled -> video.enabled"])
        self.assertEqual(left, ["channels.provider", "channels.model"])
        cfg = tomllib.loads(tomlkit.dumps(doc))
        self.assertEqual(cfg["channels"], {"provider": "ark", "model": "doubao"})
        with self.assertRaisesRegex(ValueError, "models.video.use"):
            config.validate_config({"channels": {"provider": "ark"}})
        with self.assertRaisesRegex(ValueError, "video.model 已移到 models.video.use"):
            config.validate_config({"video": {"model": "doubao"}})  # put in [video] by hand: still named

    def test_the_script_rewrites_the_file_once(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.local.toml")
            with open(p, "w", encoding="utf-8") as f:
                f.write(OLD)
            os.chmod(p, 0o600)
            with patch.object(sys, "argv", ["convert", p]), patch("builtins.print") as out:
                conv.main()
                first = open(p, encoding="utf-8").read()
                conv.main()
            self.assertIn("[links.xhs]", first)
            self.assertEqual(open(p, encoding="utf-8").read(), first)
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
            self.assertIn("nothing to convert", out.call_args[0][0])

    def test_inline_dotted_and_scattered_tables_convert_too(self):
        rest = '[llm]  # 模型\nmax_images = 2\n'
        for name, text in {
            "dotted": "links.xhs_images = false\nlinks.max_chars = 900\nchannels.fps = 2\n" + rest,
            "inline": "links = {xhs_images = false, max_chars = 900}\nchannels = {fps = 2}\n" + rest,
            "scattered": "[links]\nxhs_images = false\n" + rest + "[links.bili]\nenabled = true\n"
                         "[channels]\nfps = 2\n[links.zhihu]\nenabled = true\n",
        }.items():
            with self.subTest(name):
                out, moved, left, _ = conv.convert_text(text)
                self.assertIn("links.xhs_images -> links.xhs.images", moved)
                self.assertIn("channels.fps -> video.fps", moved)
                cfg = tomllib.loads(out)
                self.assertEqual(cfg["links"]["xhs"], {"images": False})
                self.assertEqual((cfg["video"], cfg["llm"]), ({"fps": 2}, {"max_images": 2}))
                self.assertNotIn("channels", cfg)
                self.assertIn("# 模型", out)
                config.validate_config(cfg)
                self.assertEqual(conv.convert_text(out), (out, [], [], True))

    def test_a_key_written_both_ways_keeps_its_new_value(self):
        out, moved, *_ = conv.convert_text("[links]\nxhs_images = false\n[links.xhs]\nimages = true\n"
                                           "[channels]\nfps = 2\n[video]\nfps = 3\n")
        self.assertEqual(tomllib.loads(out), {"links": {"xhs": {"images": True}}, "video": {"fps": 3}})
        self.assertEqual(moved, ["links.xhs_images dropped (links.xhs.images is set already)",
                                 "channels.fps dropped (video.fps is set already)"])

    def test_the_old_file_is_kept_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as d, patch("builtins.print"):
            p = os.path.join(d, "config.local.toml")
            for text in (OLD, "[channels]\nfps = 2\n"):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(text)
                os.chmod(p, 0o600)
                with patch.object(sys, "argv", ["convert", p]):
                    conv.main()
            self.assertEqual(sorted(os.listdir(d)), ["config.local.toml", "config.local.toml.bak", "config.local.toml.bak2"])
            self.assertEqual(open(p + ".bak", encoding="utf-8").read(), OLD)
            self.assertEqual(os.stat(p + ".bak").st_mode & 0o777, 0o600)

    def test_a_broken_file_is_left_alone(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.local.toml")
            with open(p, "w", encoding="utf-8") as f:
                f.write("[links\n")
            with patch.object(sys, "argv", ["convert", p]), self.assertRaisesRegex(SystemExit, "not converted"):
                conv.main()
            self.assertEqual(os.listdir(d), ["config.local.toml"])


if __name__ == "__main__":
    unittest.main()
