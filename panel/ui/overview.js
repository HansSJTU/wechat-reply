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
function setupTodo() {
  const c = state.config;
  if (!c || c.fetchError) return [];
  const out = [];
  if (c.error) out.push({ title: "配置文件有语法错误", detail: c.error });
  if (!c.bot_running) out.push({ title: "机器人没在运行", detail: "打开 WeChat Monitor，或在项目目录运行 uv run monitor.py" });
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
  } else if (snd === "detached" || wx?.state === "offline") {
    out.push({ title: "没连上微信", detail: local
      ? "需要用 WeChat-debug 打开微信，机器人才能发送消息"
      : "agent-wechat 没在运行：在项目目录运行 scripts/setup.sh 安装并启动它",
      ...(local ? {} : { go: { label: "查看状态", act: "wx_login", arg: "" } }) });
  }
  const byProvider = new Map();
  for (const r of (c.models?.roles || []).filter(roleInUse)) {
    if (r.error) out.push({ title: `「${r.label}」的模型设置有问题`, detail: r.error, go: { label: "去改", act: "role", arg: r.id } });
    else if (!r.key_set) byProvider.set(r.provider, [...(byProvider.get(r.provider) || []), r.label]);
  }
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
  if (!(state.chats || []).some(x => x.on)) {
    out.push({ title: "还没有开启任何会话", detail: "在左边选一个会话，打开「启用机器人」；没有的话点「+」添加" });
  }
  return out;
}

function runOverviewGo(btn) {
  const { act, arg } = btn.dataset;
  if (act === "system") selectSystem(arg);
  else if (act === "key") goKey(arg);
  else if (act === "role") goSub("models", `role:${arg}`);
  else if (act === "source") goSub(sourceTab(arg), `source:${arg}`);
  else if (act === "plugin") goSub("proactive", `plugin:${arg}`);
  else if (act === "wx_login") openWxLogin();
}

// 系统设定 → 概览 (SYS_VIEWS in core.js); redrawn in place when the config it reads changes
function renderOverview() {
  if (state.view === "system" && state.sysTab === "overview") renderSystemTab();
}

function overviewHtml() {
  const c = state.config;
  if (!c || c.fetchError) return configErrorHtml(c);
  const snd = senderState(c), local = transportOf(c) === "local";
  const wx = !local && state.wxAuth?.transport === "agent-wechat" ? state.wxAuth : null;
  const st = (dot, text, cls = "") => `<span class="dot ${dot}"></span><span class="set-val ${cls}">${esc(text)}</span>`;
  const who = wx?.authenticated && typeof wxAccountLabel === "function" ? wxAccountLabel(wx) : "";
  const wrong = wx?.state === "wrong_account";
  const sndHtml = wrong
    ? `${st("red", "登录的微信号不对", "err")}<button type="button" class="ios-btn pri" onclick="selectSystem('storage')">去处理</button>`
    : needsWxLogin(snd, wx)
    ? `${st("orange", "等你扫码登录", "warn")}<button type="button" class="ios-btn pri" onclick="openWxLogin()">去扫码</button>`
    : wx?.state === "offline" ? st("red", "没连上微信", "err")  // the daemon's own word, as above
    : {
      ready: st("green", who ? `就绪 · ${who}` : "就绪"),
      attached: st("orange", "等你在微信里手动发一条", "warn"),
      detached: st("red", "没连上微信", "err"),
      needs_login: st("orange", "已登录，等机器人连上", "warn"),
      stopped: wx?.authenticated ? st("green", who ? `已登录 · ${who}` : "助手号已登录") : st("gray", "机器人没在运行"),
      unknown: wx?.authenticated ? st("green", who ? `已登录 · ${who}` : "助手号已登录") : st("gray", "未知"),
    }[snd] || st("gray", "未知");

  const statusRows = [
    infoRow("机器人", c.bot_running ? st("green", "运行中") : st("red", "没在运行", "err")),
    infoRow("发送消息", sndHtml),
    infoRow("配置同步", liveStatusHtml(c)),
  ].join("");

  const todo = setupTodo();
  const todoRows = todo.length ? todo.map(t => rowHtml(
    `<div class="set-title-row"><span class="set-title">${esc(t.title)}</span></div>${helpHtml(esc(t.detail || ""))}`,
    t.go ? `<button type="button" class="ios-btn pri" data-act="${esc(t.go.act)}" data-arg="${esc(t.go.arg)}" onclick="runOverviewGo(this)">${esc(t.go.label)}</button>` : ""
  )).join("") : infoRow("一切就绪", st("green", "正常"), "机器人可以在开启的会话里正常工作了");

  const quickRows = [
    rowHtml('<div class="set-title-row"><span class="set-title">机器人的人设和说话方式</span></div>',
      CHEV_SVG, "nav-row", `role="button" tabindex="0" onclick="selectSystem('chat')"`),
    rowHtml('<div class="set-title-row"><span class="set-title">模型选择与 API Key</span></div>',
      CHEV_SVG, "nav-row", `role="button" tabindex="0" onclick="selectSystem('models')"`),
    rowHtml('<div class="set-title-row"><span class="set-title">群聊发言与语音总结</span></div>',
      CHEV_SVG, "nav-row", `role="button" tabindex="0" onclick="selectSystem('group')"`),
    rowHtml('<div class="set-title-row"><span class="set-title">添加一个微信会话</span></div>',
      `<button type="button" class="ios-btn" onclick="addChatPrompt()">+ 添加</button>`),
  ].join("");

  const logoutCard = wx?.authenticated
    ? secHtml("", `<div class="set-row center-act danger" role="button" tabindex="0" onclick="logoutWx(this)">退出登录</div>`)
    : "";

  return pageHead("概览", "机器人在不在正常工作，还有什么要处理")
    + secHtml("运行状态", statusRows)
    + secHtml(todo.length ? `待处理（${todo.length}）` : "待处理", todoRows)
    + secHtml("常用入口", quickRows)
    + logoutCard;
}
