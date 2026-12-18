"""The layers of wxbot (docs/architecture-refactor.md): a module imports only from its own layer or below, and
imports at the top of the file, never inside a function. Today's exceptions are listed in ALLOWED, each with
the step of the plan that removes it; the list only shrinks: a new exception fails here, and so does an entry
that no longer happens (delete it)."""
import ast
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ai (model calls, keys, usage) · L0 core · L1 infra · L2 media · L3 readers · L4 features · L5 app · L6 panel.
# A package's entry covers the modules in it, but "wxbot" is only wxbot/__init__.py: a module straight under
# wxbot/ has no layer and fails test_every_module_has_a_layer.
LAYERS = {
    "ai": -1, "wxbot": 0, "wxbot.core": 0, "wxbot.infra": 1, "wxbot.media": 2, "wxbot.readers": 3, "wxbot.features": 4,
    "wxbot.app": 5,
    "wxbot.transport": 2.5,  # beside the stack: uses L0–L2, used from L3 up
    "panel": 6,
}

# "importer -> imported (lazy|up)": lazy = inside a function, up = to a higher layer. Remove an entry when the
# step that ends it lands.
ALLOWED = {
    # app assembly: main loads the transport and the bot's parts only for the command it runs
    "wxbot.app.main -> wxbot.readers.bili (lazy)", "wxbot.app.main -> wxbot.core.config (lazy)",
    "wxbot.app.main -> wxbot.core.store (lazy)", "wxbot.app.main -> wxbot.features.files (lazy)",
    "wxbot.app.main -> wxbot.app.housekeeping (lazy)", "wxbot.app.main -> wxbot.infra.reply_steps (lazy)",
    "wxbot.app.main -> wxbot.features.memory (lazy)", "wxbot.app.main -> wxbot.app.pipeline (lazy)",
    "wxbot.app.main -> wxbot.app.scheduler (lazy)", "wxbot.app.main -> wxbot.transport (lazy)",
    "wxbot.app.main -> wxbot.transport.agent_wechat (lazy)",
    # the transport is picked at run time: only the local one loads frida
    "wxbot.transport -> wxbot.transport.agent_wechat.cli (lazy)",
    "wxbot.transport -> wxbot.transport.agent_wechat.client (lazy)",
    "wxbot.transport -> wxbot.transport.agent_wechat.transport (lazy)",
    "wxbot.transport -> wxbot.transport.local.source (lazy)",
    "wxbot.transport -> wxbot.transport.local.transport (lazy)",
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
        covers = mod == prefix or (prefix != "wxbot" and mod.startswith(prefix + "."))
        if covers and (best is None or len(prefix) > len(best[0])):
            best = (prefix, lay)
    return best[1] if best else None


def _edges():
    """(importer, imported module, lazy) for every import of a wxbot, panel or ai module by wxbot, panel or ai."""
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
                if t in mods and t != mod:
                    yield mod, t, id(n) not in top


class TestLayers(unittest.TestCase):
    def test_every_module_has_a_layer(self):
        missing = sorted(m for m in _modules() if layer(m) is None)
        self.assertEqual(missing, [], "add these to LAYERS")

    def test_imports_go_down_and_at_the_top(self):
        found, bad = set(), []
        for src, dst, lazy in _edges():
            if src.startswith("ai") and not dst.startswith("ai"):
                bad.append(f"{src} -> {dst}: ai/ is the bottom layer and imports only itself")
                continue
            if dst.startswith("wxbot.transport.local") and not src.startswith(("wxbot.transport.local",)) \
                    and src != "wxbot.transport":
                bad.append(f"{src} -> {dst}: only the transport's dispatcher loads the local transport (frida), "
                           "at run time")
                continue
            if lazy:
                found.add(f"{src} -> {dst} (lazy)")
            ls, ld = layer(src), layer(dst)
            if ld is not None and ls is not None and ld > ls:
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

    def test_no_import_cycles_anywhere(self):
        """The whole module import graph (including same-layer modules) must be a DAG."""
        mods = _modules()
        graph: dict[str, set[str]] = {m: set() for m in mods}
        for src, dst, _ in _edges():
            graph[src].add(dst)

        index = 0
        stack: list[str] = []
        on_stack: set[str] = set()
        indices: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        cycles: list[list[str]] = []

        def strongconnect(v: str):
            nonlocal index
            indices[v] = lowlink[v] = index
            index += 1
            stack.append(v)
            on_stack.add(v)
            for w in sorted(graph[v]):
                if w not in indices:
                    strongconnect(w)
                    lowlink[v] = min(lowlink[v], lowlink[w])
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            if lowlink[v] == indices[v]:
                scc = []
                while True:
                    w = stack.pop()
                    on_stack.remove(w)
                    scc.append(w)
                    if w == v:
                        break
                if len(scc) >= 2:
                    cycles.append(sorted(scc))

        for v in sorted(mods):
            if v not in indices:
                strongconnect(v)
        self.assertEqual(cycles, [], "import cycles found; break them so the module graph stays a DAG")


if __name__ == "__main__":
    unittest.main()
