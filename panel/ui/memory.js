// 核心记忆 groups facts by their actual subject (including a shared, unnamed one).
const FACT_KINDS = { member: "成员", ongoing: "进行中", preference: "习惯", fact: "事实" };
const LOG_KINDS = { auto: "对话", voice_summary: "语音总结", daily: "当日汇总" };
const memOptions = (kinds, selected) => Object.entries(kinds).map(([key, label]) =>
  `<option value="${esc(key)}" ${key === selected ? "selected" : ""}>${esc(label)}</option>`).join("");
const memEmpty = (icon, title, help, action = "") => `<div class="card mem-empty">
  <span class="rem-bell">${UI_ICONS[icon]}</span><strong>${esc(title)}</strong><span class="muted">${esc(help)}</span>${action}</div>`;

function memActions(facts) {
  return `<div class="form mem-actions">
    ${rowBtn("回复预览", "memPreview()")}
    ${rowBtn("立即提取", "runExtract(this)")}
    ${facts ? rowBtn("新建记忆", "newFact()", "pri") : ""}
  </div>`;
}

function memPreview() {
  const p = state.detail.prompt_preview;
  uiForm({ title: "回复时带给模型的内容", cancelText: "关闭", okText: "知道了",
    html: `<div class="mem-preview">${promptPart("context", "记得的事、提醒和各种清单", p.context, true)}
      ${promptPart("guide", "会做什么、怎么用工具", p.guide)}${promptTools(p.tools)}</div>` });
}

// A 称呼:小雨 preference belongs under 小雨. Preserve the stored subject when editing.
const ADDRESS_PREFIX = /^称呼[:：]\s*/;
const factSubject = f => (f.subject || "").replace(ADDRESS_PREFIX, "");
const sharedSubject = d => d.is_group ? "全群" : "本会话";
const SUBJECT_ICONS = {
  plan: _svg('<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7.5 3v4m9-4v4M3 10h18M8.5 15.5l2.3 2.2 4.7-4.7"/>'),
  place: _svg('<path d="M20 10c0 5-8 12-8 12S4 15 4 10a8 8 0 0 1 16 0Z"/><circle cx="12" cy="10" r="2.7"/>'),
  topic: UI_ICONS.bookmark,
  shared: UI_ICONS.memory,
  bot: UI_ICONS.spark,
};
// Whom or what each fact is about. The model names a subject freely (小雨, 小雨的体检, 小雨周日去外婆家), so what
// starts with a person's or the bot's name goes under that name, with the rest as the row's `topic`. Resolved from
// all facts, not the filtered ones, so that groups and icons stay as they are while searching.
const JOINT = /^\s*[和与跟及、,，&＋+/]/;  // after a name: 小雨和爸爸的旅行 is not 小雨's alone
const SEVERAL = /..\s*[和与跟及、,，&＋+/]\s*../;  // names nobody knows: 小林和阿南, but 王和平 is one person
const FAMILY_ROLE = new RegExp("^(?:妈咪|妈妈?|爸爸?|母亲|父亲|爷爷?|奶奶?|外公|外婆|公公|婆婆|岳父|岳母|[表堂]?(?:哥哥?|姐姐?|弟弟?|妹妹?)"
  + "|儿子|女儿|孙子|孙女|外孙|外孙女|丈夫|妻子|老公|老婆|男朋友|女朋友|嫂子|姐夫|妹夫|弟媳|儿媳|女婿"
  + "|舅舅|舅妈|叔叔|婶婶|伯伯|伯母|姑姑|姑妈|姑父|阿姨|小姨|大姨|姨妈|姨父|侄子|侄女|外甥|外甥女)$");
function factGroups(d) {
  const shared = sharedSubject(d), kinds = new Map(), subjects = [...new Set(d.facts.map(factSubject))].filter(Boolean);
  const about = cat => new Set(d.facts.filter(f => f.category === cat).map(factSubject));
  const members = about("member"), plans = about("ongoing");
  for (const s of subjects) if (plans.has(s)) kinds.set(s, "plan");
  for (const line of (d.profile?.places || "").split("\n")) {
    const [name, address] = line.trim().replace(/^[-•*·]+\s*/, "").split(/\s*[=＝:：]\s*/, 2);
    if (name && address) kinds.set(name, "place");
  }
  for (const name of d.bot_names || []) kinds.set(name, "bot");
  for (const f of d.facts) if (ADDRESS_PREFIX.test(f.subject)) kinds.set(factSubject(f), "person");
  for (const m of d.members || []) kinds.set(m.name, "person");
  if (!d.is_group) kinds.set(d.name, "person");
  kinds.delete("");
  kinds.set(shared, "shared");

  const fixed = s => ["person", "bot", "place", "shared"].includes(kinds.get(s));
  const names = [...kinds.keys()].filter(n => n && ["person", "bot"].includes(kinds.get(n)));
  const prefix = s => {
    let name = "";
    for (const n of names) if (n.length > name.length && s.startsWith(n)) name = n;
    return name;
  };
  const split = (s, name = prefix(s)) => {
    if (!name || fixed(s)) return null;
    const rest = s.slice(name.length), own = /^\s*的/.test(rest), topic = rest.replace(/^\s*的?\s*/, "");
    if (!topic || JOINT.test(topic) || /[a-z0-9]$/i.test(name) && /^[a-z0-9]/i.test(rest)) return null;
    return own || ([...name].length > 1 && [...topic].length > 1) ? { name, topic } : null;
  };
  // Infer missing names only after respecting exact nicknames (可爱的猫) and known prefixes.
  for (const s of [...members].filter(Boolean).sort((x, y) => x.length - y.length)) {
    if (fixed(s)) continue;
    const name = prefix(s);
    const suffix = s.slice(name.length).split(/\s*的/, 1)[0];
    if (!suffix || JOINT.test(suffix) || SEVERAL.test(suffix)) continue;
    // 小雨妈妈 can be a separate person, while 小雨周日去外婆家 is a topic about 小雨.
    if (split(s, name) && !FAMILY_ROLE.test(suffix)) continue;
    const who = name + suffix;
    if (fixed(who)) continue;
    kinds.set(who, "person");
    names.push(who);
  }
  const groups = new Map(subjects.map(s => [s, split(s) || { name: s, topic: "" }]));
  return { of: f => groups.get(factSubject(f)) || { name: shared, topic: "" }, kind: name => kinds.get(name) || "topic" };
}
const factSections = d => [[d.is_group ? "成员" : "人物", kind => kind === "person"], ["计划与主题", kind => kind !== "person"]];
const factPage = { chat: null };
function resetFacts(chat, archive = false) {
  Object.assign(factPage, { chat, q: "", person: "", category: "", archive, open: null, folded: new Set() });
}
function viewFacts(d) {
  if (d.chat !== factPage.chat) resetFacts(d.chat);
  const archived = d.facts.filter(f => f.status === "archived").length;
  const groups = factGroups(d);
  const names = [...new Set(d.facts.map(f => groups.of(f).name))].sort((a, b) => a.localeCompare(b, "zh-CN"));
  if (!names.includes(factPage.person)) factPage.person = "";
  return `<div class="bar mem-top"><span class="muted">${d.cursor?.last_msg_id ? `已提取至消息 #${d.cursor.last_msg_id}` : "尚未提取聊天消息"}</span>${memActions(true)}</div>
    <div class="form mem-filters fact-filters">
      <input type="search" class="grow" placeholder="搜索成员、主题或记忆内容" aria-label="搜索记忆" value="${esc(factPage.q)}" oninput="filterFacts('q', this.value)">
      <select aria-label="筛选成员或主题" onchange="filterFacts('person',this.value)"><option value="">全部分组</option>${factSections(d).map(([title, has]) => {
        const own = names.filter(name => has(groups.kind(name)));
        return own.length ? `<optgroup label="${title}">${memOptions(Object.fromEntries(own.map(n => [n, n])), factPage.person)}</optgroup>` : "";
      }).join("")}</select>
      <select aria-label="记忆分类" onchange="filterFacts('category',this.value)">${memOptions({"": "全部分类", ...FACT_KINDS}, factPage.category)}</select>
      <div class="ios-seg" role="group" aria-label="记忆状态">${[false, true].map(archive =>
        `<button type="button" class="${archive === factPage.archive ? "on" : ""}" aria-pressed="${archive === factPage.archive}"
          data-k="arch${+archive}" onclick="filterFacts('archive',${archive})">${archive ? "已归档" : "生效中"} <small>${archive ? archived : d.facts.length - archived}</small></button>`).join("")}</div>
    </div><div id="factList">${factList(d)}</div>`;
}
function filterFacts(key, value) {
  factPage[key] = value;
  factPage.open = null;
  factPage.folded.clear();
  if (key === "archive") redrawList();
  else $("#factList").innerHTML = factList(state.detail); // keep the input through IME composition
}
function foldFacts(name) {
  const { folded } = factPage;
  if (folded.has(name)) folded.delete(name);
  else folded.add(name);
  redrawList();
}
function factList(d) {
  const { archive, person, category, q } = factPage, terms = chatSearchTerms(q);
  const all = factGroups(d), groups = new Map();
  // The store orders by category. Show the most recently updated member first.
  for (const f of [...d.facts].sort((a, b) => b.updated_at - a.updated_at)) {
    if ((f.status === "archived") !== archive || (category && category !== f.category)) continue;
    const { name, topic } = all.of(f);
    if (person && person !== name) continue;
    const hay = [name, f.subject, f.content, FACT_KINDS[f.category]].join(" ").toLowerCase();
    if (!terms.every(t => hay.includes(t))) continue;
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push({ ...f, topic });
  }
  if (!groups.size) {
    if (terms.length || person || category) return memEmpty("memory", "没有匹配的记忆", "换个关键词、分组或分类试试。",
      rowBtn("清除筛选", "resetFacts(state.sel,factPage.archive);renderTab()"));
    if (archive) return memEmpty("memory", "没有已归档的记忆", "归档的记忆不会带进回复。", rowBtn("查看生效中", "resetFacts(state.sel);renderTab()"));
    if (d.facts.length) return memEmpty("memory", "暂无生效的记忆", "已归档的记忆可以恢复。", rowBtn("查看已归档", "factPage.archive=true;renderTab()"));
    return memEmpty("memory", "还没有核心记忆", "可以手动添加，也可以从聊天中提取。", rowBtn("新建记忆", "newFact()", "tint"));
  }
  const group = ([name, rows]) => {
    const kind = all.kind(name), id = rows[0].id, many = rows.length > 1;  // one row has nothing to count or fold
    const open = !many || !factPage.folded.has(name);
    const face = kind === "person" ? avatarFace(name) + avatarImg(memberIdByName(d, name)) : SUBJECT_ICONS[kind];
    const hue = Array.from(name).reduce((h, ch) => (h * 31 + ch.codePointAt(0)) % 360, 0);
    const cover = `<span class="mem-face" data-kind="${kind}" style="--hue:${hue}" aria-hidden="true">${face}</span>
          <span class="mem-name"><b class="mem-clamp" title="${esc(name)}">${hlEsc(name, terms)}</b>${many ? `<span class="muted">${rows.length} 条记忆 ${CHEV_SVG}</span>` : ""}</span>`;
    return `<section class="mem-person" data-person="${esc(name)}">
      <div class="mem-cover">
        ${many ? `<button class="mem-toggle" type="button" aria-expanded="${open}" data-k="person${id}" onclick="foldFacts(this.closest('.mem-person').dataset.person)">${cover}</button>`
          : `<div class="mem-toggle">${cover}</div>`}
        <button class="ios-btn" type="button" aria-label="为${esc(name)}添加记忆" onclick="newFact(${id})">${UI_ICONS.plus}</button>
      </div>
      ${open ? `<div>${rows.map(f => factItem(f, terms, d.today)).join("")}</div>` : ""}
    </section>`;
  };
  return factSections(d).map(([title, has]) => {
    const own = [...groups].filter(([name]) => has(all.kind(name)));
    return own.length ? `<section class="mem-sec"><h3>${title}</h3><div class="card mem-people">${own.map(group).join("")}</div></section>` : "";
  }).join("");
}

const FACT_ICONS = {
  member: _svg('<circle cx="12" cy="7.5" r="4.5"/><path d="M4 21a8 7 0 0 1 16 0"/>'),
  ongoing: _svg('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
  preference: _svg('<path d="M12 21 3.5 12A5.5 5.5 0 0 1 12 5a5.5 5.5 0 0 1 8.5 7Z"/>'),
  fact: UI_ICONS.book,
};
// a past day as both pages write it: 今天 / 昨天, else the date, with its year only when that is another one
const dayWord = (day, today) => !today ? "" : day === today ? "今天" : day === remPlus(today, -1) ? "昨天" : "";
const dayDate = (day, today) => day.slice(0, 4) === today?.slice(0, 4) ? remMd(day) : day;
function factDate(local, today) {
  const day = local.slice(0, 10);
  return dayWord(day, today) || dayDate(day, today);
}
function factItem(f, terms, today) {
  const open = factPage.open === f.id, active = f.status === "active";
  const expires = f.valid_until_local, due = active && expires;
  const label = ADDRESS_PREFIX.test(f.subject) ? "称呼" : FACT_KINDS[f.category] || f.category;
  const time = due ? `${FACT_ICONS.ongoing}${esc(factDate(expires, today))}到期`
    : f.updated_local ? `${esc(factDate(f.updated_local, today))}更新` : "";
  return `<div class="mem-item">
    <button type="button" class="mem-hit" aria-expanded="${open}" data-k="fact${f.id}" onclick="factPage.open=${open ? 'null' : f.id};redrawList()">
      <span class="mem-kind ${esc(f.category)}">${FACT_ICONS[f.category]}${esc(label)}</span>
      <span class="mem-text ${open ? '' : 'mem-clamp'}">${f.topic ? `<b>${hlEsc(f.topic, terms)}</b>` : ""}${hlEsc(f.content, terms)}</span>
      <span class="mem-time muted${due ? ' mem-exp' : ''}">${time}</span>${CHEV_SVG}
    </button>
    ${open ? `<div class="mem-more"><div class="muted">${esc(f.updated_local)} 更新${expires ? ` · 有效期至 ${esc(expires)}` : ""}</div>
      <div class="form">${rowBtn("编辑", `editFact(${f.id})`)}
      ${rowBtn(active ? "归档" : "恢复", `factAct('${active ? "archive" : "restore"}',${f.id})`)}${delBtn(`delFact(${f.id})`)}</div></div>` : ""}
  </div>`;
}

function factFields(d, f) {
  const shared = sharedSubject(d);
  return `<div class="mem-fields">
    <label>成员或主题<input id="fSubj" class="ios-field" list="fNames" placeholder="${shared}" value="${esc(f.subject)}"></label>
    <datalist id="fNames">${[...new Set([...(d.members || []).map(m => m.name), ...d.facts.map(factSubject)])]
      .filter(Boolean).map(name => `<option value="${esc(name)}"></option>`).join("")}</datalist>
    <label>分类<select class="ios-field" id="fCat">${memOptions(FACT_KINDS, f.category || "fact")}</select></label>
    <label>有效期至（可选）<input id="fExp" type="date" class="ios-field" value="${esc(f.valid_until_local?.slice(0,10))}"></label>
    <span class="muted">留空则长期保留，按会话时区 ${esc(d.timezone)} 到期后自动归档。</span></div>`;
}
async function newFact(subjectId, content = "") {
  const d = state.detail, row = d.facts.find(f => f.id === subjectId);
  const filters = factPage.chat === d.chat && state.tab === "facts" ? factPage : {};
  const group = row ? factGroups(d).of(row).name : filters.person;
  const subject = group === sharedSubject(d) ? "" : group;
  await uiForm({ title:"新建核心记忆", okText:"保存记忆",
    html: `<div class="dlg-in-wrap"><textarea id="fContent" aria-label="记忆内容" class="ios-ta" rows="3" placeholder="记住什么？">${esc(content)}</textarea></div>
      ${factFields(d, { subject, category: filters.category })}`,
    ready: () => $("#fContent").focus(), submit: () => addFact(d.chat) });
}

// 情景日志. The initial detail contains the newest 80 rows. A partially loaded day
// uses its own request, including when it straddles the 80-row boundary.
const journal = { detail: null, seq: 0, searchSeq: 0 };
// `keep`: the same chat was loaded again (a row deleted, a memory added), so the reader stays where they were
function resetJournal(d, keep = false) {
  const counts = d.episode_days || {};
  if (!d.episode_days) for (const e of d.episodes) counts[e.day] = (counts[e.day] || 0) + 1;
  const month = d.today?.slice(0, 7);
  Object.assign(journal, { detail: d, counts, first: Object.keys(counts).sort()[0]?.slice(0, 7) || month },
    keep ? {} : { month, sel: "", source: "", expanded: false, draft: null });
  loadJournalDay(d);
}

function viewEpisodes(d) {
  if (journal.detail !== d) resetJournal(d, journal.detail?.chat === d.chat);
  const r = state.searchRes, asked = journal.draft || r;
  const bar = `<div class="bar mem-top"><span class="muted">按会话时区 ${esc(d.timezone)}</span>${memActions(false)}</div>
    <form class="form mem-filters" onsubmit="runSearch();return false"
      oninput="journal.draft={q:$('#sQ').value,spk:$('#sSpk').value,days:$('#sDays').value}">
      <input id="sQ" class="grow" value="${esc(asked?.q)}" type="search" placeholder="搜索摘要和聊天原文" aria-label="关键词">
      <input id="sSpk" value="${esc(asked?.spk)}" placeholder="发言人" aria-label="发言人">
      <input id="sDays" value="${esc(asked?.days)}" type="number" min="1" placeholder="最近 N 天" aria-label="最近天数">
      <button type="submit" class="ios-btn pri">搜索</button>
    </form>`;
  if (r) {
    const { episodes, messages } = r;
    return bar + `<div class="bar mem-top"><b>摘要 ${episodes.length} 条 · 原文 ${messages.length} 条</b>
      ${rowBtn("清除搜索", "journal.searchSeq++;state.searchRes=null;resetJournal(state.detail);renderTab()")}</div>
      ${episodes.length || messages.length ? `<div class="mem-results">
        ${episodes.length ? `<section><h3>相关摘要</h3>${episodes.map(e => logCard(e, true)).join("")}</section>` : ""}
        ${messages.length ? `<section class="card"><h3>聊天原文</h3>${logMessages(messages)}</section>` : ""}</div>`
        : memEmpty("book", "没有匹配的记录", "试试其他关键词，或扩大时间范围。")}`;
  }
  const cal = d.today ? monthCalendar(d, journal, "journal", day => journal.counts[day] ? ["once"] : [], {once: "有日志的日期"}, true) : "";
  return bar + `<div class="mem-journal">
    <div class="mem-left ${journal.expanded ? "expanded" : ""}">
      <button type="button" class="ios-btn mem-dates" data-k="dates" aria-expanded="${journal.expanded}" onclick="journal.expanded=!journal.expanded;redrawList()">
        ${journal.expanded ? "收起日历" : "按日期查看"}${journal.expanded ? UP_CHEV_SVG : DOWN_CHEV_SVG}</button>
      ${cal}
      <div class="card mem-sources">${Object.entries({"": "全部来源", ...LOG_KINDS}).map(([key, title]) =>
        `<button type="button" data-k="src${key}" aria-pressed="${journal.source === key}" onclick="journal.source='${key}';redrawList()">${key ? logIcon(key) : UI_ICONS.book}${title}</button>`).join("")}</div>
    </div><div class="mem-feed">${journalFeed(d)}</div></div>`;
}

function journalFeed(d) {
  const { sel, source, rows } = journal;
  const top = sel ? `<div class="bar mem-top"><b>${esc(sel)} · ${remWd(sel)}</b>${rowBtn("看全部", "journalPick('')", "sm tint")}</div>`
    : d.episode_days ? '<p class="muted">显示最近 80 段日志，可按日期查看。</p>' : "";
  if (sel && !rows) return top + '<div class="muted">正在加载日志…</div>';
  const byDay = new Map();
  for (const e of rows || d.episodes) {
    if (source && e.source_type !== source) continue;
    if (!byDay.has(e.day)) byDay.set(e.day, []);
    byDay.get(e.day).push(e);
  }
  if (!byDay.size) return top + (source ? memEmpty("book", "没有匹配的日志", "试试其他来源。", rowBtn("查看全部来源", "journal.source='';renderTab()"))
    : sel ? memEmpty("book", "这一天没有情景日志", "可以选择日历上带圆点的日期。")
    : memEmpty("book", "还没有情景日志", "从聊天中提取的摘要会按日期显示在这里。", rowBtn("立即提取", "runExtract(this)", "tint")));
  return top + `<div class="mem-line">${[...byDay].map(([day, list]) => {
    const when = dayWord(day, d.today), date = dayDate(day, d.today);
    return `<section><h3>${dotHtml("once")}${esc(when || date)} · ${remWd(day)}${when ? `<span class="muted">${date}</span>` : ""}</h3>
      ${list.map(e => logCard(e)).join("")}</section>`;
  }).join("")}</div>`;
}

function journalMonth(step) {
  const [y, m] = journal.month.split("-").map(Number);
  journal.month = remIso(new Date(Date.UTC(y, m - 1 + step, 1))).slice(0, 7);
  journalPick("");
}
function journalThisMonth() {
  journal.month = state.detail.today.slice(0,7);
  journalPick("");
}
async function journalPick(day) {
  journal.sel = journal.sel === day ? "" : day;
  if (journal.sel) journal.expanded = false;
  const loaded = loadJournalDay(state.detail);
  redrawList();
  $("#body").scrollTop = 0;
  await loaded;
}
// the chosen day's rows: at once when all of them came with the detail, else from the server
async function loadJournalDay(d) {
  const seq = ++journal.seq, { sel, counts } = journal;
  const rows = sel ? d.episodes.filter(e => e.day === sel) : null;
  const partial = sel && rows.length < counts[sel];
  journal.rows = partial ? null : rows;
  if (!partial) return;
  const current = () => seq === journal.seq && d === state.detail && state.sel === d.chat && journal.detail === d;
  try {
    const res = await api(`/api/agent/episodes?c=${encodeURIComponent(d.chat)}&day=${sel}`);
    if (!current()) return;
    journal.rows = res.episodes.reverse();
    const feed = $(".mem-feed");  // only the list: a search being typed keeps its caret
    if (feed) feed.innerHTML = journalFeed(d);
  } catch (e) {
    if (!current()) return;
    journal.sel = "";
    toast("读取日志失败：" + e.message);
    if (state.tab === "episodes") redrawList();
  }
}

const logIcon = src => UI_ICONS[{auto:"chat",voice_summary:"group",daily:"sun"}[src] || "book"];
const logSource = e => `<span class="mem-meta">${logIcon(e.source_type)}${esc(LOG_KINDS[e.source_type] || e.source_type)}</span>`;
function logTime(t, date = false) {
  if (!t) return "";
  return new Intl.DateTimeFormat("zh-CN", {timeZone: state.detail.timezone, hourCycle:"h23", hour:"2-digit", minute:"2-digit",
    ...(date ? {year:"numeric",month:"2-digit",day:"2-digit"} : {})}).format(new Date(t * 1000));
}
// split as the server splits a query (store.py _QUERY_SPLIT), so every hit is marked
const logTerms = () => chatSearchTerms((state.searchRes?.q || "").replace(/[\s,，。、;；:：?!？！/()（）\[\]【】"'“”‘’]+/g, " "));
function logCard(e, showDate = false) {
  const terms = logTerms();
  return `<article class="card mem-story"><button type="button" class="mem-hit" onclick="compareEpisode(${e.id})" aria-haspopup="dialog" aria-label="对照原文 · ${esc(e.title)}">
    <span class="mem-copy"><span class="bar"><b>${hlEsc(e.title, terms)}</b><span class="muted">${showDate ? esc(e.day) : logTime(e.period_end)}</span></span>
      <span class="mem-clamp">${hlEsc(e.summary, terms)}</span>
      <span class="mem-tags">${logSource(e)}<span class="truncate">${hlEsc(e.entities, terms)}</span></span>
    </span>${CHEV_SVG}</button></article>`;
}
function logMessages(messages) {
  const terms = logTerms();
  return messages.map(m => `<div class="mem-message"><div class="muted">${m.role === "assistant" ? "机器人 · " : ""}${logTime(m.time, true)}</div>
    <div>${hlEsc(m.text, terms)}</div></div>`).join("");
}
function findEpisode(id) {
  const dayRows = journal.detail === state.detail && journal.rows;
  return (state.searchRes?.episodes || dayRows || state.detail.episodes).find(e => e.id === id);
}

async function compareEpisode(id) {
  const e = findEpisode(id), d = state.detail;
  if (!e) return;
  const start = logTime(e.period_start, true), end = logTime(e.period_end, true);
  const range = start === end ? start : start + " – " + (start.slice(0,10) === end.slice(0,10) ? logTime(e.period_end) : end);
  const save = await uiForm({title: "日志详情", cancelText:"关闭", okText:"记为核心记忆",
    html: `<div class="mem-compare"><div class="mem-summary">
      ${logSource(e)}<p class="muted">${range} · ${esc(d.timezone)}</p><h3>${hlEsc(e.title, logTerms())}</h3>
      <p>${hlEsc(e.summary, logTerms())}</p><p class="muted">${esc(e.entities)}</p>
      ${rowBtn("删除摘要", `dropEpisode(${id})`, "danger sm")}</div>
      <div class="mem-original"><b>同时段聊天原文</b><div id="memText"></div>
        <button type="button" class="ios-btn" id="memNext" onclick="loadEpisodeText(${id}, this)">加载原文</button></div></div>`,
    ready: () => loadEpisodeText(id, $("#memNext")) });
  if (save && state.detail?.chat === d.chat) newFact(null, e.summary);
}
// 删除摘要 asks in the same dialog: 取消 goes back to the summary
async function dropEpisode(id) {
  if (!(await delEpisode(id))) compareEpisode(id);
}
async function loadEpisodeText(id, btn) {
  const box = $("#memText"), offset = box.childElementCount;
  btn.disabled = true;
  btn.textContent = "读取中…";
  try {
    const r = await api(`/api/agent/episode/messages?c=${encodeURIComponent(state.detail.chat)}&id=${id}&offset=${offset}`);
    if (box !== $("#memText")) return;
    if (!offset && !r.messages.length) box.innerHTML = '<p class="muted">这段时间没有可查看的聊天原文。</p>';
    else box.insertAdjacentHTML("beforeend", logMessages(r.messages));
    btn.hidden = !r.more;
    btn.textContent = "加载更多";
  } catch {
    btn.textContent = "读取失败，点击重试";
  } finally { btn.disabled = false; }
}
