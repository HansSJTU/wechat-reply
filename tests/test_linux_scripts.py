"""The shell scripts (scripts/linux_env.sh, setup.sh, install.sh, docker-entrypoint.sh), run in bash against
throwaway folders: nothing here touches systemd, launchd, the network or the real ~/.config."""
import glob
import os
import re
import stat
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")


def _function(script: str, name: str) -> str:
    with open(os.path.join(SCRIPTS, script), encoding="utf-8") as f:
        m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", f.read(), re.M | re.S)
    assert m, f"{name} not found in {script}"
    return m.group(0)


def _executable(path: str, body: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write("#!/bin/bash\n" + body)
    os.chmod(path, 0o755)


class TestLinuxScripts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)

    def _bash(self, script: str, **env) -> subprocess.CompletedProcess:
        base = {"HOME": self.tmp, "PATH": f"{self.bin}:/usr/bin:/bin", "LANG": "C"}
        return subprocess.run(["bash", "-c", "set -euo pipefail\n" + script], env={**base, **env},
                              capture_output=True, text=True, timeout=30)

    def test_rerun_keeps_settings_saved_in_the_installed_units(self):
        units = os.path.join(self.tmp, ".config", "systemd", "user")
        os.makedirs(units)
        writer = "\n".join(_function("install.sh", n) for n in (
            "resolve_abs_path", "systemd_escape_env", "systemd_env_line", "linux_extra_env"))
        lib = f'. "{SCRIPTS}/linux_env.sh"\n'
        unit = os.path.join(units, "wechat-monitor.service")
        odd = os.path.join(self.tmp, 'my "cfg" 100%', "config.local.toml")

        first = self._bash(f'{lib}{writer}\nlinux_extra_env > "{unit}"',
                           WECHAT_REPLY_LOCAL_CONFIG=odd, WXBOT_REMOTE_LOGIN_SITES="zhihu,weibo")
        self.assertEqual(first.returncode, 0, first.stderr)

        # A new shell without the variables writes the same lines again
        again = self._bash(f"{lib}{writer}\nload_saved_linux_env\nlinux_extra_env")
        self.assertEqual(again.returncode, 0, again.stderr)
        with open(unit, encoding="utf-8") as f:
            self.assertEqual(again.stdout, f.read())
        show = 'printf "%s|%s" "${WECHAT_REPLY_LOCAL_CONFIG-unset}" "${WXBOT_REMOTE_LOGIN_SITES-unset}"'
        self.assertEqual(self._bash(f"{lib}load_saved_linux_env\n{show}").stdout, f"{odd}|zhihu,weibo")

        # The shell's own value wins, and an empty one drops the setting
        res = self._bash(f"{lib}load_saved_linux_env\n{show}",
                         WECHAT_REPLY_LOCAL_CONFIG="/srv/new.toml", WXBOT_REMOTE_LOGIN_SITES="")
        self.assertEqual(res.stdout, "/srv/new.toml|")

        # Nothing installed yet: nothing set, no error
        os.unlink(unit)
        fresh = self._bash(f"{lib}load_saved_linux_env\n{show}")
        self.assertEqual((fresh.returncode, fresh.stdout), (0, "unset|unset"))

    def test_a_dropped_setting_stays_dropped(self):
        units = os.path.join(self.tmp, ".config", "systemd", "user")
        os.makedirs(units)
        path = lambda n: os.path.join(units, n + ".service")
        prep = f'. "{SCRIPTS}/linux_env.sh"\n' + "\n".join(_function("install.sh", n) for n in (
            "resolve_abs_path", "systemd_escape_env", "systemd_env_line", "linux_extra_env")) + "\n"
        write = lambda unit, what="", **env: self.assertEqual(self._bash(
            f'{prep}load_saved_linux_env\nout="$(linux_extra_env {what})"\nprintf "%s\\n" "$out" > "{path(unit)}"',
            **env).returncode, 0)
        every = {"AGENT_WECHAT_DATA_DIR": "/srv/wx", "WXBOT_CHROMIUM_PATH": "/opt/chrome",
                 "WECHAT_REPLY_LOCAL_CONFIG": "/srv/c.toml", "WXBOT_BROWSER_CONCURRENCY": "1"}
        write("agent-wechat", "daemon", **every)
        write("wechat-monitor", **every)
        write("wechat-panel", **every)
        with open(path("agent-wechat"), encoding="utf-8") as f:
            self.assertEqual(f.read(), 'Environment="AGENT_WECHAT_DATA_DIR=/srv/wx"\n')  # none of the bot's settings

        # Dropped from the bot's unit alone: the panel's and the daemon's old values must not bring it back
        write("wechat-monitor", WXBOT_CHROMIUM_PATH="", AGENT_WECHAT_DATA_DIR="")
        for _ in range(2):  # reruns without the variables
            write("wechat-monitor")
            write("wechat-panel")
        for unit in ("wechat-monitor", "wechat-panel"):
            with open(path(unit), encoding="utf-8") as f:
                text = f.read()
            self.assertNotIn("WXBOT_CHROMIUM_PATH", text, unit)
            self.assertNotIn("AGENT_WECHAT_DATA_DIR", text, unit)
            self.assertIn("WECHAT_REPLY_LOCAL_CONFIG=/srv/c.toml", text, unit)

    def test_both_scripts_load_the_saved_settings(self):
        for script, fn in (("setup.sh", "setup_linux"), ("install.sh", "install_linux")):
            self.assertIn("load_saved_linux_env", _function(script, fn), script)

    def test_variables_before_chinese_text_have_braces(self):
        """macOS's bash 3.2 takes the first byte of `）` in "$URL）" for a part of the name, and stops there."""
        for path in [os.path.join(ROOT, "install.sh"), *glob.glob(os.path.join(SCRIPTS, "*.sh"))]:
            with open(path, encoding="utf-8") as f:
                bad = re.findall(r"\$[A-Za-z_]\w*[^\x00-\x7f]", f.read(), re.A)
            self.assertEqual(bad, [], f"{os.path.relpath(path, ROOT)}: write ${{NAME}}")

    def _service_home(self, project: str, **env) -> subprocess.CompletedProcess:
        funcs = "\n".join(_function("setup.sh", n) for n in ("service_home", "check_service_home"))
        return self._bash(f"""packaged() {{ :; }}
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
SELF="uvx wechat-reply"
{funcs}
PROJECT="{project}"
mkdir -p "$PROJECT"
cd "$PROJECT"
check_service_home setup
echo went-on""", **env)

    def test_setup_does_not_move_running_services_to_another_folder(self):
        old, new = os.path.join(self.tmp, "my 100% bot"), os.path.join(self.tmp, "new")
        self.assertEqual(self._service_home(new).stdout, "went-on\n")  # nothing installed yet
        os.makedirs(os.path.join(old, "data"))
        _executable(os.path.join(self.bin, "uname"), "echo Linux\n")
        units = os.path.join(self.tmp, ".config", "systemd", "user")
        os.makedirs(units)
        for name in ("monitor", "panel"):
            with open(os.path.join(units, f"wechat-{name}.service"), "w", encoding="utf-8") as f:
                spec = old.replace("%", "%%")
                f.write(f"StandardOutput=append:{spec}/data/{name}.out\nStandardError=append:{spec}/data/{name}.log\n")
        for system in ("Linux", "Darwin"):
            same, other = self._service_home(old), self._service_home(new)
            self.assertEqual((same.returncode, same.stdout), (0, "went-on\n"), f"{system}: {same.stderr}")
            self.assertEqual(other.returncode, 1, system)
            self.assertIn(f'WECHAT_REPLY_DIR="{old}" uvx wechat-reply setup', other.stderr)
            self.assertFalse(os.path.exists(new), "the empty folder just made is removed")
            # the same on macOS, from the LaunchAgents
            _executable(os.path.join(self.bin, "uname"), "echo Darwin\n")
            agents = os.path.join(self.tmp, "Library", "LaunchAgents")
            os.makedirs(agents, exist_ok=True)
            for name in ("monitor", "panel"):
                with open(os.path.join(agents, f"com.local.wechat-{name}.plist"), "w", encoding="utf-8") as f:
                    f.write(f"  <key>StandardErrorPath</key><string>{old}/data/{name}.log</string>\n")

    def test_docker_init_fills_a_folder_and_keeps_what_is_there(self):
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        with open(os.path.join(SCRIPTS, "docker-entrypoint.sh"), encoding="utf-8") as f:
            src = f.read().replace("/app/", ROOT + "/").replace("out=/out", f'out="{out}"')
        entry = os.path.join(self.tmp, "entry.sh")
        with open(entry, "w", encoding="utf-8") as f:
            f.write(src)
        first = self._bash(f'bash "{entry}" init')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(sorted(os.listdir(out)), [".env", "agent-wechat", "config", "data", "docker-compose.yml",
                                                   "scripts", "secrets"])
        with open(os.path.join(out, ".env"), encoding="utf-8") as f:
            self.assertEqual(f.read(), f"WXBOT_UID={os.getuid()}\nWXBOT_GID={os.getgid()}\n")
        for d in ("data", "secrets", "agent-wechat"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(out, d)).st_mode), 0o700, d)
        with open(os.path.join(out, "docker-compose.yml"), "a", encoding="utf-8") as f:
            f.write("# mine\n")
        again = self._bash(f'bash "{entry}" init')
        self.assertIn("已保留你的 docker-compose.yml", again.stdout)
        with open(os.path.join(out, "docker-compose.yml"), encoding="utf-8") as f:
            self.assertTrue(f.read().endswith("# mine\n"))

    def test_setup_goes_on_with_an_existing_ytdlp(self):
        run = ("die() { echo \"$*\" >&2; exit 1; }\n" + _function("setup.sh", "install_ytdlp")
               + "install_ytdlp\necho went-on")
        args = os.path.join(self.tmp, "uv-args")
        _executable(os.path.join(self.bin, "uv"), f'printf "%s\\n" "$@" > "{args}"\nexit 2\n')

        none = self._bash(run, PATH=f"{self.bin}:/bin")
        if not os.path.exists("/bin/yt-dlp"):
            self.assertEqual(none.returncode, 1)
            self.assertIn("yt-dlp 安装失败", none.stderr)

        _executable(os.path.join(self.bin, "yt-dlp"), "exit 0\n")  # e.g. from pipx: uv refuses to replace it
        kept = self._bash(run)
        self.assertEqual((kept.returncode, kept.stdout.strip()), (0, "went-on"), kept.stderr)
        self.assertIn(os.path.join(self.bin, "yt-dlp"), kept.stderr)
        with open(args, encoding="utf-8") as f:
            self.assertIn("yt-dlp[default]", f.read().split())

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_docker_entrypoint_refuses_an_unwritable_config_folder(self):
        app = os.path.join(self.tmp, "app")
        for d in ("data", "secrets", "config"):
            os.makedirs(os.path.join(app, d))
        with open(os.path.join(SCRIPTS, "docker-entrypoint.sh"), encoding="utf-8") as f:
            src = f.read().replace("/app/", app + "/")
        entry = os.path.join(self.tmp, "entry.sh")
        with open(entry, "w", encoding="utf-8") as f:
            f.write(src)
        cfg = os.path.join(app, "config")
        for role in ("panel", "monitor"):
            os.chmod(cfg, 0o500)
            res = self._bash(f'bash "{entry}" echo started', WXBOT_ROLE=role)
            os.chmod(cfg, stat.S_IRWXU)
            self.assertEqual(res.returncode, 1, role)
            self.assertIn("./config", res.stderr)
            self.assertNotIn("started", res.stdout)
        ok = self._bash(f'bash "{entry}" echo started', WXBOT_ROLE="panel")
        self.assertEqual((ok.returncode, ok.stdout.strip()), (0, "started"), ok.stderr)


if __name__ == "__main__":
    unittest.main()
