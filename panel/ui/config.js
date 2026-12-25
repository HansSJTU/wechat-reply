// Settings: Apple macOS / iOS Inset Grouped cards and controls, saved as soon as each field changes.
// Zero-callout inheritance on per-chat 配置: inherited fields show global defaults quietly via placeholders
// or tri-state "默认（…）" pop-ups; clearing or picking "默认（…）" reverts to global without row clutter.

// ---- Global values: what config.local.toml sets over config.toml ----
function sysItem(path) {
  const c = state.config;
  return { value: getPath(c.shared, path), source: hasPath(c.shared_local, path) ? "local" : "default",
           default: getPath(c.shared_defaults, path) };
}

// a source's / plugin's settings: the ones on its page, and the ones on its 高级设置 page
const pagePaths = fields => ({ main: new Set(fields.filter(fd => !fd.advanced).map(fd => fd.path)),
                               adv: new Set(fields.filter(fd => fd.advanced).map(fd => fd.path)) });

// [the rows of its page, those of its 高级设置, the card of a model it can have of its own, with what goes with it ("" for none)]
function sysRows(fields) {
  const rows = [], adv = [], models = [];
  const here = pagePaths(fields);
  for (const fd of fields) {
    const html = settingRow("sys", fd.path, sysItem(fd.path), fd, { here: fd.advanced ? here.adv : here.main });
    (fd.advanced ? adv : fd.kind === "model" || fd.card === "model" ? models : rows).push(html);
  }
  return [rows, adv, models.length ? secHtml("模型选择", models.join("")) : ""];
}

function resolveSysField(fd, item) {
  const nonMac = Boolean(state.config?.platform && state.config.platform !== "darwin");
  if (!nonMac || !fd.enumNonMac) return fd;
  const cur = String(item.value ?? "");
  if (cur === "local") {
    return {
      ...fd,
      enum: { ...fd.enumNonMac, local: fd.localOnlyLabel || "本机微信（仅 macOS）" },
      help: fd.helpNonMac || fd.help,
    };
  }
  return { ...fd, enum: fd.enumNonMac, help: fd.helpNonMac || fd.help };
}

// ---- Render schema sections cleanly as Apple inset grouped cards ----
function renderSchemaSections(pageId, sections) {
  const main = new Set(sections.filter(s => !s.folded).flatMap(s => s.fields.map(fd => fd.path)));
  return sections.map(sec => {
    const here = sec.folded ? new Set(sec.fields.map(fd => fd.path)) : main;  // a 高级 group is a page of its own
    const rows = sec.fields.map(fd => {
      if (fd.kind === "longstr") return promptNavRow(fd, here);
      const item = sysItem(fd.path);
      const eff = resolveSysField(fd, item);
      let html = settingRow("sys", fd.path, item, eff, { here });
      if (eff !== fd && String(item.value ?? "") === "local") {
        html = html.replace('data-v="local" onclick="pickSeg(this)"', 'data-v="local" disabled');
      }
      return html;
    }).join("");
    if (sec.folded) {
      return sec.fields.some(fd => rowShown("sys", fd, here)) ? foldSecHtml(`${pageId}|${sec.title}`, sec.title, sec.summary || "", rows) : "";
    }
    return secHtml(sec.title, rows, sec.footer || "");
  }).join("");
}

function viewSysPage(id) {
  const c = state.config;
  const err = configErrorHtml(c);
  if (err) return err;
  const page = SYS_PAGES[id];
  if (state.sub?.startsWith("prompt:")) {  // one long prompt, edited on a page of its own (promptNavRow)
    const path = state.sub.slice("prompt:".length);
    const fd = page.sections.flatMap(sec => sec.fields).find(f => f.path === path);
    if (fd) {
      const item = sysItem(path);
      const changed = item.default !== undefined && !same(item.value, item.default);
      const reset = changed ? secHtml("", `<div class="set-row center-act danger" role="button" tabindex="0" data-scope="sys"`
        + ` data-reset="${esc(path)}" onclick="resetPath(this)">恢复默认</div>`, "换回自带的版本，你改过的内容会丢掉。") : "";
      return notice() + subPageHtml(page.title, fd.label,
        secHtml("", settingRow("sys", path, item, fd, { bare: true }), esc(fd.help || "")) + reset);
    }
  }
  return notice() + pageHead(page.title, page.sub) + renderSchemaSections(id, page.sections);
}

// a long prompt on a 系统设定 page, as iOS lists a note: its name, two lines of it, 默认 / 已修改, a chevron. Its
// `when` works as a setting row's: hidden by a control on this page (refreshWhen), else a note naming that control
function promptNavRow(fd, here) {
  const item = sysItem(fd.path);
  const changed = item.default !== undefined && !same(item.value, item.default);
  const text = String(item.value ?? "").replace(/\s+/g, " ").trim();
  const hide = Boolean(fd.when) && !whenShown("sys", fd.when, false, here);
  const off = fd.when && !hide ? whenOffNote("sys", fd.when) : "";
  const lbl = `<div class="set-title-row"><span class="set-title">${esc(fd.label)}</span>${keyHtml(fd.path)}</div>`
    + helpHtml(esc(fd.help || "")) + (text ? `<div class="set-help nav-preview">${esc(text)}</div>` : "")
    + (off ? `<div class="set-help when-off">${esc(off)}</div>` : "");
  const val = `<span class="set-val${changed ? " own" : ""}">${changed ? "已修改" : text ? "默认" : "未设置"}</span>`;
  const when = fd.when ? ` data-when="${esc(whenPaths(fd.when).filter(p => here.has(p)).join(","))}"${hide ? " hidden" : ""}` : "";
  return rowHtml(lbl, `${val}${CHEV_SVG}`, `nav-row${off ? " idle" : ""}`, `role="button" tabindex="0" data-sub="prompt:${esc(fd.path)}"`
    + ` onclick="openSub(this.dataset.sub)" data-scope="sys" data-path="${esc(fd.path)}"${when}`);
}

// ---- Category 1: 模型与密钥 ----
const roleInfo = id => state.config?.models?.roles?.find(r => r.id === id) || { id, label: id, needs: "generate", description: "", params: {} };
const API_LABELS = { responses: "Responses API", chat: "Chat Completions" };
const NEED_LABELS = { generate: "文字 / 图片", video: "看视频", "decisions:text": "文字打分", "decisions:audio": "音频打分", transcribe: "语音转写" };
// a provider serves text decisions without a Decisions API of its own: its chat model writes the probabilities
const emulatedOn = (p, needs) => needs.startsWith("decisions:") && !(p.native || []).includes(needs);

function providerPage(p) {
  const cred = secHtml("凭据", secretRowsHtml(p, { label: "API Key", help: p.help }),
    "保存在本机 <code>secrets/keys.toml</code>（600 权限），改完无需重启。");
  const info = secHtml("能力与使用", [
    infoRow("当前用于", `<span class="set-val">${esc(p.used_by.join("、") || "暂未使用")}</span>`),
    infoRow("支持能力", `<span class="set-val">${esc(p.can.map(n => (NEED_LABELS[n] || n) + (emulatedOn(p, n) ? "（模拟）" : "")).join(" / "))}</span>`,
      p.can.some(n => emulatedOn(p, n)) ? "「模拟」：没有 Decisions API，由对话模型直接写出各项概率" : ""),
    infoRow("接口协议", `<span class="set-val">${esc(p.api ? API_LABELS[p.api] || p.api : "专用接口（没有对话模型）")}</span>`),
  ].join(""));
  const urlRow = settingRow("sys", `providers.${p.id}.base_url`,
    { value: p.base_url, source: p.base_url_local ? "local" : "default", default: p.base_url_default ?? undefined },
    { label: "接口地址" });
  // the Decisions API (打分 / 语种识别) sits beside base_url unless a gateway serves it elsewhere
  const decRow = p.decisions_url ? settingRow("sys", `providers.${p.id}.decisions_url`,
    { value: p.decisions_url, source: p.decisions_url_local ? "local" : "default", default: p.decisions_url_default },
    { label: "打分接口地址", help: "默认跟着接口地址走；代理把 Decisions API 放在别的路径时改这里" }) : "";
  return cred + info + foldSecHtml(`prov_adv|${p.id}`, "高级设置", "自定义代理或网关地址", urlRow + decRow);
}

const DECISIONS_HELP = "OpenAI 和 Gemini 有专门的打分接口，直接返回概率。其他供应商没有，标着「模拟打分」：由对话模型自己写出概率，没那么准，也稍慢";

// Provider + Model ID paired rows inside role detail page
function modelPairHtml(scope, path, effUse, r, hidden = false) {
  const [pid, name] = String(effUse).includes("/")
    ? [effUse.slice(0, effUse.indexOf("/")), effUse.slice(effUse.indexOf("/") + 1)]
    : ["", ""];
  // only the providers that can serve this role are offered (the one set now stays, so it can be changed)
  const provs = (state.config?.models?.providers || []).filter(p => p.can.includes(r.needs) || p.id === pid);
  const provOpts = provs.map(p => [p.id, p.label + (p.can.includes(r.needs) ? "" : "（不支持）")
    + (emulatedOn(p, r.needs) && p.can.includes(r.needs) ? "（模拟打分）" : "") + (p.set ? "" : "（未配 Key）")]);
  const ph = (provs.find(p => p.id === pid)?.suggest || {})[r.needs] || "如 gpt-6.2-sol";
  return `<div class="cfg-field model-pair" data-scope="${scope}" data-path="${esc(path)}" data-type="model" data-needs="${esc(r.needs)}" data-orig="${esc(JSON.stringify(effUse))}"${hidden ? " hidden" : ""}>
    ${rowHtml(`<div class="set-title-row"><span class="set-title">供应商</span>${keyHtml(path)}</div>`
        + helpHtml(r.needs === "decisions:text" ? DECISIONS_HELP : ""),
      popupHtml(provOpts, pid, { cls: "mdl-src", attrs: 'onchange="modelSrcChanged(this)"' }))}
    ${rowHtml(`<div class="set-title-row"><span class="set-title">模型 ID</span></div>`,
      `<span class="ios-inline-wrap"><input type="text" class="ios-inline-in mdl-name" style="width:${inlineW(name || ph, 10)}" value="${esc(name)}" placeholder="${ph}"></span>`)}
  </div>`;
}

// A plugin's own model (param_meta kind "model", 系统设定 only): whose it is, and 供应商 + 模型 ID once it names its own.
// Its value is "provider/model", or "" to follow the role `follows`.
function modelSettingHtml(path, item, m) {
  const custom = String(item.value ?? "").includes("/"), now = roleInfo(m.follows).model;
  const lbl = `<div class="set-title-row"><span class="set-title">${esc(m.label || path)}</span>${keyHtml(path)}</div>`
    + (now ? `<div class="set-help model-now"${custom ? " hidden" : ""}>${esc(`现在是 ${now}`)}</div>` : "") + helpHtml(esc(m.help || ""));
  return rowHtml(lbl, popupHtml([["follow", followLabel(m.follows)], ["custom", "单独指定"]], custom ? "custom" : "follow",
      { attrs: `data-path="${esc(path)}" data-follows="${esc(m.follows)}" onchange="setModelSource(this)"` }))
    + modelPairHtml("sys", path, custom ? String(item.value) : ownModelStart(path, m.follows), { needs: m.needs }, !custom);
}

// the model a setting starts from when it gets one of its own: config.toml's, else the one it followed
function ownModelStart(path, follows) {
  const def = String(sysItem(path).default ?? "");
  return def.includes("/") ? def : roleInfo(follows).use || defaultCustomUse();
}

// Following another model, or one of its own: the rows for that (供应商 + 模型 ID, a chat's 推理参数) fold as a `when` row
// does, at once; put back when the save is turned down. `body`: the save; `undo` puts the control back.
async function switchModel(ctl, own, scope, body, undo) {
  const row = ctl.closest(".set-row"), page = scrollBox();
  const fold = on => {
    for (const [el, show] of [[row.nextElementSibling, on], [page.querySelector(".model-params"), on], [row.querySelector(".model-now"), !on]]) {
      if (el?.matches(".model-pair, .model-params, .model-now")) setShown(el, show);
    }
  };
  fold(own);
  const pair = row.nextElementSibling;
  if (!own && pair?.matches(".model-pair")) {  // what was typed there is dropped: it would hold back every redraw, and go along with a later save
    markField(pair, null);
    delete pair.dataset.retry;
  }
  try {
    applyConfigResult(await writeConfig(scope, body), { quiet: true });
  } catch (e) {
    undo();
    fold(!own);
    toast("切换失败：" + e.message);
  }
}

function setModelSource(sel) {
  const { path, follows } = sel.dataset, own = sel.value === "custom";
  const back = own === String(sysItem(path).default ?? "").includes("/");  // what config.toml says is not written again
  return switchModel(sel, own, "sys", back ? { resets: [path] } : { updates: { [path]: own ? ownModelStart(path, follows) : "" } },
    () => { sel.value = own ? "follow" : "custom"; });
}

// Helper: resolved provider/model string of global reply (used when un-following reply)
function defaultCustomUse() {
  const raw = state.config?.shared?.models?.reply?.use;
  if (raw && String(raw).includes("/")) return raw;
  const p = (state.config?.models?.providers || [])[0];
  return p ? `${p.id}/` : "openai/";
}

// config.toml's [models.<rid>].use, else the role's built-in default: what a reset goes back to
const roleDefaultUse = rid => String(state.config?.shared_defaults?.models?.[rid]?.use ?? roleInfo(rid).defaults?.use ?? "reply");
const roleStart = rid => roleDefaultUse(rid).includes("/") ? roleDefaultUse(rid) : defaultCustomUse();

function toggleRoleFollow(rid, input) {
  const follow = input.checked, defUse = roleDefaultUse(rid), path = `models.${rid}.use`;
  // following reply, or leaving it for a role whose config.toml default names a model of its own: back to the default
  const back = follow ? defUse === "reply" : defUse.includes("/");
  return switchModel(input, !follow, "sys", back ? { resets: [path] } : { updates: { [path]: follow ? "reply" : roleStart(rid) } },
    () => { input.checked = !follow; });
}

// what a role that follows another one shows: 跟随主力模型 for 回复, else that role by name
const followLabel = use => use === "reply" ? "跟随主力模型" : `跟随「${roleInfo(use).label || use}」`;

// when a role runs: what a role nothing calls now says (模型与密钥), naming the controls that turn it on
const ROLE_USED_WHEN = {
  judge: "「主动发言」开着、「判断模式」选「模型判断」时才用（群聊与语音，或群的配置）",
  decide: "「主动发言」开着、「判断模式」选「打分」，或有会话开着跟随它的插件（重大新闻、盯消息）时才用",
  memory: "有会话打开「长期记忆」时才用（会话的配置 → 基本开关）",
  proactive: "有会话打开「主动消息」时才用（会话的配置 → 基本开关）",
  vision: "「识别收到的表情包」打开时才用（媒体与内容）",
  link_summary: "「链接解析」「文件」或转发记录看图打开时才用（媒体与内容）",
  video: "「视频理解」打开时才用（媒体与内容）",
  stt: "「识别模式」选直接转写，或外部服务失败时降级到内置转写才用（群聊与语音）",
};

function roleDetailPage(scope, r, { own, def }) {
  const id = r.id;
  const effUse = own?.use ?? def?.use ?? r.defaults?.use ?? "reply";
  const follows = !String(effUse).includes("/");
  const idle = roleInUse(r) ? ""
    : `<div class="idlebox">当前没在用：${esc(ROLE_USED_WHEN[id] || "现在的设置用不到它")}。这里的设置会保留，用到时就按它来。</div>`;
  const warn = idle + (r.error ? `<div class="warnbox">${esc(r.error)}</div>`
    : r.provider && !r.key_set ? `<div class="warnbox">还没配置 ${esc(r.provider_label || r.provider)} 的 API Key，<a href="#" data-provider="${esc(r.provider)}" onclick="goKey(this.dataset.provider);return false">前往配置</a>。</div>`
    : "");

  let modelRows = "";
  const isChat = scope === "chat";
  const chatCustom = isChat && !blank(own);
  if (isChat) {
    const gReply = roleInfo("reply").model || "全局主力模型";
    modelRows += infoRow("模型来源", popupHtml([["", `默认（${gReply}）`], ["custom", "为此会话单独指定"]],
      chatCustom ? "custom" : "", { attrs: 'onchange="setChatModelMode(this)"', muted: !chatCustom }));
    modelRows += modelPairHtml("chat", "models.reply.use", chatCustom ? effUse : defaultCustomUse(), r, !chatCustom);
  } else {
    if (follows && effUse !== "reply") {  // set by hand in config.local.toml: say which, the switch can still change it
      modelRows += infoRow(followLabel(effUse), `<span class="set-val">${esc(r.model || "")}</span>`,
        `用和「${roleInfo(effUse).label || effUse}」相同的供应商与模型（config.local.toml 里的 use = "${effUse}"）`);
    }
    if (id !== "reply" && r.needs === "generate" && r.follows !== false) {  // 视频理解 can't follow: 回复 takes no video
      modelRows += infoRow("跟随主力模型", switchHtml(effUse === "reply", `data-role="${esc(id)}" onchange="toggleRoleFollow(this.dataset.role, this)"`),
        "和「回复」使用相同的供应商与模型");
    }
    modelRows += modelPairHtml("sys", `models.${id}.use`, follows ? roleStart(id) : effUse, r, follows);
  }

  let paramCard = "";
  if (r.needs === "generate" || r.needs === "video") {
    // each param inherits (r.inherited: what it is once this role's own value is reset): 默认（…） resets it
    const ownHas = k => isTable(own) && k in own;
    const src = k => ownHas(k) ? (isChat ? "chat" : "local") : "default";
    const inh = r.inherited || {};
    // thinking off on a provider that switches it: no effort goes out (ai/registry.effort_dropped), so no picker
    const effRow = r.effort_dropped
      ? infoRow("推理强度", '<span class="set-val">不使用</span>', "关闭深度思考时不发送推理强度；打开深度思考后可以设置")
      : settingRow(scope, `models.${id}.effort`,
        { value: r.params?.effort ?? "", source: src("effort"), default: inh.effort ?? "" },
        { label: "推理强度", help: "越高越仔细，延迟也更高", enum: EFFORT_LABELS }, { inheritable: true });
    const showThinking = Boolean(r.thinking) || ownHas("thinking");
    const thinkRow = showThinking ? settingRow(scope, `models.${id}.thinking`,
      { value: Boolean(r.params?.thinking), source: src("thinking"), default: "thinking" in inh ? Boolean(inh.thinking) : null },
      { label: "深度思考", kind: "bool", help: "打开会多思考几秒，简单任务建议关闭" }, { inheritable: true }) : "";
    paramCard = secHtml("推理参数", effRow + thinkRow);
    if (isChat) paramCard = `<div class="when-group model-params"${chatCustom ? "" : " hidden"}>${paramCard}</div>`;
  }
  const emu = r.emulated ? `<div class="idlebox">${esc(r.provider_label || r.provider)} 没有 Decisions API，现在是<b>模拟打分</b>：`
    + "把问题交给它的对话模型，让它直接写出每一项的概率（0–1），再按同样的阈值判断。比原生打分慢一些、按输出计费；"
    + "要原生打分，供应商选 OpenAI 或 Gemini。</div>" : "";
  const t = r.test, shown = t && state.modelTests?.[testKey(scope, r.id)] !== "run";
  const answer = shown ? `<p class="test-ft${t.ok ? "" : " err"}">${t.ok ? "返回" : "错误"}：${esc(t.ok ? t.text : t.error)}</p>` : "";
  const testCard = r.error ? "" : secHtml("连通测试", testRowHtml(scope, r), answer, "",
    `${esc(r.test_what || "")}。用内置样例真调一次${isChat ? "这个会话现在用的模型" : "当前模型"}，会产生一次很小的费用；换了供应商或模型后会自动测一次。`);
  return warn + emu + secHtml("模型选择", modelRows, esc(r.description || "")) + paramCard + testCard;
}

// 试一下 on a model page: one real call through the API the role needs (panel/api/models.py test_model); scope "chat":
// the model this chat uses for it
const testKey = (scope, rid) => scope === "chat" ? `${state.detail?.chat}|${rid}` : rid;

function testRowHtml(scope, r) {
  // iOS Settings style: a 状态 row with its value on the right and a tinted action row; the answer is footer text
  const t = r.test, running = state.modelTests?.[testKey(scope, r.id)] === "run";
  const val = running ? '<span class="spin"></span><span class="set-val">测试中…</span>'
    : !t ? '<span class="set-val">未测试</span>'
    : t.ok ? stateHtml("ok", `可用 · ${t.seconds} 秒${t.mode ? ` · ${t.mode}` : ""}`)
    : stateHtml("bad", `不可用 · ${t.seconds} 秒`);
  const rows = [rowHtml('<div class="set-title-row"><span class="set-title">状态</span></div>', `<span class="test-val">${val}</span>`)];
  rows.push(`<div class="set-row center-act tint${running ? " off" : ""}" role="button" tabindex="0"`
    + ` onclick="if(!this.classList.contains('off'))testModel('${esc(r.id)}', '${scope}')">${t ? "重新测试" : "测试连接"}</div>`);
  return rows.join("");
}

async function testModel(rid, scope = "sys") {
  const key = testKey(scope, rid), chat = scope === "chat" ? state.detail?.chat : "";
  state.modelTests = { ...(state.modelTests || {}), [key]: "run" };
  redrawConfig();
  try {
    const t = await api("/api/agent/model/test", { role: rid, chat });
    const r = chat ? state.detail?.chat === chat && state.detail.reply_role : roleInfo(rid);
    if (r && t.use === r.use) r.test = t;  // the model may have changed meanwhile: that one's result says nothing
    toast(t.ok ? `「${r?.label || rid}」可用（${t.seconds}s）` : `「${r?.label || rid}」不可用：${t.error}`);
  } catch (e) {
    toast("测试失败：" + e.message);
  } finally {
    delete state.modelTests[key];
    redrawConfig();
  }
}

function setChatModelMode(sel) {
  const own = sel.value === "custom", put = on => { sel.value = on ? "custom" : ""; sel.parentElement.classList.toggle("muted", !on); };
  put(own);
  return switchModel(sel, own, "chat", own ? { updates: { "models.reply.use": defaultCustomUse() } } : { resets: ["models.reply"] },
    () => put(!own));
}

function viewSystemModels(c) {
  const err = configErrorHtml(c);
  if (err) return err;
  // every role is listed: what turns one on is on another page, so one nothing calls now says so (未使用)
  const { roles, providers } = c.models;
  const local = c.shared_local?.models || {}, defs = c.shared_defaults?.models || {};

  if (state.sub?.startsWith("provider:")) {
    const p = providers.find(x => `provider:${x.id}` === state.sub);
    if (p) return notice() + subPageHtml("模型与密钥", p.label, providerPage(p));
  }
  if (state.sub?.startsWith("role:")) {  // any role: a link may still point at one whose mode was just turned off
    const r = c.models.roles.find(x => `role:${x.id}` === state.sub);
    if (r) return notice() + subPageHtml("模型与密钥", r.label, roleDetailPage("sys", r, { own: local[r.id], def: defs[r.id] }));
  }

  const roleRow = r => {
    const effUse = local[r.id]?.use ?? defs[r.id]?.use ?? r.defaults?.use ?? "reply";
    const follows = !String(effUse).includes("/");
    let val;
    if (!roleInUse(r)) val = '<span class="set-val">未使用</span>';
    else if (r.error) val = stateHtml("bad", "设置异常");
    else if (r.provider && !r.key_set) val = stateHtml("warn", "缺 Key");
    else if (follows) val = `<span class="set-val">${esc(followLabel(effUse))}</span>`;
    else {
      const name = (r.model || effUse) + (r.emulated ? "（模拟打分）" : "");
      val = !r.test ? `<span class="set-val">${esc(name)}</span>`
        : r.test.ok ? stateHtml("ok", name, `${name}：测试可用`) : stateHtml("bad", name, `${name}：测试不可用：${r.test.error}`);
    }
    const off = roleInUse(r) ? "" : `<span class="when-off">当前没在用：${esc(ROLE_USED_WHEN[r.id] || "现在的设置用不到它")}</span>`;
    return navRowHtml(`role:${r.id}`, `${esc(r.id === "reply" ? "回复（主力模型）" : r.label)}${keyHtml("models." + r.id)}`,
      esc(r.description) + (off ? `<br>${off}` : ""), val, { cls: off ? "idle" : "" });
  };

  const provRow = p => {
    const used = p.used_by.length ? `用于 ${p.used_by.slice(0, 3).join("、")}${p.used_by.length > 3 ? ` 等 ${p.used_by.length} 项` : ""}` : "暂未使用";
    const st = p.set ? stateHtml("ok", "已配置")
      : p.used_by.length ? stateHtml("warn", "缺 Key")
      : '<span class="set-val">未配置</span>';
    return navRowHtml(`provider:${p.id}`, esc(p.label), esc(used), st, { icon: iconBadge(PROVIDER_STYLE, p.id, UI_ICONS.cpu, "#636366") });
  };

  const replyRole = roles.find(r => r.id === "reply");
  const followRoles = roles.filter(r => r.id !== "reply" && r.defaults?.use === "reply");
  const specialRoles = roles.filter(r => r.id !== "reply" && r.defaults?.use !== "reply");
  const customFollowN = followRoles.filter(r => String(local[r.id]?.use ?? defs[r.id]?.use ?? "reply").includes("/")).length;
  const followSummary = customFollowN
    ? `${followRoles.length} 项用途中已有 ${customFollowN} 项单独指定，其余跟随主力模型`
    : followRoles.length > 4 ? `${followRoles.map(r => r.label).slice(0, 4).join("、")}等 ${followRoles.length} 项当前均跟随主力模型`
    : `${followRoles.map(r => r.label).join("、")}当前跟随主力模型`;

  const usedProvs = providers.filter(p => p.used_by.length);
  const idleProvs = providers.filter(p => !p.used_by.length);

  return notice()
    + pageHead("模型与密钥", "先配置服务商的 API Key，再决定各类任务交给哪个模型")
    + (replyRole ? secHtml("主力模型", roleRow(replyRole),
        `默认同时服务${["回复", ...followRoles.map(r => r.label)].join("、")}；单个会话可在其「配置」里覆盖。`) : "")
    + (specialRoles.length ? secHtml("专用模型", specialRoles.map(roleRow).join(""), "这几项需要专门的多模态、打分或语音转写接口，各自独立指定模型。") : "")
    + (followRoles.length ? foldSecHtml("models|follow", "按用途单独指定", followSummary, followRoles.map(roleRow).join("")) : "")
    + (usedProvs.length ? secHtml("正在使用的供应商", usedProvs.map(provRow).join("")) : "")
    + (idleProvs.length ? foldSecHtml("models|idle_provs", "其他可用供应商", idleProvs.map(p => p.label).join("、"),
        idleProvs.map(provRow).join("")
        + `<div class="set-row"><div class="set-lbl"><div class="set-help">要接入其他 OpenAI 兼容接口（如自建 vLLM / Ollama），在 <code>config.local.toml</code> 添加 <code>[providers.名字]</code> 写上 <code>api = "chat"</code> 和 <code>base_url</code> 即可自动出现。</div></div></div>`) : "");
}

async function goSub(sysTab, subKey) {
  if (state.view !== "system" || state.sysTab !== sysTab) {
    if (!(await selectSystem(sysTab))) return;
  }
  await openSub(subKey);
}

async function goKey(pid) {
  return goSub("models", `provider:${pid}`);
}

// ---- Category 4: 媒体与内容 (图片与表情包 + 通用解析引擎 + 内容平台与登录) ----
async function saveSystemSwitch(path, on) {
  applyConfigResult(await writeConfig("sys", { updates: { [path]: on } }), { quiet: true });
}

// an API key (高德地图) rather than a site login: same card, its own words
const isKeyAuth = src => src.auth?.kind === "key";

function sourceLoginStatus(src) {  // [tone, words] for stateHtml
  const a = src.auth, chk = src.last_check;
  if (isKeyAuth(src)) {
    if (!a.set) return ["idle", "未填写"];
    if (chk && !chk.ok) return ["bad", chk.detail || "Key 不可用"];
    return ["ok", chk?.ok ? chk.detail : "已填写"];
  }
  if (src.relogin) return ["bad", "需要重新扫码登录"];
  if (!a?.set) return ["idle", "未登录"];
  if (chk?.unsure) return ["idle", "暂时无法确认"];  // the check itself got no answer: not proof the login is gone
  if (chk && !chk.ok) return ["bad", src.qr_login ? "需要重新扫码登录" : "登录已失效"];
  if (chk && chk.ok && /^已登录/.test(chk.detail || "")) return ["ok", chk.detail];
  return ["ok", "已登录"];
}

function sourceAuthCard(src) {
  const a = src.auth;
  if (!a) return "";
  const statusCtl = stateHtml(...sourceLoginStatus(src));
  const paste = a.paste, isKey = isKeyAuth(src);
  const headLeft = `<div class="set-title-row"><span class="set-title">${isKey ? "Key 状态" : "登录状态"}</span>${paste && !src.qr_login ? keyHtml(paste.key) : ""}</div>${helpHtml(esc(a.help || paste?.help || ""))}`;
  const statusRow = rowHtml(headLeft, statusCtl);
  const envRow = a.env ? infoRow("凭据来源", '<span class="set-val">环境变量（请改环境变量）</span>') : "";
  const logoutBtn = `<button type="button" class="ios-btn danger" onclick="logoutSource('${esc(src.id)}', this)"${a.env ? " disabled" : ""}>${isKey ? "删除 Key" : "退出登录"}</button>`;
  let actionRow = "";
  if (src.qr_login || a.env) {
    const btns = [];
    if (src.qr_login) {
      const lbl = a.set ? "重新扫码" : "扫码登录";
      btns.push(`<button type="button" class="ios-btn pri" onclick="startSourceQr('${esc(src.id)}')"${a.env ? " disabled" : ""}>${lbl}</button>`);
    }
    if (a.set) btns.push(logoutBtn);
    const envHint = src.qr_login ? "当前由环境变量提供，扫码登录与退出登录已禁用"
      : `当前由环境变量提供，修改与${isKey ? "删除" : "退出登录"}已禁用`;
    actionRow = btns.length ? infoRow("账号操作", `<span class="card-actions">${btns.join("")}</span>`, a.env ? envHint : "") : "";
  }
  const qrRow = src.qr_login && !a.env ? sourceQrRowHtml(src) : "";
  let pasteRow = "";
  if (paste && !a.env) {
    const ph = a.set ? "粘贴新的值来替换" : "粘贴到这里";
    const inputCtl = `<div class="secret-ctl">
      <input type="password" class="ios-field mono" autocomplete="off" spellcheck="false"
        placeholder="${ph}"
        onkeydown="if (event.key === 'Enter' && !event.isComposing) saveSecret(this)">
      <button type="button" class="ios-btn${src.qr_login ? "" : " pri"}" onclick="saveSecret(this)">保存</button>
      ${!src.qr_login && a.set ? logoutBtn : ""}
    </div>`;
    if (src.qr_login) {
      const lbl = `<div class="set-title-row"><span class="set-title">手动粘贴 Cookie（备用）</span>${keyHtml(paste.key)}</div>${helpHtml(esc(paste.help || ""))}`;
      pasteRow = rowHtml(lbl, inputCtl, "stack secret", `data-key="${esc(paste.key)}"`);
    } else {
      pasteRow = `<div class="set-row secret" data-key="${esc(paste.key)}">${inputCtl}</div>`;
    }
  }
  const what = isKey ? "Key" : "登录状态";
  const footer = a.env
    ? `当前${what}由环境变量提供（优先于 <code>secrets/keys.toml</code>），请修改环境变量。`
    : `${what}保存在本机 <code>secrets/keys.toml</code>（600 权限），改完自动生效。`;
  return secHtml(isKey ? "API Key" : "账号登录", statusRow + envRow + actionRow + qrRow + pasteRow, footer);
}

function sourcePage(src) {
  const fields = src.settings.filter(k => k !== src.switch)
    .map(k => ({ path: `${src.section}.${k}`, ...fieldMeta(`${src.section}.${k}`) }));
  const [rows, adv, modelCard] = sysRows(fields);
  const h = src.health || {}, chk = src.last_check;
  const statusDesc = [
    src.relogin ? `✗ ${src.relogin}` : "",
    chk ? `${chk.ok ? "✓" : "✗"} ${isKeyAuth(src) ? "Key" : "登录"}检测（${when(chk.at)}）：${chk.detail}` : "",
    (h.error_at || 0) > (h.ok_at || 0) ? `最近失败（${when(h.error_at)}）：${h.error}` : h.ok_at ? `最近正常：${when(h.ok_at)}` : "暂无读取记录",
  ].filter(Boolean).join(" · ");
  const statusCtl = src.can_check
    ? `<button type="button" class="ios-btn" onclick="checkSource('${esc(src.id)}', this)">${checkLabel(src)}</button>`
    : !src.enabled ? stateHtml("idle", "已关闭") : src.attention ? stateHtml("bad", "需要处理") : stateHtml("ok", "正常");
  const reloginBox = src.relogin ? `<div class="warnbox">${esc(src.relogin)}</div>` : "";
  const switchCard = secHtml("开关与状态",
    infoRow(`启用「${src.name}」`, switchHtml(src.enabled, `onchange="toggleSource('${esc(src.id)}', this)"`), src.description, { cls: "keep-lit" })
    + infoRow("读取状态", statusCtl, statusDesc), "", src.enabled ? "" : "off");
  const authCard = sourceAuthCard(src);
  // its settings only while it is on: the switch folds them open and shut (toggleSource)
  const paramCard = rows.length ? secHtml("读取参数", rows.join("")) : "";
  const advCard = fields.some(fd => fd.advanced && rowShown("sys", fd, pagePaths(fields).adv))
    ? foldSecHtml(`sources|${src.id}`, "高级设置", "超时、字数限制与提示词等参数", adv.join("")) : "";
  const settings = modelCard + paramCard + advCard
    ? `<div class="when-group" data-source="${esc(src.id)}"${src.enabled ? "" : " hidden"}>${modelCard}${paramCard}${advCard}</div>` : "";
  return reloginBox + switchCard + authCard + settings;
}

const checkLabel = src => isKeyAuth(src) ? "检测 Key" : "检测登录";

const SOURCE_GROUPS = [
  ["通用解析引擎", "", ["web", "files", "video"]],
  ["内容平台与登录", "关掉某个平台后完全不打开它的链接；需要登录的网站点进去登录。", [
    "mp", "finder",                       // 微信自家
    "douyin", "bili", "youtube",          // 视频
    "xhs", "weibo", "zhihu", "douban",    // 社区
    "toutiao", "tencent",                 // 资讯
  ]],
];

// a content source that is a reply-tool plugin's provider (高德 / Google 地图): shown under 插件, not here
const isToolSource = id => (state.config?.available_plugins || []).some(p => p.id === id && p.reply_tool);
const sourceTab = id => isToolSource(id) ? "plugins" : "media";

function sourceRowSummary(src) {
  if (!src.enabled) return stateHtml("idle", "已关闭");
  if (src.attention) return stateHtml("bad", "需要处理");
  const tool = (state.config?.available_plugins || []).find(p => p.id === src.id && p.reply_tool);
  if (isKeyAuth(src) && !src.auth.set) {
    return tool && pluginUsers(src.id).length ? stateHtml("warn", "缺 Key") : stateHtml("idle", "未填 Key");
  }
  if (tool) {  // a reply tool that is on: how many chats have it
    const n = pluginUsers(src.id).length;
    return stateHtml("ok", n ? `已开启 · ${n} 个会话` : "已开启 · 还没有会话添加");
  }
  return stateHtml("ok", src.health?.ok_at ? `${when(src.health.ok_at)} 正常` : "已开启");
}

function viewSystemMedia(c) {
  const err = configErrorHtml(c);
  if (err) return err;
  if (state.sub?.startsWith("source:")) {
    const src = c.sources.find(s => `source:${s.id}` === state.sub && !isToolSource(s.id));
    if (src) return notice() + subPageHtml("媒体与内容", src.name, sourcePage(src));
  }
  const byId = Object.fromEntries(c.sources.filter(s => !isToolSource(s.id)).map(s => [s.id, s]));
  const listed = new Set(SOURCE_GROUPS.flatMap(g => g[2]));
  const groups = [...SOURCE_GROUPS, ["其他来源", "", Object.keys(byId).filter(id => !listed.has(id))]];
  const srcCards = groups.filter(g => g[2].some(id => byId[id])).map(([title, footer, ids]) =>
    secHtml(title, ids.filter(id => byId[id]).map(id => {
      const src = byId[id];
      return navRowHtml(`source:${id}`, esc(src.name), esc(src.description), sourceRowSummary(src),
        { icon: iconBadge(SOURCE_STYLE, id, UI_ICONS.link, "#007AFF", !src.enabled) });
    }).join(""), footer)).join("");

  const [picSec, picAdvSec] = SYS_PAGES.media.sections;
  return notice()
    + pageHead(SYS_PAGES.media.title, SYS_PAGES.media.sub)
    + renderSchemaSections("media", [picSec])
    + srcCards
    + renderSchemaSections("media", [picAdvSec]);
}

function toggleSource(id, input) {
  const src = state.config.sources.find(x => x.id === id);
  const settings = scrollBox()?.querySelector(`.when-group[data-source="${CSS.escape(id)}"]`);
  return flip(input, async on => {
    if (settings) setShown(settings, on);
    try {
      await saveSystemSwitch(`${src.section}.${src.switch}`, on);
    } catch (e) {
      if (settings) setShown(settings, !on);
      throw e;
    }
    input.closest(".ios-card")?.classList.toggle("off", !on);
  });
}

async function checkSource(id, btn) {
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "检测中…";
  try {
    const res = await api("/api/agent/source/check", { source: id });
    state.config = res.config;
    toast(res.check.detail);
    renderSidebar();
    if (state.view === "system") {
      renderSystemHeader();
      if (!hasUnsavedFields()) redrawConfig();
      else _needRedraw = true;
    }
  } catch (e) {
    toast("检测失败：" + e.message);
  } finally {
    if (btn.isConnected) { btn.disabled = false; btn.textContent = label; }
  }
}

async function logoutSource(id, btn) {
  const src = state.config.sources.find(x => x.id === id) || {};
  const isKey = isKeyAuth(src);
  if (!(await uiConfirm({
    title: isKey ? `删除「${src.name || id}」的 Key？` : `退出「${src.name || id}」登录？`,
    body: isKey ? "删除后依赖该 Key 的功能将无法使用，之后可随时重新填写。" : "退出后本机保存的登录态将被清除，之后可随时重新登录。",
    okText: isKey ? "删除 Key" : "退出登录",
    danger: true,
  }))) return;
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/agent/source/logout", { source: id });
    if (_sourceQr.source === id) stopSourceQr(false, { notify: false });
    state.config = res.config;
    saved(isKey ? "已删除 Key" : "已退出登录");
    renderSidebar();
    if (state.view === "system") renderSystemHeader();
    if (!hasUnsavedFields()) redrawConfig();
    else _needRedraw = true;
  } catch (e) {
    toast((isKey ? "删除 Key 失败：" : "退出登录失败：") + e.message);
  } finally {
    if (btn?.isConnected) btn.disabled = false;
  }
}

// ---- 插件 (记忆, 提醒 and 抢红包 are plain SYS_PAGES pages) ----
const pluginKeys = (p, values) => [...new Set([...Object.keys(p.param_meta || {}), ...Object.keys(values || {})])]
  .filter(k => k in (values || {}));

function pluginPage(p) {
  const c = state.config;
  const fields = pluginKeys(p, p.defaults).map(k => ({ path: `plugins.${p.id}.${k}`, ...fieldMeta(`plugins.${p.id}.${k}`) }));
  const [rows, adv, modelCard] = sysRows(fields);
  const secrets = c.plugin_secrets?.[p.id] || [];
  const mainSec = secrets.filter(s => !s.advanced);
  const advSec = secrets.filter(s => s.advanced);
  return (mainSec.length ? secHtml("凭据", mainSec.map(s => secretRowsHtml(s)).join(""), "保存在本机 <code>secrets/keys.toml</code>（600 权限）。") : "")
    + (rows.length ? secHtml("默认参数", rows.join(""), esc(p.description || "")) : "")
    + modelCard
    + (advSec.length || adv.length ? foldSecHtml(`plugins|${p.id}`, "高级设置", "进阶凭据与轮询参数",
        advSec.map(s => secretRowsHtml(s)).join("") + adv.join("")) : "");
}

function viewSystemPlugins(c) {
  const err = configErrorHtml(c);
  if (err) return err;
  const avail = (c.available_plugins || []).filter(p => !p.reply_tool);  // the maps and skills: their own groups below
  if (state.sub?.startsWith("source:")) {
    const src = (c.sources || []).find(s => `source:${s.id}` === state.sub && isToolSource(s.id));
    if (src) return notice() + subPageHtml("插件", src.name, sourcePage(src));
  }
  if (state.sub?.startsWith("plugin:")) {
    const pl = avail.find(p => `plugin:${p.id}` === state.sub);
    if (pl) return notice() + subPageHtml("插件", pl.name, pluginPage(pl));
  }
  if (state.sub?.startsWith("skill:")) return notice() + subPageHtml("插件", sysSubTitle(), skillPage(state.sub.slice(6)));
  if (state.sub === "newskill:") return notice() + subPageHtml("插件", sysSubTitle(), newSkillPage());
  state.skill = state.skillFile = null;  // a skill page opens on what is on disk now
  const plugRows = avail.map(p => {
    const n = (state.chats || []).filter(x => (x.plugins || []).includes(p.id)).length;
    const st = p.secrets_ready === false && pluginUsers(p.id).length
      ? stateHtml("warn", "缺凭据")
      : `<span class="set-val">${n ? `${n} 个会话` : "未使用"}</span>`;
    return navRowHtml(`plugin:${p.id}`, esc(p.name), esc(p.description), st,
      { icon: iconBadge(PLUGIN_STYLE, p.id, UI_ICONS.plug, "#5856D6") });
  }).join("");

  const tools = (c.sources || []).filter(s => isToolSource(s.id));
  const toolRows = tools.map(src => navRowHtml(`source:${src.id}`, esc(src.name), esc(src.description), sourceRowSummary(src),
    { icon: iconBadge(SOURCE_STYLE, src.id, UI_ICONS.link, "#007AFF", !src.enabled) })).join("");
  return notice()
    + pageHead(SYS_PAGES.plugins.title, SYS_PAGES.plugins.sub)
    + (avail.length ? secHtml("推送插件", plugRows, "这里是全局默认参数与凭据；要给某个群添加插件，请在该会话的「插件」页操作。") : "")
    + (tools.length ? secHtml("回复工具", toolRows,
        "回复时按需查询，不用开主动消息。") : "")
    + skillsSection(c)
    + renderSchemaSections("plugins", SYS_PAGES.plugins.sections);
}

// ---- Category 6: 存储与高级 ----
function viewSystemStorage(c) {
  const err = configErrorHtml(c);
  if (err) return err;
  const wxCard = typeof wxStorageAuthCardHtml === "function" ? wxStorageAuthCardHtml(c) : "";
  const devCard = secHtml("开发者与配置",
    infoRow("显示配置项名", switchHtml(state.showKeys, 'onchange="toggleShowKeys(this.checked)"'),
      "在每一行旁边显示 config.toml 键名，方便手动编辑配置文件")
    + infoRow("配置文件状态", liveStatusHtml(c), "config.local.toml · 修改自动保存并热生效"));
  return notice()
    + pageHead(SYS_PAGES.storage.title, SYS_PAGES.storage.sub)
    + `<div id="wxAuthCard">${wxCard}</div>`  // redrawn alone when the page can't be (redrawWxPage)
    + renderSchemaSections("storage", SYS_PAGES.storage.sections)
    + devCard;
}

// ---- Per-Chat Single-Page 配置 (Zero '跟随全局' callouts, zero per-row '恢复默认' links!) ----
// a chat profile's flat keys (system_prompt = …) and the settings they stand for: the server's (config.FLAT_KEYS)
const flatKeys = () => state.config?.flat_keys || {};

function chatOwn(prof, key) {
  if (key === "emoji.send_enabled" && typeof prof?.emoji === "boolean") return prof.emoji;
  if (key === "red_packet.enabled" && typeof prof?.red_packet === "boolean") return prof.red_packet;
  return getPath(prof, key) ?? (flatKeys()[key] ? getPath(prof, flatKeys()[key]) : undefined);
}

function chatItem(prof, fd) {
  const own = chatOwn(prof, fd.chat);
  const global = fd.chatOnly ? undefined : getPath(state.config.shared, fd.path);
  return { value: own ?? (fd.chatOnly ? fd.empty : global),
           source: fd.chatOnly ? "none" : own !== undefined ? "chat" : "system", default: global };
}

// a 配置 section this chat shows: group-only sections in groups, agent-wechat-only ones (抢红包) under agent-wechat
const chatSectionShown = (sec, isGroup) => (!sec.group || isGroup)
  && (!sec.agentOnly || (getPath(state.config?.shared, "wechat.transport") || state.config?.transport || "agent-wechat") === "agent-wechat");

function chatOverriddenPaths(d) {
  const prof = d.profile || {};
  const out = [];
  for (const sec of CHAT_SECTIONS) {
    if (!chatSectionShown(sec, d.is_group)) continue;
    for (const fd of sec.fields) {
      if (fd.chatOnly || (fd.group && !d.is_group)) continue;
      if (fd.kind === "role") {
        if (!blank(getPath(prof, "models.reply"))) out.push("models.reply");
      } else if (chatOwn(prof, fd.chat) !== undefined) {
        out.push(fd.chat);
      }
    }
  }
  return out;
}

async function resetAllChatOverrides(btn) {
  const paths = chatOverriddenPaths(state.detail);
  if (!paths.length) return;
  if (!(await uiConfirm({
    title: `还原 ${paths.length} 项自定义设置？`,
    body: "此会话的自定义回复与群聊参数将恢复为全局默认（长期记忆、主动消息、群成员说明与插件不受影响）。",
    okText: "还原默认",
    danger: true,
  }))) return;
  btn.style.pointerEvents = "none";
  try {
    await applyConfigResult(await writeConfig("chat", { resets: paths }), { force: true, msg: "已还原为全局默认" });
  } catch (e) {
    toast("还原失败：" + e.message);
    btn.style.pointerEvents = "";
  }
}

function viewChatConfig(d, c) {
  const err = configErrorHtml(c);
  if (err) return err;
  const isGroup = d.is_group;
  const prof = d.profile || {};
  const names = d.bot_names || [];

  // Drill-down sub-pages inside per-chat 配置 (回复模型 / 回复提示词 / 群聊补充提示词)
  if (state.sub === "chat_model") {
    const own = getPath(prof, "models.reply");
    return notice() + subPageHtml(`${d.name} · 配置`, "回复模型",
      roleDetailPage("chat", d.reply_role || roleInfo("reply"), { own, def: c.shared.models?.reply }));
  }
  if (state.sub?.startsWith("chat_prompt:")) {
    const key = state.sub.slice("chat_prompt:".length);
    const fd = CHAT_SCHEMA[key];
    if (fd) {
      const item = chatItem(prof, fd);
      const globalTxt = String(item.default ?? "");
      const defPeek = globalTxt
        ? `<details class="def" style="padding:4px 14px 0"><summary>查看当前全局${esc(fd.label)}（${globalTxt.length} 字）</summary><div class="pre">${esc(globalTxt)}</div></details>`
        : "";
      return notice() + subPageHtml(`${d.name} · 配置`, fd.label,
        secHtml("", settingRow("chat", fd.chat, item, { ...fd, label: fd.label }, { key: fd.chat, bare: true }),
          "清空内容即自动恢复使用全局提示词。") + defPeek);
    }
  }

  // the config paths on the 配置 page itself, and in each section's 高级设置 page (`when` hides only for those)
  const listed = fd => !(fd.group && !isGroup);
  const mainHere = new Set(CHAT_SECTIONS.filter(s => chatSectionShown(s, isGroup)).flatMap(s => s.fields)
    .filter(fd => listed(fd) && !fd.advanced).map(fd => fd.path));
  const sections = CHAT_SECTIONS.filter(s => chatSectionShown(s, isGroup)).map(sec => {
    const rows = [], adv = [];
    const advHere = new Set(sec.fields.filter(fd => listed(fd) && fd.advanced).map(fd => fd.path));
    let advShown = false;
    if (sec.id === "basics") {
      rows.push(infoRow("启用机器人", switchHtml(d.on, 'onchange="toggleChatSwitch(this)"'),
        "关掉后只在本机记录消息：不回复，语音不送到云端转写；在微信里发开关指令也可切换"));
    }
    for (const fd of sec.fields) {
      if (fd.group && !isGroup) continue;
      let row;
      if (fd.kind === "role") {
        const own = getPath(prof, "models.reply");
        const r = d.reply_role || roleInfo("reply");
        const isOwn = !blank(own);
        const val = r.error ? stateHtml("bad", "设置异常")
          : `<span class="set-val${isOwn ? " own" : ""}">${esc(isOwn ? (r.model || own.use) : `默认（${r.model || "全局"}）`)}</span>`;
        row = navRowHtml("chat_model", `${esc(fd.label)}${keyHtml("models.reply")}`, "", val);
      } else if (fd.nav) {
        const item = chatItem(prof, fd);
        const isOwn = item.source === "chat";
        const preview = isOwn ? String(item.value || "").replace(/\s+/g, " ").slice(0, 48) : "";
        row = navRowHtml(`chat_prompt:${fd.chat}`, `${esc(fd.label)}${keyHtml(fd.chat)}`, esc(preview),
          `<span class="set-val${isOwn ? " own" : ""}">${isOwn ? "已自定义" : "默认"}</span>`);
      } else {
        const item = chatItem(prof, fd);
        const field = fd.chat === "stt_terms" && names.length
          ? { ...fd, help: `${fd.help}；机器人别名（${names.join("、")}）会自动加入` }
          : fd.chat === "red_packet.enabled" && !d.on && !chatValue(prof, "red_packet.when_chat_off", false)
          ? { ...fd, help: `${fd.help}（此会话当前已关闭机器人，需打开上方开关或在「高级设置」打开「暂停回复的会话也抢」才生效）` }
          : fd;
        row = settingRow("chat", fd.chat, item, field, { key: fd.chat, here: fd.advanced ? advHere : mainHere });
      }
      if (fd.advanced) {
        adv.push(row);
        advShown ||= rowShown("chat", fd, advHere);
      } else {
        rows.push(row);
      }
    }
    const advFold = advShown ? moreHtml(`${state.sel}|${sec.id}`, "高级设置", adv.join(""), `${sec.title} · 高级设置`) : "";
    return secHtml(sec.title, `<div class="set-list">${rows.join("")}</div>${advFold}`);
  });

  const ovPaths = chatOverriddenPaths(d);
  const resetAllCard = ovPaths.length
    ? secHtml("", `<div class="set-row center-act tint" role="button" tabindex="0" onclick="resetAllChatOverrides(this)">还原此会话的 ${ovPaths.length} 项自定义为全局默认</div>`)
    : "";
  const stopCard = secHtml("", `<div class="set-row center-act danger" role="button" tabindex="0" onclick="stopWatching(this)">停止监听此会话</div>`,
    "停止监听后机器人不再记录或回复此会话的消息，之后随时可以用「+」重新添加。");

  return notice()
    + pageHead("配置", "只对这个会话生效。灰字为全局默认，修改后变深色，清空或选回默认即还原")
    + sections.join("")
    + resetAllCard
    + stopCard;
}

async function toggleChatSwitch(input) {
  // the 运行记录 popover's switch names its chat; the 配置 page's is the chat shown
  const chat = input.closest("#cvInfo")?.dataset.chat || state.detail?.chat || state.sel;
  if (!chat) return;
  await flip(input, async on => {
    await api("/api/agent/chat_switch", { chat, on });
    if (state.detail?.chat === chat) state.detail.on = on;
    if (cv.status?.chat === chat || (state.view === "chat" && state.sel === chat)) {
      cv.status = { chat, on };
      syncChatStatus();
    }
    toast(on ? "已开启" : "已关闭");
    if (state.view === "chat" && state.tab === "chat" && state.sel === chat) {
      if (cv.data?.chat === chat) {
        const rule = $("#cvInfo .cv-rule");
        if (rule) rule.innerHTML = chatStatusRule({ ...cv.data, on });
      }
      await Promise.all([loadChatLog(false), loadChats(true)]);
    } else {
      await refresh();
    }
  });
}

async function stopWatching(btn) {
  if (btn.dataset.busy) return;
  if (!(await uiConfirm({
    title: "停止监听此会话？",
    body: "停止后机器人不再记录或回复它的消息，之后随时可以用左上角「+」重新添加。",
    okText: "停止监听",
    danger: true,
  }))) return;
  btn.dataset.busy = "1";
  btn.style.pointerEvents = "none";
  btn.style.opacity = "0.5";
  try {
    const res = await writeConfig("chat", { watch_list: "" });
    syncToast(res, "已停止监听");
    await loadChats(false);
  } catch (e) {
    toast("操作失败：" + e.message);
    btn.dataset.busy = "";
    btn.style.pointerEvents = "";
    btn.style.opacity = "";
  }
}
