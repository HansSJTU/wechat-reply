"""Unit tests for shared native Objective-C helper utilities (`wxbot/infra/native_helper.py`)
and caller-specific contracts across `webfetch`, `webrender`, and `weblogin`."""
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_weblogin import FakeLoginProc, wait_active_done

from wxbot.core import paths
from wxbot.infra import native_helper, net, webfetch, weblogin, webrender


class _CustomError(RuntimeError):
    pass


class _FakeProc:
    """Minimal Popen double for testing `terminate_process` and `run_helper`."""

    def __init__(
        self,
        *,
        stdout: str = "",
        returncode: int = 0,
        block_ev: threading.Event | None = None,
        ignore_terminate: bool = False,
        already_exited: bool = False,
        has_stdin: bool = True,
    ):
        self._stdout_text = stdout
        self._exit_rc = returncode
        self._block_ev = block_ev
        self._ignore_terminate = ignore_terminate
        self.returncode = returncode if already_exited else None
        self.stdin_closed = False
        self.stdout_closed = False
        self.stdin_closed_during_read: bool | None = None
        self.stdin_written: list[str] = []
        self.stdin_flushed = False
        self.terminated = False
        self.killed = False
        self.wait_timeouts: list[float | None] = []
        self.stdin = self._Stdin(self) if has_stdin else None
        self.stdout = self._Stdout(self)

    class _Stdin:
        def __init__(self, proc):
            self._p = proc

        def write(self, data):
            self._p.stdin_written.append(data)
            return len(data)

        def flush(self):
            self._p.stdin_flushed = True

        def close(self):
            self._p.stdin_closed = True

    class _Stdout:
        def __init__(self, proc):
            self._p = proc

        def read(self):
            self._p.stdin_closed_during_read = self._p.stdin_closed
            if self._p._block_ev is not None:
                self._p._block_ev.wait(5.0)
            if self._p.returncode is None:
                self._p.returncode = self._p._exit_rc
            return self._p._stdout_text

        def close(self):
            self._p.stdout_closed = True

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self._ignore_terminate:
            self.returncode = -15
            if self._block_ev is not None:
                self._block_ev.set()

    def kill(self):
        self.killed = True
        self.returncode = -9
        if self._block_ev is not None:
            self._block_ev.set()

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self.returncode is None:
            if self._ignore_terminate and not self.killed:
                raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0)
            self.returncode = self._exit_rc
        return self.returncode


class TestEnsureHelper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = os.path.join(self.tmp.name, "helper.m")
        with open(self.src, "w", encoding="utf-8") as f:
            f.write("int main(void) { return 0; }\n")

    def _fake_clang(self, calls: list[list[str]], *, rc: int = 0, stderr: str = ""):
        def _run(cmd, **kw):
            calls.append(list(cmd))
            if cmd[0].endswith("clang"):
                if rc == 0:
                    out_path = cmd[cmd.index("-o") + 1]
                    with open(out_path, "wb") as f:
                        f.write(b"#!/bin/sh\n")
                return SimpleNamespace(returncode=rc, stdout="", stderr=stderr)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        return _run

    def test_error_paths_use_requested_error_cls(self):
        with patch.object(sys, "platform", "linux"), \
             self.assertRaisesRegex(_CustomError, "仅 macOS"):
            native_helper.ensure_helper(
                self.src, "demo", error_cls=_CustomError, non_macos_error="仅 macOS",
            )

        missing = os.path.join(self.tmp.name, "missing.m")
        with patch.object(sys, "platform", "darwin"), \
             self.assertRaisesRegex(_CustomError, "缺源码"):
            native_helper.ensure_helper(
                missing, "demo", error_cls=_CustomError, missing_src_error="缺源码",
            )

        with patch.object(sys, "platform", "darwin"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper.shutil, "which", return_value=None), \
             self.assertRaisesRegex(_CustomError, "未找到 clang"):
            native_helper.ensure_helper(self.src, "demo", error_cls=_CustomError)

        calls: list[list[str]] = []
        with patch.object(sys, "platform", "darwin"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper.shutil, "which", return_value="/usr/bin/clang"), \
             patch.object(native_helper.subprocess, "run", side_effect=self._fake_clang(
                 calls, rc=1, stderr="line1\nfatal error: bad syntax\n",
             )), \
             self.assertRaisesRegex(_CustomError, "构建失败：fatal error: bad syntax"):
            native_helper.ensure_helper(
                self.src, "demo", error_cls=_CustomError, compile_error_prefix="构建失败",
            )
        bin_dir = os.path.join(self.tmp.name, "bin")
        self.assertEqual(os.listdir(bin_dir), [])  # temp output cleaned up

        # Whitespace-only stderr falls back to `exit <code>`
        with patch.object(sys, "platform", "darwin"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper.shutil, "which", return_value="/usr/bin/clang"), \
             patch.object(native_helper.subprocess, "run", side_effect=self._fake_clang(
                 calls, rc=2, stderr="   \n",
             )), \
             self.assertRaisesRegex(_CustomError, "构建失败：exit 2"):
            native_helper.ensure_helper(
                self.src, "demo", error_cls=_CustomError, compile_error_prefix="构建失败",
            )

    def test_compile_cache_hit_recompile_and_warm_flag(self):
        calls: list[list[str]] = []
        with patch.object(sys, "platform", "darwin"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper.shutil, "which", return_value="/usr/bin/clang"), \
             patch.object(native_helper.subprocess, "run", side_effect=self._fake_clang(calls)):
            dst = native_helper.ensure_helper(
                self.src, "demo-warm", frameworks=("Cocoa", "ImageIO"), warm=True,
            )
            self.assertEqual(dst, os.path.join(self.tmp.name, "bin", "demo-warm"))
            self.assertEqual(stat.S_IMODE(os.stat(dst).st_mode), 0o700)
            # 1 clang compile + 1 warmup invocation
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][0], "/usr/bin/clang")
            self.assertIn("-framework", calls[0])
            self.assertEqual(calls[0][calls[0].index("-framework") + 1], "Cocoa")
            self.assertEqual(calls[1], [dst])

            # Cache hit: mtime(dst) >= mtime(src) -> zero subprocess calls
            calls.clear()
            self.assertEqual(native_helper.ensure_helper(self.src, "demo-warm", warm=True), dst)
            self.assertEqual(calls, [])

            # Source newer than binary -> triggers recompile + warm
            newer = os.path.getmtime(dst) + 5.0
            os.utime(self.src, (newer, newer))
            self.assertEqual(native_helper.ensure_helper(self.src, "demo-warm", warm=True), dst)
            self.assertEqual(len(calls), 2)

            # warm=False: compiles once and never runs the binary upfront
            calls.clear()
            dst_cold = native_helper.ensure_helper(self.src, "demo-cold", warm=False)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "/usr/bin/clang")
            self.assertTrue(os.path.isfile(dst_cold))


class TestTerminateProcess(unittest.TestCase):
    def test_graceful_terminate_and_already_exited(self):
        proc = _FakeProc()
        native_helper.terminate_process(proc)
        self.assertTrue(proc.stdin_closed)
        self.assertTrue(proc.terminated)
        self.assertFalse(proc.killed)
        self.assertEqual(proc.wait_timeouts, [1.5])

        done = _FakeProc(already_exited=True, has_stdin=False)
        native_helper.terminate_process(done)
        self.assertFalse(done.terminated)
        self.assertFalse(done.killed)

    def test_timeout_escalates_to_sigkill(self):
        stubborn = _FakeProc(ignore_terminate=True)
        native_helper.terminate_process(stubborn)
        self.assertTrue(stubborn.stdin_closed)
        self.assertTrue(stubborn.terminated)
        self.assertTrue(stubborn.killed)
        self.assertEqual(stubborn.wait_timeouts, [1.5, 1.0])


class TestParseJsonOutput(unittest.TestCase):
    def test_valid_mixed_noise_nonzero_and_zero_exit_status(self):
        self.assertEqual(
            native_helper.parse_json_output('{"status":"ok","value":42}\n', 0),
            {"status": "ok", "value": 42},
        )
        noisy = (
            '2026-01-01 WebKit warning\n'
            '{"status":"first"}\n'
            '{not valid json\n'
            '{"no_status": true}\n'
            '{"status": 123}\n'
            '[1, 2, 3]\n'
            '{"status":"ok","tiles":3}\n'
            'trailing debug line\n'
        )
        self.assertEqual(
            native_helper.parse_json_output(noisy, 0),
            {"status": "ok", "tiles": 3},
        )
        self.assertEqual(
            native_helper.parse_json_output("plain error text\n", 2, default_detail="boom (code=2)"),
            {"status": "error", "detail": "boom (code=2)"},
        )
        self.assertEqual(
            native_helper.parse_json_output("", 0, default_detail="failed"),
            {"status": "error", "detail": "failed"},
        )
        self.assertEqual(
            native_helper.parse_json_output("", 0, default_detail="failed", zero_exit_status="canceled"),
            {"status": "canceled"},
        )
        self.assertEqual(
            native_helper.parse_json_output("noise\n", 0, default_detail="failed", zero_exit_status="canceled"),
            {"status": "canceled"},
        )
        self.assertEqual(
            native_helper.parse_json_output("", 1, default_detail="crashed", zero_exit_status="canceled"),
            {"status": "error", "detail": "crashed"},
        )


class TestRunHelper(unittest.TestCase):
    def test_normal_output_keeps_stdin_open_and_forwards_env(self):
        proc = _FakeProc(stdout='{"status":"ok"}\n', returncode=0)
        sem = threading.Semaphore(1)
        seen = []

        def fake_popen(cmd, **kw):
            seen.append((cmd, kw))
            return proc

        with patch.object(native_helper.subprocess, "Popen", side_effect=fake_popen):
            res = native_helper.run_helper(
                ["/fake/helper", "--flag"],
                timeout=2.0,
                grace_seconds=1.0,
                concurrency=sem,
                env={"SECRET": "1"},
            )
        self.assertEqual(res, native_helper.HelperResult(stdout='{"status":"ok"}\n', returncode=0))
        self.assertIs(proc.stdin_closed_during_read, False)
        self.assertTrue(proc.stdin_closed)
        self.assertTrue(proc.stdout_closed)
        self.assertEqual(seen[0][0], ["/fake/helper", "--flag"])
        self.assertEqual(seen[0][1]["env"], {"SECRET": "1"})
        # Semaphore was released
        self.assertTrue(sem.acquire(blocking=False))
        sem.release()

    def test_timeout_kills_wedged_process_and_marks_timed_out(self):
        ev = threading.Event()
        proc = _FakeProc(stdout="", block_ev=ev)
        sem = threading.Semaphore(1)

        with patch.object(native_helper.subprocess, "Popen", return_value=proc):
            res = native_helper.run_helper(
                ["/fake/helper"],
                timeout=0.05,
                grace_seconds=0.05,
                concurrency=sem,
            )
        self.assertTrue(res.timed_out)
        self.assertFalse(res.busy)
        self.assertEqual(res.stdout, "")
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.stdin_closed)
        self.assertTrue(proc.stdout_closed)
        self.assertTrue(sem.acquire(blocking=False))
        sem.release()

    def test_concurrency_full_rejects_with_busy(self):
        sem = threading.Semaphore(1)
        self.assertTrue(sem.acquire(blocking=False))
        try:
            with patch.object(
                native_helper.subprocess, "Popen", side_effect=AssertionError("must not spawn when busy"),
            ):
                res = native_helper.run_helper(
                    ["/fake/helper"], timeout=0.02, grace_seconds=0.0, concurrency=sem,
                )
        finally:
            sem.release()
        self.assertTrue(res.busy)
        self.assertFalse(res.timed_out)
        self.assertEqual(res.stdout, "")

    def test_popen_oserror_still_releases_semaphore(self):
        sem = threading.Semaphore(1)
        with patch.object(native_helper.subprocess, "Popen", side_effect=OSError("no exec")), \
             self.assertRaises(OSError):
            native_helper.run_helper(["/missing"], timeout=1.0, concurrency=sem)
        self.assertTrue(sem.acquire(blocking=False))
        sem.release()

    def test_timer_starts_before_stdin_data_write_and_unblocks_wedged_write(self):
        unblock = threading.Event()

        class _WedgedWriteProc(_FakeProc):
            class _BlockingStdin(_FakeProc._Stdin):
                def write(self, data):
                    self._p.stdin_written.append(data)
                    unblock.wait(5.0)
                    raise BrokenPipeError("terminated while writing")

            def __init__(self):
                super().__init__(stdout="", returncode=-15)
                self.stdin = self._BlockingStdin(self)

            def terminate(self):
                super().terminate()
                unblock.set()

        proc = _WedgedWriteProc()
        with patch.object(native_helper.subprocess, "Popen", return_value=proc):
            res = native_helper.run_helper(
                ["/fake/helper"],
                timeout=0.05,
                grace_seconds=0.02,
                stdin_data="x" * 131072,
            )
        self.assertTrue(res.timed_out)
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.stdin_closed)
        self.assertTrue(proc.stdout_closed)


class TestCallerContracts(unittest.TestCase):
    def setUp(self):
        weblogin.cancel_all()
        self.addCleanup(weblogin.cancel_all)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_webrender_always_raises_render_error(self):
        with patch.object(sys, "platform", "linux"), \
             self.assertRaisesRegex(webrender.RenderError, "macOS"):
            webrender.ensure_helper()

        with patch.object(sys, "platform", "darwin"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper.shutil, "which", return_value=None), \
             self.assertRaisesRegex(webrender.RenderError, "clang"):
            webrender.ensure_helper()

        with patch.object(sys, "platform", "darwin"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper.shutil, "which", return_value="/usr/bin/clang"), \
             patch.object(native_helper.subprocess, "run",
                          return_value=SimpleNamespace(returncode=1, stdout="", stderr="err boom")), \
             self.assertRaisesRegex(webrender.RenderError, "编译长图渲染器失败：err boom"):
            webrender.ensure_helper()

        with patch.object(sys, "platform", "darwin"), \
             patch.object(webrender, "ensure_helper", return_value="/fake/web-render"), \
             patch.object(native_helper, "run_helper",
                          return_value=native_helper.HelperResult("", -1, busy=True)), \
             self.assertRaisesRegex(webrender.RenderError, "繁忙"):
            webrender.measure_html("<p>hi</p>")

        with patch.object(sys, "platform", "darwin"), \
             patch.object(webrender, "ensure_helper", return_value="/fake/web-render"), \
             patch.object(native_helper, "run_helper",
                          return_value=native_helper.HelperResult("", -15, timed_out=True)), \
             self.assertRaisesRegex(webrender.RenderError, "超时"):
            webrender.measure_html("<p>hi</p>")

        with patch.object(sys, "platform", "darwin"), \
             patch.object(webrender, "ensure_helper", return_value="/fake/web-render"), \
             patch.object(native_helper, "run_helper",
                          return_value=native_helper.HelperResult('{"status":"error","detail":"bad"}', 1)), \
             self.assertRaisesRegex(webrender.RenderError, "bad"):
            webrender.measure_html("<p>hi</p>")

        # Verify webrender compiles with all 4 frameworks and warms up
        calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            if cmd[0].endswith("clang"):
                with open(cmd[cmd.index("-o") + 1], "wb") as f:
                    f.write(b"#!/bin/sh\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(sys, "platform", "darwin"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper.shutil, "which", return_value="/usr/bin/clang"), \
             patch.object(native_helper.subprocess, "run", side_effect=fake_run):
            dst = webrender.ensure_helper()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], [dst])
        for fw in ("Cocoa", "WebKit", "ImageIO", "UniformTypeIdentifiers"):
            self.assertIn(fw, calls[0])

    def test_webfetch_busy_and_timeout_contracts(self):
        with patch.object(sys, "platform", "darwin"), \
             patch.object(net, "public_host", return_value="www.douyin.com"), \
             patch.object(webfetch, "ensure_helper", return_value="/fake/web-fetch"), \
             patch.object(native_helper, "run_helper",
                          return_value=native_helper.HelperResult("", -1, busy=True)):
            self.assertEqual(
                webfetch.fetch_render_data("https://www.douyin.com/video/1", allow_hosts=("douyin.com",)),
                {"status": "timeout", "detail": "busy"},
            )
        with patch.object(sys, "platform", "darwin"), \
             patch.object(net, "public_host", return_value="www.douyin.com"), \
             patch.object(webfetch, "ensure_helper", return_value="/fake/web-fetch"), \
             patch.object(native_helper, "run_helper",
                          return_value=native_helper.HelperResult("", -15, timed_out=True)):
            self.assertEqual(
                webfetch.fetch_render_data("https://www.douyin.com/video/1", allow_hosts=("douyin.com",)),
                {"status": "timeout"},
            )

    def test_weblogin_skips_warmup_and_empty_code_zero_returns_canceled(self):
        calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            out_path = cmd[cmd.index("-o") + 1]
            with open(out_path, "wb") as f:
                f.write(b"#!/bin/sh\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(sys, "platform", "darwin"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper.shutil, "which", return_value="/usr/bin/clang"), \
             patch.object(native_helper.subprocess, "run", side_effect=fake_run):
            dst = weblogin.ensure_helper()
        # Only the clang compile ran; web-login must NEVER be warmed up upfront
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "/usr/bin/clang")
        self.assertTrue(os.path.isfile(dst))

        ev = threading.Event()
        ev.set()
        proc = FakeLoginProc(ev, output="", returncode=0)
        login = weblogin.WindowLogin(
            name="知乎",
            url="https://www.zhihu.com/signin",
            domain="zhihu.com",
            cookies=("z_c0",),
            required=("z_c0",),
            save=lambda _c: None,
        )
        with patch.object(sys, "platform", "darwin"), \
             patch.object(weblogin, "ensure_helper", return_value="/fake/web-login"), \
             patch.object(weblogin.subprocess, "Popen", return_value=proc):
            tok = login.start()["token"]
        wait_active_done(tok)
        self.assertEqual(login.poll(tok), {"state": "canceled", "detail": "已关闭知乎登录窗口"})

    def test_webrender_wraps_compile_timeout_and_popen_oserror_as_render_error(self):
        with patch.object(sys, "platform", "darwin"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper.shutil, "which", return_value="/usr/bin/clang"), \
             patch.object(native_helper.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired(["clang"], 60)):
            with self.assertRaises(webrender.RenderError):
                webrender.ensure_helper()

        with patch.object(sys, "platform", "darwin"), \
             patch.object(webrender, "ensure_helper", return_value="/missing/web-render"), \
             patch.object(native_helper.subprocess, "Popen", side_effect=OSError("spawn failed")):
            with self.assertRaises(webrender.RenderError):
                webrender.measure_html("<p>hi</p>")


class TestLinuxBrowserLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_browser_concurrency_env_meminfo_and_cgroups(self):
        meminfo = os.path.join(self.tmp.name, "meminfo")
        cg2 = os.path.join(self.tmp.name, "cg2_max")
        cg1 = os.path.join(self.tmp.name, "cg1_limit")
        missing = os.path.join(self.tmp.name, "missing")

        # Explicit env override wins (invalid or <=0 ignored)
        with patch.dict(os.environ, {"WXBOT_BROWSER_CONCURRENCY": "4"}, clear=False):
            self.assertEqual(native_helper.browser_concurrency(), 4)
        with patch.dict(os.environ, {"WXBOT_BROWSER_CONCURRENCY": "1"}, clear=False):
            self.assertEqual(native_helper.browser_concurrency(), 1)

        with patch.dict(os.environ, {"WXBOT_BROWSER_CONCURRENCY": "0"}, clear=False), \
             patch.object(sys, "platform", "linux"), \
             patch.object(native_helper, "_PROC_MEMINFO", meminfo), \
             patch.object(native_helper, "_CGROUP_V2_MEM_MAX", missing), \
             patch.object(native_helper, "_CGROUP_V1_MEM_LIMIT", missing):
            # 2 GiB <= 2.5 GiB -> 1
            with open(meminfo, "w", encoding="utf-8") as f:
                f.write("MemTotal:        2097152 kB\nMemFree: 500000 kB\n")
            self.assertEqual(native_helper.browser_concurrency(), 1)

            # 4 GiB > 2.5 GiB -> 2
            with open(meminfo, "w", encoding="utf-8") as f:
                f.write("MemTotal:        4194304 kB\n")
            self.assertEqual(native_helper.browser_concurrency(), 2)

        # cgroup v2 "max" ignored; numeric 2 GiB caps concurrency to 1 despite 16 GiB host RAM
        with open(meminfo, "w", encoding="utf-8") as f:
            f.write("MemTotal:       16777216 kB\n")
        with patch.dict(os.environ, {"WXBOT_BROWSER_CONCURRENCY": ""}, clear=False), \
             patch.object(sys, "platform", "linux"), \
             patch.object(native_helper, "_PROC_MEMINFO", meminfo), \
             patch.object(native_helper, "_CGROUP_V2_MEM_MAX", cg2), \
             patch.object(native_helper, "_CGROUP_V1_MEM_LIMIT", missing):
            with open(cg2, "w", encoding="utf-8") as f:
                f.write("max\n")
            self.assertEqual(native_helper.browser_concurrency(), 2)

            with open(cg2, "w", encoding="utf-8") as f:
                f.write(str(2 * 1024 * 1024 * 1024) + "\n")
            self.assertEqual(native_helper.browser_concurrency(), 1)

        # cgroup v1 limit also caps concurrency when v2 is absent
        with patch.dict(os.environ, {"WXBOT_BROWSER_CONCURRENCY": ""}, clear=False), \
             patch.object(sys, "platform", "linux"), \
             patch.object(native_helper, "_PROC_MEMINFO", meminfo), \
             patch.object(native_helper, "_CGROUP_V2_MEM_MAX", missing), \
             patch.object(native_helper, "_CGROUP_V1_MEM_LIMIT", cg1):
            with open(cg1, "w", encoding="utf-8") as f:
                f.write(str(int(2.5 * 1024 * 1024 * 1024)) + "\n")
            self.assertEqual(native_helper.browser_concurrency(), 1)

            # Kernel "unlimited" huge value falls back to meminfo (16 GiB -> 2)
            with open(cg1, "w", encoding="utf-8") as f:
                f.write("9223372036854771712\n")
            self.assertEqual(native_helper.browser_concurrency(), 2)

    def test_acquire_browser_slot_flock_mutual_exclusion(self):
        with patch.object(sys, "platform", "linux"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper, "browser_concurrency", return_value=2):
            s1 = native_helper.acquire_browser_slot("worker", timeout=0.0)
            s2 = native_helper.acquire_browser_slot("worker", timeout=0.0)
            self.assertIsNotNone(s1)
            self.assertIsNotNone(s2)
            self.assertNotEqual(s1.path, s2.path)
            lock_dir = os.path.join(self.tmp.name, "locks")
            self.assertEqual(stat.S_IMODE(os.stat(lock_dir).st_mode), 0o700)

            # All 2 worker slots occupied -> 3rd times out as None
            s3 = native_helper.acquire_browser_slot("worker", timeout=0.06)
            self.assertIsNone(s3)

            # Releasing one slot frees it immediately
            s1.release()
            s1.release()  # idempotent
            s4 = native_helper.acquire_browser_slot("worker", timeout=0.0)
            self.assertIsNotNone(s4)
            s2.release()
            s4.release()

            # Login slot uses a single dedicated browser-login.lock
            l1 = native_helper.acquire_browser_slot("login", timeout=0.0)
            self.assertIsNotNone(l1)
            self.assertTrue(l1.path.endswith("browser-login.lock"))
            self.assertIsNone(native_helper.acquire_browser_slot("login", timeout=0.06))
            l1.release()
            with native_helper.acquire_browser_slot("login", timeout=0.0) as l2:
                self.assertIsNotNone(l2)
            l3 = native_helper.acquire_browser_slot("login", timeout=0.0)
            self.assertIsNotNone(l3)
            l3.release()

            with self.assertRaises(ValueError):
                native_helper.acquire_browser_slot("unknown")

    def test_start_and_terminate_browser_sweeps_proc_even_after_proc_exited(self):
        # start_browser_process injects WXBOT_BROWSER_RUN and start_new_session=True on Linux
        seen = []
        fake = _FakeProc(stdout='{"status":"ok"}\n')

        def fake_popen(cmd, **kw):
            seen.append((cmd, kw))
            return fake

        with patch.object(sys, "platform", "linux"), \
             patch.object(native_helper.subprocess, "Popen", side_effect=fake_popen):
            proc, tok = native_helper.start_browser_process(["/usr/bin/python3", "web_chromium.py"])
        self.assertIs(proc, fake)
        self.assertEqual(len(tok), 24)
        self.assertTrue(seen[0][1]["start_new_session"])
        self.assertEqual(seen[0][1]["env"][native_helper.BROWSER_RUN_ENV], tok)

        # Build mocked /proc tree with matching, non-matching, own-pgrp, and foreign-UID entries
        proc_root = os.path.join(self.tmp.name, "proc")
        os.makedirs(proc_root)
        token = "deadbeef0123456789abcdef"
        entries = {
            "41001": (f"HOME=/tmp\x00WXBOT_BROWSER_RUN={token}\x00".encode(), 41000),
            "41002": (f"WXBOT_BROWSER_RUN={token}\x00FOO=bar\x00".encode(), 41000),  # same pgrp (deduped)
            "41003": (f"WXBOT_BROWSER_RUN={token}\x00".encode(), 42000),            # separate Chromium pgrp
            "41004": (f"WXBOT_BROWSER_RUN={token}_other\x00".encode(), 43000),      # prefix mismatch
            "41005": (f"WXBOT_BROWSER_RUN={token}\x00".encode(), os.getpgrp()),     # own pgrp -> MUST SKIP!
            "41006": (f"WXBOT_BROWSER_RUN={token}\x00".encode(), 44000),            # foreign UID -> MUST SKIP!
            "notapid": (b"", 0),
        }
        pgrp_map = {}
        for name, (env_bytes, pgrp) in entries.items():
            d = os.path.join(proc_root, name)
            os.makedirs(d)
            if name.isdigit():
                pgrp_map[int(name)] = pgrp
                with open(os.path.join(d, "environ"), "wb") as f:
                    f.write(env_bytes)

        real_stat = os.stat
        my_uid = os.getuid()

        def fake_stat(path):
            st = real_stat(path)
            if os.path.basename(path) == "41006":
                return SimpleNamespace(st_uid=my_uid + 9999)
            return st

        killed_pgrps: list[tuple[int, int]] = []

        def fake_killpg(pgid, sig):
            killed_pgrps.append((pgid, sig))
            # Simulate process death by removing the matching mocked /proc dirs
            for pid_str, (_, pg) in list(entries.items()):
                if pg == pgid and pid_str.isdigit():
                    env_file = os.path.join(proc_root, pid_str, "environ")
                    if os.path.exists(env_file):
                        os.unlink(env_file)

        # Already-exited helper (proc.poll() is not None) MUST still sweep /proc and SIGKILL orphaned pgrps!
        exited = _FakeProc(already_exited=True)
        with patch.object(sys, "platform", "linux"), \
             patch.object(native_helper, "_PROC_ROOT", proc_root), \
             patch.object(native_helper.os, "stat", side_effect=fake_stat), \
             patch.object(native_helper.os, "getpgid", side_effect=lambda pid: pgrp_map[pid]), \
             patch.object(native_helper.os, "killpg", side_effect=fake_killpg):
            native_helper.terminate_browser(exited, token, kill_timeout=0.2)

        self.assertTrue(exited.stdin_closed)
        self.assertEqual({pg for pg, _ in killed_pgrps}, {41000, 42000})
        self.assertTrue(all(sig == native_helper.signal.SIGKILL for _, sig in killed_pgrps))
        self.assertNotIn(os.getpgrp(), {pg for pg, _ in killed_pgrps})
        self.assertNotIn(43000, {pg for pg, _ in killed_pgrps})
        self.assertNotIn(44000, {pg for pg, _ in killed_pgrps})

    def test_run_helper_linux_browser_mode_stdin_data_and_slot_busy(self):
        proc = _FakeProc(stdout='{"status":"ok"}\n', returncode=0)
        terminated_tokens: list[str] = []

        def fake_terminate_browser(p, run_token="", **kw):
            terminated_tokens.append(run_token)
            native_helper.terminate_process(p, **kw)

        with patch.object(sys, "platform", "linux"), \
             patch.object(paths, "DATA", self.tmp.name), \
             patch.object(native_helper, "browser_concurrency", return_value=1), \
             patch.object(native_helper.subprocess, "Popen", return_value=proc), \
             patch.object(native_helper, "terminate_browser", side_effect=fake_terminate_browser):
            res = native_helper.run_helper(
                ["/usr/bin/python3", "web_chromium.py", "fetch"],
                timeout=2.0,
                browser_mode=True,
                stdin_data='{"cookies":"a=1","domain":"douyin.com"}',
                slot_kind="worker",
            )
            self.assertEqual(res.returncode, 0)
            self.assertFalse(res.busy)
            self.assertEqual(proc.stdin_written, ['{"cookies":"a=1","domain":"douyin.com"}\n'])
            self.assertTrue(proc.stdin_flushed)
            self.assertIs(proc.stdin_closed_during_read, False)
            self.assertTrue(proc.stdin_closed)
            self.assertTrue(terminated_tokens and len(terminated_tokens[0]) == 24)

            # While the single cross-process slot is held, run_helper returns busy without spawning
            held = native_helper.acquire_browser_slot("worker", timeout=0.0)
            self.assertIsNotNone(held)
            try:
                with patch.object(
                    native_helper.subprocess, "Popen", side_effect=AssertionError("must not spawn when slot busy"),
                ):
                    busy_res = native_helper.run_helper(
                        ["/usr/bin/python3", "web_chromium.py", "render"],
                        timeout=0.05,
                        browser_mode=True,
                        slot_kind="worker",
                    )
                self.assertTrue(busy_res.busy)
            finally:
                held.release()


if __name__ == "__main__":
    unittest.main()
