// 系统设定 → 表情包库: the sticker catalog in bot.db (wxbot/media/emoticons.py; sending: wxbot/features/emoji.py) that the reply LLM picks from.
// Behavior switches ([emoji]) live in 系统设定 → 媒体与内容 → 图片与表情包.
const STK_SOURCES = { wechat_fav: ["收藏", "on"], wechat_store: ["商店", "info"], received: ["收到", "off"] };
const STK_FILTERS = [["all", "全部"], ["sendable", "可发送"], ["off", "已停用"], ["nodesc", "缺描述"], ["nofile", "缺原图"],
                     ["wechat_fav", "收藏"], ["wechat_store", "商店"], ["received", "收到"]];
const STK_SORTS = [["default", "默认（与机器人一致）"], ["seen", "收到次数"], ["sent", "发送次数"],
                   ["recent", "最近收到"], ["new", "最近加入"]];
const STK_GAPS = {
  nodesc: ["缺描述", "还没有描述，机器人不知道它是什么，不会发它：在下面写一句描述即可"],
  nofile: ["缺原图", "还没拿到原图（文件大小为 0），机器人发不了它：之后收到或同步到原图会自动补上"],
};

const stkNorm = v => String(v ?? "").replace(/\s+/g, " ").trim();
const stkGaps = s => [!(s.summary || s.official_desc) && "nodesc", !(s.file_len > 0) && "nofile"].filter(Boolean);
const stkList = () => Array.isArray(state.stickers) ? state.stickers : [];
const stkRow = md5 => stkList().find(s => s.md5 === md5);
const stkInlineLimit = () => String(state.config?.shared?.emoji?.inline_catalog_limit ?? 25);
const stkDirty = () => Boolean(document.querySelector(".stk[data-dirty='1']"));

async function loadStickers() {
  try { state.stickers = (await api("/api/agent/stickers")).stickers || []; }
  catch (e) { state.stickers = { fetchError: e.message }; }
}

function stkMatches(s, { q, filter }) {
  if (filter === "sendable" && !s.sendable) return false;
  if (filter === "off" && s.sendable) return false;
  if (STK_GAPS[filter] && !stkGaps(s).includes(filter)) return false;
  if (STK_SOURCES[filter] && s.source !== filter) return false;
  const terms = q.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const hay = [s.md5, s.summary, s.tags, s.official_desc, s.attached_text].join(" ").toLowerCase();
  return terms.every(t => hay.includes(t));
}

function stkSorted(list, sort) {
  const by = { seen: s => s.seen_count, sent: s => s.sent_count, recent: s => s.last_seen_at, new: s => s.created_at }[sort];
  return by ? [...list].sort((a, b) => by(b) - by(a)) : list;
}

// 系统设定 → 表情包库 (SYS_VIEWS in core.js): the pane holds #stkCatalog
function renderStickerCatalog() {
  if (state.view === "system" && state.sysTab === "stickers") renderSystemTab();
}

function stkCatalogHtml() {
  const all = state.stickers;
  if (!all) return '<div class="card"><div class="empty">表情包加载中…</div></div>';
  if (all.fetchError) return `<div class="card"><div class="empty">表情包读取失败：${esc(all.fetchError)}
    <button type="button" class="btn" onclick="reloadStickers(this)">重试</button></div></div>`;
  const q = state.stickerQ;
  return `
    <div class="card">
      <h3><span>表情包素材 <span id="stkSummary" class="muted"></span></span>
        <span class="card-actions"><button type="button" class="btn" onclick="reloadStickers(this)">刷新</button></span></h3>
      <div class="stk-tools">
        <input type="search" class="grow" value="${esc(q.q)}" placeholder="搜索描述、标签、官方文字或 MD5…" oninput="setStickerQ('q', this.value)">
        <select onchange="setStickerQ('sort', this.value)">${STK_SORTS.map(([id, label]) =>
          `<option value="${id}" ${q.sort === id ? "selected" : ""}>排序：${label}</option>`).join("")}</select>
      </div>
      <div class="stk-tools" id="stkChips"></div>
      <div class="muted">「收藏」「商店」是机器人微信号自己的表情（启动时同步），「收到」是开启的会话里别人发的。
        回复时模型能直接看到按「默认」顺序的前 <span id="stkInlineLimit">${stkInlineLimit()}</span> 个，其余的按描述和标签搜索。
        描述和标签改完立即生效。</div>
    </div>
    <div id="stkGrid" class="stk-grid">${all.map(stkCardHtml).join("")}</div>
    <div id="stkEmpty" class="empty" hidden></div>`;
}

function applyStickerView() {
  updateStickerCounts();
  const grid = $("#stkGrid");
  if (!grid) return;
  const cards = new Map([...grid.querySelectorAll(".stk")].map(el => [el.dataset.md5, el]));
  for (const s of stkSorted(stkList(), state.stickerQ.sort)) {
    const el = cards.get(s.md5);
    if (!el) continue;
    el.hidden = !stkMatches(s, state.stickerQ);
    grid.appendChild(el);
  }
  updateStickerEmpty();
}

function updateStickerCounts() {
  if (!$("#stkSummary")) return;
  const all = stkList(), q = state.stickerQ;
  const n = f => all.filter(f).length;
  const counts = {
    all: all.length, sendable: n(s => s.sendable), off: n(s => !s.sendable),
    nodesc: n(s => stkGaps(s).includes("nodesc")), nofile: n(s => stkGaps(s).includes("nofile")),
    ...Object.fromEntries(Object.keys(STK_SOURCES).map(k => [k, n(s => s.source === k)])),
  };
  const ready = n(s => s.sendable && !stkGaps(s).length);
  $("#stkSummary").textContent = `共 ${all.length} 个 · 可发送 ${counts.sendable}`
    + (ready !== counts.sendable ? `（其中 ${ready} 个描述与原图齐全，机器人才会发）` : "");
  $("#stkChips").innerHTML = STK_FILTERS.filter(([id]) => id === "all" || counts[id] || q.filter === id).map(([id, label]) =>
    `<button type="button" class="btn ${q.filter === id ? "pri" : ""}" onclick="setStickerQ('filter', '${id}')"
       ${STK_GAPS[id] ? `title="${esc(STK_GAPS[id][1])}"` : ""}>${label} ${counts[id]}</button>`).join("");
  updateStickerEmpty();
}

function updateStickerEmpty() {
  const empty = $("#stkEmpty");
  if (!empty) return;
  empty.hidden = Boolean(document.querySelector("#stkGrid .stk:not([hidden])"));
  empty.textContent = stkList().length ? "没有符合条件的表情包" : "还没有表情包：开启会话里收到的表情包、机器人微信号收藏的表情会自动加入";
}

function stkBadgesHtml(s) {
  return stkGaps(s).map(g => `<span class="pill warn" title="${esc(STK_GAPS[g][1])}">${STK_GAPS[g][0]}</span>`).join("");
}

function stkCardHtml(s) {
  const [srcLabel, srcCls] = STK_SOURCES[s.source] || [s.source, "info"];
  const img = s.image
    ? `<img loading="lazy" src="/media/${encodeURIComponent(s.image)}" alt="${esc(s.summary || "表情包")}">`
    : '<span class="muted">没有图片文件</span>';
  const facts = [`收到 ${s.seen_count} 次`, `发送 ${s.sent_count} 次`];
  if (s.file_len) facts.push(`${Math.max(1, Math.round(s.file_len / 1024))} KB`);
  const factsTip = [s.last_seen_at && `最近收到 ${fmtTime(s.last_seen_at)}`, s.last_sent_at && `最近发送 ${fmtTime(s.last_sent_at)}`,
                    s.created_at && `加入 ${fmtTime(s.created_at)}`].filter(Boolean).join("\n");
  const sub = [s.official_desc && `官方：${s.official_desc}`, s.attached_text && `文字：${s.attached_text}`].filter(Boolean).join(" · ");
  return `
    <div class="stk ${s.sendable ? "" : "off"}" data-md5="${esc(s.md5)}">
      <div class="stk-img">${img}<span class="stk-badges">${stkBadgesHtml(s)}</span></div>
      <div class="stk-head">
        <code title="${esc(s.md5)}">${esc(s.id)}</code>
        <span class="pill ${srcCls}">${esc(srcLabel)}</span>
        ${switchHtml(s.sendable, 'onchange="toggleSticker(this)"', { title: "允许机器人发送" })}
      </div>
      <div class="stk-line ${sub ? "" : "none"}" title="${esc(sub)}">${sub ? esc(sub) : "无官方文字"}</div>
      <label class="stk-lbl">描述<textarea rows="3" maxlength="120" data-k="summary" data-orig="${esc(s.summary)}"
        oninput="stickerEdited(this)" onkeydown="stickerKey(event, this)">${esc(s.summary)}</textarea></label>
      <label class="stk-lbl">标签<input maxlength="120" data-k="tags" data-orig="${esc(s.tags)}" value="${esc(s.tags)}"
        placeholder="空格分隔" oninput="stickerEdited(this)" onkeydown="stickerKey(event, this)"></label>
      <div class="stk-line" title="${esc(factsTip)}">${facts.join(" · ")}</div>
      <div class="card-actions stk-actions">
        <button type="button" class="btn pri stk-save" disabled onclick="saveSticker(this)">保存</button>
        <button type="button" class="btn danger" onclick="deleteSticker(this)">删除</button>
      </div>
    </div>`;
}

function setStickerQ(k, v) {
  state.stickerQ[k] = v;
  applyStickerView();
}

async function reloadStickers(btn) {
  if (stkDirty() && !(await confirmDiscard({
    title: "放弃未保存的表情包修改？",
    body: "当前有尚未保存的表情包描述或标签修改，刷新后将会丢失。",
    okText: "继续刷新",
  }))) return;
  btn.disabled = true;
  try {
    await loadStickers();
    renderStickerCatalog();
  } finally {
    btn.disabled = false;
  }
}

function stickerEdited(el) {
  const card = el.closest(".stk");
  const dirty = [...card.querySelectorAll("[data-k]")].some(i => stkNorm(i.value) !== i.dataset.orig);
  card.dataset.dirty = dirty ? "1" : "";
  card.querySelector(".stk-save").disabled = !dirty;
  el.classList.toggle("cfg-dirty", stkNorm(el.value) !== el.dataset.orig);
}

function stickerKey(e, el) {
  if (e.key === "Enter" && !e.isComposing) {
    e.preventDefault();
    const btn = el.closest(".stk").querySelector(".stk-save");
    if (!btn.disabled) saveSticker(btn);
  }
}

async function saveSticker(btn) {
  const card = btn.closest(".stk"), md5 = card.dataset.md5;
  const body = { action: "update", md5 };
  card.querySelectorAll("[data-k]").forEach(i => { if (stkNorm(i.value) !== i.dataset.orig) body[i.dataset.k] = stkNorm(i.value); });
  btn.disabled = true;
  try {
    const res = await api("/api/agent/sticker", body);
    const row = stkRow(md5);
    if (row) Object.assign(row, { summary: res.sticker.summary, tags: res.sticker.tags });
    card.querySelectorAll("[data-k]").forEach(i => {
      i.value = i.dataset.orig = res.sticker[i.dataset.k];
      i.classList.remove("cfg-dirty");
    });
    card.dataset.dirty = "";
    if (row) card.querySelector(".stk-badges").innerHTML = stkBadgesHtml(row);
    updateStickerCounts();
    toast("已保存，机器人下次回复即用新的描述");
  } catch (e) {
    btn.disabled = false;
    toast("保存失败：" + e.message);
  }
}

function toggleSticker(input) {
  const card = input.closest(".stk"), md5 = card.dataset.md5;
  return flip(input, async on => {
    await api("/api/agent/sticker", { action: "update", md5, sendable: on });
    stkRow(md5).sendable = on;
    card.classList.toggle("off", !on);
    updateStickerCounts();
    toast(on ? "已允许发送" : "已停用，机器人不会再发这个表情包");
  });
}

async function deleteSticker(btn) {
  const card = btn.closest(".stk"), md5 = card.dataset.md5;
  if (!(await uiConfirm({
    title: "从表情包库删除？",
    body: "本地图片文件仍会保留；之后在开启的会话里再收到会重新加入。如果只想不让机器人发，用右上角开关停用即可。",
    okText: "删除",
    danger: true,
  }))) return;
  if (btn.isConnected) btn.disabled = true;
  try {
    await api("/api/agent/sticker", { action: "delete", md5 });
    state.stickers = stkList().filter(s => s.md5 !== md5);
    const liveCard = card.isConnected ? card : document.querySelector(`.stk[data-md5="${CSS.escape(md5)}"]`);
    liveCard?.remove();
    updateStickerCounts();
    toast("已删除");
  } catch (e) {
    if (btn.isConnected) btn.disabled = false;
    toast("删除失败：" + e.message);
  }
}
