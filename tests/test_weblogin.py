"""Unit tests for the shared native macOS WKWebView login helper (`wxbot/infra/weblogin.py` + `web_login.m`)."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from wxbot.core import paths
from wxbot.infra import native_helper, weblogin


class FakeLoginProc:
    """Controlled subprocess.Popen mock for testing `weblogin.WindowLogin`."""

    def __init__(self, release_event=None, output: str = "", returncode: int = 0):
        self._ev = release_event or threading.Event()
        self._output = output
        self._rc = returncode
        self.returncode = None
        self.terminated = False
        self.killed = False
        self.stdin_closed = False
        self.stdin = self._Stdin(self)
        self.stdout = self._Stdout(self)

    class _Stdin:
        def __init__(self, proc): self._p = proc
        def close(self): self._p.stdin_closed = True

    class _Stdout:
        def __init__(self, proc): self._p = proc
        def read(self):
            self._p._ev.wait(5)
            return self._p._output
        def close(self): pass

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self._ev.wait(timeout)
        self.returncode = self._rc
        return self.returncode

    def terminate(self):
        self.terminated = True
        self._rc = -15
        self._ev.set()

    def kill(self):
        self.killed = True
        self._rc = -9
        self._ev.set()


def wait_active_done(tok: str, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with weblogin._lock:
            sess = weblogin._active
            if sess is None or sess.token != tok or sess.done:
                return
        time.sleep(0.01)
    raise AssertionError("watcher thread did not finish in time")


class TestWebLogin(unittest.TestCase):
    def setUp(self):
        weblogin.cancel_all()
        self.addCleanup(weblogin.cancel_all)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _site(self, name="知乎", *, url="https://www.zhihu.com/signin", domain="zhihu.com",
              cookies=("z_c0", "d_c0", "_xsrf"), required=("z_c0",), saved=None, fallback_hint=""):
        saved = saved if saved is not None else []
        return weblogin.WindowLogin(
            name=name, url=url, domain=domain, cookies=cookies, required=required,
            save=saved.append, fallback_hint=fallback_hint,
        ), saved

    def test_ensure_helper_builds_caches_checks_platform_and_validates_args(self):
        with patch.object(sys, "platform", "linux"), self.assertRaisesRegex(RuntimeError, "macOS"):
            weblogin.ensure_helper()

        with patch.object(sys, "platform", "darwin"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper.shutil, "which", return_value=None), \
             self.assertRaisesRegex(RuntimeError, "clang"):
            weblogin.ensure_helper()

        if sys.platform == "darwin" and shutil.which("clang"):
            with patch.object(paths, "DATA", self.tmp.name):
                bin_path = weblogin.ensure_helper()
                self.assertTrue(os.path.isfile(bin_path))
                self.assertEqual(stat.S_IMODE(os.stat(bin_path).st_mode), 0o700)
                with patch.object(native_helper.subprocess, "run", side_effect=AssertionError("should reuse cached bin")):
                    self.assertEqual(weblogin.ensure_helper(), bin_path)
                # Real compiled binary validates required CLI args before creating a GUI window
                bad = subprocess.run([bin_path], capture_output=True, text=True, timeout=10)
                self.assertEqual(bad.returncode, 2)
                self.assertEqual(json.loads(bad.stdout.strip())["status"], "error")

    def test_start_poll_ok_filters_allowlist_and_orders_cookies(self):
        login, saved = self._site(cookies=("z_c0", "d_c0", "_xsrf"), required=("z_c0",))
        ev = threading.Event()
        payload = json.dumps({
            "status": "ok",
            "cookies": {
                "_xsrf": "xsrf_1",
                "z_c0": '"tok_secret"',
                "d_c0": '"dev_1"',
                "KLBRSID": "drop_me",
                "bad\nname": "drop_me",
            },
        })
        proc = FakeLoginProc(ev, output=f"stray log\n{payload}\n", returncode=0)
        spawned = []

        def fake_popen(cmd, **kw):
            spawned.append((cmd, kw))
            return proc

        with patch.object(weblogin, "ensure_helper", return_value="/fake/web-login"), \
             patch.object(weblogin.subprocess, "Popen", side_effect=fake_popen):
            out = login.start(timeout=120)

        tok = out["token"]
        self.assertEqual(out["mode"], "window")
        self.assertEqual(spawned[0][0], [
            "/fake/web-login",
            "--url", "https://www.zhihu.com/signin",
            "--title", "知乎扫码登录",
            "--domain", "zhihu.com",
            "--cookies", "z_c0,d_c0,_xsrf",
            "--require", "z_c0",
            "--timeout", "120",
            "--watch-stdin",
        ])
        self.assertEqual(spawned[0][1]["stderr"], weblogin.subprocess.DEVNULL)

        self.assertEqual(login.poll(tok)["state"], "waiting")
        self.assertEqual(saved, [])

        ev.set()
        wait_active_done(tok)
        res = login.poll(tok)
        self.assertEqual(res, {"state": "ok", "detail": "登录成功"})
        self.assertNotIn("tok_secret", json.dumps(res))
        self.assertEqual(saved, ['z_c0="tok_secret"; d_c0="dev_1"; _xsrf=xsrf_1'])
        self.assertEqual(login.poll(tok)["state"], "expired")

    def test_canceled_expired_missing_required_crash_and_timeout(self):
        login, saved = self._site(required=("SUB", "SSOLoginState"), cookies=("SUB", "SSOLoginState"),
                                  name="微博", fallback_hint="；备选提示")

        with self.assertRaises(ValueError):
            login.poll("bad token!")
        self.assertEqual(login.poll("unknown_token_12345")["state"], "expired")

        cases = [
            ('{"status":"canceled"}\n', 0, "canceled", ""),
            ('{"status":"expired"}\n', 0, "expired", ""),
            ('{"status":"ok","cookies":{"SUB":"_2AkVisitor"}}\n', 0, "error", "SSOLoginState"),
            ("", 2, "error", "code=2"),
        ]
        for out_txt, rc, want_state, want_sub in cases:
            ev = threading.Event()
            ev.set()
            proc = FakeLoginProc(ev, output=out_txt, returncode=rc)
            with patch.object(weblogin, "ensure_helper", return_value="/fake/bin"), \
                 patch.object(weblogin.subprocess, "Popen", return_value=proc):
                tok = login.start()["token"]
            wait_active_done(tok)
            r = login.poll(tok)
            self.assertEqual(r["state"], want_state, out_txt)
            if want_sub:
                self.assertIn(want_sub, r["detail"])
            if want_state == "error":
                self.assertIn("备选提示", r["detail"])
        self.assertEqual(saved, [])

        # Monotonic deadline terminates a wedged helper
        p_stuck = FakeLoginProc(threading.Event())
        with patch.object(weblogin, "ensure_helper", return_value="/fake/bin"), \
             patch.object(weblogin.subprocess, "Popen", return_value=p_stuck):
            tok_to = login.start(timeout=30)["token"]
        with patch("wxbot.infra.weblogin.time.monotonic", return_value=weblogin._active.started_at + 40):
            r_to = login.poll(tok_to)
        self.assertEqual(r_to["state"], "expired")
        self.assertTrue(p_stuck.terminated)

    def test_single_window_across_sites_and_targeted_cancel(self):
        zh, _ = self._site(name="知乎")
        wb, _ = self._site(name="微博", url="https://passport.weibo.com/sso/signin", domain="weibo.com",
                           cookies=("SUB", "SSOLoginState"), required=("SUB", "SSOLoginState"))
        p1, p2 = FakeLoginProc(threading.Event()), FakeLoginProc(threading.Event())
        procs = iter([p1, p2])
        with patch.object(weblogin, "ensure_helper", return_value="/fake/bin"), \
             patch.object(weblogin.subprocess, "Popen", side_effect=lambda *a, **kw: next(procs)):
            t1 = zh.start()["token"]
            t2 = wb.start()["token"]
        # Starting Weibo closes Zhihu's open window
        self.assertTrue(p1.terminated)
        self.assertTrue(p1.stdin_closed)
        self.assertFalse(p2.terminated)
        self.assertEqual(zh.poll(t1)["state"], "expired")
        # Stale cancel or logout on Zhihu does NOT kill Weibo's active window
        zh.cancel(t1)
        zh.cancel()
        self.assertFalse(p2.terminated)
        self.assertEqual(wb.poll(t2)["state"], "waiting")
        # Canceling Weibo closes its window
        wb.cancel(t2)
        self.assertTrue(p2.terminated)
        self.assertEqual(wb.poll(t2)["state"], "expired")


if __name__ == "__main__":
    unittest.main()
