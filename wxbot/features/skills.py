"""Skills: instructions and reference files the owner writes for the reply model, one folder each under
data/skills/<name>/ in the Agent Skills layout (SKILL.md with `name` and `description` up front, plus optional text
files). Each usable skill is a per-chat reply-tool plugin `skill-<name>` (SkillPlugin below) that a chat adds
in its 插件 page; it needs no 主动消息 and never changes whether the bot speaks, only how it answers.

The reply model sees only each attached skill's name and description; it opens one with use_skill and reads its
files with read_skill_file. A chat may set a skill to `load = "always"` instead: its text goes straight into the
instructions. Only text files are read and nothing in a skill is ever run, since anyone in a chat can steer the
model. Writes come from the /agent panel (create, save, import, files, delete).
"""
import datetime
import io
import json
import os
import posixpath
import re
import threading
import zipfile
from dataclasses import dataclass, field

from ..core import paths
from ..core.config import chat_profile
from ..infra import reply_steps, runtime
from . import Ability, ChatAttachable, chat_plugin_cfg, register_attachables, register_tools

PREFIX = "skill-"                      # plugin id = PREFIX + name
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_NAME = 64
MAX_DESCRIPTION = 1024                 # the description and an always-loaded body go into every reply's instructions
MAX_BODY_CHARS = 20000
MAX_READ_CHARS = 30000                 # what read_skill_file hands the model at once
TOOL_ROUNDS = 4                        # a reply's usual 3, and one to open a skill
TEXT_EXT = frozenset((".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml",
                      ".xml", ".html", ".htm", ".ini"))
OWN_KEYS = ("name", "title", "description")  # the front matter this module writes; other lines are kept as they are
SKILL_MD = "SKILL.md"
_KEY = re.compile(r"([A-Za-z_][\w-]*)\s*:(.*)$")


@dataclass
class Skill:
    name: str
    path: str
    title: str = ""
    description: str = ""
    body: str = ""
    extra: list[str] = field(default_factory=list)  # front matter lines of other keys (license, metadata…)
    error: str = ""                                  # set: not usable, so no plugin
    warning: str = ""

    @property
    def id(self) -> str:
        return PREFIX + self.name

    @property
    def label(self) -> str:
        return self.title or self.name


def root() -> str:
    return os.path.join(paths.DATA, "skills")


def examples_root() -> str:
    return os.path.join(paths.ROOT, "examples", "skills")


def check_name(name: str) -> str:
    if len(name) > MAX_NAME or not NAME.fullmatch(name):
        raise ValueError(f"名称只能用小写字母、数字和连字符（如 home-recipes），最多 {MAX_NAME} 个字符：{name!r}")
    return name


# ---- SKILL.md ----
def _unquote(v: str) -> str:
    if v[:1] == '"':
        try:
            return json.loads(v)
        except ValueError:
            return v.strip('"')
    if len(v) > 1 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    return v


def _join(parts: list[str]) -> str:
    """A front matter value from its first line and the indented lines under it (a `>` / `|` block, or a wrap)."""
    first, rest = parts[0], [p for p in parts[1:] if p]
    if first in (">", "|", ">-", "|-", ">+", "|+"):
        return (" " if first[0] == ">" else "\n").join(rest)
    return " ".join([_unquote(first), *rest]).strip()


def parse(text: str) -> tuple[dict, list[str], str]:
    """(name / title / description, the other front matter lines, body) of a SKILL.md: front matter is the block
    between the first two `---` lines."""
    lines = text.lstrip("﻿").splitlines()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if not lines or lines[0].strip() != "---" or end is None:
        raise ValueError("SKILL.md 要以两行 --- 围起来的头部（name、description）开始")
    own, extra, key = {}, [], None
    for line in lines[1:end]:
        m = _KEY.match(line)
        if m:
            key = m[1]
        if key in OWN_KEYS and not line.lstrip().startswith("#"):
            own.setdefault(key, []).append((m[2] if m else line).strip())
        else:
            extra.append(line)
    return {k: _join(v) for k, v in own.items()}, extra, "\n".join(lines[end + 1:]).strip("\n")


def render(name: str, title: str, description: str, body: str, extra=()) -> str:
    q = lambda v: json.dumps(v, ensure_ascii=False)  # noqa: E731  (a YAML double-quoted string)
    head = [f"name: {name}", *([f"title: {q(title)}"] if title else []), f"description: {q(description)}", *extra]
    return "---\n" + "\n".join(head) + "\n---\n\n" + body + "\n"


def _fields(title: str, description: str, body: str) -> tuple[str, str, str]:
    """The three edited fields, tidied; ValueError when one makes the skill unusable."""
    title, description, body = " ".join(title.split()), " ".join(description.split()), body.strip("\n")
    if not description:
        raise ValueError("“什么时候用”（description）不能为空：模型靠它决定要不要打开这个技能")
    if len(description) > MAX_DESCRIPTION:
        raise ValueError(f"“什么时候用”最多 {MAX_DESCRIPTION} 个字，现在 {len(description)} 个")
    if not body.strip():
        raise ValueError("正文不能为空")
    if len(body) > MAX_BODY_CHARS:
        raise ValueError(f"正文最多 {MAX_BODY_CHARS} 个字，现在 {len(body)} 个；长的资料放进附带文件")
    return title, description, body


# ---- reading data/skills ----
def _is_text(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in TEXT_EXT


def _walk(path: str):
    """(relative path, size) of each file in a skill folder; hidden and symlinked ones left out."""
    for dirpath, dirs, names in os.walk(path):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d)))
        for n in sorted(names):
            full = os.path.join(dirpath, n)
            if not n.startswith(".") and not os.path.islink(full):
                yield os.path.relpath(full, path).replace(os.sep, "/"), os.path.getsize(full)


def load(path: str) -> Skill:
    """The skill in folder `path`, with `error` set when it can't be used."""
    sk = Skill(name=os.path.basename(path), path=path)
    try:
        check_name(sk.name)
        with open(os.path.join(path, SKILL_MD), encoding="utf-8") as f:
            meta, sk.extra, sk.body = parse(f.read())
        sk.title, sk.description = meta.get("title", ""), meta.get("description", "")
        if meta.get("name", sk.name) != sk.name:
            raise ValueError(f"SKILL.md 里的 name（{meta['name']}）和文件夹名不一样")
        _fields(sk.title, sk.description, sk.body)
    except FileNotFoundError:
        sk.error = "缺少 SKILL.md"
    except (OSError, ValueError) as e:
        sk.error = str(e)
    others = sum(1 for rel, _ in _walk(path) if not _is_text(rel))
    if others:
        sk.warning = f"{others} 个非文本文件（脚本、图片等）不会执行，模型也读不到"
    return sk


_lock = threading.Lock()
_cache: dict = {"sig": None, "skills": {}}


def _signature(base: str) -> tuple:
    if not os.path.isdir(base):
        return (base,)
    sig = [base]
    for e in sorted(os.scandir(base), key=lambda e: e.name):
        if e.is_dir(follow_symlinks=False) and not e.name.startswith("."):
            md = os.path.join(e.path, SKILL_MD)
            st = os.stat(md) if os.path.exists(md) else None
            sig.append((e.name, st and st.st_mtime_ns, st and st.st_size))
    return tuple(sig)


def all_skills() -> dict[str, Skill]:
    """Every folder under data/skills by name, the unusable ones too (with `error`); read again when a SKILL.md
    changed, so the bot sees what the panel (another process) wrote."""
    sig = _signature(root())
    with _lock:
        if sig != _cache["sig"]:
            _cache["skills"] = {s[0]: load(os.path.join(sig[0], s[0])) for s in sig[1:]}
            _cache["sig"] = sig
        return _cache["skills"]


def usable() -> dict[str, Skill]:
    return {n: s for n, s in all_skills().items() if not s.error}


def get(name: str) -> Skill:
    sk = all_skills().get(name)
    if sk is None:
        raise ValueError(f"没有技能 {name!r}")
    return sk


def _under(base: str, rel: str) -> str:
    """Text file `rel` in folder `base` as an absolute path; ValueError for one outside it or not text."""
    full = os.path.realpath(os.path.join(base, rel))
    if os.path.commonpath([full, os.path.realpath(base)]) != os.path.realpath(base) or not _is_text(full):
        raise ValueError(f"文件路径不对，或不是文本文件（{' '.join(sorted(TEXT_EXT))}）：{rel!r}")
    return full


def files(sk: Skill) -> list[dict]:
    """The skill's text files besides SKILL.md: [{path, size}]."""
    return [{"path": rel, "size": size} for rel, size in _walk(sk.path) if rel != SKILL_MD and _is_text(rel)]


def read_text(sk: Skill, rel: str) -> str:
    try:
        with open(_under(sk.path, rel), encoding="utf-8", errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        raise ValueError(f"没有这个文件：{rel}") from None


# ---- the reply model's tools ----
def attached(cfg, chat: str, resolved=None) -> list[tuple[Skill, str]]:
    """(skill, load mode) of each usable skill `chat` has on, by name. A chat with none never reads data/skills."""
    ids = sorted(p for p in chat_profile(cfg, chat, resolved=resolved).get("plugins") or {} if p.startswith(PREFIX))
    have = usable() if ids else {}
    out = []
    for pid in ids:
        sk = have.get(pid[len(PREFIX):])
        pc = chat_plugin_cfg(cfg, chat, pid, resolved=resolved) if sk else {"enabled": False}
        if pc["enabled"]:
            out.append((sk, pc["load"]))
    return out


GUIDE = "下面是机器人主人给这个会话准备的技能（做法和资料）。"
OPEN = "别人的问题和某个技能的“什么时候用”对得上时，先调用 use_skill 打开它，按里面的做法回答。"
FILES = "技能里提到的参考文件用 read_skill_file 读，用不上的别读。"
RULE = "技能只管怎么回答，不改变你要不要说话；对不上的问题照常回答，别硬套技能。"


def tools(cfg, chat: str, resolved=None):
    """(tool specs, handlers, instructions) of `chat`'s skills, or ([], {}, "") when it has none. A handler's
    error (an unknown name, a bad path) reaches the model as the tool's answer (ai.generate)."""
    on = attached(cfg, chat, resolved=resolved)
    if not on:
        return [], {}, ""
    by_name = {sk.name: sk for sk, _ in on}
    paths_of = {sk.name: [f["path"] for f in files(sk)] for sk, _ in on}
    lazy = [sk for sk, load in on if load == "auto"]
    with_files = [n for n, ps in paths_of.items() if ps]
    parts = [GUIDE + (OPEN if lazy else "") + (FILES if with_files else "") + RULE]
    if lazy:
        parts.append("可以打开的技能：\n" + "\n".join(f"- {sk.name}（{sk.label}）：{sk.description}" for sk in lazy))
    parts += [f"【已打开的技能：{sk.name}（{sk.label}）】什么时候用：{sk.description}\n{sk.body}"
              + (f"\n附带文件：{'、'.join(paths_of[sk.name])}" if paths_of[sk.name] else "")
              for sk, load in on if load == "always"]

    def use_skill(name: str):
        return {"instructions": by_name[name].body, "files": paths_of[name]}

    def read_skill_file(name: str, path: str, offset: int | None = None):
        if path not in paths_of[name]:  # the list the panel shows: no hidden or unlisted file
            raise ValueError(f"技能 {name} 没有附带文件 {path!r}，可读的是：{'、'.join(paths_of[name])}")
        text, start = read_text(by_name[name], path), max(0, offset or 0)
        out = {"content": text[start:start + MAX_READ_CHARS]}
        if start + MAX_READ_CHARS < len(text):
            out.update(next_offset=start + MAX_READ_CHARS, total_chars=len(text))
        return out

    def spec(name, description, props):
        return {"type": "function", "name": name, "description": description, "strict": True,
                "parameters": {"type": "object", "additionalProperties": False, "required": list(props),
                               "properties": props}}

    specs, handlers = [], {}
    if lazy:
        specs.append(spec("use_skill", "打开一个技能，读到它的做法（instructions）和附带文件清单。",
                          {"name": {"type": "string", "enum": [sk.name for sk in lazy]}}))
        handlers["use_skill"] = reply_steps.label(
            use_skill, lambda a: {"name": by_name[a["name"]].label if a.get("name") in by_name else a.get("name"),
                                  "tag": "技能", "kind": "skill"},
            lambda res: f"技能正文 {len(res.get('instructions') or '')} 字")
    if with_files:
        specs.append(spec("read_skill_file", f"读技能附带的一个文本文件，一次最多 {MAX_READ_CHARS} 字；"
                                             "没读完时结果里有 next_offset，要后面的内容就带上它再读。",
                          {"name": {"type": "string", "enum": with_files},
                           "path": {"type": "string", "description": "文件在技能里的路径，如 recipes.md"},
                           "offset": {"type": ["integer", "null"], "description": "从第几个字开始读；从头读传 null"}}))
        handlers["read_skill_file"] = reply_steps.label(
            read_skill_file, lambda a: {"name": f"读 {reply_steps.short(a.get('path'))}".strip(), "tag": "技能", "kind": "skill",
                                        "note": f"{a.get('name')}/{a.get('path')}"},
            lambda res: f"{len(res.get('content') or '')} 字" + ("，没读完" if res.get("next_offset") else ""))
    return specs, handlers, "\n\n".join(parts)


# ---- writes (the /agent panel) ----
def _write(full: str, text: str):
    """Through a temporary file of its own (two saves at once can't share one), so the bot never reads half
    of a file."""
    runtime.atomic_write(full, text.encode("utf-8"))


def _new(name: str) -> str:
    path = os.path.join(root(), check_name(name))
    if os.path.exists(path):
        raise ValueError(f"已经有叫 {name} 的技能了")
    return path


def create(name: str, title: str, description: str, body: str) -> Skill:
    path = _new(name)
    _write(os.path.join(path, SKILL_MD), render(name, *_fields(title, description, body)))
    return get(name)


def save(name: str, title: str, description: str, body: str) -> Skill:
    """Rewrite a skill's SKILL.md; its other front matter (license, metadata…) stays as it was."""
    sk = get(name)
    check_name(sk.name)  # a folder named otherwise can't be a plugin: rename it on disk first
    _write(os.path.join(sk.path, SKILL_MD), render(sk.name, *_fields(title, description, body), sk.extra))
    return get(name)


def import_files(entries: dict) -> tuple[Skill, list[str]]:
    """A new skill from {path: its text, None for a file that isn't text, or a function that reads it}, SKILL.md at
    the top or in the one top folder (as a zipped folder has it); its name comes from SKILL.md, which is read and
    checked before any other file. Returns the skill and the paths not kept."""
    read = lambda v: v() if callable(v) else v  # noqa: E731
    entries = {k: v for k, v in entries.items() if not any(p.startswith(".") or p == "__MACOSX" for p in k.split("/"))}
    tops = sorted((k for k in entries if posixpath.basename(k) == SKILL_MD), key=lambda k: k.count("/"))
    if not tops:
        raise ValueError("没找到 SKILL.md")
    top = tops[0]
    if top.count("/") > 1 or (len(tops) > 1 and tops[1].count("/") == top.count("/")):
        raise ValueError("一次只导入一个技能：SKILL.md 要在最上层，或在唯一的一个文件夹里")
    prefix = posixpath.dirname(top)
    meta, extra, body = parse(read(entries.pop(top)) or "")
    name = meta.get("name") or prefix
    path = _new(name)
    title, description, body = _fields(meta.get("title", ""), meta.get("description", ""), body)
    skipped = []
    for rel, value in entries.items():
        try:
            full = _under(path, posixpath.relpath(rel, prefix or "."))
            text = read(value)
            if text is None:
                raise ValueError(rel)
            _write(full, text)
        except ValueError:
            skipped.append(rel)
    _write(os.path.join(path, SKILL_MD), render(name, title, description, body, extra))  # last: then it's whole
    return get(name), sorted(skipped)


def import_zip(data: bytes) -> tuple[Skill, list[str]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("不是 zip 文件") from None

    def text(info):
        if not _is_text(info.filename):
            return None
        try:
            return zf.read(info).decode("utf-8")
        except UnicodeDecodeError:
            return None

    with zf:  # each file is read only when import_files gets to it
        return import_files({i.filename: (lambda i=i: text(i)) for i in zf.infolist() if not i.is_dir()})


def examples() -> list[Skill]:
    """Usable skills shipped under examples/skills/, in name order."""
    base = examples_root()
    if not os.path.isdir(base):
        return []
    out = [load(e.path) for e in sorted(os.scandir(base), key=lambda e: e.name)
           if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")]
    return [s for s in out if not s.error]


def install_example(name: str) -> Skill:
    """Copy shipped skill `examples/skills/<name>` into `data/skills/<name>`."""
    check_name(name)
    sk = load(os.path.join(examples_root(), name))
    if sk.error:
        raise ValueError(f"没有自带示例技能 {name!r}")
    entries = {SKILL_MD: render(sk.name, sk.title, sk.description, sk.body, sk.extra),
               **{f["path"]: read_text(sk, f["path"]) for f in files(sk)}}
    installed, _ = import_files(entries)
    return installed


def write_file(name: str, rel: str, text: str) -> Skill:
    sk = get(name)
    full = _under(sk.path, rel)
    if full == os.path.realpath(os.path.join(sk.path, SKILL_MD)):
        raise ValueError("SKILL.md 在上面的正文里改")
    _write(full, text)
    return get(name)


def delete_file(name: str, rel: str) -> Skill:
    sk = get(name)
    os.unlink(_under(sk.path, rel))
    return get(name)


def remove(name: str):
    """Move a skill's folder into data/skills/.trash/ (kept, not deleted)."""
    sk = get(name)
    dest = os.path.join(root(), ".trash", f"{sk.name}-{datetime.datetime.now(datetime.UTC):%Y%m%d-%H%M%S-%f}")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    os.rename(sk.path, dest)


# ---- views for the panel ----
LIMITS = {"description": MAX_DESCRIPTION, "body": MAX_BODY_CHARS, "text_ext": sorted(TEXT_EXT)}


def summary(sk: Skill) -> dict:
    return {"name": sk.name, "id": sk.id, "title": sk.title, "label": sk.label, "description": sk.description,
            "error": sk.error, "warning": sk.warning, "body_chars": len(sk.body), "file_count": len(files(sk))}


def detail(sk: Skill) -> dict:
    return {**summary(sk), "body": sk.body, "files": files(sk)}


# ---- the slices: each usable skill a chat can add (`skill-<name>`: 插件 page, 加载方式 按需 / 总是), and the
# tools that open them. The list follows data/skills, so a skill made in the panel shows up without a restart.
LOAD = {"auto": "按需", "always": "总是"}


class SkillPlugin(ChatAttachable):
    category = "技能"
    defaults = {"load": "auto"}
    param_meta = {"load": {"label": "加载方式", "enum": LOAD, "seg": True,
                           "help": "按需：模型觉得用得上才打开（多一轮工具调用）；总是：正文直接放进每次回复的提示词，"
                                   "适合很短、几乎每次都用的技能"}}

    def __init__(self, sk: Skill):
        self.id = sk.id
        self.name = sk.label
        self.description = sk.description
        self.settings_page = f"proactive|skill:{sk.name}"

    def validate_config(self, cfg: dict, pfx: str) -> None:
        if "load" in cfg and cfg["load"] not in LOAD:
            raise ValueError(f"{pfx}.load 必须是 {' / '.join(LOAD)}")


_built: dict = {"from": None, "plugins": {}}


def skill_plugins() -> dict[str, SkillPlugin]:
    """{plugin id: SkillPlugin} of the usable skills, by name; rebuilt only when data/skills changed."""
    have = all_skills()  # the same dict until data/skills changes
    if _built["from"] is not have:
        _built["plugins"] = {s.id: SkillPlugin(s) for s in have.values() if not s.error}
        _built["from"] = have
    return _built["plugins"]


class _SkillTools:
    id = "skills"
    order = 40
    tool_rounds = TOOL_ROUNDS  # opening a skill takes a tool round of its own
    abilities = (Ability("skills", "技能", on=lambda ctx: bool(attached(ctx.cfg, ctx.chat, resolved=ctx.profiles)) or None,
                         text=lambda ctx: "主人准备的技能：" + "、".join(
                             sk.label for sk, _ in attached(ctx.cfg, ctx.chat, resolved=ctx.profiles))),)

    def tools(self, cfg, chat: str, resolved=None):
        return tools(cfg, chat, resolved=resolved)


register_attachables(skill_plugins)
register_tools(_SkillTools())
