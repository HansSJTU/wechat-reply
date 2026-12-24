// Settings save themselves: each edited field is written to config.local.toml (one write at a time), the
// header says whether the running bot took it, and secrets are pasted into secrets/keys.toml.

// ---- Saving: every change saves itself ----
// a long text box as tall as its text (where CSS field-sizing doesn't do it): the page scrolls, never the box
function autosizeTextareas(root = document) {
  for (const ta of root.querySelectorAll("textarea.ios-ta.grow")) {
    ta.style.height = "auto";
    ta.style.height = `${ta.scrollHeight + 2}px`;
  }
}

function onConfigInput(e) {
  if (e.type === "input" && e.target.matches?.("textarea.ios-ta.grow")) autosizeTextareas(e.target.parentElement);
  // an inline input grows with what is typed (where field-sizing doesn't do it)
  if (e.type === "input" && e.target.classList?.contains("ios-inline-in")) {
    e.target.style.width = inlineW(e.target.value || e.target.placeholder, e.target.classList.contains("mdl-name") ? 10 : 6);
  }
  const field = e.target.closest(".cfg-field");
  if (!field) return;
  if (e.type === "input" && !["checkbox", "radio"].includes(e.target.type) && e.target.tagName !== "SELECT") {
    field.dataset.dirty = "1";
    return;
  }
  if (e.type === "change") {
    // Keep pop-up muted state visually crisp immediately on change
    if (e.target.tagName === "SELECT" && e.target.parentElement?.classList.contains("ios-popup") && field.dataset.inheritable === "1") {
      e.target.parentElement.classList.toggle("muted", e.target.value === "" || isInheritChoice(e.target.value));
    }
    saveFields([field]);
  }
}

function onConfigKeydown(e) {
  if (e.key === "Enter" && !e.isComposing && e.target.matches?.(".cfg-field input:not([type=checkbox]):not(.chip-add)")) {
    e.target.blur();
  }
  // Enter in a card's own form (添加、搜索、保存档案) presses its button
  if (e.key === "Enter" && !e.isComposing && !e.repeat && e.target.matches?.(".form input:not([type=checkbox])")) {
    e.target.closest(".sk-form, .card")?.querySelector(".form > .ios-btn.pri")?.click();
  }
  // a row drawn as a button (role="button": a sub-page, a group, 还原 / 停止监听, 概览's shortcuts): Enter or Space
  if ((e.key === "Enter" || e.key === " ") && !e.isComposing && e.target.matches?.('[role="button"]:not(button)')) {
    e.preventDefault();
    e.target.click();
  }
}

const dirtyFields = () => [...document.querySelectorAll(".cfg-field[data-dirty='1']")];
const hasUnsavedFields = () => dirtyFields().length > 0 || [...document.querySelectorAll(".secret input")].some(i => i.value);
const hasDirtyConfig = () => hasUnsavedFields()
  || Boolean(document.querySelector(".stk[data-dirty='1'], .sk-form[data-dirty='1']"));

function markField(field, state_, msg = "") {
  field.dataset.dirty = state_ === "saved" || state_ === null ? "0" : "1";
  field.dataset.note = msg;
  field.classList.remove("saving", "saved", "invalid");
  if (state_) field.classList.add(state_);
  const row = field.closest(".set-row") || field;
  const host = row.querySelector(".set-lbl");
  if (!host) return;
  let note = host.querySelector(".field-note");
  if (!note) {
    note = document.createElement("div");
    note.className = "field-note";
    host.appendChild(note);
  }
  clearTimeout(note._t);
  // under the field: only what needs fixing (invalid, incomplete); saving / saved show in the bottom bubble
  note.textContent = state_ === "saving" || state_ === "saved" ? "" : msg;
  if (state_ === "saved") note._t = setTimeout(() => field.classList.remove("saved"), 1500);
}

async function saveFields(fields) {
  refreshWhen();
  // a field the server turned down (stt.provider = http before stt.url is filled) rides along with the next save
  // in its scope, since that save may be what makes it valid
  const scopes = new Set(fields.map(f => f.dataset.scope));
  const held = [...document.querySelectorAll(".cfg-field[data-retry='1']")]
    .filter(f => !fields.includes(f) && scopes.has(f.dataset.scope));
  fields = [...fields, ...held];
  const body = { updates: {}, resets: [] };
  const sent = [];
  for (const f of fields) {
    let v;
    try { v = readFieldValue(f); }
    catch (e) { markField(f, e instanceof Incomplete ? "" : "invalid", e.message); continue; }
    if (same(v, JSON.parse(f.dataset.orig || "null"))) { markField(f, null); delete f.dataset.retry; continue; }
    sent.push([f, v]);
    if (v?.__inherit) body.resets.push(f.dataset.path);
    else body.updates[f.dataset.path] = v;
  }
  if (!sent.length) return;
  sent.forEach(([f]) => markField(f, "saving", "保存中…"));
  try {
    const res = await writeConfig(sent[0][0].dataset.scope, body);
    for (const [f, v] of sent) { f.dataset.orig = JSON.stringify(v); f.dataset.dirty = "0"; delete f.dataset.retry; }  // else canRedraw() waits
    applyConfigResult(res, { quiet: true });
    // a role on a new model: one test call says at once whether it works
    for (const [f, v] of sent) {
      const rid = f.dataset.type === "model" && (f.dataset.path.match(/^models\.([^.]+)\.use$/) || [])[1];
      const r = f.dataset.scope === "chat" ? state.detail?.reply_role : roleInfo(rid);
      if (rid && String(v).includes("/") && r?.key_set && !r.error) testModel(rid, f.dataset.scope);
    }
    for (const [f] of sent) {
      const cur = f.isConnected ? f
        : document.querySelector(`.cfg-field[data-scope="${f.dataset.scope}"][data-path="${CSS.escape(f.dataset.path)}"]`);
      if (cur) markField(cur, "saved", "已保存");
    }  // applyConfigResult (quiet) showed the bubble
  } catch (e) {
    sent.forEach(([f]) => { markField(f, "invalid", "没保存：" + e.message); f.dataset.retry = "1"; });
  }
}

async function resetPath(btn) {
  btn.disabled = true;
  const scope = btn.closest("[data-scope]")?.dataset.scope || btn.dataset.scope;
  try {
    await applyConfigResult(await writeConfig(scope, { resets: [btn.dataset.reset] }), { force: true, msg: "已恢复默认" });
  } catch (e) {
    toast("恢复默认失败：" + e.message);
    btn.disabled = false;
  }
}

// Config writes serialize in order (shared by writeConfig, pluginAction, addChatPrompt).
let _writes = Promise.resolve(), _pendingWrites = 0, _needRedraw = false;
function serializeWrite(fn) {
  _pendingWrites++;
  const run = _writes.then(fn).finally(() => _pendingWrites--);
  _writes = run.catch(() => {});
  return run;
}

function writeConfig(scope, body) {
  const [url, payload] = scope === "sys" ? ["/api/agent/config/system", body]
    : ["/api/agent/config/chat", { chat: state.detail.chat, ...body }];
  return serializeWrite(() => api(url, payload));
}

function syncToast(res, msg = "已保存") {
  const status = res.reload_error ? `机器人重新加载失败：${res.reload_error}` : res.applied_live ? "已生效"
    : res.sync_pending ? "机器人马上会用上" : "机器人没在运行，启动后生效";
  toast(`${msg}（${status}）`);
  if (res.sync_pending) scheduleStatusRefresh();
}

const configShown = () => state.view === "system" || (state.view === "chat" && ["config", "plugins"].includes(state.tab));
const typing = () => Boolean(document.activeElement?.closest?.("#body") && document.activeElement.matches("input:not([type=checkbox]), textarea"));
const canRedraw = () => configShown() && !hasUnsavedFields() && !_pendingWrites && !typing() && !_foldsRunning.size && !_dlg.open;
const redrawConfig = () => {
  _needRedraw = false;
  if (state.view === "system") renderSystemConfig();
  else renderTab();
};

function flushDeferredRedraw() {
  if (!_needRedraw) return;
  setTimeout(() => { if (_needRedraw && canRedraw()) redrawConfig(); }, 0);
}

let _syncTimer = null;
function scheduleStatusRefresh() {
  clearTimeout(_syncTimer);
  _syncTimer = setTimeout(async () => {
    await loadConfig();
    renderSidebar();
    if (state.view === "chat") renderHeader();
    else if (state.view === "system") renderSystemHeader();
    renderOverview();  // 概览 shows whether the bot has the change
  }, 1300);
}

async function loadConfig() { state.config = await api("/api/agent/config"); }

function applyConfigResult(res, { force = false, msg, quiet = false } = {}) {
  state.config = res.config;
  if (res.detail?.chat === state.sel) state.detail = res.detail;
  if (!quiet || res.reload_error) syncToast(res, msg);
  else {
    saved("已保存", false);
    if (res.sync_pending) scheduleStatusRefresh();
  }
  api("/api/agent/chats").then(r => { state.chats = r.chats; renderSidebar(); }).catch(() => {});  // the next refresh tries again
  if (state.view === "chat") renderHeader();
  else if (state.view === "system") renderSystemHeader();
  if (force ? configShown() : canRedraw()) redrawConfig();
  else if (configShown()) _needRedraw = true;
}

// ---- Status helpers ----
function fmtSearchLoc(loc) {
  if (blank(loc)) return "";
  return [loc.country, loc.region, loc.city].filter(Boolean).join(" / ");
}

// The top-right status (系统设定, and a chat's 配置 / 插件): right after a save it says 已保存 and its dot becomes a
// hollow green ring that draws itself clockwise and gets a check (SAVED_ICON, played by CSS); then it goes back
// to liveStatusHtml (已生效 / 同步中…). SAVED_MS stays under the 1.3 s status refresh after a save, so that redraw
// doesn't play the effect a second time.
const SAVED_MS = 1200;
let _saved = { at: 0, msg: "" };
const SAVED_ICON = '<svg class="saved-ic" viewBox="0 0 16 16" aria-hidden="true">'
  + '<circle class="r" cx="8" cy="8" r="6.75"/><path class="k" d="M5.2 8.2l1.9 1.9 3.8-4"/></svg>';

function headerStatusHtml(c) {
  if (Date.now() - _saved.at < SAVED_MS && c && !c.error && !c.bot_reload_error) {
    return `<span class="state just-saved" role="status">${SAVED_ICON}${esc(_saved.msg)}</span>`;
  }
  return liveStatusHtml(c);
}

// a change is stored: the header shows it; `redraw` false when the caller redraws the header itself next
function saved(msg = "已保存", redraw = true) {
  _saved = { at: Date.now(), msg };
  const header = () => {
    if (!$("#hdr")) return;  // the page is gone (or a test harness without one)
    if (state.view === "chat") renderHeader();
    else if (state.view === "system") renderSystemHeader();
  };
  if (redraw) header();
  clearTimeout(saved._t);
  saved._t = setTimeout(header, SAVED_MS);
}

function liveStatusHtml(c) {
  if (!c) return "";
  if (c.error) return stateHtml("bad", "配置有错");
  if (c.bot_reload_error) return stateHtml("bad", "加载失败");
  if (c.bot_running) return c.bot_synced ? stateHtml("ok", "已生效") : stateHtml("busy", "同步中…");
  return stateHtml("idle", "未运行");
}

function configErrorHtml(c) {
  if (!c) return '<div class="empty">加载中…</div>';
  if (c.fetchError) return `<div class="empty">读取失败：${esc(c.fetchError)}</div>`;
  if (c.error) return `<div class="warnbox">配置文件 config.local.toml 有语法错误：${esc(c.error)}<br>请用文本编辑器修好它，修好之前这里没法保存。</div>`;
  return "";
}

const notice = () => state.config?.bot_reload_error
  ? `<div class="warnbox">机器人没能加载最新的设置：${esc(state.config.bot_reload_error)}</div>` : "";

// ---- Secrets: quiet status row + recessed paste row (never exposes saved value) ----
function secretRowsHtml(s, { label = s.label, help = s.help } = {}) {
  const status = s.set
    ? `<span class="dot green"></span><span class="set-val">${esc(s.summary ? `已配置 · ${s.summary}` : "已配置")}</span>`
    : '<span class="dot gray"></span><span class="set-val">未配置</span>';
  const head = rowHtml(`<div class="set-title-row"><span class="set-title">${esc(label)}</span>${keyHtml(s.key)}</div>${helpHtml(esc(help || ""))}`, status);
  const inputRow = s.env
    ? infoRow("凭据来源", '<span class="set-val">环境变量（请改环境变量）</span>')
    : `<div class="set-row secret" data-key="${esc(s.key)}"><div class="secret-ctl">
        <input type="password" class="ios-field mono" autocomplete="off" spellcheck="false"
          placeholder="${s.set ? "粘贴新的值来替换" : "粘贴到这里"}"
          onkeydown="if (event.key === 'Enter' && !event.isComposing) saveSecret(this)">
        <button type="button" class="ios-btn pri" onclick="saveSecret(this)">保存</button>
        ${s.set ? '<button type="button" class="ios-btn danger" onclick="saveSecret(this, true)">删除</button>' : ""}
      </div></div>`;
  return head + inputRow;
}

async function saveSecret(el, remove = false) {
  const row = el.closest(".secret");
  const key = row.dataset.key;
  const input = row.querySelector("input");
  const value = remove ? "" : input.value.trim();
  if (!remove && !value) return toast("先把要保存的内容粘贴进去");
  if (remove && !(await uiConfirm({
    title: "删除已保存的凭据？",
    body: "删除后用到这项凭据的功能将暂停工作，之后可随时重新粘贴保存。",
    okText: "删除",
    danger: true,
  }))) return;
  if (row.isConnected) row.querySelectorAll("button, input").forEach(b => b.disabled = true);
  try {
    const res = await api("/api/agent/secret", { key, value, remove });
    if (input) input.value = "";
    const qrSrc = state.config?.sources?.find(s => s.id === _sourceQr.source);
    if (_sourceQr.open && qrSrc?.auth?.paste?.key === key) stopSourceQr(false, { notify: false });
    state.config = res.config;
    saved(remove ? "已删除" : "已保存");
    renderSidebar();
    if (state.view === "system") renderSystemHeader();
    if (!hasUnsavedFields()) redrawConfig();  // also another credential pasted but not saved yet
    else _needRedraw = true;
  } catch (e) {
    toast("保存失败：" + e.message);
  } finally {
    if (row.isConnected) row.querySelectorAll("button, input").forEach(b => b.disabled = false);
  }
}
