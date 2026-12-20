"""Unit tests for the shared browser login helper (`wxbot/infra/weblogin.py`: macOS `web_login.m` & Linux `web_chromium.py`)."""
import json
import os
import queue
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
    """Controlled subprocess.Popen mock for testing macOS `weblogin.WindowLogin`."""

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


class FakeRemoteProc:
    """Line-by-line streaming subprocess.Popen mock for Linux `web_chromium.py login`."""

    def __init__(self, returncode: int = 0):
        self._lines: queue.Queue[str] = queue.Queue()
        self._done_ev = threading.Event()
        self._rc = returncode
        self.returncode = None
        self.terminated = False
        self.killed = False
        self.stdin_closed = False
        self.stdout_closed = False
        self.written: list[str] = []
        self.stdin = self._Stdin(self)
        self.stdout = self._Stdout(self)

    def push(self, obj_or_line: dict | str) -> None:
        line = obj_or_line if isinstance(obj_or_line, str) else (json.dumps(obj_or_line, ensure_ascii=False) + "\n")
        self._lines.put(line)

    def eof(self, returncode: int | None = None) -> None:
        if returncode is not None:
            self._rc = returncode
        self._lines.put("")
        self._done_ev.set()

    class _Stdin:
        def __init__(self, proc): self._p = proc
        def write(self, data: str):
            if self._p.stdin_closed:
                raise ValueError("I/O operation on closed file.")
            self._p.written.append(data)
            return len(data)
        def flush(self):
            if self._p.stdin_closed:
                raise ValueError("I/O operation on closed file.")
        def close(self):
            self._p.stdin_closed = True

    class _Stdout:
        def __init__(self, proc): self._p = proc
        def readline(self):
            if self._p.stdout_closed:
                return ""
            return self._p._lines.get()
        def close(self):
            self._p.stdout_closed = True

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self._done_ev.wait(timeout)
        self.returncode = self._rc
        return self.returncode

    def terminate(self):
        self.terminated = True
        self._rc = -15
        self.eof(-15)

    def kill(self):
        self.killed = True
        self._rc = -9
        self.eof(-9)


class FakeSlot:
    """Tracks cross-process browser slot release counts."""

    def __init__(self):
        self.released = 0

    def release(self):
        self.released += 1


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
              cookies=("z_c0", "d_c0", "_xsrf"), required=("z_c0",), saved=None, fallback_hint="",
              save_fn=None):
        saved = saved if saved is not None else []
        return weblogin.WindowLogin(
            name=name, url=url, domain=domain, cookies=cookies, required=required,
            save=save_fn if save_fn is not None else saved.append, fallback_hint=fallback_hint,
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

    def test_mode_for_platform_and_ensure_chromium(self):
        with patch.object(sys, "platform", "darwin"):
            self.assertEqual(weblogin.mode_for_platform(), "window")
            self.assertEqual(weblogin.mode_for_platform("weibo"), "window")
        with patch.object(sys, "platform", "win32"):
            self.assertEqual(weblogin.mode_for_platform(), "")
        with patch.object(sys, "platform", "linux"):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WXBOT_REMOTE_LOGIN_SITES", None)
                self.assertEqual(weblogin.mode_for_platform(), "remote")
                self.assertEqual(weblogin.mode_for_platform("douyin"), "remote")
            with patch.dict(os.environ, {"WXBOT_REMOTE_LOGIN_SITES": "zhihu,weibo"}, clear=False):
                self.assertEqual(weblogin.mode_for_platform(), "remote")
                self.assertEqual(weblogin.mode_for_platform("zhihu"), "remote")
                self.assertEqual(weblogin.mode_for_platform("weibo"), "remote")
                self.assertEqual(weblogin.mode_for_platform("douyin"), "")
            for off_val in ("", "none", "off", "0"):
                with patch.dict(os.environ, {"WXBOT_REMOTE_LOGIN_SITES": off_val}, clear=False):
                    self.assertEqual(weblogin.mode_for_platform("zhihu"), "")
            with patch.object(weblogin, "_CHROMIUM_HELPER", os.path.join(self.tmp.name, "missing.py")):
                self.assertEqual(weblogin.mode_for_platform(), "")

        # ensure_chromium checks script, playwright spec, and caches result
        with patch.object(weblogin, "_chromium_ok", False), \
             patch.object(weblogin, "_CHROMIUM_HELPER", os.path.join(self.tmp.name, "missing.py")), \
             self.assertRaisesRegex(RuntimeError, "web_chromium.py"):
            weblogin.ensure_chromium()
        with patch.object(weblogin, "_chromium_ok", False), \
             patch.object(weblogin.importlib.util, "find_spec", return_value=None), \
             self.assertRaisesRegex(RuntimeError, "playwright"):
            weblogin.ensure_chromium()
        with patch.object(weblogin, "_chromium_ok", False), \
             patch.object(weblogin.importlib.util, "find_spec", return_value=object()) as mock_spec:
            p1 = weblogin.ensure_chromium()
            p2 = weblogin.ensure_chromium()
            self.assertEqual(p1, weblogin._CHROMIUM_HELPER)
            self.assertEqual(p2, p1)
            self.assertEqual(mock_spec.call_count, 1)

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

        with patch.object(sys, "platform", "darwin"), \
             patch.object(weblogin, "ensure_helper", return_value="/fake/web-login"), \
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
            with patch.object(sys, "platform", "darwin"), \
                 patch.object(weblogin, "ensure_helper", return_value="/fake/bin"), \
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
        with patch.object(sys, "platform", "darwin"), \
             patch.object(weblogin, "ensure_helper", return_value="/fake/bin"), \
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
        with patch.object(sys, "platform", "darwin"), \
             patch.object(weblogin, "ensure_helper", return_value="/fake/bin"), \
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

    def test_linux_remote_login_stream_input_immediate_save_and_cleanup(self):
        login, saved = self._site(cookies=("z_c0", "d_c0", "_xsrf"), required=("z_c0",),
                                  fallback_hint="；可改用下方手动粘贴 z_c0")
        proc = FakeRemoteProc()
        slot = FakeSlot()
        spawned: list[list[str]] = []
        terminated: list[tuple] = []

        def fake_start(cmd, **kw):
            spawned.append(list(cmd))
            return proc, "run_tok_abc"

        def fake_term(p, run_token="", **kw):
            terminated.append((p, run_token))
            p.terminate()

        with patch.object(sys, "platform", "linux"), \
             patch.object(weblogin, "ensure_chromium", return_value="/fake/web_chromium.py"), \
             patch.object(native_helper, "acquire_browser_slot", return_value=slot) as mock_slot, \
             patch.object(native_helper, "start_browser_process", side_effect=fake_start), \
             patch.object(native_helper, "terminate_browser", side_effect=fake_term):
            out = login.start(timeout=180)
            tok = out["token"]
            self.assertEqual(out["mode"], "remote")
            self.assertEqual((out["width"], out["height"]), (920, 680))
            mock_slot.assert_called_once_with(kind="login", timeout=0.5)
            self.assertEqual(spawned[0], [
                sys.executable, "/fake/web_chromium.py", "login",
                "--url", "https://www.zhihu.com/signin",
                "--title", "知乎扫码登录",
                "--domain", "zhihu.com",
                "--cookies", "z_c0,d_c0,_xsrf",
                "--require", "z_c0",
                "--timeout", "180",
                "--width", "920",
                "--height", "680",
                "--watch-stdin",
            ])

            # 1) ready updates dimensions; frame overwrites only the single latest frame (O(1))
            proc.push({"type": "ready", "width": 800, "height": 600})
            proc.push({"type": "frame", "seq": 1, "mime": "image/jpeg", "data": "AAA1", "url": "https://www.zhihu.com/signin"})
            f1 = login.wait_frame(tok, after=0, timeout=1.0)
            self.assertEqual(f1["state"], "waiting")
            self.assertTrue(f1["changed"])
            self.assertEqual((f1["seq"], f1["width"], f1["height"]), (1, 800, 600))
            self.assertEqual(f1["image"], "data:image/jpeg;base64,AAA1")
            self.assertEqual(f1["url"], "https://www.zhihu.com/signin")

            # No newer frame times out cleanly with changed=False and empty image
            f_same = login.wait_frame(tok, after=1, timeout=0.04)
            self.assertEqual((f_same["state"], f_same["changed"], f_same["seq"], f_same["image"]),
                             ("waiting", False, 1, ""))

            # Newer frame replaces previous frame in place
            proc.push({"type": "frame", "seq": 2, "mime": "image/jpeg", "data": "BBB2", "url": "https://www.zhihu.com/signin?next=/"})
            f2 = login.wait_frame(tok, after=1, timeout=1.0)
            self.assertEqual((f2["changed"], f2["seq"], f2["image"]), (True, 2, "data:image/jpeg;base64,BBB2"))

            # 2) send_input validates, clamps, strips control chars, and writes NDJSON to stdin
            res_in = login.send_input(tok, [
                {"type": "mousedown", "x": -50, "y": 999, "button": "left"},
                {"type": "mousemove", "x": 120.5, "y": 240.0},
                {"type": "mouseup", "x": 120.5, "y": 240.0, "button": "right"},
                {"type": "wheel", "dx": -5000, "dy": 5000},
                {"type": "type", "text": "138\x000013\n8000\x7f"},
                {"type": "key", "key": "Backspace"},
                {"type": "reload"},
                {"type": "home"},
            ])
            self.assertEqual(res_in, {"ok": True, "accepted": 8})
            lines = [json.loads(line) for line in "".join(proc.written).splitlines()]
            self.assertEqual(lines, [
                {"type": "mousedown", "x": 0.0, "y": 600.0, "button": "left"},
                {"type": "mousemove", "x": 120.5, "y": 240.0},
                {"type": "mouseup", "x": 120.5, "y": 240.0, "button": "right"},
                {"type": "wheel", "dx": -2000.0, "dy": 2000.0},
                {"type": "type", "text": "13800138000"},
                {"type": "key", "key": "Backspace"},
                {"type": "reload"},
                {"type": "home"},
            ])

            # Invalid input payloads are rejected atomically with ValueError (nothing written)
            before_n = len(proc.written)
            bad_batches = [
                "not-a-list",
                [{"type": "reload"}] * 33,
                [{"type": "eval", "code": "alert(1)"}],
                [{"type": "mousedown", "x": float("nan"), "y": 10}],
                [{"type": "mousedown", "x": True, "y": 10}],
                [{"type": "mousedown", "x": 10, "y": 10, "button": "middle"}],
                [{"type": "wheel", "dx": "bad", "dy": 0}],
                [{"type": "type", "text": "x" * 129}],
                [{"type": "type", "text": "\x00\n\r"}],
                [{"type": "key", "key": "F12"}],
                [{"type": "reload"}, {"type": "key", "key": "Meta"}],
            ]
            for bad in bad_batches:
                with self.assertRaises(ValueError, msg=repr(bad)):
                    login.send_input(tok, bad)
            self.assertEqual(len(proc.written), before_n)

            # 3) wait_frame wakes IMMEDIATELY on `done`, AND cookies are saved immediately BEFORE poll()!
            wait_box: dict = {}

            def _waiter():
                t0 = time.monotonic()
                wait_box["res"] = login.wait_frame(tok, after=2, timeout=2.5)
                wait_box["dt"] = time.monotonic() - t0

            wt = threading.Thread(target=_waiter)
            wt.start()
            time.sleep(0.05)
            proc.push({
                "type": "done",
                "status": "ok",
                "cookies": {"z_c0": '"remote_z_c0"', "d_c0": '"dev_r"', "KLBRSID": "drop_me"},
            })
            proc.eof(0)
            wt.join(timeout=2.0)
            self.assertFalse(wt.is_alive())
            self.assertLess(wait_box["dt"], 1.0)
            self.assertEqual(wait_box["res"]["state"], "ok")
            self.assertFalse(wait_box["res"]["changed"])
            # Saved immediately without poll()!
            self.assertEqual(saved, ['z_c0="remote_z_c0"; d_c0="dev_r"'])

            # poll() returns ok without double-saving!
            poll_res = login.poll(tok)
            self.assertEqual(poll_res, {"state": "ok", "detail": "登录成功"})
            self.assertEqual(len(saved), 1)
            self.assertEqual(login.poll(tok)["state"], "expired")

            # Cleanup terminated browser with run_token and released slot exactly once
            deadline = time.monotonic() + 2.0
            while slot.released == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(slot.released, 1)
            self.assertTrue(any(p is proc and rt == "run_tok_abc" for p, rt in terminated))

    def test_linux_remote_cancel_race_prevents_late_done_save_and_preemption(self):
        saved: list[str] = []
        zh, _ = self._site(name="知乎", saved=saved, fallback_hint="；手动粘贴")
        wb, _ = self._site(name="微博", url="https://passport.weibo.com/sso/signin", domain="weibo.com",
                           cookies=("SUB", "ALF"), required=("SUB", "ALF"), saved=[])

        # 1) Busy login slot rejects cleanly with fallback_hint
        with patch.object(sys, "platform", "linux"), \
             patch.object(weblogin, "ensure_chromium", return_value="/fake/web_chromium.py"), \
             patch.object(native_helper, "acquire_browser_slot", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "已有正在进行的远程登录会话.*手动粘贴"):
                zh.start()

        # 2) cancel_requested set before late `done` MUST NOT call save()
        proc_race = FakeRemoteProc()
        slot_race = FakeSlot()
        terminated: list[tuple] = []

        def fake_term(p, run_token="", **kw):
            terminated.append((p, run_token))
            p.terminate()

        with patch.object(sys, "platform", "linux"), \
             patch.object(weblogin, "ensure_chromium", return_value="/fake/web_chromium.py"), \
             patch.object(native_helper, "acquire_browser_slot", return_value=slot_race), \
             patch.object(native_helper, "start_browser_process", return_value=(proc_race, "rt_race")), \
             patch.object(native_helper, "terminate_browser", side_effect=fake_term):
            tok = zh.start()["token"]
            with weblogin._lock:
                sess = weblogin._active
                sess.cancel_requested = True
            # Even if a late `done` arrives from stdout after cancel_requested, save MUST NOT run
            proc_race.push({"type": "done", "status": "ok", "cookies": {"z_c0": '"late_secret"'}})
            proc_race.eof(0)
            wait_active_done(tok)
            self.assertEqual(saved, [])
            self.assertEqual(zh.poll(tok)["state"], "canceled")
            deadline = time.monotonic() + 2.0
            while slot_race.released == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(slot_race.released, 1)

        # 3) Missing required cookie / save exception reports error cleanly with fallback_hint (once)
        proc_err = FakeRemoteProc()
        slot_err = FakeSlot()
        with patch.object(sys, "platform", "linux"), \
             patch.object(weblogin, "ensure_chromium", return_value="/fake/web_chromium.py"), \
             patch.object(native_helper, "acquire_browser_slot", return_value=slot_err), \
             patch.object(native_helper, "start_browser_process", return_value=(proc_err, "rt_err")), \
             patch.object(native_helper, "terminate_browser", side_effect=fake_term):
            tok_e = zh.start()["token"]
            proc_err.push({"type": "done", "status": "ok", "cookies": {"d_c0": "only_device"}})
            proc_err.eof(0)
            wait_active_done(tok_e)
            r_err = zh.poll(tok_e)
            self.assertEqual(r_err["state"], "error")
            self.assertIn("z_c0", r_err["detail"])
            self.assertEqual(r_err["detail"].count("手动粘贴"), 1)
            self.assertEqual(saved, [])

        # save() exception on done is captured cleanly without crashing watcher
        zh_fail, _ = self._site(
            name="知乎", fallback_hint="；手动粘贴",
            save_fn=lambda _c: (_ for _ in ()).throw(OSError("disk full")),
        )
        proc_save_err = FakeRemoteProc()
        slot_save_err = FakeSlot()
        with patch.object(sys, "platform", "linux"), \
             patch.object(weblogin, "ensure_chromium", return_value="/fake/web_chromium.py"), \
             patch.object(native_helper, "acquire_browser_slot", return_value=slot_save_err), \
             patch.object(native_helper, "start_browser_process", return_value=(proc_save_err, "rt_se")), \
             patch.object(native_helper, "terminate_browser", side_effect=fake_term):
            tok_se = zh_fail.start()["token"]
            proc_save_err.push({"type": "done", "status": "ok", "cookies": {"z_c0": '"ok_tok"'}})
            proc_save_err.eof(0)
            wait_active_done(tok_se)
            r_se = zh_fail.poll(tok_se)
            self.assertEqual(r_se["state"], "error")
            self.assertIn("disk full", r_se["detail"])
            self.assertEqual(r_se["detail"].count("手动粘贴"), 1)

        # 4) Single-session preemption across sites calls terminate_browser + releases previous slot
        p1, p2 = FakeRemoteProc(), FakeRemoteProc()
        s1, s2 = FakeSlot(), FakeSlot()
        starts = iter([(p1, "rt_1"), (p2, "rt_2")])
        slots = iter([s1, s2])
        terminated.clear()
        with patch.object(sys, "platform", "linux"), \
             patch.object(weblogin, "ensure_chromium", return_value="/fake/web_chromium.py"), \
             patch.object(native_helper, "acquire_browser_slot", side_effect=lambda **kw: next(slots)), \
             patch.object(native_helper, "start_browser_process", side_effect=lambda cmd, **kw: next(starts)), \
             patch.object(native_helper, "terminate_browser", side_effect=fake_term):
            t1 = zh.start()["token"]
            t2 = wb.start()["token"]
            self.assertTrue(p1.terminated)
            self.assertEqual(s1.released, 1)
            self.assertTrue(any(p is p1 and rt == "rt_1" for p, rt in terminated))
            self.assertEqual(zh.wait_frame(t1, after=0, timeout=0.05)["state"], "expired")
            with self.assertRaises(ValueError):
                zh.send_input(t1, [{"type": "reload"}])
            wb.cancel(t2)
            self.assertTrue(p2.terminated)
            self.assertEqual(s2.released, 1)
            self.assertTrue(any(p is p2 and rt == "rt_2" for p, rt in terminated))

    def test_linux_remote_save_outside_lock_stop_session_nonblocking_and_sandbox_warning(self):
        # 1) owner.save() in _handle_remote_done MUST run outside global weblogin._lock
        save_entered = threading.Event()
        release_save = threading.Event()
        lock_free_during_save = {"ok": False}
        saved: list[str] = []

        def slow_save(cookie_str: str) -> None:
            # Verify global _lock is NOT held while saving
            acquired = weblogin._lock.acquire(blocking=False)
            if acquired:
                weblogin._lock.release()
                lock_free_during_save["ok"] = True
            save_entered.set()
            release_save.wait(timeout=3.0)
            saved.append(cookie_str)

        zh, _ = self._site(name="知乎", save_fn=slow_save)
        proc = FakeRemoteProc()
        slot = FakeSlot()
        logs: list[str] = []

        def fake_term(p, run_token="", **kw):
            p.terminate()

        with patch.object(sys, "platform", "linux"), \
             patch.object(weblogin, "ensure_chromium", return_value="/fake/web_chromium.py"), \
             patch.object(native_helper, "acquire_browser_slot", return_value=slot), \
             patch.object(native_helper, "start_browser_process", return_value=(proc, "rt_lock")), \
             patch.object(native_helper, "terminate_browser", side_effect=fake_term), \
             patch.object(weblogin, "log", side_effect=logs.append):
            tok = zh.start()["token"]
            # ready with sandbox=False logs a clear warning
            proc.push({"type": "ready", "width": 920, "height": 680, "sandbox": False, "sandbox_warning": "no-sandbox-test"})
            proc.push({"type": "done", "status": "ok", "cookies": {"z_c0": '"tok_outside"'}})
            proc.eof(0)

            self.assertTrue(save_entered.wait(timeout=2.0))
            self.assertTrue(lock_free_during_save["ok"])
            # poll() does NOT deadlock while owner.save() is blocked!
            self.assertEqual(zh.poll(tok)["state"], "waiting")
            release_save.set()
            wait_active_done(tok)
            self.assertEqual(zh.poll(tok)["state"], "ok")
            self.assertEqual(saved, ['z_c0="tok_outside"'])
            self.assertEqual(len(logs), 1)
            self.assertIn("no-sandbox-test", logs[0])

        # 2) _stop_session calls terminate_browser FIRST and never deadlocks when stdin_lock is held
        proc2 = FakeRemoteProc()
        slot2 = FakeSlot()
        order: list[str] = []

        def fake_term2(p, run_token="", **kw):
            order.append("terminate")
            p.terminate()

        with patch.object(sys, "platform", "linux"), \
             patch.object(weblogin, "ensure_chromium", return_value="/fake/web_chromium.py"), \
             patch.object(native_helper, "acquire_browser_slot", return_value=slot2), \
             patch.object(native_helper, "start_browser_process", return_value=(proc2, "rt_wedged")), \
             patch.object(native_helper, "terminate_browser", side_effect=fake_term2):
            tok2 = zh.start()["token"]
            with weblogin._lock:
                sess2 = weblogin._active
            # Simulate a wedged send_input holding stdin_lock
            self.assertTrue(sess2.stdin_lock.acquire(blocking=False))
            try:
                t0 = time.monotonic()
                zh.cancel(tok2)
                dt = time.monotonic() - t0
            finally:
                sess2.stdin_lock.release()
            self.assertLess(dt, 1.5)
            self.assertTrue(proc2.terminated)
            self.assertEqual(order[:1], ["terminate"])
            self.assertEqual(slot2.released, 1)


if __name__ == "__main__":
    unittest.main()
