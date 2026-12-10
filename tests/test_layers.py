"""The layers of wxbot (docs/architecture-refactor.md): a module imports only from its own layer or below, and
imports at the top of the file, never inside a function. Today's exceptions are listed in ALLOWED, each with
the step of the plan that removes it; the list only shrinks: a new exception fails here, and so does an entry
that no longer happens (delete it)."""
import ast
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# L0 core · L1 infra · L2 media · L3 readers · L4 features · L5 app · L6 panel. Modules not yet moved into
# their package are placed by where they are going.
LAYERS = {
    "wxbot": 0, "wxbot.core": 0, "wxbot.infra": 1,
    "wxbot.channels": 2, "wxbot.images": 2, "wxbot.docs": 2, "wxbot.stt": 2,
    "wxbot.sites": 3, "wxbot.bili": 3, "wxbot.zhihu": 3, "wxbot.weibo": 3, "wxbot.xhs": 3, "wxbot.douban": 3,
    "wxbot.douyin": 3, "wxbot.toutiao": 3, "wxbot.tencent_news": 3,
    "wxbot.links": 4, "wxbot.files": 4, "wxbot.emoji": 4, "wxbot.memory": 4, "wxbot.skills": 4,
    "wxbot.maps": 4, "wxbot.plugins": 4, "wxbot.sources": 4,
    "wxbot.main": 5, "wxbot.pipeline": 5, "wxbot.scheduler": 5, "wxbot.understand": 5, "wxbot.prompts": 5,
    "wxbot.housekeeping": 5, "wxbot.bootstrap": 5,
    "wxbot.transport": 2.5,  # beside the stack: uses L0–L2, used from L3 up
    "panel": 6,
}

# "importer -> imported (lazy|up)": lazy = inside a function, up = to a higher layer. Remove an entry when the
# step that ends it lands.
ALLOWED = {
    # app assembly: main loads the transport and the bot's parts only for the command it runs
    "wxbot.main -> wxbot.bili (lazy)", "wxbot.main -> wxbot.core.config (lazy)",
    "wxbot.main -> wxbot.core.store (lazy)", "wxbot.main -> wxbot.files (lazy)",
    "wxbot.main -> wxbot.housekeeping (lazy)", "wxbot.main -> wxbot.infra.reply_steps (lazy)",
    "wxbot.main -> wxbot.memory (lazy)", "wxbot.main -> wxbot.pipeline (lazy)",
    "wxbot.main -> wxbot.scheduler (lazy)", "wxbot.main -> wxbot.transport (lazy)",
    "wxbot.main -> wxbot.transport.agent_wechat (lazy)",
    "wxbot.bootstrap -> wxbot.sources (lazy)", "wxbot.bootstrap -> wxbot.infra.net (lazy)",
    # the transport is picked at run time: only the local one loads frida
    "wxbot.transport -> wxbot.transport.agent_wechat.cli (lazy)",
    "wxbot.transport -> wxbot.transport.agent_wechat.client (lazy)",
    "wxbot.transport -> wxbot.transport.agent_wechat.transport (lazy)",
    "wxbot.transport -> wxbot.transport.local.source (lazy)",
    "wxbot.transport -> wxbot.transport.local.transport (lazy)",
    # step 2 (media/): the sticker store moves to media/stickers, the video settings to media/video
    "wxbot.transport.local.emoticon -> wxbot.emoji (up)",
    "wxbot.transport.local.source -> wxbot.emoji (up)", "wxbot.transport.local.source -> wxbot.sources (up)",
    "wxbot.transport.local.transport -> wxbot.emoji (lazy)", "wxbot.transport.local.transport -> wxbot.emoji (up)",
    "wxbot.transport.agent_wechat.media -> wxbot.emoji (lazy)", "wxbot.transport.agent_wechat.media -> wxbot.emoji (up)",
    "wxbot.transport.agent_wechat.send -> wxbot.emoji (lazy)", "wxbot.transport.agent_wechat.send -> wxbot.emoji (up)",
    "wxbot.transport.agent_wechat.stickers -> wxbot.emoji (up)",
    # step 3 (readers/): the generic article reader (links.extract / _body) moves down to readers/web
    "wxbot.douban -> wxbot.links (lazy)", "wxbot.douban -> wxbot.links (up)",
    "wxbot.toutiao -> wxbot.links (lazy)", "wxbot.toutiao -> wxbot.links (up)",
    "wxbot.weibo -> wxbot.links (lazy)", "wxbot.weibo -> wxbot.links (up)",
    "wxbot.zhihu -> wxbot.links (lazy)", "wxbot.zhihu -> wxbot.links (up)",
    # step 4 (schema): config stops importing what it validates; the transport takes its settings as data
    "wxbot.core.config -> wxbot.plugins (lazy)", "wxbot.core.config -> wxbot.plugins (up)",
    "wxbot.core.config -> wxbot.emoji (lazy)", "wxbot.core.config -> wxbot.emoji (up)",
    "wxbot.core.config -> wxbot.transport.base (lazy)", "wxbot.core.config -> wxbot.transport.base (up)",
    "wxbot.transport.agent_wechat.cli -> wxbot.core.config (lazy)",
    "wxbot.transport.agent_wechat.stickers -> wxbot.core.config (lazy)",
    "wxbot.transport.agent_wechat.media -> wxbot.channels (lazy)",
    # step 5 (slices): a reader asks the settings registry whether it is on, not the 系统插件 table
    "wxbot.bili -> wxbot.sources (lazy)", "wxbot.bili -> wxbot.sources (up)",
    "wxbot.sources -> wxbot.maps (lazy)",
}


def _modules():
    out = {}
    for top in ("wxbot", "panel", "ai"):
        for dp, dns, fns in os.walk(os.path.join(ROOT, top)):
            dns[:] = [d for d in dns if d != "__pycache__"]
            for f in fns:
                if f.endswith(".py"):
                    rel = os.path.relpath(os.path.join(dp, f), ROOT)
                    m = rel[:-3].replace(os.sep, ".")
                    out[m[: -len(".__init__")] if m.endswith(".__init__") else m] = rel
    return out


def layer(mod: str):
    best = None
    for prefix, lay in LAYERS.items():
        if (mod == prefix or mod.startswith(prefix + ".")) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, lay)
    return best[1] if best else None


def _edges():
    """(importer, imported module, lazy) for every import of a wxbot module by wxbot, panel or ai."""
    mods = _modules()
    for mod, rel in mods.items():
        pkg = mod if rel.endswith("__init__.py") else mod.rsplit(".", 1)[0]
        tree = ast.parse(open(os.path.join(ROOT, rel), encoding="utf-8").read())
        top = {id(n) for n in tree.body}
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                if n.level:
                    parts = pkg.split(".")
                    base = ".".join(parts[: len(parts) - (n.level - 1)] + ([n.module] if n.module else []))
                else:
                    base = n.module or ""
                targets = {f"{base}.{a.name}" if f"{base}.{a.name}" in mods else base for a in n.names}
            elif isinstance(n, ast.Import):
                targets = {a.name for a in n.names}
            else:
                continue
            for t in targets:
                if t.startswith("wxbot") and t in mods and t != mod:
                    yield mod, t, id(n) not in top


class TestLayers(unittest.TestCase):
    def test_every_module_has_a_layer(self):
        missing = sorted(m for m in _modules() if m.startswith(("wxbot", "panel")) and layer(m) is None)
        self.assertEqual(missing, [], "add these to LAYERS")

    def test_imports_go_down_and_at_the_top(self):
        found, bad = set(), []
        for src, dst, lazy in _edges():
            if src.startswith("ai"):
                bad.append(f"{src} -> {dst}: ai/ is the bottom layer and never imports wxbot")
                continue
            if src.startswith("panel") and dst.startswith("wxbot.transport.local"):
                bad.append(f"{src} -> {dst}: the panel runs without the local transport's sender")
                continue
            if lazy:
                found.add(f"{src} -> {dst} (lazy)")
            ls, ld = layer(src), layer(dst)
            if ld is not None and ls is not None and ld > ls and not (ld == 2.5 and ls >= 3):
                found.add(f"{src} -> {dst} (up)")
        if src_wx := [e for e in found if " -> panel" in e]:
            bad += src_wx
        self.assertEqual(bad, [])
        new, gone = sorted(found - ALLOWED), sorted(ALLOWED - found)
        self.assertEqual(new, [], "imports that break the layers (import at the top, from your layer or below)")
        self.assertEqual(gone, [], "fixed: delete these from ALLOWED")

    def test_wxbot_never_imports_panel(self):
        mods = _modules()
        for mod, rel in mods.items():
            if mod.startswith("wxbot"):
                src = open(os.path.join(ROOT, rel), encoding="utf-8").read()
                self.assertNotRegex(src, r"(?m)^\s*(from|import) panel\b", mod)


if __name__ == "__main__":
    unittest.main()
