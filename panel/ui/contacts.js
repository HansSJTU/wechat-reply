// Adding chats: the picker of the bot account's WeChat contacts and groups (「+」).

// 「+」: pick chats from the bot account's WeChat (recent conversations, then groups and friends), like
// WeChat's own 选择联系人; a typed ID stays as the fallback for a chat the list doesn't show.
const picker = { rows: [], q: "", picked: new Set(), manual: false, busy: false, error: "" };

async function addChatPrompt() {
  if (!(await confirmLeaveDirty())) return;
  Object.assign(picker, { rows: [], q: "", picked: new Set(), manual: false, busy: false, error: "", loading: true });
  let el = $("#chatPicker");
  if (!el) {
    el = document.createElement("div");
    el.id = "chatPicker";
    el.className = "pk-dim";
    bindDimClose(el, closeChatPicker);
    document.body.appendChild(el);
  }
  el.innerHTML = `
    <div class="pk" role="dialog" aria-modal="true" aria-labelledby="pkTitle">
      <div class="pk-hd">
        <span class="pk-title" id="pkTitle">添加会话</span>
        <button type="button" class="pk-x" aria-label="关闭" onclick="closeChatPicker()">${X_TINY_SVG}</button>
      </div>
      <div class="pk-search">
        <input id="pkQ" class="ios-field" type="search" placeholder="搜索" autocomplete="off" oninput="pickerSearch(this.value)">
      </div>
      <div class="pk-list" id="pkList"><div class="empty">正在读取微信通讯录…</div></div>
      <div class="pk-ft" id="pkFt"></div>
    </div>`;
  el.hidden = false;
  document.addEventListener("keydown", pickerKey);
  $("#pkQ").focus();
  renderPickerFooter();
  try {
    const d = await api("/api/agent/directory");
    picker.rows = d.chats || [];
  } catch (e) {
    picker.error = e.message;
  }
  picker.loading = false;
  if (!picker.rows.length) picker.manual = true;
  renderPickerList();
  renderPickerFooter();
}

function closeChatPicker() {
  const el = $("#chatPicker");
  if (el) el.hidden = true;
  document.removeEventListener("keydown", pickerKey);
}

function pickerKey(e) {
  if (e.key === "Escape") { e.preventDefault(); closeChatPicker(); }
}

function pickerSearch(q) {
  picker.q = q.trim();
  renderPickerList();
}

function pickerRowHtml(r) {
  const on = r.watched || picker.picked.has(r.chat);
  const sub = (r.is_group ? "群聊" : "单聊") + (r.watched ? " · 已添加" : "");
  return `
    <div class="pk-row ${r.watched ? "added" : ""} ${on ? "on" : ""}" role="option" aria-selected="${on}" tabindex="0"
         data-chat="${esc(r.chat)}" onclick="pickerToggle(this.dataset.chat)"
         onkeydown="if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); pickerToggle(this.dataset.chat); }">
      <span class="pk-check" aria-hidden="true"></span>
      ${avatarHtml(r.chat, r.name)}
      <span class="pk-txt"><span class="pk-nm">${esc(r.name)}</span><span class="pk-sub">${sub}</span></span>
      ${r.at ? `<span class="pk-tm">${when(r.at)}</span>` : ""}
    </div>`;
}

function renderPickerList() {
  const box = $("#pkList");
  if (!box || picker.loading) return;
  const q = picker.q.toLowerCase();
  const rows = q ? picker.rows.filter(r => r.name.toLowerCase().includes(q) || r.chat.toLowerCase().includes(q)) : picker.rows;
  const groups = q ? [["搜索结果", rows]] : [
    ["最近聊天", rows.filter(r => r.at)],
    ["群聊", rows.filter(r => !r.at && r.is_group)],
    ["联系人", rows.filter(r => !r.at && !r.is_group)],
  ];
  const body = groups.filter(([, rs]) => rs.length)
    .map(([lbl, rs]) => `<div class="pk-lbl">${lbl}</div>` + rs.map(pickerRowHtml).join("")).join("");
  const needLogin = picker.error && transportOf(state.config) === "agent-wechat"
    && (!state.wxAuth?.authenticated || /登录|no account/i.test(picker.error));
  box.innerHTML = body || (picker.error
    ? `<div class="empty">读不到机器人微信号的会话<br><span class="muted">${esc(picker.error)}</span>`
      + (needLogin ? `<div style="margin-top:12px"><button type="button" class="ios-btn pri" onclick="closeChatPicker();openWxLogin()">去扫码登录</button></div>` : "")
      + `</div>`
    : `<div class="empty">${q ? "没有找到匹配的会话" : "机器人的微信号还没有任何会话"}</div>`);
}

function renderPickerFooter() {
  const ft = $("#pkFt");
  if (!ft) return;
  const n = picker.picked.size;
  ft.innerHTML = picker.manual ? `
      <input id="pkId" class="ios-field mono" placeholder="微信号、wxid_… 或 …@chatroom" autocomplete="off"
             onkeydown="if (event.key === 'Enter') addPickedChats()">
      <button type="button" class="ios-btn" onclick="pickerManual(false)" ${picker.rows.length ? "" : "hidden"}>从列表选</button>
      <button type="button" class="ios-btn pri" onclick="addPickedChats()" ${picker.busy ? "disabled" : ""}>添加</button>`
    : `
      <button type="button" class="pk-link" onclick="pickerManual(true)">找不到？填写 ID</button>
      <span class="pk-sp"></span>
      <button type="button" class="ios-btn" onclick="closeChatPicker()">取消</button>
      <button type="button" class="ios-btn pri" onclick="addPickedChats()" ${n && !picker.busy ? "" : "disabled"}>${n ? `添加（${n}）` : "添加"}</button>`;
}

function pickerManual(on) {
  picker.manual = on;
  renderPickerFooter();
  (on ? $("#pkId") : $("#pkQ"))?.focus();
}

function pickerToggle(chat) {
  const r = picker.rows.find(x => x.chat === chat);
  if (!r) return;
  if (r.watched) {  // already added: go to it instead
    closeChatPicker();
    selectChat(chat);
    return;
  }
  picker.picked.has(chat) ? picker.picked.delete(chat) : picker.picked.add(chat);
  const el = [...document.querySelectorAll("#pkList .pk-row")].find(x => x.dataset.chat === chat);
  if (el) el.outerHTML = pickerRowHtml(r);
  [...document.querySelectorAll("#pkList .pk-row")].find(x => x.dataset.chat === chat)?.focus();
  renderPickerFooter();
}

async function addPickedChats() {
  if (picker.busy) return;
  const chats = picker.manual ? [($("#pkId")?.value || "").trim()].filter(Boolean) : [...picker.picked];
  if (!chats.length) return;
  picker.busy = true;
  renderPickerFooter();
  let res, added = 0;
  try {
    for (const chat of chats) {
      res = await serializeWrite(() => api("/api/agent/config/chat", { chat, watch_list: "listen" }));
      added++;
    }
  } catch (e) {
    toast("添加失败：" + e.message);
  }
  picker.busy = false;
  if (!added) return renderPickerFooter();
  closeChatPicker();
  const chat = res.detail?.chat || chats[added - 1];
  resetNav();
  showPhoneLayer("page");
  Object.assign(state, { view: "chat", sel: chat, shown: chat, config: res.config, detail: res.detail, tab: "config" });
  store("chatsSel", chat);
  store("agentTab", "config");
  syncToast(res, added > 1 ? `已添加 ${added} 个会话` : "已添加");
  await loadChats(true);
  renderHeader();
  renderTab();
}
