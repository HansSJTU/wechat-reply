// Settings pages in motion: rows that show only in some modes (schema `when`), folding them, and the
// sub-page drill-down (push / pop like UINavigationController, keeping the scroll position).

// ---- Rows that only matter in some modes (schema `when`, or a content source's param_meta) ----
// A row hides only for a control on its own page: the reader sees what hid it and can change it back right there
// (as iOS does). A control anywhere else (another category, the page a 高级设置 group was opened from, 系统设定 for
// a chat's 配置) never hides it: it stays, greyed, with a note naming that control (whenOffNote).
const whenAny = cond => Array.isArray(cond) ? cond : [cond];
const whenPaths = cond => [...new Set(whenAny(cond).flatMap(Object.keys))];
const wants = (want, v) => (Array.isArray(want) ? want : [want]).some(w => same(w, v));
// with `here` (the config paths drawn on the row's page), only those are asked; the others count as met
const whenMet = (cond, get, here = null) => whenAny(cond).some(all =>
  Object.entries(all).every(([p, want]) => (here && !here.has(p)) || wants(want, get(p))));

// a control as the page shows it right now: { v } | { inherit: true } | null (not on this page, or half filled in)
function onPage(scope, key) {
  const f = scrollBox()?.querySelector(`.cfg-field[data-scope="${scope}"][data-path="${CSS.escape(key)}"]`);
  if (!f) return null;
  try {
    const v = readFieldValue(f);
    return v?.__inherit ? { inherit: true } : { v };
  } catch { return null; }
}

function sysValue(path, live) {
  const cur = live && onPage("sys", path);
  return cur && !cur.inherit ? cur.v : getPath(state.config?.shared, path);
}

// where a chat sets `path` for itself: its 配置 key, else the same path in the [group] / [summary] / [emoji] / [llm] / [red_packet]
// tables the bot merges per chat (config.py chat_*_cfg: emoji = {enabled = …} by hand); [stt], [media], [links]: none
const PER_CHAT_TABLES = new Set(["group", "summary", "emoji", "llm", "red_packet"]);
const chatKeyOf = path => CHAT_KEY[path] ?? (PER_CHAT_TABLES.has(path.split(".")[0]) ? path : undefined);

// a chat's own value, else the global one
function chatValue(prof, path, live) {
  const key = chatKeyOf(path);
  const cur = key && live && onPage("chat", key);
  if (cur) return cur.inherit ? sysValue(path, false) : cur.v;
  return (key && chatOwn(prof, key)) ?? sysValue(path, false);
}

// Whether a row with `when` shows. live: as the controls on the page are now (a save of them may still be on its way,
// or turned down: stt.provider = http before stt.url is filled), else as saved. A 系统设定 row is a global default,
// so it also shows when one chat's own settings use it (a group that turns 主动发言 on while the global one is off).
// `here`: ask only the controls drawn on the row's page (whenMet); without it, whether the row is in effect at all.
function whenShown(scope, cond, live = false, here = null) {
  if (scope === "chat") return whenMet(cond, p => chatValue(state.detail?.profile || {}, p, live), here);
  if (whenMet(cond, p => sysValue(p, live), here)) return true;
  if (!whenPaths(cond).some(p => (!here || here.has(p)) && chatKeyOf(p))) return false;
  return Object.values(state.config?.local?.chat_profiles || {}).filter(isTable)
    .some(prof => whenMet(cond, p => (chatKeyOf(p) && chatOwn(prof, chatKeyOf(p))) ?? sysValue(p, live), here));
}

// a row that stays though it isn't in effect now: which controls elsewhere turn it off ("" when it is in effect)
function whenOffNote(scope, cond) {
  if (whenShown(scope, cond)) return "";
  const get = scope === "chat" ? p => chatValue(state.detail?.profile || {}, p, false) : p => sysValue(p, false);
  const off = whenPaths(cond).filter(p => !whenAny(cond).some(all => p in all && wants(all[p], get(p)))).map(p => {
    const m = SYS_SCHEMA[p] || paramMeta(p) || {}, v = get(p);
    const where = scope === "chat" && !CHAT_KEY[p] ? "系统设定里" : "";  // a chat's row, set only globally
    return typeof v === "boolean" || v == null ? `${where}「${m.label || p}」没开` : `${where}「${m.label || p}」是「${m.enum?.[v] ?? v}」`;
  });
  return `当前不生效：${off.join("，") || "要先打开它依赖的设置"}`;
}

// whether a row isn't hidden on the page holding `here` (a 高级设置 group with none left is left out)
const rowShown = (scope, fd, here) => !fd.when || whenShown(scope, fd.when, false, here);

// a control changed: show or hide the rows on this page that depend on it at once, before its save is back
// (data-when: the controls on the row's own page; a note about one elsewhere is redrawn after the save)
function refreshWhen() {
  for (const row of scrollBox()?.querySelectorAll(".cfg-field[data-when], .nav-row[data-when]") || []) {
    const m = fieldMetaOf(row);
    const here = new Set(row.dataset.when.split(",").filter(Boolean));
    if (m.when && here.size) setShown(row, whenShown(row.dataset.scope, m.when, true, here));
  }
}

// iOS: a row (or group of cards) that appears grows open and pushes what is below down; one that goes folds shut;
// changed back half-way, it plays back from where it is. Only size and opacity move; off with 减弱动态效果.
// A redraw waits for them (canRedraw), else it would cut one short.
const FOLD_MS = 320;
const _foldsRunning = new Set();
function setShown(el, show) {
  const run = el._fold;
  if (run) {
    if (run.show !== show) {
      run.show = show;
      run.anim.reverse();
      clearTimeout(run.timer);
      run.timer = setTimeout(run.done, FOLD_MS + 200);
    }
    return;
  }
  if (el.hidden === !show) return;
  if (!el.animate || reduceMotion()) { el.hidden = !show; return; }
  el.hidden = false;
  const cs = getComputedStyle(el);
  const open = { height: cs.height, minHeight: cs.minHeight, paddingTop: cs.paddingTop, paddingBottom: cs.paddingBottom,
                 marginTop: cs.marginTop, marginBottom: cs.marginBottom, opacity: 1 };
  const shut = { height: "0px", minHeight: "0px", paddingTop: "0px", paddingBottom: "0px",
                 marginTop: "0px", marginBottom: "0px", opacity: 0 };
  el.style.overflow = "hidden";
  // no scroll anchoring meanwhile: the browser would scroll to keep a row below in place, moving the control just
  // clicked; as on iOS, the control stays and what is below moves
  const box = scrollBox();
  if (box) box.style.overflowAnchor = "none";
  const anim = el.animate(show ? [shut, open] : [open, shut], { duration: FOLD_MS, easing: NAV_EASE, fill: "both" });
  const f = el._fold = { anim, show };
  f.done = () => {
    if (el._fold !== f) return;
    el._fold = null;
    clearTimeout(f.timer);
    el.hidden = !f.show;
    anim.cancel();
    el.style.overflow = "";
    _foldsRunning.delete(f);
    if (box && !_foldsRunning.size) box.style.overflowAnchor = "";
    flushDeferredRedraw();
  };
  f.timer = setTimeout(f.done, FOLD_MS + 200);  // also when the page went away under it
  _foldsRunning.add(f);
  anim.finished.then(f.done, () => {});
}

// On phones the desktop columns become successive screens. Keep the current
// level independent of refreshes, which regularly replace the header and body.
const phoneMode = window.matchMedia?.("(max-width: 760px)") || { matches: false };
const PHONE_BACK = `<button type="button" class="phone-back" aria-label="返回" onclick="phoneBack()">${BACK_SVG}</button>`;
let phoneMotion;
const phoneScroll = {};
function showPhoneLayer(next, back = false) {
  if (!phoneMode.matches) return;
  const app = $(".app");
  const from = app.dataset.layer;
  if (from === next) return;
  finishNav();
  const list = $("#body .sys-nav");
  if (list && (from === "menu" || from === "plugins")) phoneScroll[from] = list.scrollTop;
  app.dataset.layer = next;
  // The glass sheet and its backdrop stay put, even when the menu changes.
  const pane = next === "inbox" ? $("#chatList") : $("#body");
  phoneMotion?.cancel();
  if (pane?.animate && !reduceMotion()) {
    phoneMotion = pane.animate([
      { transform: back ? "translateX(-24px)" : "translateX(24px)" },
      { transform: "none" }
    ], { duration: 240, easing: NAV_EASE });
  }
  if (next === "page" && !back) requestAnimationFrame(() => {
    if (state.view === "system" && state.sysTab === "stats") renderStatsView();
    autosizeTextareas();
  });
  if (back && next !== "inbox" && list) list.scrollTop = phoneScroll[next] || 0;
}

function phoneBack() {
  const level = $(".app").dataset.layer;
  if (level === "page" && state.fold) return closeFold();
  if (level === "page" && state.sub) return closeSub();
  const go = () => {
    const plugin = state.view === "chat" && state.tab === "plugins";
    const parent = level === "menu" ? "inbox" : level === "page" && plugin ? "plugins" : "menu";
    stopSourceQr();
    showPhoneLayer(parent, true);
    return true;
  };
  if (hasDirtyConfig()) {
    return afterConfirm(confirmLeaveDirty(), () => { redrawConfig(); return go(); });
  }
  return go();
}

// ---- Sub-page drill-down navigation (preserves scroll position) ----
const scrollBox = () => $("#sysScroll") || $("#body");

function restoreScroll(top) {
  const box = scrollBox();
  if (box) box.scrollTop = top || 0;
}

function redrawNav() {
  redrawConfig();
  if (state.view === "system") renderSystemHeader();  // the path shows the sub-page
}

// Move the two content columns side by side over the same stationary glass.
// Neither page needs an opaque background, a dimmer or a new backdrop filter.
const NAV_MS = 310, NAV_EASE = "cubic-bezier(0.32, 0.72, 0, 1)";
const reduceMotion = () => Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)").matches);
let finishSlide = null;
function finishNav() { finishSlide?.(); }

function navTransition(dir, go) {
  finishNav();
  const old = scrollBox();
  const outgoing = old?.querySelector(":scope > .ios-wrap");
  if (!outgoing?.animate || reduceMotion()) return go();
  // A quick drill-down can interrupt the category's entrance. Measure
  // after it settles so the two slides share one coordinate system.
  phoneMotion?.cancel();
  outgoing.getAnimations().forEach(a => a.cancel());
  const viewport = old.getBoundingClientRect();
  const content = outgoing.getBoundingClientRect();  // includes the old scroll offset
  go();
  const box = scrollBox();
  const incoming = box?.querySelector(":scope > .ios-wrap");
  if (!incoming || outgoing.isConnected || !viewport.width) return;

  // Reuse the detached content at its original size and position. Clip it
  // to the detail column so it can't move behind the translucent sidebar.
  const sheet = $("main"), bounds = sheet.getBoundingClientRect();
  const clip = document.createElement("div");
  clip.className = "nav-ghost";
  clip.inert = true;
  Object.assign(clip.style, {
    left: `${viewport.left - bounds.left - sheet.clientLeft}px`, top: `${viewport.top - bounds.top - sheet.clientTop}px`,
    width: `${viewport.width}px`, height: `${viewport.height}px`
  });
  Object.assign(outgoing.style, {
    left: `${content.left - viewport.left}px`, top: `${content.top - viewport.top}px`, width: `${content.width}px`
  });
  // Keep the outgoing view out of field queries and autosave.
  for (const el of outgoing.querySelectorAll("[id], [data-dirty], [data-retry], .secret input")) {
    el.removeAttribute("id");
    el.removeAttribute("data-dirty");
    el.removeAttribute("data-retry");
    if (el.matches(".secret input")) el.value = "";
  }
  clip.appendChild(outgoing);
  sheet.appendChild(clip);
  box.classList.add("nav-sliding");
  const delta = (dir === "push" ? 1 : -1) * viewport.width;
  const slide = (el, from, to) => el.animate(
    [{ transform: `translateX(${from}px)` }, { transform: `translateX(${to}px)` }],
    { duration: NAV_MS, easing: NAV_EASE, fill: "both" });
  const anims = [slide(outgoing, 0, -delta), slide(incoming, delta, 0)];
  const done = () => {
    if (finishSlide !== done) return;
    finishSlide = null;
    clip.remove();
    box.classList.remove("nav-sliding");
    anims.forEach(a => a.cancel());
  };
  finishSlide = done;
  Promise.all(anims.map(a => a.finished)).then(done, done);
}

// state.sub is a sub-page (provider:*, role:*, …); state.fold a group drilled into from the list or from that
// sub-page. A sub-page opened from inside a group remembers it (state.subParent) so back returns there.
function openSub(key) {
  return afterConfirm(confirmLeaveDirty(), () => {
    stopSourceQr();
    const top = scrollBox()?.scrollTop || 0;
    state.subParent = state.fold && !state.sub ? { fold: state.fold, foldTitle: state.foldTitle, scroll: top } : null;
    if (!state.fold) state.listScroll = top;
    state.fold = null;
    state.sub = key;
    navTransition("push", () => { redrawNav(); restoreScroll(0); });
    return true;
  });
}

function closeSub() {
  return afterConfirm(confirmLeaveDirty(), () => {
    stopSourceQr();
    const parent = state.subParent;
    state.sub = null;
    state.subParent = null;
    state.fold = parent?.fold || null;
    state.foldTitle = parent?.foldTitle || "";
    navTransition("pop", () => { redrawNav(); restoreScroll(parent ? parent.scroll : state.listScroll); });
    return true;
  });
}

function openFold(key) {
  return afterConfirm(confirmLeaveDirty(), () => {
    stopSourceQr();
    const top = scrollBox()?.scrollTop || 0;
    state.foldScroll = top;
    if (!state.sub) state.listScroll = top;
    state.fold = key;
    state.foldTitle = _folds.get(key)?.title || "";
    navTransition("push", () => { redrawNav(); restoreScroll(0); });
    return true;
  });
}

function closeFold() {
  return afterConfirm(confirmLeaveDirty(), () => {
    state.fold = null;
    navTransition("pop", () => { redrawNav(); restoreScroll(state.foldScroll); });
    return true;
  });
}

// back to the category's own list, from any depth
function closeToList() {
  return afterConfirm(confirmLeaveDirty(), () => {
    stopSourceQr();
    state.sub = state.fold = state.subParent = null;
    navTransition("pop", () => { redrawNav(); restoreScroll(state.listScroll); });
    return true;
  });
}

// what a chat / tab switch does: no sub-page or group stays open
function resetNav() { stopSourceQr(); state.sub = state.fold = state.subParent = null; }
