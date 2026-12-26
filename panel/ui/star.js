// The server picks one milestone across all chats. Only probe gh when its card has a place to render.
const starInvite = { offer: null, busy: false, skipped: new Set() };
const STAR_ICON = _svg('<path d="m12 2 3.1 6.4 7.1 1-5.1 5 1.2 7-6.3-3.3-6.3 3.3 1.2-7-5.1-5 7.1-1Z"/>', 18);

function syncStarInvite(next) {
  if (starInvite.busy) return;
  const stage = next?.stage;
  if (stage && !starInvite.skipped.has(stage)) {
    if (stage === starInvite.offer?.stage) starInvite.offer.replies = next.replies;
    else starInvite.offer = { ...next };
  } else {
    starInvite.offer = null;
  }
  renderStarInvite();
}

function starSidebarTitle() {
  const name = (state.view === "chat" && state.detail?.bot_names?.[0]) || state.config?.shared?.group?.names?.[0];
  return `${name && name.length <= 6 ? name : "助手"}帮上忙了吗？`;
}

function starInviteHtml({ stage, replies, account, failed }) {
  const overview = stage === "overview";
  const title = overview ? `助手已经回复了 <span class="star-count">${replies}</span> 次`
    : esc(starSidebarTitle());
  const copy = failed ? "一键点星暂时不可用，欢迎到 GitHub 支持我们。"
    : overview ? "谢谢你一直在用 wechat-reply。喜欢的话，欢迎在 GitHub 上点颗星。"
    : "给 wechat-reply 点颗星，让更多人发现它。";
  const disabled = starInvite.busy ? "disabled" : "";
  const gh = account.mode === "gh";
  const primary = gh
    ? `<button type="button" class="ios-btn pri" onclick="actOnStar('star')" ${disabled}>${STAR_ICON}${disabled ? "点星中…" : "一键 Star"}</button>`
    : `<a class="ios-btn pri" href="https://github.com/HansSJTU/wechat-reply" target="_blank" rel="noopener noreferrer"
         onclick="actOnStar('web')" onauxclick="if (event.button === 1) actOnStar('web')">${STAR_ICON}去 GitHub 点星</a>`;
  return `<section class="star-invite" aria-label="支持 wechat-reply">
    <span class="star-medal">${STAR_ICON}</span>
    <strong>${title}</strong>
    <p>${copy}</p>
    ${gh ? `<div class="star-account">GitHub 账号 <b>@${esc(account.login)}</b></div>` : ""}
    <div class="star-actions">${primary}
      ${overview ? `<button type="button" class="ios-btn" onclick="actOnStar('dismiss')" ${disabled}>不再提示</button>` : ""}
    </div>
    <button type="button" class="star-close" aria-label="${overview ? "关闭并不再提示" : "关闭点星邀请"}"
      onclick="actOnStar('dismiss')" ${disabled}>${X_TINY_SVG}</button>
  </section>`;
}

async function renderStarInvite() {
  const offer = starInvite.offer;
  const side = $("#starSidebar"), overview = $("#starOverview");
  const host = offer?.stage === "sidebar" ? side : offer?.stage === "overview" ? overview : null;
  for (const el of [side, overview]) {
    if (el && el !== host && el.firstElementChild) el.replaceChildren();
  }
  if (!host || offer.checking) return;
  if (!offer.account) {
    if (document.hidden || window.top !== window.self) return;
    offer.checking = true;
    try {
      offer.account = await api("/api/agent/star/status", { stage: offer.stage });
    } catch {
      return;  // retry at the next sidebar refresh
    } finally {
      offer.checking = false;
    }
    if (offer !== starInvite.offer) return;
    if (!["gh", "web"].includes(offer.account.mode)) return syncStarInvite(null);
    return renderStarInvite();  // the overview may have been replaced during the lookup
  }
  if (!host.firstElementChild || host.dataset.busy !== String(starInvite.busy)) {
    host.innerHTML = starInviteHtml(offer);
    host.dataset.busy = String(starInvite.busy);
  } else {
    const count = host.querySelector(".star-count");
    if (count && count.textContent !== String(offer.replies)) count.textContent = String(offer.replies);
  }
}

async function actOnStar(action) {
  const offer = starInvite.offer;
  if (!offer || starInvite.busy) return;
  starInvite.busy = true;
  const { stage, account } = offer;
  if (action !== "star") {
    starInvite.skipped.add(stage);
    starInvite.offer = null;
  }
  renderStarInvite();
  let result;
  try {
    ({ result } = await api("/api/agent/star", { stage, action, login: account.login }));
  } catch {
    if (action !== "star") toast("未能确认操作结果，请检查面板连接");
  }
  starInvite.busy = false;
  if (action === "star" && (!result || result === "failed")) {
    Object.assign(offer, { account: { mode: "web" }, failed: true });  // the same card, now a link
    return renderStarInvite();
  }
  if (result === "starred" || result === "opened") starInvite.skipped.add("sidebar").add("overview");
  if (result === "starred") toast("已为 wechat-reply 点星，谢谢支持！");
  syncStarInvite(null);
}
