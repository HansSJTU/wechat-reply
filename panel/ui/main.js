// Start-up: listeners, first load, refresh timers. Loaded last.
applyShowKeys(state.showKeys);
// Measure the space the browser actually reserves. A platform overlay
// scrollbar takes no layout space, even when a thumb is visible.
if (CSS.supports("scrollbar-gutter", "stable both-edges")) {
  const probe = document.createElement("div");
  probe.style.cssText = "position:fixed;visibility:hidden;overflow:scroll;width:80px;height:80px";
  document.body.append(probe);
  document.documentElement.style.setProperty("--rail", (probe.offsetWidth - probe.clientWidth) + "px");
  probe.className = "rail-probe";
  document.documentElement.style.setProperty("--list-rail", (probe.offsetWidth - probe.clientWidth) + "px");
  probe.remove();
}
phoneMode.addEventListener?.("change", () => {
  finishNav();
  phoneMotion?.cancel();
  $(".app").dataset.layer = "page";
});
$("#body").addEventListener("input", onConfigInput);
$("#body").addEventListener("change", onConfigInput);
$("#body").addEventListener("focusout", flushDeferredRedraw);
// long text boxes are as tall as their text, whenever a page is drawn or the window resized
new MutationObserver(() => requestAnimationFrame(() => autosizeTextareas())).observe(document.body, { childList: true, subtree: true });
window.addEventListener("resize", () => autosizeTextareas());
document.addEventListener("keydown", e => {
  if ((e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === "f"
      && state.view === "chat"
      && !$("#chatPicker:not([hidden])") && !$("#wxLogin:not([hidden])") && !$("#imgViewer:not([hidden])") && !$("#uiDialog:not([hidden])")) {
    const box = $("#cvSearch"), input = $("#cvSearchIn");
    if (box && box.offsetParent !== null && document.activeElement !== input) {
      e.preventDefault();
      openChatSearch();
      return;
    }
  }
  onConfigKeydown(e);
});
document.addEventListener("compositionend", onChatSearchCompositionEnd);
document.addEventListener("mousedown", e => {
  if (!e.target.closest?.("#cvSearch")) {
    if (cv.search.listOpen) closeChatSearchList();
    if (cv.search.open && !cv.search.raw.trim()) closeChatSearch();
  }
});
loadChats(false);
// sidebar, login status and overview summary refresh every 10 s (the open chat log follows the 1 s stamp poll)
setInterval(async () => {
  await loadRecent();
  refreshWxLogin();
  renderSidebar();
  const summary = $("#overviewSummary");
  if (summary && summary.textContent !== overviewChatSummary(mergedChats())) renderOverview();
}, 10000);
// 60 s fallback refresh for the open chat log
setInterval(() => {
  if (!document.hidden) pollChatLog();
}, 60000);
// the open chat follows the bot within a second (a voice's chain step by step): a cheap stamp of the files,
// bot.db and config it reads every second, the whole chat only when the stamp moved or an update was missed
const stampPoll = { last: "", busy: false };
setInterval(async () => {
  if (document.hidden || stampPoll.busy || state.view !== "chat" || state.tab !== "chat" || !state.sel) return;
  stampPoll.busy = true;
  try {
    const { stamp } = await api("/api/chat/stamp");
    const moved = stampPoll.last && stamp !== stampPoll.last;
    stampPoll.last = stamp;
    if (moved || chatLogDue()) pollChatLog();
  } catch {} finally { stampPoll.busy = false; }
}, 1000);
// running steps and messages count up every second between refreshes
setInterval(() => {
  for (const el of document.querySelectorAll(".ptick")) el.textContent = fmtDur(Date.now() / 1000 - +el.dataset.t0);
}, 1000);
