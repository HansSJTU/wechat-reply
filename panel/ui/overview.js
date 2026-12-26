// 概览: is the bot working, and what still needs doing before it can (a checklist that links to each fix).

function senderState(c) {
  const s = c?.sender, pid = c?.config_applied?.pid;
  if (!c?.bot_running) return "stopped";
  if (!s || s.pid !== pid) return "unknown";
  return s.status;  // attached | ready | detached | needs_login
}

// the running bot's transport (what it started with), else what the config says
const transportOf = c => (c?.bot_running && c?.sender && c.sender.pid === c?.config_applied?.pid && c.sender.transport)
  || c?.transport || "agent-wechat";

// the chats a plugin actually runs in (attached, not paused, 主动消息 on): only these need its credentials
const pluginUsers = pid => (state.chats || []).filter(x => (x.plugins_active || []).includes(pid));

// The daemon's own word beats the bot's last report, which lags a sign-in by up to 10 s.
const needsWxLogin = (snd, wx) => !wx?.authenticated && (snd === "needs_login" || wx?.state === "needs_login");

// What is in the way, most basic first: {title, detail, go?: {label, act, arg}}.
function setupTodo(chats = mergedChats()) {
  const c = state.config;
  if (!c || c.fetchError) return [];
  const out = [];
  if (c.error) out.push({ title: "配置文件有语法错误", detail: c.error });
  if (!c.bot_running) out.push({ title: "机器人没在运行", detail: `${c.setup_hint}，它会重新启动` });
  else if (c.bot_reload_error) out.push({ title: "机器人没能加载最新的设置", detail: c.bot_reload_error });
  const snd = senderState(c), local = transportOf(c) === "local";
  const wx = !local && state.wxAuth?.transport === "agent-wechat" ? state.wxAuth : null;
  if (snd === "attached") out.push({ title: "发送功能还没就绪", detail: "在电脑上的微信里随便给谁手动发一条文字消息，机器人就能开始发送了" });
  else if (wx?.state === "wrong_account") {
    out.push({ title: "登录的微信号不对", detail: "它不是面板数据所属的助手号，机器人不会用它工作",
      go: { label: "去处理", act: "system", arg: "storage" } });
  } else if (!local && needsWxLogin(snd, wx)) {
    out.push({ title: "助手微信号还没登录", detail: "准备一个独立的备用微信号（勿用日常主力大号），在面板中扫码接入",
      go: { label: "去扫码", act: "wx_login", arg: "" } });
  } else if (wx?.state !== "reconnecting" && (snd === "detached" || wx?.state === "offline")) {
    out.push({ title: "没连上微信", detail: local
      ? "需要用 WeChat-debug 打开微信，机器人才能发送消息"
      : `agent-wechat 没在运行：${c.setup_hint} 安装并启动它`,
      ...(local ? {} : { go: { label: "查看状态", act: "wx_login", arg: "" } }) });
  }
  const byProvider = new Map();
  for (const r of (c.models?.roles || []).filter(roleInUse)) {
    if (r.error) out.push({ title: `「${r.label}」的模型设置有问题`, detail: r.error, go: { label: "去改", act: "role", arg: r.id } });
    else if (!r.key_set) byProvider.set(r.provider, [...(byProvider.get(r.provider) || []), r.label]);
  }
  for (const p of (c.models?.providers || []).filter(p => p.used_by?.length && !p.set)) byProvider.set(p.id, p.used_by);  // plugins' own models too
  for (const [pid, labels] of byProvider) {
    const p = (c.models.providers || []).find(x => x.id === pid);
    out.push({ title: `还没配置 ${p?.label || pid} 的 API Key`, detail: `${labels.join("、")}要用它`,
      go: { label: "去配置", act: "key", arg: pid } });
  }
  for (const s of (c.sources || []).filter(x => x.attention)) {
    out.push({ title: s.relogin ? `${s.name}需要重新登录` : `${s.name}读取失败`,
      detail: s.relogin || s.health?.error || s.last_check?.detail || "登录可能过期了",
      go: { label: "去处理", act: "source", arg: s.id } });
  }
  for (const pl of (c.available_plugins || []).filter(p => p.secrets_ready === false)) {
    const users = pluginUsers(pl.id);
    if (users.length) {
      out.push({ title: pl.reply_tool ? `${pl.name}还没填 Key` : `${pl.name}还没配置凭据`,
        detail: `${users.map(x => x.name).join("、")}用了这个插件`,
        go: { label: "去配置", act: pl.reply_tool ? "source" : "plugin", arg: pl.id } });
    }
  }
  if (state.chatsLoaded && !chats.some(x => x.on)) {
    out.push({ title: "还没有开启任何会话", detail: "在会话的「配置」中打开「启用机器人」，或点「+」添加会话" });
  }
  return out;
}

function runOverviewGo(btn) {
  const { act, arg } = btn.dataset;
  if (act === "system") selectSystem(arg);
  else if (act === "key") goKey(arg);
  else if (act === "role") goSub("models", `role:${arg}`);
  else if (act === "source") goSub(sourceTab(arg), `source:${arg}`);
  else if (act === "plugin") goSub("plugins", `plugin:${arg}`);
  else if (act === "wx_login") openWxLogin();
}

// 系统设定 → 概览 (SYS_VIEWS in core.js); redrawn in place when the config it reads changes
function renderOverview() {
  if (state.view === "system" && state.sysTab === "overview") renderSystemTab();
}

// Fetch the one-shot WebP on demand. A fresh object URL replays it without another download.
let mascotPlay = 0, jumpFile = null, jumpUrl = "";
function jumpSrc() {
  jumpFile ||= fetch("/static/wechat-jump.webp")
    .then(r => r.ok ? r.blob() : Promise.reject(new Error(r.status)))
    .catch(e => { jumpFile = null; throw e; });
  return jumpFile.then(blob => URL.createObjectURL(blob));
}

function showMascot(control, action = reduceMotion() ? "still" : "jump") {
  const stage = control.closest(".mascot");
  const image = stage.querySelector("img");
  const menu = stage.querySelector(".mascot-menu");
  const toggle = image.dataset.pose === "idle" ? "logo" : "idle";
  const pose = action === "still" ? toggle : action;
  const play = pose === "jump" ? "重播动画" : "播放动画";
  const still = pose === "idle" ? "查看图标" : "恢复原图";
  menu.hidePopover?.();
  image.dataset.pose = pose;
  image.parentElement.setAttribute("aria-label", reduceMotion() ? still : play);
  menu.querySelector(".play-label").textContent = play;
  menu.querySelector(".still-label").textContent = still;
  const run = ++mascotPlay;  // a later click wins over a download still under way
  const show = src => {
    if (run !== mascotPlay) return src.startsWith("blob:") && URL.revokeObjectURL(src);
    if (jumpUrl) URL.revokeObjectURL(jumpUrl);  // the image that showed it is being replaced
    jumpUrl = src.startsWith("blob:") ? src : "";
    image.getAnimations?.().forEach(animation => animation.cancel());
    image.src = src;
    // Keep the hug and jump at full size. Ease into the CSS logo scale with the film's final zoom.
    if (pose === "jump") image.animate?.([{ scale: "1", offset: 0 }], {
      delay: 3600, duration: 700, easing: "ease-in-out", fill: "backwards"
    });
  };
  if (pose !== "jump") return show(pose === "logo" ? "/static/wechat-reply.png" : "/static/wechat-robot.webp");
  jumpSrc().then(show, () => run === mascotPlay && showMascot(control, "idle"));
}

function mascotHtml() {
  return `<div class="mascot">
    <button class="mascot-trigger" type="button" onclick="showMascot(this)" aria-label="${reduceMotion() ? "查看图标" : "播放动画"}">
      <img class="status-mascot" src="/static/wechat-robot.webp" width="768" height="512" alt="" draggable="false"
           data-pose="idle" onerror="if (this.dataset.pose !== 'idle') showMascot(this, 'idle')">
    </button>
    <button class="mascot-more" type="button" popovertarget="mascotMenu" aria-label="机器人菜单">
      <svg width="18" height="18" viewBox="0 0 18 18" fill="currentColor" aria-hidden="true">
        <circle cx="3.5" cy="9" r="1.55"/><circle cx="9" cy="9" r="1.55"/><circle cx="14.5" cy="9" r="1.55"/>
      </svg>
    </button>
    <div id="mascotMenu" class="mascot-menu" popover="auto" role="group" aria-label="机器人">
      <button type="button" onclick="showMascot(this, 'jump')">
        ${_svg('<path d="M6 4.8a1 1 0 0 1 1.55-.83l12 7.2a1 1 0 0 1 0 1.66l-12 7.2A1 1 0 0 1 6 19.2Z"/>', 16)}
        <span class="play-label">播放动画</span>
      </button>
      <button type="button" onclick="showMascot(this, 'still')">
        ${_svg('<rect x="3" y="3" width="18" height="18" rx="5"/><circle cx="9" cy="9" r="1.5"/><path d="m4 18 5-5 3 3 4-5 5 5"/>', 16)}
        <span class="still-label">查看图标</span>
      </button>
    </div>
  </div>`;
}

// Use the same live switch values as the sidebar, including chats with no profile yet.
function overviewChatSummary(chats) {
  if (!state.chatsLoaded) return "暂未获取会话状态";
  const active = chats.filter(x => x.on);
  const groups = active.filter(x => x.is_group).length;
  return active.length ? `已开启 ${active.length} 个会话 · ${groups} 个群聊 · ${active.length - groups} 个单聊` : "尚未开启会话";
}

function overviewHtml() {
  const c = state.config;
  if (!c || c.fetchError) return configErrorHtml(c);
  const snd = senderState(c), local = transportOf(c) === "local";
  const wx = !local && state.wxAuth?.transport === "agent-wechat" ? state.wxAuth : null;
  const who = wx?.authenticated && typeof wxAccountLabel === "function" ? wxAccountLabel(wx) : "";
  const wrong = wx?.state === "wrong_account";
  const sndHtml = wrong
    ? stateHtml("bad", "登录的微信号不对")
    : needsWxLogin(snd, wx) ? stateHtml("warn", "等你扫码登录")
    : wx?.state === "reconnecting" ? stateHtml("warn", "正在重新连接微信")
    : wx?.state === "offline" ? stateHtml("bad", "没连上微信")  // the daemon's own word, as above
    : {
      ready: stateHtml("ok", "就绪"),
      attached: stateHtml("warn", "等你在微信里手动发一条"),
      detached: stateHtml("bad", "没连上微信"),
      needs_login: stateHtml("warn", "已登录，等机器人连上"),
      stopped: wx?.authenticated ? stateHtml("ok", "助手号已登录") : stateHtml("idle", "机器人没在运行"),
      unknown: wx?.authenticated ? stateHtml("ok", "助手号已登录") : stateHtml("idle", "未知"),
    }[snd] || stateHtml("idle", "未知");

  const statusRows = [
    infoRow("机器人", c.bot_running ? stateHtml("ok", "运行中") : stateHtml("bad", "没在运行")),
    infoRow("发送消息", sndHtml),
    infoRow("配置同步", liveStatusHtml(c)),
  ].join("");

  const chats = mergedChats();
  const todo = setupTodo(chats);
  const todoRows = todo.map(t => rowHtml(
    `<div class="set-title-row"><span class="set-title">${esc(t.title)}</span></div>${helpHtml(esc(t.detail || ""))}`,
    t.go ? `<button type="button" class="ios-btn pri" data-act="${esc(t.go.act)}" data-arg="${esc(t.go.arg)}" onclick="runOverviewGo(this)">${esc(t.go.label)}</button>` : ""
  )).join("");

  const headline = todo.length ? `有 ${todo.length} 项待处理`
    : state.chatsLoaded && snd === "ready" && c.bot_synced ? "一切就绪" : "运行概览";

  const shortcuts = [
    ["chat", "机器人人设", "调整说话方式和回复风格", "selectSystem('chat')"],
    ["models", "模型与密钥", "选择模型，管理 API Key", "selectSystem('models')"],
    ["group", "群聊与语音", "设置主动发言和语音总结", "selectSystem('group')"],
    ["plus", "添加会话", "从微信好友或群聊中选择", "addChatPrompt()"],
  ].map(([icon, title, desc, action]) => `
    <button type="button" class="shortcut" onclick="${action}">
      <span class="shortcut-icon ${icon}">${UI_ICONS[icon]}</span>
      <span><strong>${title}</strong><small>${desc}</small></span>
      ${CHEV_SVG}
    </button>`).join("");

  const account = wx?.authenticated ? `
    <div class="overview-account">
      ${_WX_BUBBLE_SVG}<span>${esc(who || "助手号已登录")}</span>
      <div class="set-row center-act danger" role="button" tabindex="0" onclick="logoutWx(this)">退出登录</div>
    </div>` : "";

  return `<div class="overview">
    <section class="overview-status">
      <div class="overview-intro">
        ${mascotHtml()}
        <div class="overview-label">${UI_ICONS.wave}运行状态</div>
        <h2>${headline}</h2>
        <p id="overviewSummary">${overviewChatSummary(chats)}</p>
      </div>
      <div class="overview-metrics">${statusRows}</div>
    </section>
    <div id="starOverview"></div>
    ${todoRows ? secHtml("待处理", todoRows) : ""}
    <section class="shortcuts">
      <h3>常用入口</h3>
      <div class="shortcut-grid">${shortcuts}</div>
    </section>
    ${account}
  </div>`;
}
