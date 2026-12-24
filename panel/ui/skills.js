// Skills (wxbot/features/skills.py): data/skills/<name>/SKILL.md + text files, each a per-chat plugin `skill-<name>`.
// 系统设定 → 提醒与插件 lists them (the first few, then 全部技能), opens one to edit its text and files, and makes new
// ones (blank, a pasted SKILL.md, or an imported zip / folder). A chat's 插件 page adds them and tries one sentence.

const SKILL_STYLE = [UI_ICONS.book, "#AF52DE"];
const SKILL_SHOWN = 5;  // rows on 提醒与插件 before the rest fold into 全部技能
const SKILL_TEMPLATE = "---\nname: home-recipes\ntitle: 家常菜谱\ndescription: 有人问某道菜怎么做、今天吃什么时用\n---\n\n## 回答时\n- …";

const isSkillId = id => String(id).startsWith("skill-");
const skillUsers = id => (state.chats || []).filter(x => (x.plugins || []).includes(id));
const skillOf = name => (state.config?.skills || []).find(s => s.name === name);
const skillLimits = () => state.config.skill_limits;
const fmtBytes = n => n < 1000 ? `${n} B` : `${(n / 1000).toFixed(n < 10000 ? 1 : 0)} KB`;
const formVal = id => $("#" + id)?.value ?? "";
// a form (#id) with typing not saved yet: a redraw of the page draws that typing again, not the saved text
const typedIn = id => $("#" + id)?.dataset.dirty === "1" ? $("#" + id) : null;
// a whole-row button (新建、保存、删除…)
const actRow = (label, onclick, cls = "tint") =>
  `<div class="set-row center-act ${cls}" role="button" tabindex="0" onclick="${onclick}">${label}</div>`;

function skillRow(s) {
  const n = skillUsers(s.id).length;
  const value = s.error ? '<span class="dot red"></span><span class="set-val err">格式有误</span>'
    : `<span class="set-val${s.warning ? " warn" : ""}">${n ? `${n} 个会话` : "未使用"}</span>`;
  return navRowHtml(`skill:${s.name}`, esc(s.label), esc(s.error || s.description), value,
    { icon: iconBadge(PLUGIN_STYLE, s.id, "", "", Boolean(s.error)) });
}

// the 技能 group on 提醒与插件
function skillsSection(c) {
  const list = c.skills;
  const rows = list.length
    ? list.slice(0, SKILL_SHOWN).map(skillRow).join("")
      + (list.length > SKILL_SHOWN ? moreHtml("proactive|skills", `全部技能（${list.length} 个）`, list.map(skillRow).join(""), "全部技能") : "")
    : rowHtml('<span class="set-title muted-title">还没有技能</span>', "");
  return secHtml("技能", rows + actRow("新建或导入技能", "openSub('newskill:')"),
    "技能是写给回复模型的做法和资料，放在 <code>data/skills/</code>（SKILL.md 加参考文件，和 Agent Skills 的格式一样）。"
    + "只读文本，不执行脚本。要给某个会话用，在该会话的「插件」页添加。");
}

// Run a button's action: the button is off meanwhile, and a failure is a toast
async function busy(btn, failMsg, fn) {
  if (btn.classList.contains?.("off")) return;  // pressed again from the keyboard
  btn.classList.add("off");
  try { await fn(); } catch (e) { toast(`${failMsg}：${e.message}`); } finally { btn.classList.remove("off"); }
}

// A skill change: `then(answer)` sets where the page goes, then the page is drawn again from the new config
async function skillAction(body, msg, then = () => {}) {
  const r = await api("/api/agent/skill", body);
  if (r.skill) state.skill = r.skill;
  then(r);
  applyConfigResult(r, { force: true, quiet: true });
  toast(typeof msg === "function" ? msg(r) : msg);
}

// ---- one skill's page ----
async function loadSkill(name) {
  if (state.skillLoading === name) return;
  state.skillLoading = name;
  try { state.skill = (await api("/api/agent/skill?name=" + encodeURIComponent(name))).skill; }
  catch (e) { state.skill = { name, loadError: e.message }; }
  state.skillLoading = null;
  if (state.view === "system" && state.sub === `skill:${name}`) renderSystemTab();
}

function skillCount(el, max) {
  el.nextElementSibling.textContent = `${el.value.length} / ${max} 字`;
}

const countedTa = (id, value, max, cls = "grow", rows = 2) =>
  `<textarea class="ios-ta ${cls}" id="${id}" rows="${rows}" spellcheck="false" oninput="skillCount(this, ${max})">${esc(value)}</textarea>`
  + `<div class="field-note" style="text-align:right">${value.length} / ${max} 字</div>`;

function skillFields(s, ids) {
  const lim = skillLimits();
  return secHtml("基本信息",
      infoRow("显示名", `<input class="ios-field" id="${ids.title}" style="width:220px" value="${esc(s.title)}" placeholder="${esc(s.name || "不填就用名称")}">`,
        "面板里显示的名字，不填就用名称")
      + rowHtml(`<div class="set-title-row"><span class="set-title">什么时候用</span>${keyHtml("description")}</div>`
        + helpHtml("模型只看得到这一句来决定要不要打开这个技能：写清楚“遇到什么问题时用”"),
        countedTa(ids.desc, s.description, lim.description), "stack"))
    + secHtml("正文（SKILL.md）", `<div class="set-row stack">${countedTa(ids.body, s.body, lim.body, "mono", 16)}</div>`,
      "写给模型的做法：它打开这个技能时读到的就是这段。长的资料放进附带文件，正文里写清什么时候去读哪个。");
}

function skillFileRows(s) {
  const edit = state.skillFile?.name === s.name ? state.skillFile : null;
  const typed = typedIn("skFileEdit")?.dataset.path === edit?.path;
  const editor = `<div class="set-row stack sk-form" id="skFileEdit" data-path="${esc(edit?.path)}" data-dirty="${typed ? 1 : 0}"
      oninput="this.dataset.dirty='1'">
    <div class="set-l"><div class="set-lbl"><div class="set-title-row"><span class="set-title">${esc(edit?.path)}</span></div></div></div>
    <textarea class="ios-ta mono" id="skFileText" rows="12" spellcheck="false">${esc(typed ? formVal("skFileText") : edit?.text)}</textarea>
    <div style="display:flex;gap:8px;justify-content:flex-end"><button type="button" class="ios-btn" onclick="closeSkillFile()">取消</button>
    <button type="button" class="ios-btn pri" onclick="saveSkillFile(this)">保存文件</button></div></div>`;
  const rows = s.files.map(f => edit?.path === f.path ? editor
    : infoRow(f.path, `<span class="set-val">${fmtBytes(f.size)}</span>
        <button type="button" class="ios-btn" data-path="${esc(f.path)}" onclick="openSkillFile(this)">编辑</button>
        <button type="button" class="ios-btn danger" data-path="${esc(f.path)}" onclick="deleteSkillFile(this)">删除</button>`));
  if (edit && !s.files.some(f => f.path === edit.path)) rows.push(editor);  // a new file
  return rows.join("") + actRow("新建文本文件", "newSkillFile()") + actRow("上传文件", "$('#skUpload').click()")
    + `<input type="file" id="skUpload" multiple hidden accept="${skillLimits().text_ext.join(",")}" onchange="uploadSkillFiles(this)">`;
}

function skillPage(name) {
  const s = state.skill?.name === name ? state.skill : null;
  if (!s) { loadSkill(name); return '<div class="empty">加载中…</div>'; }
  if (s.loadError) return `<div class="warnbox">${esc(s.loadError)}</div>`;
  const users = skillUsers(s.id);
  const typed = typedIn("skForm")?.dataset.skill === s.name;
  const shown = typed ? { ...s, title: formVal("skTitle"), description: formVal("skDesc"), body: formVal("skBody") } : s;
  return `${s.error ? `<div class="warnbox">这个技能现在用不了：${esc(s.error)}。改好保存后就能挂到会话上。</div>` : ""}
    ${s.warning ? `<div class="warnbox">${esc(s.warning)}</div>` : ""}
    ${pageHead(s.label, `${s.id} · 改完点保存，下一条回复就用新的`)}
    <div class="sk-form" id="skForm" data-skill="${esc(s.name)}" data-dirty="${typed ? 1 : 0}" oninput="this.dataset.dirty='1'">
      ${skillFields(shown, { title: "skTitle", desc: "skDesc", body: "skBody" })}
      ${secHtml("", actRow("<b>保存</b>", "saveSkill(this)"))}
    </div>
    ${secHtml("附带文件", skillFileRows(s),
      `模型用 read_skill_file 按需读这些文件。只收文本文件：${skillLimits().text_ext.join(" ")}。`)}
    ${secHtml("用在这些会话", users.length
      ? users.map(x => rowHtml(`<div class="set-title-row"><span class="set-title">${esc(x.name || x.chat)}</span></div>`, CHEV_SVG, "nav-row",
          `role="button" tabindex="0" data-chat="${esc(x.chat)}" onclick="goChatPlugin(this.dataset.chat, state.skill.id)"`)).join("")
      : rowHtml('<span class="set-title muted-title">还没有会话用它</span>', ""),
      "在会话的「插件」页添加、暂停或移除，也能在那里试一句话。")}
    ${secHtml("", actRow("删除技能", "deleteSkill(this)", "danger"),
      `删除后移到 <code>data/skills/.trash/</code>${users.length ? `，同时从用它的 ${users.length} 个会话里移除` : ""}。`)}`;
}

// The buttons on a skill's page act on the open one (state.skill); a file's path is its button's data-path.
function saveSkill(btn) {
  return busy(btn, "保存失败", () => skillAction({ action: "save", name: state.skill.name, title: formVal("skTitle"),
    description: formVal("skDesc"), body: formVal("skBody") }, "已保存技能", () => { $("#skForm").dataset.dirty = "0"; }));
}

async function deleteSkill(btn) {
  const s = state.skill, n = skillUsers(s.id).length;
  if (!(await uiConfirm({
    title: `删除技能「${s.label}」？`,
    body: `${n ? `会同时从正在使用的 ${n} 个会话里移除，` : ""}文件夹将移到 data/skills/.trash/。`,
    okText: "删除技能",
    danger: true,
  }))) return;
  return busy(btn, "删除失败", () => skillAction({ action: "delete", name: s.name }, "已删除技能", resetNav));
}

// the file being edited in place: {name, path, text}; one at a time
const leaveSkillFile = () => !typedIn("skFileEdit") || confirmDiscard({
  title: "放弃未保存的文件修改？",
  body: "正在编辑的附带文件尚未保存，离开后这些修改将会丢失。",
  okText: "放弃修改",
});

async function openSkillFile(btn) {
  const { name } = state.skill, { path } = btn.dataset;
  if (!(await leaveSkillFile())) return;
  return busy(btn, "打开文件失败", async () => {
    const r = await api(`/api/agent/skill/file?name=${encodeURIComponent(name)}&path=${encodeURIComponent(path)}`);
    state.skillFile = { name, path, text: r.text };
    renderSystemTab();
  });
}

async function newSkillFile() {
  if (!(await leaveSkillFile())) return;
  const raw = await uiPrompt({
    title: "新建文本文件",
    body: "输入文件名或相对路径，保存后模型可按需读取。",
    placeholder: "如 recipes.md、notes/menu.csv",
    mono: true,
    okText: "新建",
  });
  const path = (raw || "").trim();
  if (!path) return;
  state.skillFile = { name: state.skill.name, path, text: "" };
  renderSystemTab();
}

function closeSkillFile() { state.skillFile = null; renderSystemTab(); }

function saveSkillFile(btn) {
  const f = state.skillFile;
  return busy(btn, "保存文件失败", () => skillAction(
    { action: "write_file", name: f.name, path: f.path, text: formVal("skFileText") }, `已保存 ${f.path}`,
    () => { state.skillFile = null; }));
}

async function deleteSkillFile(btn) {
  const { path } = btn.dataset;
  if (!(await uiConfirm({
    title: `删除文件「${path}」？`,
    body: "该附带文件将从技能目录中删除。",
    okText: "删除",
    danger: true,
  }))) return;
  return busy(btn, "删除文件失败", () => skillAction({ action: "delete_file", name: state.skill.name, path }, `已删除 ${path}`,
    () => { if (state.skillFile?.path === path) state.skillFile = null; }));
}

async function uploadSkillFiles(input) {
  const { name } = state.skill;
  const have = new Set(state.skill.files.map(f => f.path));
  const files = [...input.files];
  input.value = "";
  const picked = [];
  for (const f of files) {
    if (!have.has(f.name) || await uiConfirm({
      title: `替换已有文件「${f.name}」？`,
      body: "同名文件已存在，继续上传将覆盖原有内容。",
      okText: "替换",
      danger: true,
    })) {
      picked.push(f);
    }
  }
  const write = async f => ({ action: "write_file", name, path: f.name, text: await f.text() });
  try {
    for (const f of picked.slice(0, -1)) await api("/api/agent/skill", await write(f));
    if (picked.length) await skillAction(await write(picked.at(-1)), `已上传 ${picked.length} 个文件`);
  } catch (e) { toast("上传失败：" + e.message); }
}

async function goChatPlugin(chat, pid) {
  if (!(await confirmLeaveDirty())) return;
  state.tab = "plugins";
  store("agentTab", "plugins");
  state.plugSel = { chat, id: pid };
  await selectChat(chat, "page");
}

// ---- 新建或导入技能 ----
const NEW_MODES = { blank: "从空白新建", paste: "粘贴 SKILL.md", import: "导入 zip / 文件夹" };

function setSkillNewMode(mode) {
  return afterConfirm(confirmLeaveDirty(), () => {
    state.skillNewMode = mode;
    renderSystemTab();
    return true;
  });
}

function skillExamplesHtml() {
  const list = state.config?.skill_examples || [];
  if (!list.length) return "";
  const rows = list.map(s => infoRow(s.label,
    skillOf(s.name) ? '<span class="set-val">已添加</span>'
      : `<button type="button" class="ios-btn tint" data-name="${esc(s.name)}" onclick="installExampleSkill(this)">添加</button>`,
    s.description)).join("");
  return secHtml("自带示例", rows, "点「添加」复制到 <code>data/skills/</code>，之后可自由修改，并在会话的「插件」页启用。");
}

function newSkillPage() {
  const mode = state.skillNewMode || "blank";
  const seg = `<div class="ios-seg" style="margin-bottom:14px">${Object.entries(NEW_MODES).map(([m, l]) =>
    `<button type="button" class="${m === mode ? "on" : ""}" onclick="setSkillNewMode('${m}')">${esc(l)}</button>`).join("")}</div>`;
  const body = {
    blank: () => secHtml("名称", infoRow("名称", `<input class="ios-field mono" id="nkName" style="width:220px" placeholder="home-recipes">`,
        "小写字母、数字和连字符；会成为插件 id（skill-名称）和文件夹名，建好后不能改"))
      + skillFields({ name: "", title: "", description: "", body: "" }, { title: "nkTitle", desc: "nkDesc", body: "nkBody" })
      + secHtml("", actRow("<b>创建</b>", "createSkill(this)")),
    paste: () => secHtml("SKILL.md", `<div class="set-row stack"><textarea class="ios-ta mono" id="nkText" rows="16" spellcheck="false"
        placeholder="${esc(SKILL_TEMPLATE)}"></textarea></div>`,
        "开头两行 --- 之间要有 name（小写字母、数字、连字符）和 description；title 可选。")
      + secHtml("", actRow("<b>导入</b>", "importSkill(this, { files: { 'SKILL.md': formVal('nkText') } })")),
    import: () => secHtml("导入",
      infoRow("zip 文件", `<button type="button" class="ios-btn tint" onclick="this.nextElementSibling.click()">选择 zip</button>
        <input type="file" hidden accept=".zip" onchange="importSkillZip(this)">`, "一个技能打成的 zip")
      + infoRow("文件夹", `<button type="button" class="ios-btn tint" onclick="this.nextElementSibling.click()">选择文件夹</button>
        <input type="file" hidden webkitdirectory onchange="importSkillDir(this)">`, "含 SKILL.md 的技能文件夹"),
      "SKILL.md 要在最上层，或在唯一的一个文件夹里；名称取 SKILL.md 里的 name。脚本、图片等非文本文件会跳过，不会执行。"),
  }[mode]();
  return pageHead("新建技能", "一个技能是一个文件夹：SKILL.md（什么时候用 + 做法）加可选的参考文件") + skillExamplesHtml() + seg
    + `<div class="sk-form" data-dirty="0" oninput="this.dataset.dirty='1'">${body}</div>`;
}

// make a skill (create / import), then open its page
function newSkill(btn, failMsg, body) {
  return busy(btn, failMsg, () => skillAction(body,
    r => `已创建技能「${r.skill.label}」${r.skipped?.length ? `，跳过了 ${r.skipped.length} 个非文本文件` : ""}`,
    r => { state.skillNewMode = null; state.sub = `skill:${r.skill.name}`; }));
}

const createSkill = btn => newSkill(btn, "创建失败",
  { action: "create", name: formVal("nkName").trim(), title: formVal("nkTitle"), description: formVal("nkDesc"), body: formVal("nkBody") });
const importSkill = (btn, src) => newSkill(btn, "导入失败", { action: "import", ...src });
const installExampleSkill = btn => newSkill(btn, "添加失败", { action: "install_example", name: btn.dataset.name });

async function importSkillZip(input) {
  const bytes = new Uint8Array(await input.files[0].arrayBuffer());
  input.value = "";
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return importSkill(input.previousElementSibling, { zip: btoa(bin) });
}

async function importSkillDir(input) {
  const ext = skillLimits().text_ext;
  const files = {};
  for (const f of input.files) {  // a file that isn't text goes as null: the answer says it was skipped
    const rel = f.webkitRelativePath || f.name;
    files[rel] = ext.some(x => rel.toLowerCase().endsWith(x)) ? await f.text() : null;
  }
  input.value = "";
  return importSkill(input.previousElementSibling, { files });
}

// ---- a chat's 插件 page ----
function skillPluginBody(d, pid, p) {
  const s = (state.config?.skills || []).find(x => x.id === pid);
  return `<div class="muted">${esc(pid)}${s ? ` · 正文 ${s.body_chars} 字 · ${s.file_count} 个附带文件` : ""}</div>
    <div style="margin-top:6px">${esc(p.description)}</div>
    ${s?.warning ? `<div class="warnbox" style="margin-top:8px">${esc(s.warning)}</div>` : ""}`;
}

function skillTestHtml(pid) {
  return `<div class="set-list">${rowHtml(`<div class="set-title-row"><span class="set-title">试一句话</span></div>`
      + helpHtml("用这个会话的设置空跑一次回复，看模型会不会打开这个技能、读了什么；会调用回复模型，不会发到微信"),
    `<div style="display:flex;gap:8px"><input class="ios-field" id="skTest_${esc(pid)}" style="flex:1" placeholder="比如：今晚吃什么好"
       onkeydown="if (event.key === 'Enter') this.nextElementSibling.click()">
     <button type="button" class="ios-btn pri" onclick="testSkill('${esc(pid)}', this)">运行</button></div>`, "stack")}</div>
    <div id="skTestOut_${esc(pid)}" class="pre test-out" hidden></div>`;
}

function skillTraceHtml(r) {
  const call = c => {
    const args = Object.values(c.args).filter(v => v != null).map(v => JSON.stringify(v)).join(", ");
    const note = c.error ?? `${c.tool === "use_skill" ? "读到正文" : "读到"} ${c.chars} 字`;
    return `<span class="h">→ ${esc(c.tool)}</span>(${esc(args)})  <span class="c">${esc(note)}</span>`;
  };
  return (r.calls.length ? r.calls.map(call).join("\n") : '<span class="c">没有调用技能工具</span>')
    + `\n\n回复：${r.reply ? esc(r.reply) : '<span class="c">（不回复）</span>'}`
    + `\n\n<span class="c">${r.calls.length} 次工具调用 · ${r.seconds} 秒</span>`;
}

function testSkill(pid, btn) {
  const text = formVal("skTest_" + pid).trim();
  if (!text) return toast("先写一句要试的话");
  const chat = state.detail.chat, out = $("#skTestOut_" + pid);
  return busy(btn, "试运行失败", async () => {
    const r = await api("/api/agent/skill/test", { chat, name: pid.slice("skill-".length), text });
    if (state.detail?.chat !== chat || !out.isConnected) return;  // another chat (or page) is shown now
    out.hidden = false;
    out.innerHTML = skillTraceHtml(r);
  });
}
