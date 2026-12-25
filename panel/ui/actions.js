// Buttons: facts, episodes, reminders, watches, plugins.
// ---- Actions ----
async function refresh() {
  await loadChats(true);
  if (state.view === "system") await selectSystem();
  else if (state.view === "chat" && state.sel) await selectChat(state.sel);
}

// a box that has to be filled in first: say so, and put the caret there
function missing(box, msg) {
  toast(msg);
  $(box)?.focus?.();
}

async function addFact() {
  if (!$("#fContent").value.trim()) return missing("#fContent", "请填写要记住的内容");
  try {
    await api("/api/agent/fact", {
      action: "add", chat: state.detail.chat, category: $("#fCat").value, subject: $("#fSubj").value,
      content: $("#fContent").value, valid_until: $("#fExp").value,
    });
    toast("已添加核心记忆");
    await refresh();
  } catch (e) { toast("添加失败：" + e.message); }
}

async function editFact(id) {
  const chat = state.detail?.chat;
  const f = state.detail?.facts?.find(x => x.id === id);
  if (!f) return;
  const content = await uiPrompt({
    title: "修改记忆内容",
    body: f.subject ? `主体：${f.subject}` : "",
    value: f.content,
    multiline: true,
    rows: 3,
    okText: "保存",
  });
  if (content === null || !content.trim()) return;
  try {
    await api("/api/agent/fact", { action: "update", id, chat, content: content.trim() });
    toast("已更新");
    await refresh();
  } catch (e) { toast("保存失败：" + e.message); }
}

async function factAct(action, id) {
  try { await api("/api/agent/fact", { action, id, chat: state.detail.chat }); toast(action === "archive" ? "已归档" : "已恢复"); await refresh(); }
  catch (e) { toast("操作失败：" + e.message); }
}

// Deleting a row of a list: it asks first, naming the row and what does less, since nothing brings it back
async function delRow(title, body, url, payload) {
  if (!(await uiConfirm({ title, body, okText: "删除", danger: true }))) return false;
  try { await api(url, { action: "delete", ...payload }); }
  catch (e) { toast("删除失败：" + e.message); return false; }
  toast("已删除");
  await refresh();
  return true;
}

function delFact(id) {
  const f = state.detail?.facts?.find(x => x.id === id);
  return delRow("删除这条记忆？", `${f ? `「${f.content}」\n` : ""}删除后找不回来；只是不想再带进回复，用「归档」就行。`,
    "/api/agent/fact", { id, chat: state.detail.chat });
}

// what an extraction did (wxbot/features/memory.py extract_chat), in words
const EXTRACT_SKIPPED = { not_enabled: "这个会话没开长期记忆", chat_off: "这个会话关着", busy: "机器人正在整理，稍后再试",
                          no_new_messages: "没有还没整理过的消息" };
function extractText(r) {
  if (r.skipped) return EXTRACT_SKIPPED[r.skipped] || `没有整理：${r.skipped}`;
  const n = (k, word) => r[k] ? `${word} ${r[k]} 条` : "";
  const did = [r.episode ? "记下一段经历" : "", n("facts_added", "新增记忆"), n("facts_updated", "更新记忆"),
               n("facts_archived", "归档记忆"), n("reminders_added", "记下提醒")].filter(Boolean);
  return did.length ? `整理完成：${did.join("、")}` : "整理完成，没有值得记的新内容";
}

async function runExtract(btn) {
  btn.disabled = true; btn.textContent = "提取中…";
  try {
    const r = await api("/api/agent/extract", { chat: state.detail.chat });
    toast(extractText(r.result), { ms: 4000 });
    await refresh();
  } catch (e) { toast("提取失败：" + e.message); }
  finally { btn.disabled = false; btn.textContent = "立即提取未处理消息"; }
}

async function runSearch() {
  try {
    const q = $("#sQ").value, spk = $("#sSpk").value, days = $("#sDays").value;
    const res = await api(`/api/agent/search?c=${encodeURIComponent(state.detail.chat)}&q=${encodeURIComponent(q)}&speaker=${encodeURIComponent(spk)}&days=${encodeURIComponent(days)}`);
    state.searchRes = { ...res, q, spk, days };  // what was asked stays in the boxes, to be changed and asked again
    renderTab();
    $("#sQ")?.focus();
  } catch (e) { toast("搜索失败：" + e.message); }
}

function delEpisode(id) {
  const e = state.detail?.episodes?.find(x => x.id === id);
  return delRow(e ? `删除「${e.title}」？` : "删除这段日志？", "只删这段摘要，原来的聊天记录还能搜到。删除后找不回来。", "/api/agent/episode", { id });
}

async function addReminder() {
  const rep = $("#rRep").value;
  if (!$("#rTitle").value.trim()) return missing("#rTitle", "请填写提醒的事项");
  if (rep === "none" && !$("#rOnce").value.trim()) return missing("#rOnce", "请选好触发时间");
  if (rep === "yearly" && !$("#rMonth").value) return missing("#rMonth", "请填写是几月");
  if (["yearly", "monthly"].includes(rep) && !$("#rDay").value) return missing("#rDay", "请填写是几号");
  if (rep === "cron" && !$("#rCron").value.trim()) return missing("#rCron", "请填写 cron 表达式");
  const [hh, mm] = ($("#rTime").value || "08:00").split(":").map(x => parseInt(x, 10) || 0);
  try {
    await api("/api/agent/reminder", {
      action: "add", chat: state.detail.chat, kind: $("#rKind").value, calendar_type: $("#rCal").value,
      repeat_type: rep, title: $("#rTitle").value, target_who: $("#rWho").value,
      trigger_local: $("#rOnce").value, month: $("#rMonth").value || 1, day: $("#rDay").value || 1,
      is_leap: $("#rLeap").checked,
      weekday: $("#rWd").value, hour: hh, minute: mm, advance_days: $("#rAdv").value,
      cron_expr: $("#rCron").value,
      allow_quiet_hours: $("#rQuiet").checked, look_up: $("#rLook").checked,
    });
    toast("已添加提醒");
    await refresh();
  } catch (e) { toast("添加失败：" + e.message); }
}

const toggleReminder = (id, input) => flip(input, async on => {
  await api("/api/agent/reminder", { action: "toggle", id, chat: state.detail.chat });
  toast(on ? "已启用提醒" : "已停用提醒");
  await refresh();
});

function delReminder(id) {
  const r = state.detail?.reminders?.find(x => x.id === id);
  return delRow(r ? `删除「${r.title}」？` : "删除这条提醒？",
    `删除后找不回来。${r?.status === "pending" ? (r.repeat_rule ? "以后每次都不再提醒；" : "") + "只想先停一停，关掉它的开关就行。" : ""}`,
    "/api/agent/reminder", { id, chat: state.detail.chat });
}

// the form above the list, filled with one row of it: saving writes that row again (its code stays)
function editMarket(id) {
  const x = state.detail?.watch_items?.find(w => w.id === id);
  if (!x) return;
  const p = x.params || {};
  for (const [box, v] of [["#mSym", x.item_key], ["#mLbl", x.label], ["#mPct", p.change_pct], ["#mAbove", p.target_above],
                          ["#mBelow", p.target_below]]) $(box).value = v ?? "";
  $("#mSym").readOnly = true;
  $("#mCancel").hidden = false;
  $("#mSave").textContent = "保存";
  $("#mPct").focus();
}

async function saveMarket() {
  if (!$("#mSym").value.trim()) return missing("#mSym", "请填写股票代码");
  const params = {};
  if ($("#mPct").value) params.change_pct = parseFloat($("#mPct").value);
  if ($("#mAbove").value) params.target_above = parseFloat($("#mAbove").value);
  if ($("#mBelow").value) params.target_below = parseFloat($("#mBelow").value);
  const cur = $("#mSym").readOnly ? state.detail.watch_items.find(w => w.watcher === "market" && w.item_key === $("#mSym").value) : null;
  try {
    await api("/api/agent/watch", {
      action: "upsert", chat: state.detail.chat, watcher: "market",
      item_key: $("#mSym").value, label: $("#mLbl").value, params, enabled: cur ? cur.enabled : true,
    });
    toast(cur ? "已保存" : "已添加自选标的");
    await refresh();
  } catch (e) { toast((cur ? "保存失败：" : "添加失败：") + e.message); }
}

async function addNews() {
  if (!$("#nKey").value.trim()) return missing("#nKey", "请填写关键词或 RSS 链接");
  try {
    await api("/api/agent/watch", { action: "upsert", chat: state.detail.chat, watcher: "news", item_key: $("#nKey").value });
    toast("已添加新闻关注");
    await refresh();
  } catch (e) { toast("添加失败：" + e.message); }
}

const toggleWatch = (id, input) => flip(input, async enabled => {
  await api("/api/agent/watch", { action: "toggle", id, enabled });
  input.closest("tr").classList.toggle("off", !enabled);  // refresh() leaves the tab alone while it has unsaved edits
  await refresh();
});

async function setWatchWho(id, key, add) {
  const x = state.detail?.watch_items?.find(w => w.id === id), m = state.detail?.members?.find(p => p.id === key);
  if (!x || !key || (add && !m)) return;
  const who = x.params?.who || [];
  try {
    await api("/api/agent/watch", { action: "who", id,
      who: add ? [...who, { id: m.id, name: m.name }] : who.filter(p => (p.id || p.name) !== key) });
  } catch (e) {
    toast("没改成：" + e.message);
  }
  await refresh();
}

async function delWatch(id) {
  const x = state.detail?.watch_items?.find(w => w.id === id);
  const name = x ? x.label || x.item_key : "";
  if (!(await delRow(x ? `删除「${name}」${x.watcher === "fortune" ? "的生辰档案" : ""}？` : "删除这一项？",
    "删除后找不回来；只想先停一停，关掉它的开关就行。", "/api/agent/watch", { id }))) return;
  const editing = state.fortuneEdit?.id === id;
  if (editing) { state.fortuneEdit = null; fortuneFormSaved(); }
  if (editing || (typedIn("fForm") && !hasUnsavedFields())) renderTab();  // refresh() leaves a page with typing alone; the list changed
}

function syncFortuneForm() {
  const cal = $("#fCal")?.value || "solar";
  const leapWrap = $("#fLeapWrap");
  if (leapWrap) leapWrap.style.display = cal === "lunar" ? "inline-flex" : "none";
  const leapEl = $("#fLeap");
  if (leapEl && cal !== "lunar") leapEl.checked = false;
  const timeEl = $("#fTime");
  if (timeEl) timeEl.disabled = Boolean($("#fTimeUnknown")?.checked);
}

// open profile `id` in the form (null: a blank one). The form is drawn from state.fortuneEdit; what was typed goes.
function openFortuneForm(id) {
  state.fortuneEdit = id == null ? null : { chat: state.detail.chat, id };
  fortuneFormSaved();
  renderTab();
}
const fortuneFormSaved = () => { const f = $("#fForm"); if (f) f.dataset.dirty = "0"; };

function editFortuneProfile(id) {
  if (!(state.detail?.watch_items || []).some(w => w.id === id && w.watcher === "fortune")) return;
  return afterConfirm(confirmLeaveDirty({ body: "表单里有还没保存的内容，换成另一份档案后会丢失。" }), () => {
    openFortuneForm(id);
    $("#fName")?.focus?.();
    return true;
  });
}

const cancelFortuneEdit = () => openFortuneForm(null);

async function saveFortuneProfile() {
  const chat = state.detail?.chat;
  if (!chat) return;
  const editIdRaw = $("#fEditId")?.value;
  const editId = editIdRaw ? parseInt(editIdRaw, 10) : (state.fortuneEdit?.chat === chat ? state.fortuneEdit.id : null);
  const name = ($("#fName")?.value || "").trim();
  if (!name) return missing("#fName", "请填写姓名");
  if (name.length > 32) return missing("#fName", "姓名最多 32 个字符");
  const bind = ($("#fBind")?.value || "").trim();
  const calendar = $("#fCal")?.value === "lunar" ? "lunar" : "solar";
  const is_leap = calendar === "lunar" && Boolean($("#fLeap")?.checked);
  const dateStr = ($("#fDate")?.value || "").trim();
  const dm = dateStr.match(/^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$/);
  if (!dm) return missing("#fDate", "请填写有效的出生日期（格式 YYYY-MM-DD，如 1995-08-15）");
  const year = parseInt(dm[1], 10), month = parseInt(dm[2], 10), day = parseInt(dm[3], 10);
  if (year < 1900 || year > 2100 || month < 1 || month > 12 || day < 1 || day > 31) return missing("#fDate", "出生日期超出有效范围（年份 1900–2100）");
  const timeUnknown = Boolean($("#fTimeUnknown")?.checked);
  const timeStr = timeUnknown ? "" : ($("#fTime")?.value || "").trim().replace("：", ":");
  let time_known = false, hour = null, minute = null;
  if (!timeUnknown && timeStr) {
    const tm = timeStr.match(/^(\d{1,2}):(\d{2})$/);
    if (!tm) return missing("#fTime", "请填写有效的出生时间（格式 HH:MM，如 14:30），或勾选「时辰未知」");
    hour = parseInt(tm[1], 10);
    minute = parseInt(tm[2], 10);
    if (hour < 0 || hour > 23 || minute < 0 || minute > 59) return missing("#fTime", "出生时间须在 00:00 至 23:59 之间");
    time_known = true;
  }
  const rawGender = $("#fGender")?.value || "unknown";
  const gender = ["male", "female", "unknown"].includes(rawGender) ? rawGender : "unknown";
  const birth_place = ($("#fPlace")?.value || "").trim();
  const allow_lookup = Boolean($("#fAllowLookup")?.checked);
  const normName = name.replace(/\s+/g, " ").toLowerCase();
  const item_key = bind ? `sender:${bind}` : `name:${normName}`;
  const params = {
    name,
    sender_id: bind,
    allow_lookup,
    calendar,
    year,
    month,
    day,
    is_leap,
    hour,
    minute,
    time_known,
    gender,
    birth_place,
    source: "panel",
  };
  const cur = editId ? (state.detail?.watch_items || []).find(w => w.id === editId) : null;
  try {
    await api("/api/agent/watch", {
      action: "upsert",
      ...(editId ? { id: editId } : {}),
      chat,
      watcher: "fortune",
      item_key,
      label: name,
      params,
      ...(cur ? { enabled: Boolean(cur.enabled) } : {}),
    });
    state.fortuneEdit = null;
    fortuneFormSaved();
    toast(editId ? "已更新生辰档案" : "已保存生辰档案");
    await refresh();
  } catch (e) {
    toast("保存失败：" + e.message, { ms: 4000 });
  }
}

async function addGenericWatch(pid) {
  const kEl = document.getElementById("wKey_" + pid);
  const lEl = document.getElementById("wLbl_" + pid);
  try {
    await api("/api/agent/watch", {
      action: "upsert", chat: state.detail.chat, watcher: pid,
      item_key: kEl ? kEl.value : "", label: lEl ? lEl.value : "",
    });
    toast("已添加监控项");
    await refresh();
  } catch (e) { toast("添加失败：" + e.message); }
}

// a chat's plugins (/api/agent/config/chat/plugin): serialized with writeConfig; adding or removing redraws, switching doesn't
const pluginAction = (action, pid, extra = {}) =>
  serializeWrite(() => api("/api/agent/config/chat/plugin", { action, chat: state.detail.chat, plugin: pid, ...extra }));

// the page stays on 添加插件, so several can be added in a row; the list on the left marks each new one (plugNew)
async function addChatPlugin(pid, btn) {
  if (!(await confirmLeaveDirty({ body: "当前页面有未保存的修改，添加插件会刷新视图并丢失这些修改。", okText: "继续添加" }))) return;
  const { chat, available_plugins = [], proactive_enabled } = state.detail;
  const needPro = !proactive_enabled && !available_plugins.find(p => p.id === pid)?.reply_tool;  // a reply tool (地图) needs no 主动消息
  btn.disabled = true;
  try {
    const res = await pluginAction("add", pid, { enable_proactive: needPro });
    state.plugSel = { chat, id: PLUG_ADD };
    if (state.view === "chat" && state.sel === chat && state.tab === "plugins") plugNew.add(pid);  // not once another page is open
    await applyConfigResult(res, { force: true, msg: needPro ? "已添加插件，并打开了这个会话的主动消息" : "已添加插件" });
    [...document.querySelectorAll("#body .sys-nav-item")].find(x => x.dataset.plug === pid)?.scrollIntoView({ block: "nearest" });
  } catch (e) {
    toast("添加插件失败：" + e.message);
    btn.disabled = false;
  }
}

async function removeChatPlugin(pid, btn) {
  const { chat } = state.detail;
  const name = state.detail.plugins[pid]?.name || pid;  // not in the onclick: a skill's name is anyone's text
  if (!(await uiConfirm({
    title: `移除插件「${name}」？`,
    body: `将从「${state.detail.name}」移除此插件，移除后可随时重新添加。`,
    okText: "移除",
    danger: true,
  }))) return;
  btn.disabled = true;
  try {
    const res = await pluginAction("remove", pid);
    plugNew.delete(pid);
    state.plugSel = { chat, id: PLUG_ADD };  // where it can be added again, not some other plugin's page
    await applyConfigResult(res, { force: true, msg: "已移除插件" });
  } catch (e) {
    toast("移除插件失败：" + e.message);
    btn.disabled = false;
  }
}

// in place, so a Dry Run's output and a half-typed watch item on the tab stay
const toggleChatPlugin = (pid, input) => flip(input, async enabled => {
  const res = await pluginAction("toggle", pid, { enabled });
  state.config = res.config;
  if (res.detail.chat === state.sel) state.detail = res.detail;  // not if another chat was opened meanwhile
  input.closest(".card").classList.toggle("off", !enabled);
  redrawPlugNav();
  syncToast(res, enabled ? "已启用插件" : "已暂停插件");
});

async function enableProactiveForChat(btn) {
  btn.disabled = true;
  try {
    await applyConfigResult(await writeConfig("chat", { updates: { proactive: true } }), { force: true, msg: "已开启主动提醒" });
  } catch (e) {
    toast("开启失败：" + e.message);
    btn.disabled = false;
  }
}

async function testPlugin(pid, btn) {
  const oldText = btn.textContent;
  btn.disabled = true; btn.textContent = "试运行中…";
  try {
    const r = await api("/api/agent/plugin/test", { chat: state.detail.chat, plugin: pid });
    const n = (r.matched_events || []).length;
    const extra = r.in_window === false ? "（当前不在通勤监控时段，以下为实时状态预览）" : "";
    toast(`试运行完成，命中 ${n} 条事件${extra}`);
    await selectChat(state.sel);
    const out = document.getElementById("pTestOut_" + pid);
    if (out) { out.hidden = false; out.textContent = JSON.stringify(r, null, 2); }
  } catch (e) { toast("试运行失败：" + e.message); }
  finally { btn.disabled = false; btn.textContent = oldText; }
}
