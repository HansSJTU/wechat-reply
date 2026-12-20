"""Unit tests for wxbot/app/housekeeping.py: launchd log rotation and data/media expiry."""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from wxbot.app import housekeeping
from wxbot.core.paths import ROOT


class TestRotateLogs(unittest.TestCase):
    def test_rotates_inherited_descriptor_in_a_child_process(self):
        """Like launchd: the log is opened outside the process and passed as stdout / stderr."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "monitor.log")
            for i in (1, 2, 3):  # older generations: .3 must fall off the end
                with open(f"{p}.{i}", "w") as f:
                    f.write(f"gen{i}\n")
            code = ("import sys, os; sys.path.insert(0, sys.argv[1]); from wxbot.app import housekeeping as h\n"
                    "print('x' * 2000, flush=True)\n"
                    "assert h.rotate_std_logs(1000, keep=3) == [sys.argv[2]], 'not rotated'\n"
                    "assert h.rotate_std_logs(1000, keep=3) == [], 'rotated twice'\n"
                    "print('after', flush=True); print('err', file=sys.stderr, flush=True)\n")
            with open(p, "a") as log:
                subprocess.run([sys.executable, "-c", code, ROOT, os.path.realpath(p)],
                               stdout=log, stderr=log, check=True, timeout=60)
            with open(p) as f:
                self.assertEqual(f.read(), "after\nerr\n")
            with open(p + ".1") as f:
                self.assertEqual(f.read(), "x" * 2000 + "\n")
            with open(p + ".2") as f:
                self.assertEqual(f.read(), "gen1\n")
            with open(p + ".3") as f:
                self.assertEqual(f.read(), "gen2\n")
            self.assertFalse(os.path.exists(p + ".4"))

    def test_terminal_or_small_files_are_left_alone(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "small.log")
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
            try:
                os.write(fd, b"tiny\n")
                self.assertEqual(housekeeping.rotate_std_logs(1000, fds=(fd,)), [])
                r, w = os.pipe()
                try:
                    self.assertEqual(housekeeping.rotate_std_logs(0, fds=(w,)), [])  # not a regular file
                finally:
                    os.close(r), os.close(w)
            finally:
                os.close(fd)
            self.assertFalse(os.path.exists(p + ".1"))

    def test_linux_proc_self_fd_fallback_and_rotation(self):
        from types import SimpleNamespace

        no_getpath = SimpleNamespace()  # Linux fcntl lacks F_GETPATH
        with patch.dict(sys.modules, {"fcntl": no_getpath}):
            with patch("os.readlink", return_value="/var/log/monitor.log") as rl:
                self.assertEqual(housekeeping._fd_path(7), "/var/log/monitor.log")
                rl.assert_called_once_with("/proc/self/fd/7")
            with patch("os.readlink", return_value="pipe:[12345]"):
                self.assertIsNone(housekeeping._fd_path(7))
            with patch("os.readlink", return_value="/var/log/monitor.log (deleted)"):
                self.assertIsNone(housekeeping._fd_path(7))
            with patch("os.readlink", side_effect=OSError("no proc")):
                self.assertIsNone(housekeeping._fd_path(7))

            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "monitor.log")
                fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.write(fd, b"x" * 2000)
                    with patch("os.readlink", return_value=p):
                        rotated = housekeeping.rotate_std_logs(1000, keep=2, fds=(fd,))
                    self.assertEqual(rotated, [p])
                    os.write(fd, b"after\n")
                finally:
                    os.close(fd)
                with open(p) as f:
                    self.assertEqual(f.read(), "after\n")
                with open(p + ".1") as f:
                    self.assertEqual(f.read(), "x" * 2000)


class TestCleanMedia(unittest.TestCase):
    def test_expiry_rules(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as d:
            def make(name, age_days):
                path = os.path.join(d, name)
                with open(path, "wb") as f:
                    f.write(b"x")
                os.utime(path, (now - age_days * 86400, now - age_days * 86400))
                return name
            make("1_aa.jpg", 40)
            new_img = make("2_bb.png", 5)
            make("7_gg_ch_123.mp4", 40)
            new_vid = make("8_hh_ch_456.mp4", 5)
            old_emoji = make("emoji_0123456789abcdef0123456789abcdef.gif", 400)
            old_voice, new_voice = make("3_cc_voice.wav", 400), make("4_dd_voice.wav", 5)
            make("5_ee_voice.silk", 2)
            fresh_scrap = make("6_ff_voice.pcm", 0.1)
            make("9_ii_ch_789.mp4.part", 2)
            os.mkdir(os.path.join(d, "sub"))

            # voice_days=0 & emoji_days=0: voices & cached catalog stickers are kept, old images/videos and stale scraps go
            n = housekeeping.clean_media(d, image_days=30, voice_days=0, video_days=30, emoji_days=0, now=now)
            self.assertEqual(n, 4)
            self.assertEqual(set(os.listdir(d)), {new_img, new_vid, old_emoji, old_voice, new_voice, fresh_scrap, "sub"})

            # voice_days & emoji_days set: old voices and old stickers go, newer voices stay
            n = housekeeping.clean_media(d, image_days=0, voice_days=365, video_days=0, emoji_days=180, now=now)
            self.assertEqual(n, 2)
            self.assertEqual(set(os.listdir(d)), {new_img, new_vid, new_voice, fresh_scrap, "sub"})

    def test_missing_dir(self):
        self.assertEqual(housekeeping.clean_media("/nonexistent/media", image_days=1), 0)


class TestStartHook(unittest.TestCase):
    def test_on_tick_runs_and_wakes_early(self):

        ticks = []
        two = threading.Event()

        def tick():
            ticks.append(1)
            if len(ticks) >= 2:
                two.set()

        with patch.object(housekeeping, "rotate_std_logs", return_value=[]):
            wake = housekeeping.start(lambda: {}, media=False, interval=60.0, on_tick=tick)
            deadline = time.monotonic() + 2.0
            while not ticks and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreaterEqual(len(ticks), 1)
            wake()
            self.assertTrue(two.wait(2.0))

    def test_settings_it_cannot_use_do_not_stop_the_ticks(self):
        """The B站 cookie refresh runs on them."""
        for bad in ({"log_max_mb": "x"}, {"log_keep": "x"}, {"image_days": "x"}, 5):
            ticked = threading.Event()
            with self.subTest(bad), patch.object(housekeeping, "rotate_std_logs", return_value=[]), \
                 patch.object(housekeeping, "clean_media", return_value=0), patch.object(housekeeping, "log"):
                housekeeping.start(lambda bad=bad: {"housekeeping": bad}, interval=60.0, on_tick=ticked.set)
                self.assertTrue(ticked.wait(2))


if __name__ == "__main__":
    unittest.main()
