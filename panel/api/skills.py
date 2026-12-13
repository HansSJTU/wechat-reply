"""Skills in /agent (wxbot/features/skills.py): reading, writing, importing and deleting them, and
trying one on a sentence."""
import base64
import copy
import time

from ai import usage
from panel import toml_edit
from panel.api import config as config_api
from panel.api import shared
from wxbot.app import prompts
from wxbot.core.config import CONFIG_LOCK, chat_llm_cfg, chat_profile, chat_timezone, is_group_chat, write_local_config
from wxbot.core.paths import ROOT
from wxbot.features import skills


def get_skill(name: str) -> dict:
    """One skill for its page in 系统设定 → 提醒与插件: its text and files. Under `skill`: its own `error` (what makes
    it unusable) is no failed request."""
    return {"skill": skills.detail(skills.get(name))}


def get_skill_file(name: str, path: str) -> dict:
    return {"text": skills.read_text(skills.get(name), path)}


def _detach_everywhere(pid: str, root: str) -> float | None:
    """Take plugin `pid` off every chat in config.local.toml: the new file's mtime, None when no chat had it."""
    with CONFIG_LOCK:
        base_p, raw, old_local, _ = toml_edit.read_local_and_base(root)
        new_local = copy.deepcopy(old_local)
        had = [p for p in (new_local.get("chat_profiles") or {}).values() if pid in (p.get("plugins") or {})]
        for prof in had:
            del prof["plugins"][pid]
            if not prof["plugins"]:
                del prof["plugins"]
        return write_local_config(toml_edit.patch_toml_text(raw, new_local), base_path=base_p) if had else None


def mutate_skill(body: dict, root: str = ROOT, db_path: str | None = None) -> dict:
    """Create / save / import / delete a skill, or write / delete one of its files (data/skills)."""
    action, name = body.get("action"), body.get("name") or ""
    fields = [body.get(k) or "" for k in ("title", "description", "body")]
    out: dict = {"ok": True}
    sk = None
    if action == "create":
        sk = skills.create(name, *fields)
    elif action == "save":
        sk = skills.save(name, *fields)
    elif action == "import":  # a zip (base64), or a folder's / a pasted SKILL.md's files
        sk, out["skipped"] = (skills.import_zip(base64.b64decode(body["zip"])) if body.get("zip")
                              else skills.import_files(body.get("files") or {}))
    elif action == "install_example":
        sk = skills.install_example(name)
    elif action == "write_file":
        sk = skills.write_file(name, body.get("path") or "", body.get("text") or "")
    elif action == "delete_file":
        sk = skills.delete_file(name, body.get("path") or "")
    elif action == "delete":
        mtime = _detach_everywhere(skills.PREFIX + name, root)
        skills.remove(name)
        if mtime is not None:
            out.update(shared.wait_for_bot_sync(shared.get_store(db_path), mtime))
    else:
        raise ValueError(f"不支持的技能操作：{action!r}")
    if sk is not None:
        out["skill"] = skills.detail(sk)
    out["config"] = config_api.config_view(root=root, db_path=db_path)
    return out


def test_skill(body: dict, cfg: dict | None = None, db_path: str | None = None) -> dict:
    """One dry-run reply to `text` in `chat` with only this skill on (loaded as the chat has it set): which skill
    tools the model called and what it would answer. Never sends to WeChat."""
    chat, text = body["chat"], body["text"]
    cfg, st, profiles, _, _ = shared.request_context(cfg, db_path)
    sk = skills.get(body["name"])
    if sk.error:
        raise ValueError(sk.error)
    prof = copy.deepcopy(chat_profile(cfg, chat, resolved=profiles))
    own = (prof.get("plugins") or {}).get(sk.id)
    prof["plugins"] = {sk.id: {**own, "enabled": True} if isinstance(own, dict) else True}
    resolved = {**profiles, chat: prof}
    specs, handlers, guide = skills.tools(cfg, chat, resolved=resolved)
    calls = []

    def traced(tool, fn):
        def run(**kw):
            calls.append(call := {"tool": tool, "args": kw})
            try:
                res = fn(**kw)
            except Exception as e:  # ai.generate hands it to the model; the trace shows it too
                call["error"] = str(e)
                raise
            call["chars"] = len(res.get("instructions") or res.get("content") or "")
            return res
        return run

    t = time.monotonic()
    with usage.scope(kind="plugin", feature=sk.id, action="test", chat=chat):
        reply = prompts.reply(chat_llm_cfg(cfg, chat, resolved=resolved), [{"role": "user", "text": text, "time": time.time()}],
                              group=is_group_chat(chat), extra=guide, tools=specs,
                              tool_handlers={k: traced(k, f) for k, f in handlers.items()},
                              max_tool_rounds=skills.TOOL_ROUNDS, tz=chat_timezone(cfg, chat, resolved=resolved))
    return {"ok": True, "reply": reply, "calls": calls, "seconds": round(time.monotonic() - t, 1)}


# ---- routes (panel/server.py): GET handlers take the query, POST handlers the JSON body
GET = {
    "/api/agent/skill": lambda q: get_skill(q.get("name", "")),
    "/api/agent/skill/file": lambda q: get_skill_file(q.get("name", ""), q.get("path", "")),
}
POST = {
    "/api/agent/skill": mutate_skill,
    "/api/agent/skill/test": test_skill,
}
