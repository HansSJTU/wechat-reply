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


if __name__ == "__main__":
    unittest.main()
