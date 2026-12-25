"""The model roles in /agent 模型与密钥: what each role uses and inherits, and testing a role (or a chat's
override) with a request shaped like the bot's own."""
import base64
import copy
import json
import os
import time

import ai
from ai import decisions as ai_decisions
from ai import keys as ai_keys
from ai import registry as ai_registry
from ai import usage
from panel.api import shared, sources
from wxbot.core import schema
from wxbot.core.config import (chat_emoji_cfg, chat_group_cfg, chat_llm_cfg, chat_memory_enabled, chat_models_cfg,
                               chat_proactive_enabled)
from wxbot.core.paths import DATA
from wxbot.features import attachables, chat_plugin_cfg, records
from wxbot.media import stt, videos

# 系统设定 → 模型: the roles by what they serve (ai.ROLES order within each)
ROLE_GROUPS = (("聊天", "回复、群聊判断、总结、记忆与主动消息", ("reply", "judge", "decide", "summary", "memory", "proactive")),
               ("内容理解", "表情包、分享链接、文件与视频", ("vision", "link_summary", "video")),
               ("语音", "开启的聊天里的语音转写", ("stt",)))


ROLE_PARAMS = ("effort", "thinking")  # the params the panel edits per role; each can be reset to what it inherits


def role_view(cfg: dict, rid: str, own: dict | None = None, base: dict | None = None) -> dict:
    """One role as the panel shows it: its metadata, resolved model, effective params and key status.
    `inherited`: each ROLE_PARAMS value the role would have once its own setting (`own`, the [models.<rid>] table
    being edited) is reset, falling back to `base` (what is under it: config.toml's, or the global role for a chat)."""
    r = ai.ROLES.get(rid) or ai_registry.Role(rid, "", "generate", {})
    row = {"id": rid, "label": r.label, "description": r.description, "needs": r.needs, "follows": r.follows, "defaults": r.default,
           "params": {}, "inherited": {}, "test_what": TEST_WHAT[test_kind(rid)]}
    try:
        m = ai.resolve(cfg, rid)
        supported = ai_registry.supports(m, r.needs)
        err = "" if supported else f"「{r.label}」要用{ai_registry.NEEDS_LABEL[r.needs]}，{m.brand} 没有"
        row.update(model=m.label, use=f"{m.provider}/{m.name}", provider=m.provider, provider_label=m.brand, key=m.key,
                   key_set=bool(ai_keys.get(m.key)), supported=supported,
                   emulated=r.needs.startswith("decisions:")
                   and ai_registry.decisions_mode({**m.options, "api": m.api}, r.needs.partition(":")[2]) == "chat",
                   thinking=bool(m.options.get("thinking")), params=dict(m.params), error=err,
                   effort_dropped=ai_registry.effort_dropped(m))
    except ValueError as e:
        row.update(error=str(e), key_set=False, supported=False, thinking=False)
    own = own if isinstance(own, dict) else {}
    base = base if isinstance(base, dict) else {}
    for k in ROLE_PARAMS:
        if k not in own:
            if k in row["params"]:
                row["inherited"][k] = row["params"][k]
            continue
        after = copy.deepcopy(cfg)
        entry = (after.get("models") or {}).get(rid)
        if isinstance(entry, dict):
            if k in base:
                entry[k] = copy.deepcopy(base[k])
            else:
                entry.pop(k, None)
        try:
            p = ai.resolve(after, rid).params
        except ValueError:
            continue
        if k in p:
            row["inherited"][k] = p[k]
    return row


def with_test(row: dict, t) -> dict:
    """`row` with its last test_model answer, if that tested the model it uses now (another one's says nothing)."""
    if isinstance(t, dict) and t.get("use") == row.get("use"):
        row["test"] = t
    return row


def _follows(models: dict, rid: str) -> list[str]:
    """The roles `rid` takes its model from (`use = "<role>"`, through each), as ai.registry.resolve walks them."""
    seen, use = [], rid
    while "/" not in use and use not in seen:
        seen.append(use)
        try:
            use = str(ai_registry._entry(models, use).get("use") or "").strip()
        except ValueError:
            break
    return seen[1:]


def plugin_models(cfg: dict) -> set[tuple[str, str]]:
    """(plugin's name, "provider/model" or the role it follows) of each model setting (kind "model" in its param_meta or
    its Configurable's labels) of the plugins some chat has on; `cfg` as roles_in_use takes it."""
    out = set()
    try:
        table = {f"#{i}": p for i, p in enumerate((cfg.get("chat_profiles") or {}).values()) if isinstance(p, dict)}
        for a in attachables().values():
            c = schema.configurable(a.id)
            if c and not c.enabled(cfg):
                continue
            keys = {k: m for k, m in {**(c.labels if c else {}), **a.param_meta}.items() if m.get("kind") == "model"}
            base = {**schema.defaults(c.section), **c.table(cfg)} if c and keys else {}
            for chat in table if keys else ():
                if (p := {**base, **chat_plugin_cfg(cfg, chat, a.id, resolved=table)})["enabled"]:
                    out.update((a.name, str(p.get(k) or "").strip() or m["follows"]) for k, m in keys.items())
    except (AttributeError, KeyError, TypeError, ValueError):  # a hand-edited config.local.toml of the wrong shape
        return set()
    return out


def roles_in_use(cfg: dict) -> set[str] | None:
    """The roles the bot calls with `cfg` (config.toml with config.local.toml over it, [chat_profiles] included),
    asked of the same helpers the bot uses, any chat counting; plus the roles those follow (`use = "<role>"`).
    A role of the user's own (not in ai.ROLES) always counts. None: the config can't be read that far (all count)."""
    try:
        table = {f"#{i}": p for i, p in enumerate((cfg.get("chat_profiles") or {}).values()) if isinstance(p, dict)}
        every = ["", *table]  # "": the global settings, as a chat without a profile has them
        groups = [chat_group_cfg(cfg, c, resolved=table) for c in every]
        judged = lambda api: any(g.get("auto") and g.get("judge_api", "decisions") == api for g in groups)  # noqa: E731
        s = stt.settings(cfg)
        runs = {
            "reply": True,
            "summary": True,  # 总结 on demand, in any 开启 group
            "judge": judged("responses"),
            "decide": judged("decisions"),
            "memory": any(chat_memory_enabled(cfg, c, resolved=table) for c in table),
            "proactive": any(chat_proactive_enabled(cfg, c, resolved=table) for c in table),
            "vision": any(chat_emoji_cfg(cfg, c, resolved=table)["enabled"] for c in every),
            "link_summary": (sources.get("web").enabled(cfg) or sources.get("files").enabled(cfg)  # [links] or [files]
                             or records.reads_images(cfg)),  # or the pictures of forwarded records
            "video": sources.get("video").enabled(cfg),  # [video] enabled: every video summary
            "stt": "openai" in (s["provider"], s["fallback"]),  # 直接转写, or the HTTP service's fallback
        }
        used = {r for r in dict.fromkeys([*ai.ROLES, *(cfg.get("models") or {})]) if runs.get(r, True)}
        used.update(use for _, use in plugin_models(cfg) if "/" not in use)
        for c in every:  # a chat's own [models] may follow other roles
            models = chat_models_cfg(cfg, c, resolved=table).get("models") or {}
            for r in list(used):
                used.update(_follows(models, r))
        return used
    except (AttributeError, KeyError, TypeError, ValueError):  # a hand-edited config.local.toml of the wrong shape
        return None


def models_view(cfg: dict, local: dict | None = None, defaults: dict | None = None,
                in_use: set[str] | None = None, tests: dict | None = None, plugins=()) -> dict:
    """系统设定 → 模型: each role ([models], ai.ROLES) with the model it resolves to and whether its provider's key
    is set, in ROLE_GROUPS; each provider with what it can serve, its key status (never the value) and endpoint,
    the ones in use first. `local` / `defaults`: config.local.toml / config.toml, for what a reset goes back to.
    `in_use`: roles_in_use() (None: all); the others are marked in_use False and serve no provider's used_by.
    `plugins`: plugin_models(), whose own models use a provider too."""
    roles, used = {}, {}
    own_models = (local or {}).get("models") or {}
    def_models = (defaults or {}).get("models") or {}
    for rid in dict.fromkeys([*ai.ROLES, *(cfg.get("models") or {})]):
        row = role_view(cfg, rid, own_models.get(rid), def_models.get(rid))
        row["in_use"] = in_use is None or rid in in_use
        with_test(row, (tests or {}).get(rid))
        if row.get("provider") and row["in_use"]:
            used.setdefault(row["provider"], []).append(row["label"])
        roles[rid] = row
    for name, use in sorted(plugins):
        if "/" in use:
            used.setdefault(use.partition("/")[0], []).append(name)
    groups = [{"title": t, "description": d, "roles": [roles.pop(r) for r in ids if r in roles]}
              for t, d, ids in ROLE_GROUPS]
    if roles:
        groups.append({"title": "其他", "description": "config.local.toml 里自己加的用途", "roles": list(roles.values())})
    provs, own = [], ((local or {}).get("providers") or {})
    needs = sorted({r.needs for r in ai.ROLES.values()})
    rank = {pid: i for i, pid in enumerate(ai_registry.PROVIDERS)}  # built-ins in PROVIDERS order, own ones after
    for pid, p in sorted(ai.providers(cfg).items(), key=lambda kv: (kv[0] not in used, rank.get(kv[0], len(rank)), kv[0])):
        row = {"id": pid, "label": p.get("label") or pid, "api": p.get("api", ""), "help": p.get("help", ""),
               "can": [n for n in needs if ai_registry.can(p, n)],
               "native": [n for n in needs if not n.startswith("decisions:") or ai_registry.decisions_mode(p, n[10:]) == "native"],
               "suggest": p.get("suggest") or {}, "thinking": bool(p.get("thinking")),
               "base_url": p["base_url"], "base_url_default": ai_registry.PROVIDERS.get(pid, {}).get("base_url"),
               "base_url_local": "base_url" in (own.get(pid) or {}),
               "used_by": used.get(pid, []), **sources.secret_status({"key": p["key"]})}
        if p.get("decisions"):  # its Decisions API: decisions_url, else next to base_url (ai.decisions.default_url)
            derived = ai_decisions.default_url(p["decisions"], p["base_url"])
            row.update(decisions_url=str(p.get("decisions_url") or "").rstrip("/") or derived,
                       decisions_url_default=derived, decisions_url_local="decisions_url" in (own.get(pid) or {}))
        provs.append(row)
    return {"groups": groups, "roles": [r for g in groups for r in g["roles"]], "providers": provs}


MODEL_TESTS_KEY = "model_tests"  # bot.db state: {role, or "<chat>|<role>": the last test_model answer}


# a spoken clip, a video with it as sound, an image
SAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")


SAMPLE_SPEECH = "大家好，今天天气不错，我们下午去公园散步吧。"


TEST_DECISION = {"greeting": {"type": "predicate", "instructions": "这条消息是在跟大家打招呼吗？"},
                 "kind": {"type": "choice", "instructions": "这条消息主要是什么？",
                          "choices": {"invite": "约大家做点什么", "question": "提问", "other": "别的"}}}


TEST_TOOL = {"type": "function", "name": "get_time", "description": "查询现在的时间",
             "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
             "strict": True}


TEST_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["answer"],
               "properties": {"answer": {"type": "integer"}}}


# what a role's test exercises: the API the role itself uses (Role.needs), and for a chat model what the bot asks
# of it in that role: tools (回复 calls read_link, the weather …), images (表情包), a JSON schema (判断, 记忆)
ROLE_TESTS = {"reply": "tools", "vision": "image", "judge": "schema", "memory": "schema"}


TEST_WHAT = {"text": "问一句简单的话（对话接口）", "tools": "让它调用一个工具再回答（回复要用工具和联网）",
             "image": "看一张样例图片（表情包识别要看图）", "schema": "按 JSON 格式回答（判断和记忆提取要结构化输出）",
             "video": "总结一段 5 秒的样例视频，走和真实视频一样的上传方式（视频接口）",
             "decisions:text": "对一条样例消息打分：一个是非题、一个选择题（Decisions API 或模拟打分）",
             "decisions:audio": "对一段样例语音打分（听音频的 Decisions API）",
             "transcribe": "转写一段 5 秒的样例语音（语音转写接口）"}


def test_kind(role: str) -> str:
    """What test_model runs for `role`: its API (video, decisions, transcription), else what it asks of a chat model."""
    needs = (ai.ROLES.get(role) or ai_registry.Role(role, "", "generate", {})).needs
    return ROLE_TESTS.get(role, "text") if needs == "generate" else needs


def test_key(role: str, chat: str = "") -> str:
    return f"{chat}|{role}" if chat else role


def test_model(role: str, chat: str = "", cfg: dict | None = None, db_path: str | None = None) -> dict:
    """One real call of `role` with the model it uses now (globally, or in `chat`) on a built-in sample (试一下 on a
    model page), through the API the role needs (test_kind): the video through the bot's own video path
    (videos.summarize_video: inline or upload, as a real one goes), the Decisions questions above (native or
    模拟打分), the sample clip transcribed; a chat model calls a tool, reads an image or answers in a JSON schema.
    {ok, use, label, kind, mode, seconds, text, error, at}; kept per role (and chat) in bot.db, so the page shows
    whether the model set now has worked."""
    cfg, st, profiles, _, _ = shared.request_context(cfg, db_path)
    rcfg = chat_llm_cfg(cfg, chat, resolved=profiles) if chat else cfg
    kind = test_kind(role)
    m = ai.resolve(rcfg, role)
    out = {"use": f"{m.provider}/{m.name}", "label": m.label, "kind": kind, "mode": "", "text": "", "error": ""}
    t0 = time.monotonic()
    user = lambda *parts: [{"role": "user", "content": list(parts)}]  # noqa: E731
    try:
        with usage.scope(kind="builtin", feature="model_test", action=role, chat=chat or None):
            if kind.startswith("decisions:"):
                if ai_registry.decisions_mode({**m.options, "api": m.api}, kind[10:]) == "chat":
                    out["mode"] = "模拟打分"
                if kind == "decisions:audio":
                    with open(os.path.join(SAMPLES, "voice.wav"), "rb") as f:
                        content = [{"type": "input_audio", "data": base64.b64encode(f.read()).decode(), "format": "wav"}]
                    qs = {"greeting": {"type": "predicate", "instructions": "说话人是在跟大家打招呼吗？"}}
                else:
                    content, qs = [{"type": "input_text", "text": SAMPLE_SPEECH}], TEST_DECISION
                a = ai.decide(rcfg, role, "下面是一条微信群消息。", content, qs, timeout=30)
                out["text"] = f"打招呼的概率 {a['greeting']['p']:.2f}" + (
                    f"；类型 {a['kind']['choice']}" + (f"（{a['kind']['confidence']:.2f}）" if a["kind"].get("confidence") is not None else "")
                    if "kind" in a else "")
            elif kind == "transcribe":
                with open(os.path.join(SAMPLES, "voice.wav"), "rb") as f:
                    out["text"] = ai.transcribe(rcfg, role, f.read(), stt.settings(cfg)["prompt"], ["zh"], timeout=60).strip()
                if not out["text"]:
                    raise RuntimeError("转写结果是空的")
            elif kind == "video":
                tmp = os.path.join(DATA, "media", f"model_test_{os.getpid()}.mp4")
                os.makedirs(os.path.dirname(tmp), exist_ok=True)
                with open(os.path.join(SAMPLES, "video.mp4"), "rb") as src, open(tmp, "wb") as dst:
                    dst.write(src.read())
                try:
                    out["text"] = videos.summarize_video(tmp, "用一两句话说这个视频的画面和里面说的话。",
                                                         {**cfg, "models": rcfg.get("models") or cfg.get("models")}, duration=5)
                finally:
                    os.remove(tmp)
                if not out["text"]:
                    raise RuntimeError("没有总结出内容")
            elif kind == "tools":
                calls = []

                def get_time():
                    calls.append(1)
                    return {"time": "15:30"}
                res = ai.generate(rcfg, role, "", user({"type": "input_text", "text": "现在几点？先调用 get_time 查一下再用一句话回答。"}),
                                  tools=[TEST_TOOL], handlers={"get_time": get_time}, timeout=60)
                if not calls:
                    raise RuntimeError(f"没有调用工具（回答：{res.text.strip()[:80]}）")
                out["text"] = f"调用了 get_time → {res.text.strip()}"
            elif kind == "image":
                with open(os.path.join(SAMPLES, "image.png"), "rb") as f:
                    img = "data:image/png;base64," + base64.b64encode(f.read()).decode()
                out["text"] = ai.generate(rcfg, role, "", user({"type": "input_image", "image_url": img},
                                                               {"type": "input_text", "text": "用一句话说这张图里有什么。"}),
                                          timeout=60).text.strip()
            elif kind == "schema":
                raw = ai.generate(rcfg, role, "", user({"type": "input_text", "text": "1 加 1 等于几？"}),
                                  schema=TEST_SCHEMA, schema_name="answer", timeout=60).text
                try:
                    answer = json.loads(raw)["answer"]
                except (ValueError, KeyError, TypeError):
                    raise RuntimeError(f"没按 JSON 格式回答：{' '.join(raw.split())[:120]}") from None
                out["text"] = f"按 JSON 格式回答：{json.dumps({'answer': answer})}"
            else:
                out["text"] = ai.generate(rcfg, role, "", user({"type": "input_text", "text": "用一句话回答：1 加 1 等于几？"}),
                                          timeout=60).text.strip()
            if not out["text"]:
                raise RuntimeError("回答是空的")
        out["ok"] = True
    except Exception as e:
        out.update(ok=False, error=" ".join(f"{e}".split())[:400] or type(e).__name__)
    out.update(seconds=round(time.monotonic() - t0, 1), at=time.time())
    st.set_state(MODEL_TESTS_KEY, {**(st.get_state(MODEL_TESTS_KEY, {}) or {}), test_key(role, chat): out})
    return out


# ---- routes (panel/server.py): GET handlers take the query, POST handlers the JSON body
GET = {}
POST = {
    "/api/agent/model/test": lambda r: test_model(r.get("role", ""), r.get("chat", "")),
}
