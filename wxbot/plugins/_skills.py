"""Each usable skill in data/skills (wxbot/skills.py) as a per-chat reply-tool plugin `skill-<name>`: a chat adds it
in its 插件 page and may set how it loads (`load`: 按需 / 总是). The list follows the folder, so a skill made in the
panel shows up in the bot without a restart. Its text and files are edited in 系统设定 → 提醒与插件 → 技能."""
from .. import skills
from . import ProactivePlugin

LOAD = {"auto": "按需", "always": "总是"}


class SkillPlugin(ProactivePlugin):
    category = "技能"
    reply_tool = True
    defaults = {"load": "auto"}
    param_meta = {"load": {"label": "加载方式", "enum": LOAD, "seg": True,
                           "help": "按需：模型觉得用得上才打开（多一轮工具调用）；总是：正文直接放进每次回复的提示词，"
                                   "适合很短、几乎每次都用的技能"}}

    def __init__(self, sk: skills.Skill):
        self.id = sk.id
        self.name = sk.label
        self.description = sk.description
        self.settings_page = f"proactive|skill:{sk.name}"

    def validate_config(self, cfg: dict, pfx: str) -> None:
        if "load" in cfg and cfg["load"] not in LOAD:
            raise ValueError(f"{pfx}.load 必须是 {' / '.join(LOAD)}")


_built: dict = {"from": None, "plugins": {}}


def plugins() -> dict[str, SkillPlugin]:
    """{plugin id: SkillPlugin} of the usable skills, by name; rebuilt only when data/skills changed."""
    have = skills.all_skills()  # the same dict until data/skills changes
    if _built["from"] is not have:
        _built["plugins"] = {s.id: SkillPlugin(s) for s in have.values() if not s.error}
        _built["from"] = have
    return _built["plugins"]
