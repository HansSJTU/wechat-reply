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

// where a chat sets `path` for itself: its 配置 key, else the same path in the [group] / [summary] / [emoji] / [llm]
// tables the bot merges per chat (config.py chat_*_cfg: emoji = {enabled = …} by hand); [stt], [media], [links]: none
const PER_CHAT_TABLES = new Set(["group", "summary", "emoji", "llm"]);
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

// iOS navigation between a list and the page it opens. push: the new page slides in from the right edge over
// the old one, which drifts a third to the left and dims; pop: the old page slides off to the right and the one
// under it comes back. The old page is a still copy (a "ghost") laid over the pane while `go` draws the new one,
// so nothing has to be rendered twice. Off with 减弱动态效果 (prefers-reduced-motion).
// Smoothness: only transform and opacity animate (the compositor runs them; filter / box-shadow would repaint the
// whole pane every frame). The dimming is a dark layer fading in or out, the edge shadow is painted once on the
// page that moves, and both pages become layers (will-change) before they move.
const NAV_MS = 380, NAV_EASE = "cubic-bezier(0.32, 0.72, 0, 1)";  // close to UINavigationController's curve
const NAV_PARALLAX = "-30%", NAV_DIM = 0.16;
const reduceMotion = () => Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)").matches);
let _navGhost = null;
function finishNav() { _navGhost?.finish(); }  // another view is being drawn: no ghost of the last one stays on top

function navTransition(dir, go) {
  _navGhost?.finish();  // a click during a transition: end the running one first
  const old = scrollBox();
  if (!old?.animate || reduceMotion()) return go();
  const rect = old.getBoundingClientRect(), top = old.scrollTop;
  const place = (el, z) => Object.assign(el.style, { left: `${rect.left}px`, top: `${rect.top}px`,
                                                    width: `${rect.width}px`, height: `${rect.height}px`, zIndex: z });
  const push = dir === "push";
  // stacking: push = ghost (1) · dim (in the ghost) · new page (2); pop = new page (2) · dim (3) · ghost (4)
  const ghost = document.createElement("div");
  ghost.className = "nav-ghost";
  ghost.inert = true;
  place(ghost, push ? 1 : 4);
  const snap = old.cloneNode(true);  // keeps its own id for its styles (#body); the real pane is earlier, so $() finds that
  snap.classList.add("nav-snap");
  // inside it nothing counts as the page: no ids, no unsaved fields (dirtyFields), no secret being typed
  for (const el of snap.querySelectorAll("[id], [data-dirty], [data-retry], .secret input")) {
    el.removeAttribute("id");
    el.removeAttribute("data-dirty");
    el.removeAttribute("data-retry");
    if (el.matches(".secret input")) el.value = "";
  }
  ghost.appendChild(snap);
  const dim = document.createElement("div");
  dim.className = "nav-dim";
  if (push) ghost.appendChild(dim);
  else place(dim, 3);
  document.body.append(...(push ? [ghost] : [dim, ghost]));
  snap.scrollTop = top;

  go();
  const box = scrollBox();
  const saved = box.getAttribute("style");
  Object.assign(box.style, { position: "relative", zIndex: 2, willChange: "transform" });
  const mover = push ? box : snap;  // the page on top, with the edge shadow
  mover.classList.add("nav-edge");
  const opt = { duration: NAV_MS, easing: NAV_EASE };
  const slide = (el, from, to) => el.animate([{ transform: `translate3d(${from}, 0, 0)` }, { transform: `translate3d(${to}, 0, 0)` }], opt);
  const anims = push
    ? [slide(box, "100%", "0"), slide(snap, "0", NAV_PARALLAX), dim.animate([{ opacity: 0 }, { opacity: NAV_DIM }], opt)]
    : [slide(snap, "0", "100%"), slide(box, NAV_PARALLAX, "0"), dim.animate([{ opacity: NAV_DIM }, { opacity: 0 }], opt)];
  const done = () => {
    if (_navGhost?.el !== ghost) return;
    _navGhost = null;
    ghost.remove();
    dim.remove();
    anims.forEach(a => a.cancel());
    mover.classList.remove("nav-edge");
    if (saved == null) box.removeAttribute("style");
    else box.setAttribute("style", saved);
  };
  _navGhost = { el: ghost, finish: done };
  Promise.all(anims.map(a => a.finished)).then(done, done);
}

// state.sub is a sub-page (provider:*, role:*, …); state.fold a group drilled into from the list or from that
// sub-page. A sub-page opened from inside a group remembers it (state.subParent) so back returns there.
function openSub(key) {
  if (!confirmLeaveDirty()) return false;
  stopSourceQr();
  const top = scrollBox()?.scrollTop || 0;
  state.subParent = state.fold && !state.sub ? { fold: state.fold, foldTitle: state.foldTitle, scroll: top } : null;
  if (!state.fold) state.listScroll = top;
  state.fold = null;
  state.sub = key;
  navTransition("push", () => { redrawNav(); restoreScroll(0); });
  return true;
}

function closeSub() {
  if (!confirmLeaveDirty()) return false;
  stopSourceQr();
  const parent = state.subParent;
  state.sub = null;
  state.subParent = null;
  state.fold = parent?.fold || null;
  state.foldTitle = parent?.foldTitle || "";
  navTransition("pop", () => { redrawNav(); restoreScroll(parent ? parent.scroll : state.listScroll); });
  return true;
}

function openFold(key) {
  if (!confirmLeaveDirty()) return false;
  stopSourceQr();
  const top = scrollBox()?.scrollTop || 0;
  state.foldScroll = top;
  if (!state.sub) state.listScroll = top;
  state.fold = key;
  state.foldTitle = _folds.get(key)?.title || "";
  navTransition("push", () => { redrawNav(); restoreScroll(0); });
  return true;
}

function closeFold() {
  if (!confirmLeaveDirty()) return false;
  state.fold = null;
  navTransition("pop", () => { redrawNav(); restoreScroll(state.foldScroll); });
  return true;
}

// back to the category's own list, from any depth
function closeToList() {
  if (!confirmLeaveDirty()) return false;
  stopSourceQr();
  state.sub = state.fold = state.subParent = null;
  navTransition("pop", () => { redrawNav(); restoreScroll(state.listScroll); });
  return true;
}

// what a chat / tab switch does: no sub-page or group stays open
function resetNav() { stopSourceQr(); state.sub = state.fold = state.subParent = null; }
