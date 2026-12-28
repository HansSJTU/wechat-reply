// State, API calls, SF-style vector icons, app sidebar and top-level navigation.
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Panel times follow the local machine / browser clock; chat-facing logic uses each chat's configured timezone.
const _dt = t => new Date(t * 1000);
const _pad = n => String(n).padStart(2, "0");
const hm = t => `${_pad(_dt(t).getHours())}:${_pad(_dt(t).getMinutes())}`;
const day = t => `${_dt(t).getMonth() + 1}月${_dt(t).getDate()}日`;
const fullTime = t => { const x = _dt(t); return `${x.getFullYear()}/${x.getMonth() + 1}/${x.getDate()} ${hm(t)}`; };
const when = t => {  // today: 17:36, else 12/3
  const n = new Date(), x = _dt(t);
  return x.getFullYear() === n.getFullYear() && x.getMonth() === n.getMonth() && x.getDate() === n.getDate()
    ? hm(t) : `${x.getMonth() + 1}/${x.getDate()}`;
};
const stored = k => { try { return localStorage.getItem(k); } catch { return null; } };
const store = (k, v) => { try { localStorage.setItem(k, v); } catch {} };
const TABS = ["chat", "facts", "episodes", "reminders", "plugins", "logs", "config"];

// Uniform 2px-stroke SF-Symbols-style inline SVGs (no raw emojis or single-character badges)
const _svg = (paths, sz = 14) =>
  `<svg width="${sz}" height="${sz}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`;

const UI_ICONS = {
  // App sidebar & 系统设定 categories
  overview: _svg('<rect x="3" y="3" width="7.5" height="7.5" rx="1.8"/><rect x="13.5" y="3" width="7.5" height="7.5" rx="1.8"/><rect x="3" y="13.5" width="7.5" height="7.5" rx="1.8"/><rect x="13.5" y="13.5" width="7.5" height="7.5" rx="1.8"/>', 13),
  stickers: _svg('<circle cx="12" cy="12" r="9.5"/><path d="M8.5 14.5s1.3 2 3.5 2 3.5-2 3.5-2"/><line x1="9" y1="9.5" x2="9.01" y2="9.5"/><line x1="15" y1="9.5" x2="15.01" y2="9.5"/>', 13),
  stats: _svg('<line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/>', 13),
  gear: _svg('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>', 13),
  models: _svg('<path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/>', 13),
  chat: _svg('<path d="M22 11c0 4.7-4.5 8.5-10 8.5-1.1 0-2.1-.1-3.1-.4L4 21l1.1-3.8C3.2 15.7 2 13.5 2 11 2 6.3 6.5 2.5 12 2.5S22 6.3 22 11z"/>', 13),
  group: _svg('<path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/>', 13),
  media: _svg('<circle cx="12" cy="12" r="9.5"/><line x1="2.5" y1="12" x2="21.5" y2="12"/><path d="M12 2.5a14.5 14.5 0 0 1 4 9.5 14.5 14.5 0 0 1-4 9.5 14.5 14.5 0 0 1-4-9.5 14.5 14.5 0 0 1 4-9.5z"/>', 13),
  memory: _svg('<path d="M21 8v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8"/><rect x="1.5" y="3" width="21" height="5" rx="1.5"/><line x1="10" y1="12" x2="14" y2="12"/>', 13),
  proactive: _svg('<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/>', 13),
  red_packet: _svg('<rect x="4.5" y="2" width="15" height="20" rx="2.5"/><path d="M4.5 7c4.5 3.2 10.5 3.2 15 0"/><circle cx="12" cy="10.2" r="2.1" fill="currentColor"/>', 13),
  storage: _svg('<ellipse cx="12" cy="5" rx="8.5" ry="3"/><path d="M20.5 12c0 1.66-3.8 3-8.5 3s-8.5-1.34-8.5-3"/><path d="M3.5 5v14c0 1.66 3.8 3 8.5 3s8.5-1.34 8.5-3V5"/>', 13),
  // Row squircle icons (providers, content sources, plugins)
  spark: _svg('<path d="M12 3l2.2 6.8L21 12l-6.8 2.2L12 21l-2.2-6.8L3 12l6.8-2.2L12 3z"/>'),
  compass: _svg('<circle cx="12" cy="12" r="9.5"/><polygon points="16 8 14 14 8 16 10 10 16 8"/>'),
  globe: _svg('<circle cx="12" cy="12" r="9.5"/><path d="M2.5 12h19M12 2.5c2.6 2.8 3.9 6 3.9 9.5s-1.3 6.7-3.9 9.5c-2.6-2.8-3.9-6-3.9-9.5s1.3-6.7 3.9-9.5z"/>'),
  draw: _svg('<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/>'),
  cpu: _svg('<rect x="5" y="5" width="14" height="14" rx="2.5"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/>'),
  route: _svg('<circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="6" r="2.5"/><path d="M6 15.5V9a3 3 0 0 1 3-3h6.5"/>'),
  flame: _svg('<path d="M12 2.5c2 3.5 6 5.5 6 10.5a6 6 0 1 1-12 0c0-2.5 1.3-4.7 3-6.5.2 2 1.2 3 2.5 3 0-3-.5-5 .5-7z"/>'),
  cloud: _svg('<path d="M17.5 19H7a4.5 4.5 0 0 1-.5-8.97A5.5 5.5 0 0 1 17.3 9a4 4 0 0 1 .2 10z"/>'),
  wave: _svg('<path d="M2 12h3l2.5-6 4 12 3-8 2.5 4H22"/>'),
  link: _svg('<path d="M10 13a5 5 0 0 0 7.54.54l2.92-2.92a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-2.92 2.92a5 5 0 0 0 7.07 7.07l1.71-1.71"/>'),
  film: _svg('<rect x="2.5" y="4.5" width="19" height="15" rx="2.5"/><polygon points="10 9 15.5 12 10 15 10 9" fill="currentColor" stroke="none"/>'),
  article: _svg('<path d="M6 3h9l4 4v14a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 5 21V4.5A1.5 1.5 0 0 1 6.5 3z"/><line x1="9" y1="12" x2="15" y2="12"/><line x1="9" y1="16" x2="13" y2="16"/>'),
  bookmark: _svg('<path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/>'),
  tv: _svg('<rect x="2.5" y="6.5" width="19" height="13" rx="2.5"/><path d="M8 3l4 3.5L16 3"/>'),
  feed: _svg('<path d="M4 11a9 9 0 0 1 9 9"/><path d="M4 4a16 16 0 0 1 16 16"/><circle cx="5.5" cy="18.5" r="1.5" fill="currentColor" stroke="none"/>'),
  qa: _svg('<path d="M2 4h7a3 3 0 0 1 3 3v13a2 2 0 0 0-2-2H2V4z"/><path d="M22 4h-7a3 3 0 0 0-3 3v13a2 2 0 0 1 2-2h8V4z"/>'),
  cam: _svg('<rect x="2.5" y="6" width="13.5" height="12" rx="2.5"/><path d="M16 10l5.5-3v10L16 14"/>'),
  sun: _svg('<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2.5 12h2M19.5 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/>'),
  trend: _svg('<polyline points="22 7 13.5 15.5 8.5 10.5 2 17"/><polyline points="16 7 22 7 22 13"/>'),
  news: _svg('<path d="M4 4h12a2 2 0 0 1 2 2v14H6a2 2 0 0 1-2-2V4z"/><path d="M18 9h2a1 1 0 0 1 1 1v8a2 2 0 0 1-2 2h-1"/><line x1="8" y1="9" x2="14" y2="9"/><line x1="8" y1="13" x2="14" y2="13"/>'),
  train: _svg('<rect x="5" y="3" width="14" height="14" rx="3"/><line x1="5" y1="11" x2="19" y2="11"/><circle cx="8.5" cy="14" r="1" fill="currentColor" stroke="none"/><circle cx="15.5" cy="14" r="1" fill="currentColor" stroke="none"/><path d="M8 17l-2 4M16 17l2 4"/>'),
  plus: _svg('<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>'),
  book: _svg('<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>'),
  plug: _svg('<path d="M12 22v-5"/><path d="M9 8V2"/><path d="M15 8V2"/><path d="M18 8v5a6 6 0 0 1-12 0V8z"/>'),
  fortune: _svg('<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9z"/><path d="M19 3v4M17 5h4"/>'),
  soup: _svg('<path d="M3 11h18a9 9 0 0 1-6 8.5V21H9v-1.5A9 9 0 0 1 3 11z"/><path d="M8.5 7.5c-1-1.5 1-2.5 0-4M13 7.5c-1-1.5 1-2.5 0-4"/>'),
};

const CHEV_SVG = '<svg class="chev-svg" width="6.5" height="11" viewBox="0 0 7 12" fill="none" aria-hidden="true"><path d="M1.25 1.25L5.75 6L1.25 10.75" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const BACK_SVG = '<svg width="8" height="14" viewBox="0 0 9 15" fill="none" aria-hidden="true"><path d="M7.5 1.5L1.5 7.5L7.5 13.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const POP_SVG = '<svg class="pop-chev" width="10" height="14" viewBox="0 0 10 14" fill="none" aria-hidden="true"><path d="M2.5 5.2L5 2.7L7.5 5.2M2.5 8.8L5 11.3L7.5 8.8" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const X_TINY_SVG = '<svg width="9" height="9" viewBox="0 0 10 10" fill="none" aria-hidden="true"><path d="M2.2 2.2L7.8 7.8M7.8 2.2L2.2 7.8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>';
const X_CIRCLE_SVG = '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true"><circle cx="8" cy="8" r="6.5" fill="currentColor" fill-opacity="0.18"/><path d="M5.7 5.7L10.3 10.3M10.3 5.7L5.7 10.3" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>';

const sqIcon = (icon, tint, cls = "") => `<span class="sq ${cls}" style="--tint:${tint}" aria-hidden="true">${icon}</span>`;

// What something is (a memory's category, a plugin's kind): a neutral label
const tagHtml = (text, cls = "", title = "") =>
  `<span class="tag${cls ? ` ${cls}` : ""}"${title ? ` title="${esc(title)}"` : ""}>${esc(text)}</span>`;
// What state it is in: a dot and a word or two, in one of these tones everywhere in the panel
const STATE_DOT = {
  ok: "green",     // on, or done
  busy: "orange",  // on its way
  warn: "orange",  // somebody should look at it
  bad: "red",      // failed
  idle: "gray",    // off, over, or skipped on purpose
};
// The one dot: one size, always right before the words it is about. With no words of its own it needs a title
const dotHtml = (color, title = "") =>
  `<span class="dot ${color}"${title ? ` role="img" title="${esc(title)}" aria-label="${esc(title)}"` : ""}></span>`;
const stateHtml = (tone, text, title = "") =>
  `<span class="state ${tone}"${title ? ` title="${esc(title)}"` : ""}>${dotHtml(STATE_DOT[tone])}<span>${esc(text)}</span></span>`;

const _savedTab = stored("agentTab");
let state = {
  view: "chat",          // "system" (概览, 表情包库 and 用量统计 too: state.sysTab) | "chat"
  chats: [],             // /api/agent/chats: whitelisted chats + any with memory rows
  chatsLoaded: false,    // before the first answer, an empty `chats` doesn't mean there are none
  recent: [],            // /api/chats: every recorded chat, newest message first
  sel: stored("chatsSel"),
  tab: TABS.includes(_savedTab) ? _savedTab : "chat",
  sysTab: "overview",    // one of SYS_CATS
  sub: null,             // open sub-page (provider:*, role:*, source:*, plugin:*, chat_model, chat_prompt:*)
  showKeys: stored("showKeys") === "1",
  detail: null,
  searchRes: null,
  config: null,
  wxAuth: null,          // /api/agent/wechat/status
  stats: null,           // /api/agent/usage
  statsQ: { days: 14, day: "", kind: "", feature: "", model: "", chat: "" },
  stickers: null,        // /api/agent/stickers
  stickerQ: { q: "", filter: "all", sort: "default" },
  statsUI: { metric: "tokens", stack: "io", sort: "tokens", featScope: "all", detailTab: "daily", zeroDays: false },
  fortuneEdit: null,
};

// iOS Settings groups. A category's ID also selects its UI_ICONS symbol, unless it has an `icon`.
const SYS_GROUPS = [
  [{ id: "overview", label: "概览", tint: "#087DFF" }],
  [
    { id: "models", label: "模型与密钥", tint: "#8354EC" },
    { id: "chat", label: "对话与人设", tint: "#23C856" },
    { id: "group", label: "群聊与语音", tint: "#0A87FC" },
    { id: "media", label: "媒体与内容", tint: "#FF891B" },
  ],
  [
    { id: "memory", label: "记忆", tint: "#5A59E7" },
    { id: "proactive", label: "提醒", tint: "#FF3559" },
    { id: "red_packet", label: "抢红包", tint: "#F2552C" },
    { id: "plugins", icon: "plug", label: "插件", tint: "#8354EC" },
    { id: "storage", label: "存储与高级", tint: "#80828D" },
  ],
  [
    { id: "stickers", label: "表情包库", tint: "#FFAB00" },
    { id: "stats", label: "用量统计", tint: "#17ABB0" },
  ],
];
const SYS_CATS = SYS_GROUPS.flat();
const _savedSys = stored("agentSysTab");
if (SYS_CATS.some(c => c.id === _savedSys)) state.sysTab = _savedSys;

// 显示配置项名: moved into 存储与高级 → 开发者与配置
const applyShowKeys = on => document.body.classList.toggle("show-keys", on);
function toggleShowKeys(on) { state.showKeys = on; store("showKeys", on ? "1" : "0"); applyShowKeys(on); }

// Folded panels (data-panel) keep the state the user left them in across re-renders
const openPanels = new Map();
document.addEventListener("toggle", e => {
  const k = e.target.dataset?.panel;
  if (k) openPanels.set(k, e.target.open);
}, true);
const panelAttrs = (key, open = false) => `data-panel="${esc(key)}" ${openPanels.get(key) ?? open ? "open" : ""}`;

// The one on/off control (iOS style): checkbox drawn as an Apple switch
const switchHtml = (on, attrs = "", { text = "", title = "" } = {}) =>
  `<label class="switch"${title ? ` title="${esc(title)}"` : ""}>${text ? `<span>${esc(text)}</span>` : ""}<span class="ios-switch">`
  + `<input type="checkbox" ${on ? "checked" : ""}${title ? ` aria-label="${esc(title)}"` : ""} ${attrs}><span></span></span></label>`;

// A switch that saves on its own: disabled while `save(checked)` runs, flipped back if it fails.
async function flip(input, save) {
  input.disabled = true;
  try { await save(input.checked); }
  catch (e) { input.checked = !input.checked; toast("切换失败：" + e.message); }
  finally { input.disabled = false; }
}

// The floating bubble for messages (errors, 已恢复默认, a login check…), centered at the bottom of the content
// pane. A setting's own save says so in the top-right status instead (saved() in autosave.js).
// `act`: [words, what it does], a button in the bubble (撤销).
function toast(msg, { ms = 2400, act = null } = {}) {
  const el = $("#toast");
  const main = document.querySelector("main")?.getBoundingClientRect();
  if (main?.width) el.style.left = `${main.left + main.width / 2}px`;
  el.textContent = act ? "" : msg;
  el.classList[act ? "add" : "remove"]("has-act");
  if (act) {
    const label = document.createElement("span");
    label.className = "truncate";
    label.textContent = msg;
    const b = document.createElement("button");
    Object.assign(b, { type: "button", textContent: act[0], onclick() { hide(); act[1](); } });
    el.append(label, b);
  }
  function hide() {
    el.classList.remove("show");
    el.inert = true;
  }
  el.inert = false;
  el.classList.remove("show");
  void el.offsetWidth;  // restart the rise when one bubble follows another
  el.classList.add("show");
  clearTimeout(el._t);
  el._t = setTimeout(hide, ms);
}

// One glass modal for every confirm, prompt and form, never the browser's own: a Promise of true/false, or of the text /
// null. A form's `submit` runs on 确定, and the modal closes once it returns true
const _dlg = { open: false, submit: null, busy: false, kind: "", resolve: null, prevFocus: null, seq: 0, closeTimer: null };

// a click on the dim backdrop closes; a press that starts inside the sheet and is dragged out doesn't
function bindDimClose(el, close) {
  let downOnDim = false;
  el.onmousedown = e => { downOnDim = e.target === el; };
  el.onclick = e => { if (downOnDim && e.target === el) close(); };
}

function _openUiDialog(kind, opts) {
  const root = $("#uiDialog");
  if (_dlg.open && _dlg.resolve) {
    const prev = _dlg.resolve, prevKind = _dlg.kind;
    _dlg.resolve = null;
    prev(prevKind === "prompt" ? null : false);
  }
  clearTimeout(_dlg.closeTimer);
  _dlg.seq++;
  const {
    title = "", body = "", okText = "确定", cancelText = "取消", danger = false,
    value = "", placeholder = "", multiline = false, mono = false, rows = 3, html = "", submit = null,
  } = opts;
  const isPrompt = kind === "prompt";
  const inCls = `${multiline ? "ios-ta grow" : "ios-field"}${mono ? " mono" : ""} dlg-in`;
  const inputHtml = !isPrompt ? "" : `<div class="dlg-in-wrap">${
    multiline
      ? `<textarea id="dlgInput" class="${inCls}" rows="${rows}" placeholder="${esc(placeholder)}" oninput="autosizeTextareas(this.parentElement)">${esc(value)}</textarea>`
      : `<input id="dlgInput" type="text" class="${inCls}" value="${esc(value)}" placeholder="${esc(placeholder)}" autocomplete="off">`
  }</div>`;
  const okCls = danger ? "ios-btn dlg-btn danger-fill" : "ios-btn pri dlg-btn";
  root.innerHTML = `<div class="dlg${isPrompt || html ? " is-prompt" : ""}" role="dialog" aria-modal="true" aria-labelledby="dlgTitle"${body ? ' aria-describedby="dlgBody"' : ""}>
    <h3 class="dlg-title" id="dlgTitle">${esc(title)}</h3>
    ${body ? `<p class="dlg-body" id="dlgBody">${esc(body)}</p>` : ""}
    ${inputHtml}${html}
    <div class="dlg-acts">
      <button type="button" class="ios-btn dlg-btn" data-dlg="cancel" onclick="closeUiDialog(false)">${esc(cancelText)}</button>
      <button type="button" class="${okCls}" data-dlg="ok" onclick="closeUiDialog(true)">${esc(okText)}</button>
    </div>
  </div>`;
  root.classList.remove("closing");
  root.hidden = false;
  bindDimClose(root, () => closeUiDialog(false));
  if (!_dlg.open) {
    _dlg.prevFocus = document.activeElement;
    document.addEventListener("keydown", _onUiDialogKey, true);
  }
  _dlg.open = true;
  _dlg.kind = kind;
  _dlg.submit = submit;
  if (isPrompt && multiline) autosizeTextareas(root);
  const input = $("#dlgInput") || (html ? root.querySelector("input") : null);
  if (input) {
    input.focus();
    if (multiline) input.setSelectionRange(input.value.length, input.value.length);
    else input.select();
  } else {
    // a destructive confirm starts on 取消, so a stray Enter never deletes or signs out
    root.querySelector(`[data-dlg="${danger ? "cancel" : "ok"}"]`).focus();
  }
  return new Promise(res => { _dlg.resolve = res; });
}

function closeUiDialog(confirmed = false) {
  if (!_dlg.open) return;
  if (confirmed && _dlg.submit) return void submitUiDialog();
  const root = $("#uiDialog");
  const { kind, resolve, prevFocus } = _dlg;
  const val = kind === "prompt" ? (confirmed ? $("#dlgInput").value : null) : Boolean(confirmed);
  _dlg.open = false;
  _dlg.resolve = null;
  _dlg.prevFocus = null;
  document.removeEventListener("keydown", _onUiDialogKey, true);
  const seq = ++_dlg.seq;
  const finishHide = () => {
    if (_dlg.seq !== seq) return;
    root.hidden = true;
    root.classList.remove("closing");
    root.innerHTML = "";
  };
  if (reduceMotion()) {
    finishHide();
  } else {
    root.classList.add("closing");
    _dlg.closeTimer = setTimeout(finishHide, 150);
  }
  try { if (prevFocus?.isConnected) prevFocus.focus({ preventScroll: true }); } catch {}
  resolve?.(val);
  flushDeferredRedraw();  // a redraw held back while the dialog was up
}

async function submitUiDialog() {
  if (_dlg.busy) return;
  const { seq, submit } = _dlg;
  let ok = false;
  _dlg.busy = true;
  try { ok = await submit(); } finally { _dlg.busy = false; }
  if (!ok || !_dlg.open || _dlg.seq !== seq) return;
  _dlg.submit = null;
  closeUiDialog(true);
}

function _onUiDialogKey(e) {
  if (!_dlg.open || e.isComposing || e.keyCode === 229) return;
  const root = $("#uiDialog");
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopPropagation();
    closeUiDialog(false);
    return;
  }
  if (e.key === "Tab") {
    const items = [...root.querySelectorAll("textarea, input, select, summary, button:not([disabled])")].filter(x => !x.closest("[hidden], details:not([open]) > :not(summary)"));
    if (items.length) {
      const first = items[0], last = items[items.length - 1];
      const active = document.activeElement;
      if (e.shiftKey && (active === first || !items.includes(active))) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && (active === last || !items.includes(active))) {
        e.preventDefault();
        first.focus();
      }
    }
    return;
  }
  if (e.key === "Enter") {
    const t = e.target;
    if (t?.tagName === "TEXTAREA" && e.shiftKey && !e.metaKey && !e.ctrlKey) return;  // Shift+Enter: a new line
    if (t?.tagName === "SUMMARY" || t?.tagName === "BUTTON" && !t.dataset?.dlg) return;  // a form's own button does its own thing
    e.preventDefault();
    if (e.repeat) return;  // an Enter still held from the key that opened it confirms nothing
    closeUiDialog(t?.dataset?.dlg !== "cancel");
  }
}

const uiConfirm = opts => _openUiDialog("confirm", typeof opts === "string" ? { title: opts } : opts);
const uiPrompt = (opts, value = "") => _openUiDialog("prompt", typeof opts === "string" ? { title: opts, value } : opts);
// `html`: the form's fields; `ready` runs once they are on the page
const uiForm = ({ ready, ...opts }) => { const done = _openUiDialog("form", opts); ready?.(); return done; };
// a step behind a confirm that is often not needed: it runs at once when `ok` is a plain boolean (nothing to ask,
// so no frame is lost), after the answer when `ok` is a dialog's Promise; returns fn()'s value, or a Promise of it
const afterConfirm = (ok, fn) => typeof ok?.then === "function" ? ok.then(yes => yes ? fn() : false) : (ok ? fn() : false);
// throwing away edits not yet saved
const confirmDiscard = (opts = {}) => uiConfirm({
  title: "放弃未保存的更改？", okText: "放弃更改", danger: true, ...opts,
});

async function api(url, body) {
  const opt = body ? { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body) } : {};
  const r = await fetch(url, opt);
  const d = await r.json();
  if (!r.ok || d.error) throw new Error(d.error || ("HTTP " + r.status));
  return d;
}

async function loadRecent() {
  let recent;
  try { recent = await api("/api/chats"); } catch { return; }  // keep the last list
  state.recent = recent.chats || [];
  if ("star" in recent) syncStarInvite(recent.star);
}

async function loadChats(keepSel = true) {
  loadWxStatus({ allowAutoOpen: !keepSel });  // not waited for: the panel works while agent-wechat doesn't answer
  const [chatsRes, cfgRes] = await Promise.allSettled([
    api("/api/agent/chats"),
    api("/api/agent/config"),
    loadRecent(),
  ]);
  if (cfgRes.status === "fulfilled") state.config = cfgRes.value;
  if (!keepSel) autoOpenWxLogin();
  if (chatsRes.status === "fulfilled") {
    Object.assign(state, { chats: chatsRes.value.chats || [], chatsLoaded: true });
    _paintWxQr();  // the sign-in screen says what the chats will do
  }
  renderSidebar();
  if (state.view === "system") {
    renderSystemHeader();
    if (!hasDirtyConfig()) renderSystemConfig();  // also unsaved sticker descriptions on 表情包库
    return;
  }
  const all = mergedChats();
  if (!keepSel || !state.sel) {
    const pick = all.find(c => c.chat === state.sel);
    if (pick) selectChat(pick.chat);
    else selectSystem("overview", "menu");
  }
}

function mergedChats() {
  const byId = new Map();
  for (const r of state.recent) byId.set(r.chat, { ...r });
  for (const a of state.chats) {
    const x = byId.get(a.chat);
    byId.set(a.chat, x ? { ...x, agent: a } : { chat: a.chat, name: a.name, on: a.on, is_group: a.is_group, agent: a });
  }
  return [...byId.values()].sort((a, b) => (b.last_time || 0) - (a.last_time || 0));
}
const entry = cid => mergedChats().find(c => c.chat === cid);

// Each key describes one direct child. Keep both ends of a polled list
// mounted so appends and in-place updates don't disturb the reader.
const listKeys = new WeakMap();
function updateRows(list, keys, render = key => key) {
  const old = listKeys.get(list) || [];
  let from = 0, end = keys.length, oldEnd = old.length;
  while (from < end && keys[from] === old[from]) from++;
  if (from === end && from === oldEnd) return false;
  while (end > from && oldEnd > from && keys[end - 1] === old[oldEnd - 1]) {
    end--;
    oldEnd--;
  }
  let html = "";
  for (let n = from; n < end; n++) html += render(keys[n], n);
  if (!from && oldEnd === old.length) {
    list.innerHTML = html;
  } else {
    const after = list.children[oldEnd];
    for (let n = from; n < oldEnd; n++) list.children[from].remove();
    if (html && after) after.insertAdjacentHTML("beforebegin", html);
    else if (html) list.insertAdjacentHTML("beforeend", html);
  }
  listKeys.set(list, keys);
  return true;
}

// whether the bot works in a chat, in the words of its switch (「启用机器人」, 开启指令 / 关闭指令)
const chatStateHtml = on => stateHtml(on ? "ok" : "idle", on ? "开启" : "关闭");

function renderSidebar() {
  const cfg = state.config;
  const all = mergedChats();
  // 系统设定 carries 概览's word: the number of things to fix, else whether the settings are live
  const todoN = cfg && !cfg.fetchError ? setupTodo(all).length : 0;
  const sysDot = !cfg ? ""
    : cfg.fetchError ? stateHtml("bad", "读取失败")
    : todoN ? `<span class="sb-badge" title="${todoN} 项待处理">${todoN}</span>`
    : liveStatusHtml(cfg);
  updateRows($("#sysBar"), [`
    <button type="button" class="nav-row-btn sysitem ${state.view === 'system' ? 'sel' : ''}" onclick="selectSystem(state.sysTab, 'menu')">
      ${UI_ICONS.gear}
      <span class="nm">系统设定</span>${sysDot}
    </button>`]);

  // The active chat's aliases can arrive after the GitHub account lookup.
  const inviteTitle = $("#starSidebar strong");
  if (inviteTitle && inviteTitle.textContent !== starSidebarTitle()) inviteTitle.textContent = starSidebarTitle();
  const count = $("#chatCount");
  if (count && count.textContent !== String(all.length)) count.textContent = all.length;
  if (!all.length) {
    updateRows($("#chatList"), ['<div class="empty">还没有会话<br><span class="muted">点右上角「+」添加一个</span></div>']);
    return;
  }
  updateRows($("#chatList"), all.map(c => {
    const a = c.agent;
    const selected = state.view === "chat" && c.chat === state.sel;
    return `<button type="button" class="citem ${selected ? 'sel' : ''}" data-chat="${esc(c.chat)}" aria-current="${selected}"
            onclick="selectChat(this.dataset.chat)">
      <span class="chat-summary">
        <span class="row">
          <span class="nm truncate">${esc(c.name)}</span>
          ${c.last_time ? `<span class="tm">${when(c.last_time)}</span>` : ''}
        </span>
        <span class="row">
          <span class="pv truncate">${c.last_sender ? esc(c.last_sender) + '：' : ''}${esc(c.last_preview || (c.is_group ? '群聊' : '单聊'))}</span>
          ${chatStateHtml(c.on)}
        </span>
        ${a ? `<span class="meta truncate">
          插件 ${a.plugins_count ?? 0} · 待办 ${a.reminders_count ?? 0}${a.red_packet ? ' · 抢红包' : ''}${a.location?.name ? ' · ' + esc(a.location.name) : ''}
        </span>` : ''}
      </span>
    </button>`;
  }));
}

// On phones the menu is a separate screen and retains the reader's scroll position.
function showSelectedNav(selector) {
  if (phoneMode.matches) return;
  const item = $(selector);
  const nav = item?.closest?.(".sys-nav, .tabs");
  if (!nav) return;
  if (nav.scrollWidth > nav.clientWidth) {
    nav.scrollLeft = item.offsetLeft - (nav.clientWidth - item.offsetWidth) / 2;
  } else if (item.offsetTop + item.offsetHeight > nav.clientHeight) {
    nav.scrollTop = item.offsetTop - (nav.clientHeight - item.offsetHeight) / 2;
  }
}

// true at once when nothing is unsaved, else the answer of a dialog (a Promise)
function confirmLeaveDirty(opts = {}) {
  return !hasDirtyConfig() || confirmDiscard({ body: "当前配置有未保存的修改，离开后这些更改将会丢失。", ...opts });
}

// 概览, 表情包库 and 用量统计 are 系统设定 categories; these open them (and reload them when already open)
const selectOverview = () => selectSystem("overview");
const selectStickers = () => selectSystem("stickers");
const selectStats = () => selectSystem("stats");

// 系统设定: one left-hand list of categories (SYS_CATS); the config is read for every one of them, since the nav's
// badges and 概览 come from it. 表情包库 reads the sticker catalog and 用量统计 the usage alongside.
async function selectSystem(tab = state.sysTab, layer = "page") {
  if (!SYS_CATS.some(c => c.id === tab)) tab = "overview";
  const switching = state.view !== "system" || state.sysTab !== tab;
  if (switching && !(await confirmLeaveDirty())) return false;
  if (switching) leavePage();
  showPhoneLayer(layer);
  Object.assign(state, { view: "system", shown: null, sysTab: tab });
  store("agentSysTab", tab);
  renderSidebar();
  renderSystemHeader();
  if (switching || !hasDirtyConfig()) renderSystemTab();
  const loads = [loadConfig().catch(e => {
    // 表情包库 and 用量统计 don't need the config to work: keep the last one there
    if (!state.config || !["stickers", "stats"].includes(tab)) state.config = { fetchError: e.message };
  })];
  if (tab === "stickers") loads.push(loadStickers());  // never throws
  if (tab === "stats") loads.push(loadStats().catch(e => { state.stats = { fetchError: e.message }; }));
  await Promise.all(loads);
  if (state.view !== "system" || state.sysTab !== tab) return false;
  renderSidebar();
  renderSystemHeader();
  if (!hasDirtyConfig()) renderSystemTab();
  return true;
}

function renderSystemHeader() {
  const c = state.config;
  const cat = SYS_CATS.find(x => x.id === state.sysTab) || SYS_CATS[0];
  // the path: 系统设定 › 模型与密钥 › DeepSeek; on a sub-page the category goes back to its list
  // the path: 系统设定 › 模型与密钥 › DeepSeek › 高级设置; each step but the last goes back to it
  const subTitle = sysSubTitle();
  const steps = [[cat.label, "closeToList()"]];
  if (state.subParent) steps.push([state.subParent.foldTitle, "closeSub()"]);
  if (subTitle) steps.push([subTitle, "closeFold()"]);
  if (state.fold) steps.push([state.foldTitle, ""]);
  const crumbs = steps.map(([label, go], i) => i === steps.length - 1
    ? `<span class="sub">${esc(label)}</span>`
    : `<button type="button" class="crumb" onclick="${go}" title="返回${esc(label)}">${esc(label)}</button>`).join('<span class="hdr-sep">›</span>');
  $("#hdr").innerHTML = `
    <div class="hrow">
      ${PHONE_BACK}
      <span class="title">系统设定</span>
      <span class="hdr-sep">›</span>
      ${crumbs}
      ${cat.id === "stats" && hasStatsFilter() ? tagHtml("已筛选") : ""}
      <span class="hdr-tools">${headerStatusHtml(c)}</span>
    </div>`;
}

// The open sub-page's name (provider:*, role:*, source:*, plugin:*, skill:*, newskill:), as its own page title shows it
function sysSubTitle() {
  const s = state.sub, c = state.config;
  if (state.view !== "system" || !s || !c || c.fetchError) return "";
  const i = s.indexOf(":");
  const [kind, id] = [s.slice(0, i), s.slice(i + 1)];
  const find = list => (list || []).find(x => x.id === id);
  if (kind === "prompt") return SYS_PAGES[state.sysTab]?.sections.flatMap(sec => sec.fields).find(f => f.path === id)?.label || id;
  if (kind === "provider") return find(c.models?.providers)?.label || id;
  if (kind === "role") return find(c.models?.roles)?.label || id;
  if (kind === "source") return find(c.sources)?.name || id;
  if (kind === "plugin") return find(c.available_plugins)?.name || id;
  if (kind === "skill") return skillOf(id)?.label || id;
  if (kind === "newskill") return "新建技能";
  return "";
}

// the category list on the left: another category opens it; the open one, from a sub-page or group, goes back
// to its own list (as Settings does)
function sysNavClick(id) {
  if (state.view === "system" && state.sysTab === id && (state.sub || state.fold)) return closeToList();
  return selectSystem(id);
}

// #body layout mode: default (padded scrollable), chatmode (flex log), sysmode (split Apple Settings), formmode (centered Apple form)
function bodyEl(mode = "") {
  finishNav();  // a page transition (nav.js) ends when anything redraws
  const b = $("#body");
  b.classList.toggle("chatmode", mode === "chatmode");
  b.classList.toggle("sysmode", mode === "sysmode");
  b.classList.toggle("formmode", mode === "formmode");
  return b;
}

// a model role the bot calls with the current settings (server roles_in_use); the others say 未使用, unwarned
const roleInUse = r => r.in_use !== false;

function sysCategoryBadges(c) {
  if (!c || c.fetchError) return {};
  const badRoles = (c.models?.roles || []).filter(r => roleInUse(r) && (r.error || !r.key_set));
  // and the providers without a key that only a plugin's own model uses
  const missingModels = badRoles.length + (c.models?.providers || []).filter(p => p.used_by?.length && !p.set
    && !badRoles.some(r => r.provider === p.id)).length;
  const badSources = (c.sources || []).filter(x => x.attention && !isToolSource(x.id)).length;
  const badToolSources = (c.sources || []).filter(x => x.attention && isToolSource(x.id)).length;
  const keyless = (c.available_plugins || []).filter(p => p.secrets_ready === false && pluginUsers(p.id).length);
  const badPlugins = keyless.filter(p => !p.reply_tool).length;
  const badTools = keyless.filter(p => p.reply_tool && !c.sources?.find(x => x.id === p.id)?.attention).length;
  const todo = setupTodo().length;
  return { overview: todo, models: missingModels, media: badSources, plugins: badPlugins + badToolSources + badTools };
}

// each category's pane; 表情包库 and 用量统计 are wider (a card grid, charts and tables). Each looks its view
// up when called: the settings scripts, overview.js and stickers.js load after this file.
const SYS_VIEWS = {
  overview: () => overviewHtml(),
  models: c => viewSystemModels(c),
  chat: () => viewSysPage("chat"),
  group: () => viewSysPage("group"),
  media: c => viewSystemMedia(c),
  memory: () => viewSysPage("memory"),
  proactive: () => viewSysPage("proactive"),
  red_packet: () => viewSysPage("red_packet"),
  plugins: c => viewSystemPlugins(c),
  storage: c => viewSystemStorage(c),
  stickers: () => pageHead("表情包库", "机器人能发的表情包：描述、标签和能不能发",
      `<button type="button" class="ios-btn" onclick="selectSystem('media')">识别与发送设置</button>`)
    + `<div id="stkCatalog">${stkCatalogHtml()}</div>`,
  stats: () => '<div id="statsPane"></div>',  // renderStatsView fills it, title included
};
const WIDE_CATS = new Set(["stickers", "stats"]);

// A list on the left, whose rows open on the right (on a phone, the next screen): 系统设定's categories and a chat's
// plugins. `dot` goes before the name; `trail` is a count or a word on how it stands, before the arrow.
const sideRowHtml = ({ on, attrs, icon, label, dot = "", trail = "" }) => `
    <button type="button" class="sys-nav-item${on ? " on" : ""}" aria-current="${on ? "page" : "false"}" ${attrs}>
      ${icon}<span class="side-nm" title="${esc(label)}">${dot}<span class="truncate">${esc(label)}</span></span>${trail}${CHEV_SVG}
    </button>`;
const sideGroupHtml = rows => rows.length ? `<div class="sys-group">${rows.join("")}</div>` : "";

function systemNavHtml(badges) {
  const row = ({ id, icon = id, label, tint }) => sideRowHtml({
    on: state.sysTab === id, label, icon: sqIcon(UI_ICONS[icon], tint, `symbol-${id}`),
    attrs: `onclick="sysNavClick('${id}')"`, trail: badges[id] ? `<span class="sb-badge">${badges[id]}</span>` : "",
  });
  return SYS_GROUPS.map(group => sideGroupHtml(group.map(row))).join("");
}

function renderSystemTab() {
  const b = bodyEl("sysmode");
  const menuTop = $(".sys-categories")?.scrollTop;
  const nav = systemNavHtml(sysCategoryBadges(state.config));
  const cat = SYS_CATS.find(x => x.id === state.sysTab) || SYS_CATS[0];
  _folds.clear();
  const pane = foldPane((SYS_VIEWS[state.sysTab] || SYS_VIEWS.overview)(state.config),
    state.sub ? sysSubTitle() : cat.label);
  // a redraw of the same page (after a save) keeps where the reader was; another page or sub-page starts at the top
  const page = `${state.sysTab}|${state.sub || ""}|${state.fold || ""}`;
  const prev = $("#sysScroll");
  const top = prev && prev.dataset.page === page ? prev.scrollTop : 0;
  // A status refresh must not interrupt an animation or reset its final frame.
  const mascot = state.sysTab === "overview" && prev?.querySelector(".mascot");
  b.innerHTML = `<div class="sys-shell">
    <nav class="sys-nav sys-categories" aria-label="系统设定分类">${nav}</nav>
    <div class="sys-scroll" id="sysScroll" data-page="${esc(page)}">
      <div class="ios-wrap${WIDE_CATS.has(state.sysTab) ? " wide" : ""}">${pane}</div></div>
  </div>`;
  if (mascot) $("#sysScroll .mascot")?.replaceWith(mascot);
  if (state.sysTab === "overview" && typeof renderStarInvite === "function") renderStarInvite();
  showSelectedNav(".sys-nav-item.on");
  if (phoneMode.matches && menuTop) $(".sys-categories").scrollTop = menuTop;
  if (state.sysTab === "stickers") applyStickerView();
  if (state.sysTab === "stats") renderStatsView();
  if (top) $("#sysScroll").scrollTop = top;
  renderSystemHeader();  // after the page: drawing it may have closed a 高级设置 group that no longer exists
  // Only the new detail content moves. Keep the glass and the category list still.
  const prevTab = prev?.dataset.page.split("|")[0];
  if (prev && prevTab !== state.sysTab && !reduceMotion()) {
    $("#sysScroll .ios-wrap")?.animate?.([{ transform: "translateY(6px)" }, { transform: "none" }],
                                         { duration: 220, easing: "cubic-bezier(0.25, 0.1, 0.25, 1)" });
  }
}

function renderSystemConfig() {
  renderSystemTab();
}
