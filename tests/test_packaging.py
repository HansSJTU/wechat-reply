"""pyproject.toml is the one list of what the bot, the panel, the tests and the scripts need (uv.lock pins it):
every third-party package the code imports is declared there, every declared one is still used, and its version
is the one `monitor.py --version` prints, in uv.lock too (a stale lock makes `uv run` rewrite it on the user's
machine, and `scripts/setup.sh update` then refuses the changed checkout)."""
import ast
import os
import re
import sys
import tomllib
import unittest

import wxbot

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIRST_PARTY = {"wxbot", "ai", "panel", "tests"}
IMPORT_TO_DIST = {"jwt": "pyjwt"}  # where the import name isn't the distribution's
NOT_FROM_PYPI = {"lldb": "Xcode's lldb runs hook_cc.py and provides the module"}


def _project() -> dict:
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
        return tomllib.load(f)["project"]


def _dist(req: str) -> str:
    return re.split(r"[<>=!~\[; ]", req, maxsplit=1)[0].lower().replace("_", "-")


def _third_party_imports() -> dict[str, set[str]]:
    """{distribution: files importing it} over the code. Ours: the modules importable by their bare name because
    their folder is on sys.path (the repo root, tests/, scripts/, the local transport's setup/ scripts and the
    private_io next to them); a module inside a package (wxbot/features/maps/google.py) doesn't hide a package
    named `google`."""
    files = [os.path.join(ROOT, "monitor.py")]
    for top in ("wxbot", "panel", "ai", "scripts", "tests"):
        for dp, dns, fns in os.walk(os.path.join(ROOT, top)):
            dns[:] = [d for d in dns if d != "__pycache__"]
            files += [os.path.join(dp, f) for f in fns if f.endswith(".py")]
    on_path = {ROOT, *(os.path.join(ROOT, d) for d in ("tests", "scripts", "wxbot/transport/local/setup"))}
    ours = {os.path.basename(p)[:-3] for p in files if os.path.dirname(p) in on_path}
    out: dict[str, set[str]] = {}
    for path in files:
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                names = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                names = [n.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top in sys.stdlib_module_names or top in FIRST_PARTY or top in NOT_FROM_PYPI or top in ours:
                    continue
                dist = IMPORT_TO_DIST.get(top, top).lower().replace("_", "-")
                out.setdefault(dist, set()).add(os.path.relpath(path, ROOT))
    return out


class TestPackaging(unittest.TestCase):
    def test_pyproject_uv_lock_and_wxbot_agree_on_the_version(self):
        with open(os.path.join(ROOT, "uv.lock"), "rb") as f:
            lock = next(p["version"] for p in tomllib.load(f)["package"] if p["name"] == _project()["name"])
        self.assertEqual((_project()["version"], lock), (wxbot.__version__, wxbot.__version__),
                         "set the version in wxbot/__init__.py and pyproject.toml, then run `uv lock`")

    def test_what_the_code_imports_is_what_pyproject_declares(self):
        declared = {_dist(r) for r in _project()["dependencies"]}
        used = _third_party_imports()
        self.assertEqual({d: sorted(f) for d, f in used.items() if d not in declared}, {},
                         "imported but not in pyproject.toml: add it, then `uv lock`")
        self.assertEqual(sorted(declared - set(used)), [], "declared but never imported: remove it, then `uv lock`")

    def test_entry_points_run_in_the_project_environment(self):
        """No `# /// script` block, no `--script` shebang: either would make uv run the file in a throwaway
        environment of its own instead of the locked .venv."""
        for rel in ("monitor.py", "panel/server.py", "tests/run.py", "scripts/convert_config_tables.py",
                    "scripts/verify_linux_phase0.py",
                    "wxbot/transport/local/setup/derive_image_key.py"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                src = f.read()
            self.assertNotIn("# /// script", src, rel)
            self.assertNotIn("--script", src.split("\n", 1)[0], rel)

    def test_dockerfile_and_setup_agree_on_agent_wechat_version(self):
        with open(os.path.join(ROOT, "scripts", "setup.sh"), encoding="utf-8") as f:
            setup_src = f.read()
        with open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as f:
            docker_src = f.read()
        m_setup = re.search(r"^AGENT_WECHAT_VERSION=([0-9]+\.[0-9]+\.[0-9]+)\b", setup_src, re.M)
        m_docker = re.search(r"^ARG\s+AGENT_WECHAT_VERSION=([0-9]+\.[0-9]+\.[0-9]+)\b", docker_src, re.M)
        self.assertIsNotNone(m_setup, "AGENT_WECHAT_VERSION not found in scripts/setup.sh")
        self.assertIsNotNone(m_docker, "ARG AGENT_WECHAT_VERSION not found in Dockerfile")
        self.assertEqual(
            m_docker.group(1),
            m_setup.group(1),
            "keep Dockerfile ARG AGENT_WECHAT_VERSION in sync with scripts/setup.sh",
        )


if __name__ == "__main__":
    unittest.main()
