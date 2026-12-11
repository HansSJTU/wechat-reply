// Start-up: listeners, first load, refresh timers. Loaded last.
applyShowKeys(state.showKeys);
$("#body").addEventListener("input", onConfigInput);
$("#body").addEventListener("change", onConfigInput);
$("#body").addEventListener("focusout", flushDeferredRedraw);
// long text boxes are as tall as their text, whenever a page is drawn or the window resized
new MutationObserver(() => requestAnimationFrame(() => autosizeTextareas())).observe(document.body, { childList: true, subtree: true });
window.addEventListener("resize", () => autosizeTextareas());
document.addEventListener("keydown", onConfigKeydown);
loadChats(false);
// as the old /chats page: new messages, 开启/关闭 and transcripts show up within 10 s
setInterval(async () => {
  await loadRecent();
  refreshWxLogin();
  renderSidebar();
  loadChatLog(false);
}, 10000);
// the open chat follows the bot within a second (a voice's chain step by step): a cheap stamp of the files it
// reads every second, the whole chat only when the stamp moved
const stampPoll = { last: "", busy: false };
setInterval(async () => {
  if (document.hidden || stampPoll.busy || state.view !== "chat" || state.tab !== "chat" || !state.sel) return;
  stampPoll.busy = true;
  try {
    const { stamp } = await api("/api/chat/stamp");
    if (stamp !== stampPoll.last) {
      if (stampPoll.last) loadChatLog(false);
      stampPoll.last = stamp;
    }
  } catch {} finally { stampPoll.busy = false; }
}, 1000);
// running steps and messages count up every second between refreshes
setInterval(() => {
  for (const el of document.querySelectorAll(".ptick")) el.textContent = fmtDur(Date.now() / 1000 - +el.dataset.t0);
}, 1000);
