// Buttons: facts, episodes, reminders, watches, plugins.
// ---- Actions ----
async function refresh() {
  await loadChats(true);
  if (state.view === "system") await selectSystem();
  else if (state.view === "chat" && state.sel) await selectChat(state.sel);
}

async function addFact() {
  try {
    await api("/api/agent/fact", {
      action: "add", chat: state.detail.chat, category: $("#fCat").value, subject: $("#fSubj").value,
      content: $("#fContent").value, valid_until: $("#fExp").value,
    });
    toast("已添加核心记忆");
    await refresh();
  } catch (e) { toast("失败: " + e.message); }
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
  } catch (e) { toast("失败: " + e.message); }
}

async function factAct(action, id) {
  try { await api("/api/agent/fact", { action, id, chat: state.detail.chat }); toast("已更新"); await refresh(); }
  catch (e) { toast("失败: " + e.message); }
}

async function runExtract(btn) {
  btn.disabled = true; btn.textContent = "提取中…";
  try {
    const r = await api("/api/agent/extract", { chat: state.detail.chat });
    toast("提取完成：" + JSON.stringify(r.result));
    await refresh();
  } catch (e) { toast("提取失败: " + e.message); }
  finally { btn.disabled = false; btn.textContent = "立即提取未处理消息"; }
}

async function runSearch() {
  try {
    const q = $("#sQ").value, spk = $("#sSpk").value, days = $("#sDays").value;
    state.searchRes = await api(`/api/agent/search?c=${encodeURIComponent(state.detail.chat)}&q=${encodeURIComponent(q)}&speaker=${encodeURIComponent(spk)}&days=${encodeURIComponent(days)}`);
    renderTab();
  } catch (e) { toast("搜索失败: " + e.message); }
}

async function delEpisode(id) {
  try { await api("/api/agent/episode", { action: "delete", id }); toast("已删除日志"); await refresh(); }
  catch (e) { toast("失败: " + e.message); }
}

async function addReminder() {
  const rep = $("#rRep").value;
  const [hh, mm] = ($("#rTime").value || "08:00").split(":").map(x => parseInt(x, 10) || 0);
  try {
    await api("/api/agent/reminder", {
      action: "add", chat: state.detail.chat, kind: $("#rKind").value, calendar_type: $("#rCal").value,
      repeat_type: rep, title: $("#rTitle").value, target_who: $("#rWho").value,
      trigger_local: $("#rOnce").value, month: $("#rMonth").value || 1, day: $("#rDay").value || 1,
      is_leap: $("#rLeap").checked,
      weekday: $("#rWd").value || 0, hour: hh, minute: mm, advance_days: $("#rAdv").value,
      cron_expr: $("#rCron").value,
      allow_quiet_hours: $("#rQuiet").checked,
    });
    toast("已保存提醒");
    await refresh();
  } catch (e) { toast("失败: " + e.message); }
}

async function remAct(action, id) {
  try { await api("/api/agent/reminder", { action, id, chat: state.detail.chat }); toast("已更新"); await refresh(); }
  catch (e) { toast("失败: " + e.message); }
}

async function addMarket() {
  const params = {};
  if ($("#mPct").value) params.change_pct = parseFloat($("#mPct").value);
  if ($("#mAbove").value) params.target_above = parseFloat($("#mAbove").value);
  if ($("#mBelow").value) params.target_below = parseFloat($("#mBelow").value);
  try {
    await api("/api/agent/watch", {
      action: "upsert", chat: state.detail.chat, watcher: "market",
      item_key: $("#mSym").value, label: $("#mLbl").value, params,
    });
    toast("已保存自选标的");
    await refresh();
  } catch (e) { toast("失败: " + e.message); }
}

async function addNews() {
  try {
    await api("/api/agent/watch", { action: "upsert", chat: state.detail.chat, watcher: "news", item_key: $("#nKey").value });
    toast("已添加新闻关注");
    await refresh();
  } catch (e) { toast("失败: " + e.message); }
}

const toggleWatch = (id, input) => flip(input, async enabled => {
  await api("/api/agent/watch", { action: "toggle", id, enabled });
  input.closest("tr").classList.toggle("off", !enabled);  // refresh() leaves the tab alone while it has unsaved edits
  await refresh();
});

async function delWatch(id) {
  try { await api("/api/agent/watch", { action: "delete", id }); toast("已删除"); await refresh(); }
  catch (e) { toast("失败: " + e.message); }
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
  } catch (e) { toast("失败: " + e.message); }
}

// a chat's plugins (/api/agent/config/chat/plugin): serialized with writeConfig; adding or removing redraws, switching doesn't
const pluginAction = (action, pid, extra = {}) =>
  serializeWrite(() => api("/api/agent/config/chat/plugin", { action, chat: state.detail.chat, plugin: pid, ...extra }));

async function addChatPlugin(pid, btn) {
  if (!(await confirmLeaveDirty({ body: "当前页面有未保存的修改，添加插件会刷新视图并丢失这些修改。", okText: "继续添加" }))) return;
  const meta = (state.detail.available_plugins || []).find(p => p.id === pid);
  const needPro = !state.detail.proactive_enabled && !meta?.reply_tool;  // a reply tool (地图) needs no 主动消息
  btn.disabled = true;
  try {
    const res = await pluginAction("add", pid, { enable_proactive: needPro });
    state.plugSel = { chat: state.detail.chat, id: pid };  // the 插件 list opens the one just added
    await applyConfigResult(res, { force: true, msg: needPro ? "已添加插件，并打开了这个会话的主动消息" : "已添加插件" });
  } catch (e) {
    toast("添加插件失败：" + e.message);
    btn.disabled = false;
  }
}

async function removeChatPlugin(pid, btn) {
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
    state.plugSel = null;  // the 插件 list falls back to its first plugin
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
  btn.disabled = true; btn.textContent = "测试中…";
  try {
    const r = await api("/api/agent/plugin/test", { chat: state.detail.chat, plugin: pid });
    const n = (r.matched_events || []).length;
    const extra = r.in_window === false ? "（当前不在通勤监控时段，以下为实时状态预览）" : "";
    toast(`测试成功，命中 ${n} 条事件${extra}`);
    await selectChat(state.sel);
    const out = document.getElementById("pTestOut_" + pid);
    if (out) { out.hidden = false; out.textContent = JSON.stringify(r, null, 2); }
  } catch (e) { toast("测试失败: " + e.message); }
  finally { btn.disabled = false; btn.textContent = oldText; }
}
