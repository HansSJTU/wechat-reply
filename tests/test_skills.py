"""Skills (wxbot/features/skills.py): data/skills/<name>/SKILL.md + text files as per-chat reply-tool plugins `skill-<name>`
(wxbot/features/skills.py): parsing and writing SKILL.md, what makes one unusable, the reply model's use_skill /
read_skill_file tools (never outside the skill's folder, never a script), imports, the /agent panel's API and pages,
and the reply pipeline. No model is called: the reply model is a fake."""
import base64
import io
import json
import os
import tempfile
import time
import tomllib
import unittest
import zipfile
from unittest.mock import patch

from fake_transport import fake_transport
from helpers import run_ui_js, temp_store

from panel.api import config as config_api
from panel.api import plugins as plugins_api
from panel.api import shared
from panel.api import skills as skills_api
from wxbot import features
from wxbot.app.pipeline import Pipeline
from wxbot.core import paths
from wxbot.core.config import validate_config
from wxbot.core.paths import ROOT
from wxbot.features import chat_plugin_cfg, skills

CHAT = "wxid_family"
MD = """---
name: home-recipes
title: 家常菜谱
description: 有人问某道菜怎么做、今天吃什么时用
license: MIT
metadata:
  version: "1.0"
---

## 回答时
- 先说材料，再按步骤说
- 家里常做的菜在 recipes.md
"""


class SkillCase(unittest.TestCase):
    """Each test gets its own data/ (so data/skills) and a fresh look at it."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.data = td.name
        p = patch.object(paths, "DATA", td.name)
        p.start()
        self.addCleanup(p.stop)
        self.root = os.path.join(td.name, "skills")

    def put(self, name, files: dict):
        for rel, text in files.items():
            full = os.path.join(self.root, name, *rel.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(text)
        return skills.all_skills().get(name)


class TestSkillFiles(SkillCase):
    def test_parse_keeps_other_front_matter_keys(self):
        meta, extra, body = skills.parse(MD)
        self.assertEqual(meta, {"name": "home-recipes", "title": "家常菜谱", "description": "有人问某道菜怎么做、今天吃什么时用"})
        self.assertEqual(extra, ["license: MIT", "metadata:", '  version: "1.0"'])
        self.assertTrue(body.startswith("## 回答时"))

    def test_quoted_and_folded_values(self):
        meta, _, _ = skills.parse('---\nname: a\ndescription: "用: 这个 \\"引号\\""\ntitle: \'它\'\'s\'\n---\nx')
        self.assertEqual((meta["description"], meta["title"]), ('用: 这个 "引号"', "它's"))
        meta, _, _ = skills.parse("---\nname: a\ndescription: >\n  第一行\n  第二行\n---\nx")
        self.assertEqual(meta["description"], "第一行 第二行")

    def test_render_round_trips(self):
        text = skills.render("a", "标题", '问菜时用: 包括"忌口"', "正文", ["license: MIT"])
        self.assertIn('description: "问菜时用: 包括\\"忌口\\""', text)
        meta, extra, body = skills.parse(text)
        self.assertEqual((meta, extra, body),
                         ({"name": "a", "title": "标题", "description": '问菜时用: 包括"忌口"'}, ["license: MIT"], "正文"))

    def test_bad_skill_md(self):
        for text in ("no front matter", "---\nname: a\n"):
            with self.assertRaises(ValueError):
                skills.parse(text)

    def test_unusable_skills_say_why_and_are_no_plugin(self):
        self.put("Bad_Name", {"SKILL.md": MD})
        self.put("no-md", {"notes.md": "x"})
        self.put("other", {"SKILL.md": MD})  # name: home-recipes
        self.put("no-desc", {"SKILL.md": "---\nname: no-desc\n---\n正文"})
        got = {n: s.error for n, s in skills.all_skills().items()}
        self.assertIn("名称只能用", got["Bad_Name"])
        self.assertEqual(got["no-md"], "缺少 SKILL.md")
        self.assertIn("和文件夹名不一样", got["other"])
        self.assertIn("description", got["no-desc"])
        self.assertFalse([p for p in tuple(features.attachables()) if p.startswith("skill-")])

    def test_scripts_and_binaries_are_flagged_never_listed(self):
        sk = self.put("pdf", {"SKILL.md": MD.replace("home-recipes", "pdf"), "scripts/fill.py": "print(1)",
                              "run.sh": "rm -rf /", "logo.png": "x", "forms.md": "表单说明"})
        self.assertEqual(sk.error, "")
        self.assertEqual(sk.warning, "3 个非文本文件（脚本、图片等）不会执行，模型也读不到")
        self.assertEqual([f["path"] for f in skills.files(sk)], ["forms.md"])

    def test_create_save_and_write_files(self):
        sk = skills.create("home-recipes", "家常菜谱", "问菜怎么做时用", "## 做法")
        self.assertEqual((sk.title, sk.description, sk.body, sk.id), ("家常菜谱", "问菜怎么做时用", "## 做法", "skill-home-recipes"))
        with self.assertRaises(ValueError):
            skills.create("home-recipes", "", "x", "y")
        for bad in ("Home", "a_b", "-a", "a--b", "", "x" * 65):
            with self.assertRaises(ValueError, msg=bad):
                skills.create(bad, "", "x", "y")
        self.put("home-recipes", {"SKILL.md": MD})  # someone added license / metadata by hand
        sk = skills.save("home-recipes", "菜谱", "问菜时用", "新正文")
        with open(os.path.join(sk.path, "SKILL.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("license: MIT\nmetadata:\n  version", text)
        self.assertEqual((sk.title, sk.body), ("菜谱", "新正文"))
        for kw in ({"description": ""}, {"body": " "}, {"description": "x" * 1025}, {"body": "x" * 20001}):
            args = {"title": "", "description": "d", "body": "b", **kw}
            with self.assertRaises(ValueError, msg=kw):
                skills.save("home-recipes", **args)
        skills.write_file("home-recipes", "notes/menu.csv", "菜,忌口")
        self.assertEqual(skills.read_text(sk, "notes/menu.csv"), "菜,忌口")
        for bad in ("SKILL.md", "../x.md", "/etc/passwd.md", "run.sh", "a/../../x.md", ""):
            with self.assertRaises(ValueError, msg=bad):
                skills.write_file("home-recipes", bad, "x")
        self.assertEqual(skills.files(skills.delete_file("home-recipes", "notes/menu.csv")), [])

    def test_the_shipped_example_is_a_usable_skill(self):
        sk = skills.load(os.path.join(ROOT, "examples", "skills", "writing-help"))
        self.assertEqual((sk.error, sk.warning, sk.label), ("", "", "帮忙写文字"))
        self.assertEqual([f["path"] for f in skills.files(sk)], ["festivals.md", "occasions.md"])
        svg_sk = skills.load(os.path.join(ROOT, "examples", "skills", "svg-drawing"))
        self.assertEqual((svg_sk.error, svg_sk.warning, svg_sk.label), ("", "", "SVG 高清画图排版"))
        self.assertEqual([f["path"] for f in skills.files(svg_sk)], ["charts.md", "diagrams.md", "sketches.md"])
        self.assertEqual([s.name for s in skills.examples()], ["svg-drawing", "writing-help"])

    def test_remove_goes_to_trash(self):
        for _ in range(2):
            skills.create("a", "", "d", "b")
            skills.remove("a")
        trash = os.path.join(self.root, ".trash")
        self.assertEqual(len(os.listdir(trash)), 2)
        self.assertTrue(all(n.startswith("a-") and os.path.isfile(os.path.join(trash, n, "SKILL.md")) for n in os.listdir(trash)))
        self.assertNotIn("a", skills.all_skills())

    def test_a_change_on_disk_is_seen_without_a_restart(self):
        self.assertIsNone(features.attachable("skill-a"))
        self.put("a", {"SKILL.md": "---\nname: a\ndescription: d\n---\nb"})
        self.assertEqual(features.attachable("skill-a").description, "d")
        self.put("a", {"SKILL.md": "---\nname: a\ndescription: 改了\n---\nb"})
        self.assertEqual(features.attachable("skill-a").description, "改了")


class TestImport(SkillCase):
    def zip(self, entries: dict):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, text in entries.items():
                zf.writestr(name, text)
        return buf.getvalue()

    def test_zip_in_one_folder_keeps_text_and_skips_the_rest(self):
        data = self.zip({"home-recipes/SKILL.md": MD, "home-recipes/recipes.md": "红烧肉",
                         "home-recipes/refs/a.csv": "1", "home-recipes/scripts/x.py": "print()",
                         "home-recipes/img.png": "png", "__MACOSX/home-recipes/._x": "", "home-recipes/.DS_Store": ""})
        sk, skipped = skills.import_zip(data)
        self.assertEqual(sk.name, "home-recipes")
        self.assertEqual([f["path"] for f in skills.files(sk)], ["recipes.md", "refs/a.csv"])
        self.assertEqual(skipped, ["home-recipes/img.png", "home-recipes/scripts/x.py"])
        self.assertFalse(os.path.exists(os.path.join(sk.path, "scripts")))
        with self.assertRaises(ValueError):  # the same name again
            skills.import_zip(data)

    def test_zip_reads_skill_md_first_and_nothing_else_when_it_is_refused(self):
        bad = self.zip({"big.csv": "x" * 100000, "more.jsonl": "{}", "SKILL.md": "---\nname: big\n---\nbody"})
        with patch.object(zipfile.ZipFile, "read", autospec=True, side_effect=zipfile.ZipFile.read) as read:
            with self.assertRaises(ValueError):
                skills.import_zip(bad)
        self.assertEqual([c.args[1].filename for c in read.call_args_list], ["SKILL.md"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "big")))
        with patch.object(zipfile.ZipFile, "read", autospec=True, side_effect=zipfile.ZipFile.read) as read:
            skills.import_zip(self.zip({"a.md": "a", "SKILL.md": MD, "b.png": "png"}))
        self.assertEqual([c.args[1].filename for c in read.call_args_list], ["SKILL.md", "a.md"])  # never the png

    def test_zip_slip_and_two_skills_are_refused(self):
        sk, skipped = skills.import_files({"SKILL.md": MD, "../../escape.md": "x", "ok.md": "y"})
        self.assertEqual(skipped, [])  # a path starting with "." is dropped, never written
        self.assertFalse(os.path.exists(os.path.join(self.data, "escape.md")))
        self.assertEqual([f["path"] for f in skills.files(sk)], ["ok.md"])
        with self.assertRaises(ValueError):
            skills.import_files({"a/SKILL.md": MD, "b/SKILL.md": MD})
        with self.assertRaises(ValueError):
            skills.import_zip(b"not a zip")
        with self.assertRaises(ValueError):
            skills.import_files({"notes.md": "x"})


class TestSkillTools(SkillCase):
    def setUp(self):
        super().setUp()
        self.put("home-recipes", {"SKILL.md": MD, "recipes.md": "红烧肉" * 20000, "refs/忌口.csv": "爸爸,辣"})
        self.put("expense", {"SKILL.md": "---\nname: expense\ndescription: 问报销时用\n---\n先填单"})
        self.put("broken", {"SKILL.md": "---\nname: broken\n---\nx"})
        self.put("home-recipes", {".drafts/secret.md": "草稿", ".hidden.md": "藏起来的"})  # in the folder, not listed
        os.symlink("/etc/hosts", os.path.join(self.root, "expense", "hosts.md"))
        skills.all_skills()

    def prof(self, **plugs):
        return {CHAT: {"plugins": plugs}}

    def test_nothing_without_a_skill(self):
        self.assertEqual(skills.tools({}, CHAT, resolved={CHAT: {}}), ([], {}, ""))
        self.assertEqual(skills.tools({}, CHAT, resolved=self.prof(**{"skill-home-recipes": False, "skill-broken": True,
                                                                        "skill-gone": True})), ([], {}, ""))

    def test_a_chat_without_skills_never_reads_data_skills(self):
        def scans(prof):
            with patch.object(skills, "_signature", wraps=skills._signature) as sig:
                skills.tools({}, CHAT, resolved=prof)
            return sig.call_count
        self.assertEqual(scans({CHAT: {"plugins": {"amap": True}}}), 0)
        one = scans(self.prof(**{"skill-expense": True}))
        for i in range(20):
            self.put(f"x{i}", {"SKILL.md": f"---\nname: x{i}\ndescription: d\n---\nb"})
        self.assertEqual(scans({CHAT: {}}), 0)
        self.assertEqual(scans(self.prof(**{"skill-expense": True})), one)

    def test_on_demand_lists_names_and_descriptions_only(self):
        specs, handlers, guide = skills.tools({}, CHAT, resolved=self.prof(**{"skill-home-recipes": True, "skill-expense": True}))
        self.assertEqual([s["name"] for s in specs], ["use_skill", "read_skill_file"])
        self.assertEqual(specs[0]["parameters"]["properties"]["name"]["enum"], ["expense", "home-recipes"])
        self.assertEqual(specs[1]["parameters"]["properties"]["name"]["enum"], ["home-recipes"])
        for s in specs:
            self.assertEqual(set(s["parameters"]["required"]), set(s["parameters"]["properties"]))
        self.assertIn("home-recipes（家常菜谱）：有人问某道菜怎么做", guide)
        self.assertNotIn("先说材料", guide)  # the text only when opened
        self.assertIn("不改变你要不要说话", guide)
        opened = handlers["use_skill"](name="home-recipes")
        self.assertEqual(opened["files"], ["recipes.md", "refs/忌口.csv"])
        self.assertIn("先说材料", opened["instructions"])
        with self.assertRaises(KeyError):  # ai.generate hands the error to the model
            handlers["use_skill"](name="broken")

    def test_read_skill_file_stays_in_the_folder_and_pages(self):
        _, h, _ = skills.tools({}, CHAT, resolved=self.prof(**{"skill-home-recipes": True, "skill-expense": True}))
        read = h["read_skill_file"]
        self.assertEqual(read(name="home-recipes", path="refs/忌口.csv", offset=None)["content"], "爸爸,辣")
        first = read(name="home-recipes", path="recipes.md", offset=None)
        self.assertEqual((len(first["content"]), first["next_offset"], first["total_chars"]), (30000, 30000, 60000))
        last = read(name="home-recipes", path="recipes.md", offset=first["next_offset"])
        self.assertEqual((len(last["content"]), "next_offset" in last), (30000, False))
        for name, bad in (("home-recipes", "../expense/SKILL.md"), ("home-recipes", "/etc/hosts"), ("home-recipes", "a.py"),
                          ("home-recipes", "SKILL.md/../../../x.md"), ("home-recipes", "nope.md"),
                          ("home-recipes", ".drafts/secret.md"), ("home-recipes", ".hidden.md"),  # not listed
                          ("expense", "hosts.md")):  # a symlink out
            with self.assertRaises(ValueError, msg=bad):
                read(name=name, path=bad, offset=None)
        with self.assertRaises(KeyError):
            read(name="other", path="recipes.md", offset=None)

    def test_always_puts_the_text_in_and_needs_no_use_skill(self):
        specs, handlers, guide = skills.tools({}, CHAT, resolved=self.prof(**{"skill-home-recipes": {"load": "always"}}))
        self.assertEqual([s["name"] for s in specs], ["read_skill_file"])
        self.assertIn("已打开的技能：home-recipes（家常菜谱）", guide)
        self.assertIn("先说材料", guide)
        self.assertIn("附带文件：recipes.md、refs/忌口.csv", guide)
        self.assertNotIn("use_skill", guide)
        specs, _, guide = skills.tools({}, CHAT, resolved=self.prof(**{"skill-expense": {"load": "always"}}))
        self.assertEqual((specs, "先填单" in guide, "read_skill_file" in guide), ([], True, False))

    def test_skill_plugins_are_reply_tools(self):
        p = features.attachable("skill-home-recipes")
        self.assertEqual((p.name, p.category, p.descriptor()["reply_tool"], p.settings_page),
                         ("家常菜谱", "技能", True, "proactive|skill:home-recipes"))
        self.assertIn("skill-expense", tuple(features.attachables()))
        self.assertEqual(tuple(features.attachables())[:4], ("weather", "market", "news", "path"))
        self.assertIsNone(features.attachable("skill-broken"))
        self.assertTrue(chat_plugin_cfg({}, CHAT, "skill-expense", resolved=self.prof(**{"skill-expense": True}))["enabled"])
        validate_config({"chat_profiles": {CHAT: {"plugins": {"skill-expense": {"load": "always"}}}}})
        with self.assertRaises(ValueError):
            validate_config({"chat_profiles": {CHAT: {"plugins": {"skill-expense": {"load": "sometimes"}}}}})


class TestSkillsPanel(SkillCase):
    def setUp(self):
        super().setUp()
        self.cfgroot = os.path.join(self.data, "cfg")
        os.makedirs(self.cfgroot)
        with open(os.path.join(self.cfgroot, "config.toml"), "w", encoding="utf-8") as f:
            f.write("[llm]\nsystem_prompt = \"sys\"\n")
        _, self.st = temp_store(self)
        for p in (patch("panel.api.shared.chat_name_map", return_value={}),
                  patch.object(shared, "get_store", return_value=self.st)):
            p.start()
            self.addCleanup(p.stop)

    def call(self, fn, **body):
        return fn(body, root=self.cfgroot)

    def local(self):
        with open(os.path.join(self.cfgroot, "config.local.toml"), "rb") as f:
            return tomllib.load(f)

    def test_create_attach_save_and_delete(self):
        r = self.call(skills_api.mutate_skill, action="create", name="home-recipes", title="家常菜谱",
                      description="问菜时用", body="正文")
        self.assertEqual(r["skill"]["id"], "skill-home-recipes")
        self.assertEqual([s["name"] for s in r["config"]["skills"]], ["home-recipes"])
        self.assertIn("skill-home-recipes", [p["id"] for p in r["config"]["available_plugins"]])
        r = self.call(plugins_api.mutate_chat_plugin, action="add", chat=CHAT, plugin="skill-home-recipes")
        self.assertTrue(r["detail"]["plugins"]["skill-home-recipes"]["enabled"])
        self.assertFalse(r["detail"]["proactive_enabled"])
        self.call(plugins_api.mutate_chat_plugin, action="add", chat="wxid_b", plugin="skill-home-recipes")
        self.call(config_api.save_chat_config, chat="wxid_b", updates={"plugins.amap": True})
        r = self.call(skills_api.mutate_skill, action="write_file", name="home-recipes", path="a.md", text="资料")
        self.assertEqual(r["skill"]["files"], [{"path": "a.md", "size": 6}])
        self.assertEqual(skills_api.get_skill_file("home-recipes", "a.md")["text"], "资料")
        with self.assertRaises(ValueError):
            skills_api.get_skill_file("home-recipes", "../../cfg/config.toml")
        with self.assertRaises(ValueError):
            self.call(skills_api.mutate_skill, action="save", name="home-recipes", title="", description="", body="x")
        r = self.call(skills_api.mutate_skill, action="delete", name="home-recipes")
        self.assertTrue(os.listdir(os.path.join(self.root, ".trash"))[0].startswith("home-recipes-"))
        profs = self.local()["chat_profiles"]
        self.assertNotIn("plugins", profs[CHAT])
        self.assertEqual(profs["wxid_b"]["plugins"], {"amap": True})
        self.assertEqual(r["config"]["skills"], [])
        with self.assertRaises(ValueError):
            skills_api.get_skill("home-recipes")

    def test_an_unusable_skill_opens_and_is_fixed_from_its_page(self):
        self.put("half", {"SKILL.md": "---\nname: half\n---\n正文"})
        got = skills_api.get_skill("half")
        self.assertEqual(set(got), {"skill"})  # no top-level error: the request worked
        self.assertIn("description", got["skill"]["error"])
        r = self.call(skills_api.mutate_skill, action="save", name="half", title="", description="问半个时用", body="正文")
        self.assertEqual(r["skill"]["error"], "")
        self.assertIn("skill-half", [p["id"] for p in r["config"]["available_plugins"]])

    def test_import_paths(self):
        r = self.call(skills_api.mutate_skill, action="import", files={"SKILL.md": MD})
        self.assertEqual((r["skill"]["name"], r["skipped"]), ("home-recipes", []))
        z = io.BytesIO()
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("SKILL.md", MD.replace("home-recipes", "zipped"))
            zf.writestr("x.exe", "MZ")
        r = self.call(skills_api.mutate_skill, action="import", zip=base64.b64encode(z.getvalue()).decode())
        self.assertEqual((r["skill"]["name"], r["skipped"]), ("zipped", ["x.exe"]))
        r = self.call(skills_api.mutate_skill, action="import",
                      files={"dir/SKILL.md": MD.replace("home-recipes", "dir"), "dir/a.md": "a", "dir/b.png": None})
        self.assertEqual((r["skill"]["name"], r["skipped"]), ("dir", ["dir/b.png"]))
        for body in ({"zip": "!!"}, {}, {"files": {"SKILL.md": "no front matter"}}):
            with self.assertRaises(ValueError):
                self.call(skills_api.mutate_skill, action="import", **body)
        r = self.call(skills_api.mutate_skill, action="install_example", name="svg-drawing")
        self.assertEqual((r["skill"]["name"], [f["path"] for f in r["skill"]["files"]]),
                         ("svg-drawing", ["charts.md", "diagrams.md", "sketches.md"]))
        with self.assertRaises(ValueError):  # already installed
            self.call(skills_api.mutate_skill, action="install_example", name="svg-drawing")
        with self.assertRaises(ValueError):
            self.call(skills_api.mutate_skill, action="install_example", name="no-such-example")

    def test_try_a_sentence_runs_the_tools_and_sends_nothing(self):
        self.put("home-recipes", {"SKILL.md": MD, "recipes.md": "红烧肉"})
        cfg = {"llm": {"system_prompt": "sys"}, "chat_profiles": {CHAT: {"plugins": {"skill-home-recipes": {"load": "auto"}}}}}
        seen = {}

        def fake_reply(lcfg, history, **kw):
            seen.update(kw, text=history[-1]["text"])
            kw["tool_handlers"]["use_skill"](name="home-recipes")
            kw["tool_handlers"]["read_skill_file"](name="home-recipes", path="recipes.md", offset=None)
            with self.assertRaises(ValueError):
                kw["tool_handlers"]["read_skill_file"](name="home-recipes", path="../x.md", offset=None)
            return "做红烧肉吧"

        with patch("panel.api.skills.prompts.reply", side_effect=fake_reply):
            r = skills_api.test_skill({"chat": "wxid_new", "name": "home-recipes", "text": "今晚吃什么"}, cfg=cfg)
        self.assertEqual(r["reply"], "做红烧肉吧")
        self.assertEqual([(c["tool"], c.get("chars"), "error" in c) for c in r["calls"]],
                         [("use_skill", len(skills.get("home-recipes").body), False), ("read_skill_file", 3, False),
                          ("read_skill_file", None, True)])
        self.assertEqual((seen["text"], seen["max_tool_rounds"]), ("今晚吃什么", 4))
        self.assertIn("home-recipes（家常菜谱）", seen["extra"])
        with self.assertRaises(ValueError):
            skills_api.test_skill({"chat": CHAT, "name": "nope", "text": "x"}, cfg=cfg)

    def test_pages_render(self):
        for i, name in enumerate(["a1", "a2", "a3", "a4", "a5", "a6"]):
            self.put(name, {"SKILL.md": f"---\nname: {name}\ntitle: 技能{i}\ndescription: 用法{i}\n---\n正文{i}"})
        self.put("pdf", {"SKILL.md": "---\nname: pdf\ndescription: PDF\n---\nx", "run.sh": "x"})
        self.put("zz-bad", {"SKILL.md": "---\nname: zz-bad\n---\nx"})
        cfg = config_api.config_view(root=self.cfgroot)
        detail = skills.detail(skills.get("a1"))
        run_ui_js(self, f"""
state.config = {json.dumps(cfg, ensure_ascii=False)};
state.chats = [{{ chat: "{CHAT}", name: "家人", plugins: ["skill-a1"], plugins_active: ["skill-a1"] }}];
state.view = "system"; state.sysTab = "proactive"; state.sub = null;
let pro = viewSystemProactive(state.config);
must(pro.includes("技能") && pro.includes('data-sub="skill:a1"') && pro.includes("1 个会话"), "a skill row with its chats");
must(pro.indexOf("回复工具") < pro.indexOf(">技能<"), "技能 after 回复工具");
must(!pro.includes('data-sub="skill:a6"') && pro.includes("全部技能（8 个）"), "past 5 the rest fold into 全部技能");
must(!pro.includes('data-sub="plugin:skill-a1"'), "a skill is no 推送插件");
must(pro.includes("新建或导入技能"), "the new-skill row");
must(_folds.get("proactive|skills").body.includes("格式有误"), "an unusable skill says so in 全部技能");
must(_folds.get("proactive|skills").body.includes('set-val warn'), "a skill with scripts is flagged");
state.sub = "skill:a1";
state.skill = {json.dumps(detail, ensure_ascii=False)};
let page = viewSystemProactive(state.config);
for (const want of ['id="skTitle"', 'id="skDesc"', 'id="skBody"', "正文0", "用法0", "保存", "删除技能", "家人", "goChatPlugin", "上传文件"])
  must(page.includes(want), "skill page missing " + want);
must(sysSubTitle() === "技能0", "the header names the skill");
state.skillFile = {{ name: "a1", path: "new.md", text: "", isNew: true }};
must(viewSystemProactive(state.config).includes('id="skFileText"'), "a new file opens an editor");
state.sub = "newskill:";
for (const mode of ["blank", "paste", "import"]) {{
  state.skillNewMode = mode;
  page = viewSystemProactive(state.config);
  must(page.includes("新建技能") && !/undefined|NaN/.test(page), "new skill page " + mode);
}}
must(page.includes("webkitdirectory") && page.includes('accept=".zip"'), "zip and folder import");
must(page.includes("自带示例") && page.includes('data-name="svg-drawing"') && page.includes("installExampleSkill(this)"), "shipped examples installer");
state.sub = null;
pro = viewSystemProactive(state.config);
must(state.skill === null, "back on the list the skill is read again next time");
const meta = state.config.available_plugins.find(p => p.id === "skill-a1");
const d = {{ chat: "{CHAT}", name: "家人", is_group: true, proactive_enabled: false, profile: {{}},
            available_plugins: state.config.available_plugins,
            plugins: {{ "skill-a1": {{ ...meta, raw_enabled: true, enabled: true,
                         params: {{ load: {{ value: "auto", source: "system", default: "auto" }} }}, overrides: {{}} }} }} }};
const cat = viewPluginCatalog(d);
must(cat.includes(">技能<") && cat.includes("addChatPlugin('skill-a2'") && !cat.includes("addChatPlugin('skill-a1'"), "skills in the catalog");
must(!cat.includes("skill-zz-bad"), "an unusable skill can't be added");
must(cat.indexOf("推送插件") < cat.indexOf(">技能<"), "推送插件 first");
const pg = viewPluginPage(d, "skill-a1");
for (const want of ["技能0", "用法0", 'data-path="plugins.skill-a1.load"', "按需", "总是", "skTest_skill-a1", "goSub('proactive', 'skill:a1')", "正文和附带文件在"])
  must(pg.includes(want), "chat skill page missing " + want);
must(!pg.includes("主动消息"), "a skill never asks for 主动消息");
must(iconBadge(PLUGIN_STYLE, "skill-a1", "", "").includes("{'#AF52DE'}"), "skills have their own icon");
const tr = skillTraceHtml({{ calls: [{{ tool: "use_skill", args: {{ name: "a1" }}, chars: 3 }},
  {{ tool: "read_skill_file", args: {{ name: "a1", path: "x.md", offset: null }}, error: "没有这个文件" }}], reply: "<b>好</b>", seconds: 1.2 }});
must(tr.includes("→ use_skill") && tr.includes("读到正文 3 字") && tr.includes("没有这个文件") && tr.includes("&lt;b&gt;好"), "trace: " + tr);
must(!/undefined|NaN/.test(pro + pg + cat + tr), "undefined in the page");
""")


class TestSkillPageActions(SkillCase):
    def test_buttons_drafts_and_late_answers(self):
        self.put("a1", {"SKILL.md": "---\nname: a1\ntitle: 菜\ndescription: 用法\n---\n保存过的正文", "chef's-notes.md": "笔记"})
        _, st = temp_store(self)
        with patch("panel.api.shared.chat_name_map", return_value={}), patch.object(shared, "get_store", return_value=st):
            cfg = config_api.config_view(root=self.data)
        detail = skills_api.get_skill("a1")["skill"]
        run_ui_js(self, f"""
const unesc = s => s.replace(/&#39;/g, "'").replace(/&quot;/g, '"').replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
const els = {{}};
document.querySelector = sel => els[sel] ?? null;
const calls = [];
let answer = () => ({{}});
api = async (url, body) => {{ calls.push([url, body]); return answer(url, body); }};
toast = () => {{}};
applyConfigResult = () => {{}};
renderSystemTab = () => {{}};
const btn = attrs => ({{ dataset: attrs, classList: {{ add() {{}}, remove() {{}} }} }});
state.config = {json.dumps(cfg, ensure_ascii=False)};
state.view = "system"; state.sysTab = "proactive"; state.sub = "skill:a1";
(async () => {{
  // 3: the page's answer is under `skill`, and a skill's own error doesn't stop the page
  answer = () => ({{ skill: {{ ...{json.dumps(detail, ensure_ascii=False)}, error: "缺 description" }} }});
  await loadSkill("a1");
  let page = skillPage("a1");
  must(page.includes('id="skTitle"') && page.includes("删除技能") && page.includes("缺 description"), "a broken skill can be fixed: " + page);

  // 1: a file name with a quote is only in data-path, and the handler gets it as it is
  const onclicks = [...page.matchAll(/onclick="([^"]*)"/g)].map(m => unesc(m[1]));
  must(!onclicks.some(o => o.includes("chef")), "no file name inside an onclick: " + onclicks.join(" | "));
  const paths = [...page.matchAll(/data-path="([^"]*)"/g)].map(m => unesc(m[1]));
  must(paths.includes("chef's-notes.md"), "the path is in data-path: " + paths);
  answer = () => ({{ text: "笔记" }});
  await openSkillFile(btn({{ path: paths[0] }}));
  must(calls.at(-1)[0].endsWith("path=" + encodeURIComponent("chef's-notes.md")), "the handler asks for that file: " + calls.at(-1)[0]);
  must(state.skillFile.path === "chef's-notes.md" && state.skillFile.text === "笔记", "the file is open");
  _openUiDialog = async () => true;  // 删除文件's confirm, answered yes
  answer = () => ({{ skill: state.skill }});
  await deleteSkillFile(btn({{ path: "chef's-notes.md" }}));
  must(calls.at(-1)[1].path === "chef's-notes.md" && calls.at(-1)[1].name === "a1", "delete gets the name as it is");

  // 4: typing in the text survives opening / closing a file; typing in a file survives saving the text
  els["#skForm"] = {{ dataset: {{ dirty: "1", skill: "a1" }} }};
  els["#skBody"] = {{ value: "没保存的正文" }};
  els["#skTitle"] = {{ value: "菜" }};
  els["#skDesc"] = {{ value: "用法" }};
  state.skillFile = {{ name: "a1", path: "chef's-notes.md", text: "笔记" }};
  page = skillPage("a1");
  must(page.includes("没保存的正文") && !page.includes("保存过的正文") && page.includes('data-dirty="1"'), "typed text kept on a redraw");
  closeSkillFile();
  must(skillPage("a1").includes("没保存的正文"), "and after closing the file");
  state.skillFile = {{ name: "a1", path: "chef's-notes.md", text: "笔记" }};
  els["#skFileEdit"] = {{ dataset: {{ dirty: "1", path: "chef's-notes.md" }} }};
  els["#skFileText"] = {{ value: "没保存的笔记" }};
  answer = () => ({{ skill: state.skill }});
  await saveSkill(btn({{}}));
  must(calls.at(-1)[1].body === "没保存的正文", "save sends the typed text");
  must(els["#skForm"].dataset.dirty === "0", "saved: no longer a draft");
  must(state.skillFile?.path === "chef's-notes.md", "saving the text keeps the file being edited");
  must(skillFileRows(state.skill).includes("没保存的笔记"), "and what was typed in it");

  // 7: a late answer is not written into another chat's page
  const out = {{ isConnected: true, hidden: true, innerHTML: "" }};
  els["#skTestOut_skill-a1"] = out;
  els["#skTest_skill-a1"] = {{ value: "今晚吃什么" }};
  state.detail = {{ chat: "A" }};
  let release;
  api = (url, body) => new Promise(res => {{ release = () => res({{ calls: [], reply: "A 的回复", seconds: 1 }}); calls.push([url, body]); }});
  let run = testSkill("skill-a1", btn({{}}));
  state.detail = {{ chat: "B" }};
  release(); await run;
  must(calls.at(-1)[1].chat === "A" && out.innerHTML === "" && out.hidden, "B's page keeps its own result box");
  state.detail = {{ chat: "A" }};
  run = testSkill("skill-a1", btn({{}}));
  release(); await run;
  must(out.innerHTML.includes("A 的回复") && !out.hidden, "same chat: the result shows");
}})().catch(e => {{ console.error(e.stack || e); process.exit(1); }});
""")

    def test_remove_button_has_no_plugin_name_in_its_code(self):
        run_ui_js(self, """
const d = { chat: "c", name: "家", is_group: false, proactive_enabled: true, profile: {}, available_plugins: [],
            plugins: { "skill-x": { id: "skill-x", name: "x'); alert(1); ('", category: "技能", reply_tool: true,
                                    description: "d", raw_enabled: true, enabled: true, params: {}, overrides: {}, param_meta: {} } } };
state.config = { skills: [], skill_limits: { text_ext: [".md"], description: 1, body: 1 }, sources: [] };
const pg = viewPluginPage(d, "skill-x");
must(pg.includes(`onclick="removeChatPlugin('skill-x', this)"`), "remove passes the id only: " + pg);
""")


class TestSkillsInReplies(SkillCase):
    def test_reply_model_gets_skill_tools_only_in_the_chat_that_has_them(self):
        self.put("home-recipes", {"SKILL.md": MD})
        td, st = temp_store(self)
        cfg = {"reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600, "max_per_minute": 6,
                         "stop_file": os.path.join(td, "STOP")},
               "group": {"auto": False}, "summary": {"auto": False}, "llm": {"system_prompt": "sys"},
               "stt": {"provider": "openai"}}
        sent, seen = [], {}
        sender = fake_transport(send_text=lambda to, text: (
            sent.append((to, text)) or {"client_msg_id": len(sent), "task_id": len(sent), "detail": "ok"}))
        pipe = Pipeline(cfg, st, sender, profiles={CHAT: {"plugins": {"skill-home-recipes": True}},
                                                   "wxid_other": {"plugins": {"skill-home-recipes": False}}})

        def fake_reply(lcfg, history, **kw):
            seen[history[-1]["text"]] = ([t["name"] for t in kw.get("tools") or []], kw.get("extra") or "",
                                         kw.get("max_tool_rounds"))
            return "好的"

        now = int(time.time())
        with patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply):
            for i, chat in enumerate((CHAT, "wxid_other"), 1):
                pipe.on_message({"chat": chat, "local_id": i, "time": now, "type": "text", "text": f"今晚吃什么 {i}",
                                 "is_group": False, "sender": chat, "sender_name": "甲", "reply": "always", "is_self": False})
            end = time.time() + 5
            while len(sent) < 2 and time.time() < end:
                time.sleep(0.03)
        tools_on, extra_on, rounds_on = seen["今晚吃什么 1"]
        self.assertIn("use_skill", tools_on)
        self.assertIn("home-recipes（家常菜谱）", extra_on)
        self.assertEqual(rounds_on, 4)
        tools_off, extra_off, rounds_off = seen["今晚吃什么 2"]
        self.assertNotIn("use_skill", tools_off)
        self.assertNotIn("家常菜谱", extra_off)
        self.assertIsNone(rounds_off)

    def test_svg_skill_and_send_svg_offered_together(self):
        skills.install_example("svg-drawing")
        td, st = temp_store(self)
        cfg = {"reply": {"debounce_seconds": 0.05, "history_hours": 12, "max_age_seconds": 600, "max_per_minute": 6,
                         "stop_file": os.path.join(td, "STOP")},
               "group": {"auto": False}, "summary": {"auto": False}, "llm": {"system_prompt": "sys"},
               "stt": {"provider": "openai"}, "svg": {"enabled": True}}
        sent, seen = [], {}
        sender = fake_transport(
            send_text=lambda to, text: (sent.append((to, text)) or {"client_msg_id": 1, "task_id": 1, "detail": "ok"}),
            send_image=lambda to, data, **kw: (sent.append((to, len(data))) or {"client_msg_id": 2, "detail": "ok"}),
        )
        pipe = Pipeline(cfg, st, sender, profiles={CHAT: {"plugins": {"svg": True, "skill-svg-drawing": True}}})

        def fake_reply(lcfg, history, **kw):
            seen["tools"] = [t["name"] for t in kw.get("tools") or ()]
            seen["rounds"] = kw.get("max_tool_rounds")
            seen["extra"] = kw.get("extra") or ""
            opened = kw["tool_handlers"]["use_skill"](name="svg-drawing")
            self.assertIn("charts.md", opened["files"])
            chart_guide = kw["tool_handlers"]["read_skill_file"](name="svg-drawing", path="charts.md", offset=None)
            self.assertIn("63.66", chart_guide["content"])
            return "画好了"

        now = int(time.time())
        with patch("wxbot.app.pipeline.prompts.reply", side_effect=fake_reply):
            pipe.on_message({"chat": CHAT, "local_id": 1, "time": now, "type": "text", "text": "画张占比图",
                             "is_group": False, "sender": CHAT, "sender_name": "甲", "reply": "always", "is_self": False})
            end = time.time() + 5
            while not sent and time.time() < end:
                time.sleep(0.03)
        self.assertEqual(seen["rounds"], skills.TOOL_ROUNDS)  # open + read + draw + one retry
        for tool_name in ("use_skill", "read_skill_file", "send_svg"):
            self.assertIn(tool_name, seen["tools"])
        self.assertIn("send_svg 时必用", seen["extra"])  # the skill's own description is what points at it


if __name__ == "__main__":
    unittest.main()
