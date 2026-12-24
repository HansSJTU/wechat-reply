// The bot itself, scripted: takes what the visitor sends from the phone beside the panel (postMessage), walks it through
// the same stages as wxbot/app/pipeline.py (transcribe or read, wait, judge, cooldown, tools, write) and puts each stage
// into the chat the panel shows. Who it is for, the scores and the answers come from the patterns below, not a model;
// the rules on top of them (WAYS, thresholds, cooldown, switches, plugins, memory) follow the panel's own settings.
{
const {S, botNames, now, epoch, touch, section, profile, detail, setSwitch} = DEMO;
const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
const wait = s => new Promise(r => setTimeout(r, s * (still ? 300 : 1000)));
const post = m => parent !== window && parent.postMessage({wr: 1, ...m}, "*");
const hash = s => [...s].reduce((h, c) => (h * 31 + c.charCodeAt(0)) >>> 0, 7);
const has = (s, re) => re.test(s);
const WAIT = 2.4;  // [group] wait_seconds is 20; the demo doesn't make anyone sit through it
const addressed = (chat, text) => botNames(chat).find(name => text.includes(name));
function withoutName(chat, text) {
  for (const name of botNames(chat).sort((a, b) => b.length - a.length)) {
    text = text.replaceAll("@" + name, "").replaceAll(name, "");
  }
  return text.replace(/^[，,、\s]+/, "").trim();
}
const flying = {};  // chat -> {burst, timer, busy}

// ---- what it knows
const WD = "日一二三四五六";
function dayOf(s) {  // the day a sentence means: {t: midnight, word}
  const d = new Date(), t0 = epoch(d.getFullYear(), d.getMonth() + 1, d.getDate());
  const m = /大后天|后天|明[天早晚]|今[天早晚]|(下)?(?:周|星期|礼拜)([一二三四五六日天末])/.exec(s);
  if (!m) return null;
  if (m[2]) { const w = m[2] === "末" ? 6 : "日一二三四五六".indexOf(m[2] === "天" ? "日" : m[2]); let n = (w - d.getDay() + 7) % 7 || (m[1] ? 0 : 7); if (m[1]) n = (w || 7) - (d.getDay() || 7) + 7; return {t: t0 + n * 86400, word: m[0]}; }
  return {t: t0 + ({大: 3, 后: 2, 明: 1, 今: 0})[m[0][0]] * 86400, word: m[0]};
}
const CN = {零: 0, 一: 1, 二: 2, 两: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9, 十: 10, 十一: 11, 十二: 12};
function hourOf(s) {
  const m = /(凌晨|早上|上午|中午|下午|傍晚|晚上)?\s*(\d{1,2}|十[一二]?|[零一二两三四五六七八九])\s*(?:点|:|：)\s*(半|\d{1,2})?/.exec(s); if (!m) return null;
  let h = CN[m[2]] ?? +m[2]; if (/下午|傍晚|晚上/.test(m[1] || "") && h < 12) h += 12; if (m[1] === "中午" && h < 11) h += 12;
  return h > 23 ? null : {h, mi: m[3] === "半" ? 30 : +(m[3] || 0)};
}
const clock = ({h, mi}) => (h < 6 ? "凌晨" : h < 12 ? "早上" : h < 13 ? "中午" : h < 18 ? "下午" : "晚上") + (h > 12 ? h - 12 : h) + "点" + (mi === 30 ? "半" : mi ? `${mi}分` : "");
const facts = (c, re) => S.details[c].facts.filter(f => f.status === "active" && re.test(f.subject + f.content));
const line = f => `${f.subject}${/^[在是有]/.test(f.content) || !f.subject ? "" : ""}${f.content}`;
const on = (c, pid) => detail(c).plugins[pid]?.enabled;
const WEATHER = {0: "今天多云，4 到 11 度，晚上有点凉。", 1: "明天多云转小雨，下午三点后更容易下，出门带把伞。", 2: "周六阴天，山里早上 1 度左右，下午可能飘点小雨。"};
const tool = (tag, kind, name, secs, note) => ({tag, kind, name, secs, note});

// {re, ans(s, chat, item) -> {x, tools?} or null, p: how surely it can answer}
const CARD = {bazi: "盘排好了，解读都在图里。", iching: "卦起好了，解读都在图里。", tarot: "牌抽好了，解读都在图里。", almanac: "黄历查好了，解读都在图里。"};
const used = {};  // chat|who|kind -> draws today
function draw(kind, label, s, c, who) {
  if (!on(c, "fortune")) return {x: "这个群没加「赛博算命」插件，加上我就能算。"};
  const set = SHOW[kind], key = [c, who, kind].join("|"), limit = detail(c).plugins.fortune.params.daily_limit?.value ?? 3;
  if (kind !== "almanac" && (used[key] || 0) >= limit) return {x: "今天的次数用完了，同一件事反复问也不准，明天再来吧。", tools: [tool("赛博算命", "skill", label, .2, `今日已满（${limit}次）`)]};
  const hit = set.findIndex(p => p.question && [...p.question].filter(ch => s.includes(ch)).length >= 4), i = hit >= 0 ? hit : (used[key] || 0) % set.length, p = set[i]; used[key] = (used[key] || 0) + 1;
  return {x: CARD[kind] + (p.question && hit < 0 ? `演示页的牌和卦是提前排好的，这张问的是「${p.question}」。` : ""), images: [{image: p.image, text: `[图片] ${p.title}`}],
    tools: [tool("赛博算命", "skill", `${label}${p.question ? " " + p.question : ""}`, .3, p.title.split(" · ").slice(1).join(" · ")), tool("赛博算命", "skill", "写解读并出图", 1.5, "已出图")]};
}
const reporting = {};
function analyze(s, c) {
  if (!on(c, "deep_analysis")) return {x: "这个群没加「深度分析」插件。读书会和徒步队那边加了，可以去那儿试。"};
  if (reporting[c]) return {x: "上一份还在写，等它发完再开新的。"};
  const topic = has(s, /调研|研究/) || S.logs[c].name.includes("徒步"), r = topic ? SHOW.report_hike : SHOW.report_reading, own = !topic || has(s, /徒步|登山|爬山|低山|冬天|装备/);
  return {x: (own ? "" : "这个主题要联网查，演示页里先拿一份现成的给你看。") + (topic ? "收到，我查查资料，整理成研报长图发你，稍等一两分钟。" : "收到，我仔细读完《一个读书会的十二周》，整理成研报长图发你，稍等一两分钟。"),
    tools: [tool("深度分析", "skill", `启动深度分析 ${topic ? "冬天走低山要注意什么" : "mp.weixin.qq.com"}`, .2, "已派发（OpenAI · gpt-6.2-sol）")], after: () => report(c, r, topic)};
}
async function report(c, r, topic) {  // minutes on a real machine, seconds here
  const log = S.logs[c], fl = flying[c]; reporting[c] = true; fl.busy++;
  const steps = [], pending = {kind: "msg", time: now(), type: "text", sender: `${botNames(c)[0]}（机器人）`, bot: true, pending: true, pending_kind: "deep_analysis", text: "正在深度分析…", progress: {state: "running", at: now(), steps}};
  log.items.push(pending); bump(); post({type: "working", chat: c});
  try {
    for (const [name, secs, note] of [...(topic ? [] : [["读取完整内容", .9]]), ["高思考研读与撰写", 3.4, `gpt-6.2-sol · 88.0s · ${r.chars} 字${topic ? " · 联网检索 6 次" : ""}`], ["渲染研报长图", 1.2, r.sizes]]) {
      const st = {name, start: now(), state: "run", ...(steps.length ? {} : {tag: "深度分析", kind: "skill"})}; steps.push(st); pending.progress.at = now(); bump();
      await wait(secs); Object.assign(st, {state: "ok", end: now(), ...(note ? {note} : {})}); bump();
    }
  } finally { log.items.splice(log.items.indexOf(pending), 1); reporting[c] = false; fl.busy--; bump(); }
  if (!log.on) return;
  r.images.forEach((image, i) => { const item = {kind: "msg", time: now() + i / 100, type: "image", sender: pending.sender, bot: true, text: `[图片] 【深度分析】${r.title}`, image, deep_analysis: true, report_title: r.title, ...(i ? {} : {progress: {state: "done", at: now(), steps}})}; add(c, item); post({type: "msg", chat: c, item: slim(item), spoke: true}); });
  S.usage.push({at: now(), provider: "openai", api: "responses", model: "gpt-6.2-sol", kind: "plugin", feature: "deep_analysis", action: "analyze", chat: c, input_tokens: 9200, output_tokens: 3100, cached_tokens: 0, reasoning_tokens: 1800, latency_ms: 88000, ok: 1, error: ""});
}
const KNOW = [
  {id: "greens", re: /哪.{0,3}最快|最快.{0,4}(吃|收|剪)|哪种.{0,4}好(种|养)/, p: .8, ans(s, c) {
    if (![...S.logs[c].items].some(i => i.briefs && i.link?.source === "小红书")) return null;
    return {x: "豌豆苗最快，图上写十天左右就能剪第一茬，窗边放个盘子就能种。小葱也省事，剪了还会长。", tools: [tool("", "", "看图找 哪种最快 xiaohongshu.com", 1.3, "https://www.xiaohongshu.com/explore/example")]}; }},
  {id: "deep", re: /深度(分析|调研|研究|总结)|研报|详细总结/, p: .3, ans: (s, c) => analyze(s, c)},
  {id: "iching", re: /起.{0,2}卦|算.{0,2}卦|卜.{0,2}卦|周易/, p: .3, ans: (s, c, it) => draw("iching", "周易起卦", s, c, it.sender)},
  {id: "tarot", re: /塔罗|抽.{0,3}牌/, p: .3, ans: (s, c, it) => draw("tarot", "塔罗抽牌", s, c, it.sender)},
  {id: "bazi", re: /八字|命盘|排盘/, p: .3, ans: (s, c, it) => !on(c, "fortune") || it.sender === "小雨" || s.includes("小雨") ? draw("bazi", "八字排盘", s, c, it.sender) : {x: "把出生日期、时间和地点告诉我，公历还是农历也说一声。演示页里只存了小雨的生辰，换成小雨来问就能看到盘。"}},
  {id: "almanac", re: /黄历|宜忌|黄道吉日/, p: .5, ans: (s, c, it) => draw("almanac", "查老黄历 2026-12-12", s, c, it.sender)},
  {id: "luck", re: /运势|运气/, p: .3, ans: (s, c) => on(c, "fortune") ? {x: "今天戊午日，火土都旺，适合把拖着的事定下来，别跟人争输赢。正事下午三点前办，晚上早点歇。图个乐。", tools: [tool("赛博算命", "skill", "今日运势", .3, "戊午日")]} : {x: "这个群没加「赛博算命」插件，加上我就能算。"}},
  {id: "draw", re: /画(一?[张个幅])?|示意图|流程图|剖面图/, p: .2, when: s => !has(s, /画面|漫画|画展/), ans(s, c) {
    if (!on(c, "svg")) return {x: "这个群没加「SVG 画图」插件，加上我就能画了。"};
    const hike = has(s, /剖面|爬升|西线|徒步/) || S.logs[c].name.includes("徒步"), p = hike ? SHOW.svg_profile : SHOW.svg_route, own = has(s, /外婆|路|剖面|爬升|西线/);
    return {x: own ? hike ? "画好了，最陡的就中间那一公里，阿南慢点走没问题。" : "画好了，桂花路口右转，看到小学就到了。" : "演示页没接模型，先拿一张画好的给你看。", images: [{image: p.image, text: `[图片] ${p.title}`}], tools: [tool("SVG", "skill", `画图 ${p.title}`, 1.1, p.size)]}; }},
  {id: "write", re: /祝福|贺卡|寄语|写.{0,6}(话|邀请|请假|文案)/, p: .2, ans: (s, c) => ({x: "外婆，生日快乐！今年的番茄红得特别早，您教的法子真管用。周末我们都回来，您只管坐着等开饭。", ...(on(c, "skill-writing-help") ? {tools: [tool("技能", "skill", "帮忙写文字", .4, "技能正文已打开"), tool("技能", "skill", "读 festivals.md", .3, "")]} : {})})},
  {id: "remind", re: /提醒|别忘了?叫|叫我.*起/, p: .2, ans(s, c, it) {
    const d = dayOf(s), h = hourOf(s) || {h: 8, mi: 0}, what = s.replace(/^.*?(提醒|叫)(一下)?(我们?|大家|爸爸?|妈妈?|你们)?(一下)?/, "").replace(/(记得|要)?/, "").replace(/[。！!？?~]/g, "").replace(/大后天|后天|明[天早晚]|今[天早晚]|下?(周|星期|礼拜)[一二三四五六日天末]/, "").replace(/(凌晨|早上|上午|中午|下午|傍晚|晚上)?\s*(\d{1,2}|十[一二]?|[一二两三四五六七八九])\s*[点:：]\s*(半|\d{1,2})?分?/, "").trim();
    if (!what) return {x: "提醒什么？说一声我就记下。"};
    let t = (d ? d.t : 0) || DEMO.epoch(new Date().getFullYear(), new Date().getMonth() + 1, new Date().getDate());
    t += h.h * 3600 + h.mi * 60; if (t <= now()) t += 86400;
    const dd = new Date(t * 1000), who = /大家|我们|你们/.test(s) ? "大家" : it.sender;
    DEMO.addReminder({chat: c, title: what, target_who: who, trigger_at: t}); changed();
    return {x: `好，${d ? d.word : `${dd.getMonth() + 1}月${dd.getDate()}日`}${clock(h)}提醒${who === "大家" ? "大家" : "你"}${what}。`}; }},
  {id: "remember", re: /记住|记一下|帮.*记/, p: .2, ans(s, c, it) {
    const what = s.replace(/^.*?(记住|记一下|记)[，,：:\s]*/, "").replace(/[。！!]$/, "").trim(); if (!what) return {x: "要我记什么？"};
    const m = /^(我|妈妈|爸爸|外婆|小雨|阿南|老周|小禾|小林|大宇)/.exec(what), who = m ? (m[0] === "我" ? it.sender : m[0]) : "";
    DEMO.fact({action: "add", chat: c, category: who ? "member" : "fact", subject: who, content: m ? what.slice(m[0].length) : what}); changed();
    return {x: "记下了。"}; }},
  {id: "time", re: /几点了|现在几点/, p: .95, ans: () => ({x: `现在 ${DEMO.local(now()).slice(11)}。`})},
  {id: "date", re: /几号|星期几|周几|农历|阴历/, p: .95, ans(s) { const t = dayOf(s)?.t || now(), d = new Date(t * 1000), l = DEMO.lunarOf(t); return {x: `${dayOf(s)?.word || "今天"}是 ${d.getMonth() + 1} 月 ${d.getDate()} 日，星期${WD[d.getDay()]}，农历${"正二三四五六七八九十冬腊"[l.month - 1]}月${["初", "十", "廿", "三"][Math.floor((l.day - 1) / 10)] === "初" ? "初" + "一二三四五六七八九十"[l.day - 1] : l.day === 20 ? "二十" : l.day === 30 ? "三十" : ["", "十", "廿"][Math.floor(l.day / 10)] + "一二三四五六七八九"[l.day % 10 - 1]}。`}; }},
  {id: "sunrise", re: /日出|日落|天亮|天黑/, p: .93, ans: s => ({x: has(s, /日落|天黑/) ? "周六日落大约 17:02，下山最好留出一个小时余量。" : "周六日出大约 6:52，想在山顶等的话，6:30 前到比较稳。", tools: [tool("联网", "web", `搜索 12月12日 ${has(s, /日落|天黑/) ? "日落" : "日出"}时间`, 0, "")]})},
  {id: "weather", re: /天气|下雨|下雪|带伞|冷不冷|多少度|气温|降温/, p: .93, ans(s) { const t = dayOf(s)?.t, d = new Date(), n = t ? Math.round((t - epoch(d.getFullYear(), d.getMonth() + 1, d.getDate())) / 86400) : 0; return {x: WEATHER[n] || "那天还太远，预报不准，提前两天我再看一次。", tools: [tool("联网", "web", `搜索 示例市天气预报 ${dayOf(s)?.word || "今天"}`, 0, "")]}; }},
  {id: "near", re: /附近|周边|哪.*(吃|喝|停车|加油|咖啡)|推荐.*(店|餐厅|馆)/, p: .46, ans(s, c) { if (!on(c, "amap")) return {x: "这个群没加地图插件，我查不了附近的店。"}; const q = has(s, /咖啡/) ? "咖啡" : has(s, /停车/) ? "停车场" : has(s, /加油/) ? "加油站" : "家常菜"; return {x: {咖啡: "外婆家附近 600 米有家「巷口咖啡」，评分 4.6，人均 28 元。", 停车场: "最近的是桂花路停车场，走过去 4 分钟，每小时 5 元。", 加油站: "最近的加油站在西岭大道，开车 6 分钟。", 家常菜: "桂花路口有家「阿婆小馆」，评分 4.7，人均 62 元，周末中午最好先订位。"}[q], tools: [tool("高德", "map", `搜周边 ${q}`, .5, "3 个结果")]}; }},
  {id: "route", re: /多久|多远|怎么(去|走)|打车|开车|坐(地铁|公交)|路线怎么/, p: .9, when: s => has(s, /到|去|打车|开车|地铁|公交|从/) && !has(s, /读|看完|煮|蒸/), ans(s, c) {
    if (!on(c, "amap")) return {x: "这个群没加地图插件，我没法查路线，怕说错。"};
    const m = /(?:从)?([^，,。\s]{1,8}?)(?:打车|开车|坐地铁|坐公交|走路|走)?(?:到|去)([^，,。？?\s]{1,8}?)(?:要|得|大概|大约|需要|多|怎|有|$)/.exec(s.replace(/^.*从/, "从")) || [];
    const a = (m[1] || "南站").replace(/^从/, ""), b = (m[2] || "外婆家").replace(/(打车|开车)$/, ""), known = /外婆/.test(b) && /南站/.test(a), bus = has(s, /地铁|公交/), h = hash(a + b);
    const km = known ? 14.2 : 3 + h % 180 / 10, min = known ? 25 : Math.round(km * 1.5 + 4), fee = Math.round(km * 1.9 + 5);
    return {x: bus ? `${a}到${b}坐公交地铁大约 ${Math.round(min * 1.7)} 分钟，中间换一次车。` : has(s, /开车/) ? `从${a}开车到${b}大约 ${min} 分钟，${km.toFixed(1)} 公里，现在不堵。` : `从${a}打车到${b}大约 ${min} 分钟，车费约 ${known ? 32 : fee} 元。`, tools: [tool("高德", "map", bus ? "公交地铁路线" : "驾车路线", .6, `${a} → ${b}\n${km.toFixed(1)} 公里 · 约 ${min} 分钟`)]}; }},
  {id: "food", re: /点菜|忌口|点什么|不能吃|不吃什么|过敏|菜单/, p: .72, ans(s, c) { const f = facts(c, /不吃|过敏|忌|不能吃|爱吃|喜欢吃|吃素|吃辣/); return {x: f.length ? `${f.map(line).join("，")}，点菜避开就行。` : "我这儿没记着谁有忌口，点之前在群里问一句更稳。"}; }},
  {id: "meet", re: /什么时候(讨论|集合)|几点(讨论|集合)|在哪集合|哪里集合|讨论时间/, p: .85, ans(s, c) { const f = facts(c, /集合|讨论/); return f.length ? {x: `${f.map(line).join("；").replace(/^(集合点|讨论时间)/, "")}。`} : {x: "这个还没人在群里定过。"}; }},
  {id: "route2", re: /选路线|路线.*注意|爬升/, p: .7, ans(s, c) { const f = facts(c, /爬升|膝盖|路线/); return f.length ? {x: `${f.slice(0, 2).map(line).join("；")}。按这个挑，西边那条合适。`} : null; }},
  {id: "read", re: /(\d+|[一二两三四五六七八九十])\s*万字/, p: .9, ans(s) { const m = /(\d+|[一二两三四五六七八九十])\s*万字/.exec(s), n = CN[m[1]] ?? +m[1]; return {x: `按每分钟 400 字算，${m[1]}万字大约 ${n * 25} 分钟${n * 25 >= 120 ? `，也就是 ${(n * 25 / 60).toFixed(1).replace(".0", "")} 小时` : ""}。`}; }},
  {id: "calc", re: /\d+(\.\d+)?\s*[-+*×xX÷/加减乘除]\s*(以)?\s*\d+/, p: .97, ans(s) { const m = /(\d+(?:\.\d+)?)\s*([-+*×xX÷/加减乘除])\s*(?:以)?\s*(\d+(?:\.\d+)?)/.exec(s), a = +m[1], b = +m[3], r = {"+": a + b, 加: a + b, "-": a - b, 减: a - b, "÷": a / b, "/": a / b, 除: a / b}[m[2]] ?? a * b; return {x: isFinite(r) ? `等于 ${+r.toFixed(4)}。` : "除数不能是 0。"}; }},
  {id: "boil", re: /(饺子|汤圆|馄饨|鸡蛋|面条).*(煮|蒸)|(煮|蒸).*(饺子|汤圆|馄饨|鸡蛋|面条)/, p: .94, ans: s => ({x: has(s, /鸡蛋/) ? "水开后下锅，溏心 6 分钟，全熟 9 分钟，捞出来过凉水好剥壳。" : has(s, /汤圆/) ? "水开下锅，浮起来后再小火煮 3 分钟，中间加一次凉水。" : has(s, /面条/) ? "水开下锅，再开时加半碗凉水，再开就差不多了。" : "水开下锅，点三次凉水，肉馅的总共煮 8 分钟左右，冷冻的多煮 2 分钟。"})},
  {id: "plant", re: /番茄|西红柿|浇水|种菜|黄叶/, p: .88, when: s => has(s, /[?？吗么怎]|为什么|多久/), ans: () => ({x: "冬天两三天浇一次就行，表土干了再浇，浇太勤容易烂根。红透的先摘，剩下的长得更快。"})},
  {id: "link", re: /这篇|文章|链接|讲了?(什么|啥)|说得?对|靠谱|这个文件|PDF|总结一下/i, p: .7, ans(s, c, it) {
    const src = [...S.logs[c].items].reverse().find(i => i.briefs && i !== it && i.type === "app"); if (!src) return null;
    return {x: src.link?.source !== "生活小常识" && src.link ? `${src.briefs[0]}` : src.link ? "文章的意思是水温 38–42℃、泡一刻钟左右就够。这个说法大体靠谱，有静脉曲张或糖尿病的先问医生。" : "这份清单列了 18 样东西，最要紧的是头灯、热水和备用袜子；雨衣写了两次，删一条就行。", tools: [src.link ? tool("", "", `读取链接 ${new URL(src.link.url).hostname.replace("www.", "")}`, .5, src.link.title) : tool("", "", "读文件 周六徒步装备清单.pdf", .4, "")]}; }},
  {id: "pick", re: /(.{1,8})还是(.{1,8})[?？好吗]*$/, p: .42, ans(s) { const m = /([^，,。\s]{1,8})还是([^，,。？?\s]{1,8})/.exec(s); const b = m[2].replace(/好$/, ""); return {x: `我选${hash(s) % 2 ? m[1].replace(/^(吃|去|走|选|是)/, "") : b}，别纠结了。`}; }},
  {id: "who", re: /你是谁|你叫什么|真人|机器人吗|你会(什么|啥)|能做什么/, p: .9, ans: () => ({x: "我是群里的 AI 助手。聊天、看图看文件、听语音、查路线天气、记提醒，喊我就行。"})},
  {id: "joke", re: /笑话|无聊|讲个/, p: .4, ans: () => ({x: "番茄问黄瓜：你怎么总是板着脸？黄瓜说：我没板着，我本来就是一根。"})},
  {id: "topic", re: /股|基金|大盘(?!饺|菜|鸡|水)|芯片|大模型|\bAI\b|人工智能|新闻|汇率|金价|房价/i, p: .35, topic: true, ans: () => null},
];
const CHAT = [
  [/饺子|包子|馄饨/, "这一盘够吃两顿了吧，煮的时候记得点三次凉水。"], [/云海|日出|山顶|风景/, "这云海太值了，早起没白爬。"], [/番茄|西红柿|开花|发芽/, "长势真好，再过几天又能摘一茬。"],
  [/蛋糕|面包|烤/, "看着就松软，留一块给我看看也行。"], [/读完|看完/, "最长的一章过去了，后面就快了。"], [/堵/, "今天路上是真堵，晚半小时再出门会好很多。"], [/猫|狗/, "它这表情，像是刚被你叫醒。"],
  [/加班|累|困/, "辛苦了，今天早点睡，别的明天再说。"], [/考|面试|升|中了/, "恭喜，今晚得加个菜。"], [/跑|走了|公里/, "这个量很可以，记得拉伸。"],
];

// ---- the judge: who it is for, what it is, the facts
const WAYS = {bot: [["bot"], null, ["needs_response"]], question: [["group", "none"], ["question"], ["answerable", "unanswered"]],
  share: [["group", "none"], ["share"], ["share_to_group", "can_comment", "unanswered"]], topic: [["group", "none"], ["question", "share", "chat"], ["hot_topic", "opening"]],
  chat: [["group", "none"], ["chat"], ["life_chat", "can_comment", "opening"]]};
const PRIVATE = /你们|谁(去|来|带|讲|接|买)|几点到|来不来|去不去|要不要|在不在家|到哪了|到家|回来吃|买了吗|吃了吗/;
const textOf = i => i.type === "voice" ? i.mandarin || "" : ["image", "video", "emoji"].includes(i.type) ? "" : i.text || "";
const know = s => KNOW.find(k => k.re.test(s) && (!k.when || k.when(s)));

function read(i, c) {  // what the Decisions API would answer about one message
  const s = textOf(i), people = S.details[c].members.map(m => m.name).concat("妈", "爸", "外婆", "陈叔").filter(n => n !== i.sender);
  const f = {needs_response: .05, answerable: .04, share_to_group: .06, can_comment: .07, unanswered: .96, hot_topic: .02, opening: .12, life_chat: .38};
  let to = "group", kind = "chat";
  const q = has(s, /[?？]|吗|几点|几号|多少|多久|多远|怎么|为什么|什么|谁|哪|呢$/), k = know(s), reaction = CHAT.find(([re]) => re.test(s));
  if (i.type === "emoji") Object.assign(f, {life_chat: .9, can_comment: .82, opening: .88});
  else if (i.type === "image" || i.type === "video") { kind = "share"; Object.assign(f, {share_to_group: .95, can_comment: .86, unanswered: .97, life_chat: .93, opening: .74}); }
  else if (addressed(c, s)) { to = "bot"; kind = q ? "question" : "other"; f.needs_response = has(s, /谢谢|好的|哈哈|辛苦/) && !q ? .16 : .97; if (k) f.answerable = k.p; }
  else if (people.some(n => new RegExp(`^@?${n}(${n})?[，,、\\s你]`).test(s))) { to = "member"; kind = q ? "question" : "chat"; f.life_chat = .55; }
  else if (has(s, /^(好的?|谢谢|哈+|嗯+|收到|ok|行|可以|是的?|对|赞|牛|确实|来了|知道了)([，,！!。~\s哈呀啦]|收到|$)/i) && s.length < 9) { to = "none"; kind = "other"; f.life_chat = .08; }
  else if (has(s, /提醒|记住|记一下/)) { kind = "other"; f.opening = .2; }
  else if (q) { kind = "question"; f.answerable = has(s, PRIVATE) && !k ? .02 : k ? k.p : .22; f.opening = .55; f.life_chat = .6; if (k?.topic) { f.hot_topic = .94; f.opening = .86; } }
  else if (has(s, /刚|今天|终于|拍|做了|包了|照片|收了|买到|到手|你们看/) && !k?.topic) { kind = "share"; Object.assign(f, {share_to_group: .91, can_comment: reaction ? .81 : .34, life_chat: .88, opening: .58}); }
  else if (k?.topic) { f.hot_topic = .92; f.opening = .62; f.life_chat = .3; }
  else { f.life_chat = .71; f.can_comment = reaction ? .66 : .31; f.opening = reaction && s.length > 8 ? .82 : .38; }
  const h = hash(s + i.time); let n = 0;
  for (const x in f) f[x] = Math.min(.99, Math.max(.01, +(f[x] + ((h >> n++ * 3) % 7 - 3) / 200).toFixed(2)));
  return {to, kind, facts: f, conf: {to: +(.94 + h % 6 / 100).toFixed(2), kind: +(.91 + h % 8 / 100).toFixed(2)}};
}
function judge(burst, c) {
  const last = burst.at(-1), g = section(c, "group"), v = read(last, c), voice = burst.every(i => i.type === "voice");
  const th = f => Math.max(g.fact_thresholds?.[f] ?? g.reply_threshold, voice ? g.voice_reply_threshold : 0);
  const open = Object.entries(WAYS).filter(([, w]) => w[0].includes(v.to) && (!w[1] || w[1].includes(v.kind)));
  const margin = ([, w]) => Math.min(...w[2].map(f => v.facts[f] - th(f))), best = open.sort((a, b) => margin(b) - margin(a))[0];
  const need = best ? best[1][2] : [], weak = need.slice().sort((a, b) => v.facts[a] - th(a) - v.facts[b] + th(b))[0];
  const d = {...v, need, rule: best?.[0] ?? null, p: weak ? v.facts[weak] : null, th: weak ? th(weak) : null, voice, reply: !!best && margin(best) >= 0, reason: "", n: burst.length, at: DEMO.local(now()) + ":00", skipped: null};
  if (!d.reply) d.skipped = "judge: no";
  else if (d.rule !== "bot") {
    const past = S.logs[c].items.filter(i => i.auto && i.auto !== "bot"), ago = r => r.length ? (now() - r.at(-1).time) / 60 : 1e9, share = past.filter(i => i.auto === "share");
    if (ago(past) < g.cooldown_minutes) d.skipped = `cooldown: spoke up unasked ${Math.round(ago(past))} min ago`;
    else if (d.rule === "share" && ago(share) < g.share_cooldown_minutes) d.skipped = `share cooldown: ${Math.round(ago(share))} min ago`;
  }
  return d;
}

// ---- writing into the chat
const PREV = {voice: "[语音]", image: "[图片]", video: "[视频]", emoji: "[表情]"};
async function changed() {  // memory or reminders moved: the counts in the list and the tabs, and the open page
  touch(); await loadChats(true);
  if (state.view === "chat" && state.sel && !hasDirtyConfig()) selectChat0(state.sel);
}
let redraw; const bump = () => { touch(); clearTimeout(redraw); redraw = setTimeout(() => { if (state.view === "chat" && state.tab === "chat") pollChatLog(); }, 0); };
function add(c, item) {
  S.logs[c].items.push(item);
  const r = S.recent.find(x => x.chat === c);
  if (!item.bot && r) { r.last_time = item.time; r.count++; r.last_sender = r.is_group ? item.sender : ""; r.last_preview = PREV[item.type] || (item.link ? `[链接] ${item.link.title}` : item.text); loadRecent().then(renderSidebar); }
  bump(); return item;
}
const spend = (feature, action, model, api, i, o, ms, chat) => S.usage.push({at: now(), provider: "deepseek", api, model, kind: "builtin", feature, action, chat, input_tokens: i, output_tokens: o, cached_tokens: 0, reasoning_tokens: 0, latency_ms: ms, ok: 1, error: ""});

async function run(chain, steps) {  // steps: [name, seconds, note]
  for (const [name, secs, note] of steps) {
    const st = {name, start: now(), state: "run"}; chain.steps.push(st); chain.at = now(); bump();
    await wait(secs); Object.assign(st, {state: "ok", end: now(), ...(note ? {note} : {})}); bump();
  }
  chain.state = "done"; bump();
}

async function reply(c, trigger, why, auto) {
  const s = withoutName(c, textOf(trigger)), log = S.logs[c], bot = `${botNames(c)[0]}（机器人）`;
  const before = log.items.length, pending = {kind: "msg", time: now(), type: "text", sender: bot, bot: true, pending: true, text: "", progress: {state: "running", at: now(), steps: [{name: "写回复", kind: "model", start: now(), state: "run"}]}};
  log.items.push(pending); bump(); post({type: "typing", chat: c, on: !log.is_group});
  const t0 = now(); await wait(.7);
  let a = null;
  if (trigger.type === "emoji") a = {sticker: S.stickers.find(x => x.sendable && x.image === (hash(trigger.emoji_img + trigger.time) % 2 ? "sticker-joy.png" : "sticker-wow.png")) || null, x: ""};
  else if (trigger.red_packet) a = {x: `谢谢${trigger.sender}，${trigger.red_packet.wishing}！`};
  else if (trigger.type === "video") a = {x: "云往两边散开那几秒太值了，这个点能到山顶，几点出发的？"};
  else if (trigger.type === "image") a = {x: {"dumplings.jpg": "褶子捏得真齐，这盘得有七八个一口闷的。蘸料都备好了，开动吧。", "clouds.jpg": "太阳刚好从云里冒出来，这张可以当群头像了。", "tomato.jpg": "三个都红透了，边上那个青的再等一周。"}[trigger.image]};
  else {
    const k = know(s); a = k?.ans(s, c, trigger);
    if (!a && !s) a = {x: "在呢，说吧。"}; if (a && !a.x && !a.sticker) a = null;
    if (!a && has(s, /谢谢|辛苦|多谢/)) a = {x: "不客气。"};
    if (!a && has(s, /早上好|早安|^早/)) a = {x: "早，今天多云，晚上有点凉，多带件外套。"};
    if (!a && has(s, /晚安/)) a = {x: "晚安，明早见。"};
    if (!a && has(s, /你好|在吗|在不在|hello|hi\b/i)) a = {x: "在呢。"};
    if (!a) { const f = S.details[c].facts.find(f => f.status === "active" && f.subject.length > 1 && s.includes(f.subject)); if (f && auto !== "share") a = {x: `我记着的是：${line(f)}。`}; }
    if (!a) { const r = CHAT.find(([re]) => re.test(s)); if (r) a = {x: r[1]}; }
    if (!a && !auto) a = {x: k?.topic ? "这种会变的消息得上网查过才敢说。演示页没联网，装好以后再问我。" : "这个我得好好想想。演示页里我只背了些常见问题，装好以后接上模型就都能聊了。"};
  }
  const write = log.items.indexOf(pending);
  if (!a) {  // unasked and nothing certain to say: the reply model backs out, the card says so
    log.items.splice(write, 1); if (trigger.decision) trigger.decision.skipped = "reply model backed out"; bump(); post({type: "typing", chat: c, on: false}); return false;
  }
  const steps = pending.progress.steps;
  for (const t of a.tools || []) {
    steps.pop(); const st = {name: t.name, start: now(), state: "run", ...(t.tag ? {tag: t.tag, kind: t.kind} : {}), ...(t.note ? {note: t.note} : {})}; steps.push(st); bump();
    await wait(t.secs || .5); Object.assign(st, {state: "ok", end: t.secs ? now() : st.start});
    steps.push({name: "写回复", kind: "model", start: now(), state: "run"}); pending.progress.at = now(); bump();
  }
  await wait(.5 + Math.min(1.1, a.x.length / 45));
  Object.assign(steps.at(-1), {state: "ok", end: now(), note: `共 ${a.tools ? 2 : 1} 轮模型调用，${(now() - t0).toFixed(1)}s`});
  const at = log.items.indexOf(pending); log.items.splice(at, 1);
  if (a.sticker) {
    const p = {kind: "msg", time: now(), type: "emoji", sender: bot, bot: true, text: `[表情包] ${a.sticker.summary}`, emoji_img: a.sticker.image, emoji_desc: a.sticker.summary, ...(auto ? {auto} : {})};
    a.sticker.sent_count++; add(c, p); post({type: "typing", chat: c, on: false}); post({type: "msg", chat: c, item: slim(p), spoke: true}); return true;
  }
  const item = {kind: "msg", time: now(), type: "text", sender: bot, bot: true, text: a.x, ...(a.tools ? {progress: {state: "done", at: now(), steps}} : {}), ...(auto ? {auto} : {})};
  if (log.is_group && section(c, "group").quote_reply !== false && log.items.slice(before).some(i => i.kind === "msg" && !i.bot)) item.quote = {sender: trigger.sender, text: textOf(trigger) || "[图片]"};
  add(c, item); spend("reply", auto ? "auto" : log.is_group ? "mention" : "direct", "deepseek-flash", "chat_completions", 5100, 60 + a.x.length, 2300, c);
  post({type: "typing", chat: c, on: false}); post({type: "msg", chat: c, item: slim(item), spoke: true});
  for (const p of a.images || []) { const pic = {kind: "msg", time: now() + .01, type: "image", sender: bot, bot: true, ...p}; add(c, pic); post({type: "msg", chat: c, item: slim(pic), spoke: true}); }
  a.after?.();
  return true;
}

function summary(c) {
  const said = S.logs[c].items.filter(i => i.kind === "msg" && !i.bot && now() - i.time < 43200 && !i.mentions_me && !i.named), v = said.filter(i => i.type === "voice").length;
  if (said.length < 2) return "上次总结之后还没有新的聊天，暂时没什么可总结的。";
  const what = i => i.red_packet ? "发了个红包" : i.type === "video" ? "发了一段视频" : i.type === "emoji" ? "发了个表情包" : i.link ? `分享了《${i.link.title}》` : textOf(i) || "发了一张照片";
  return `【聊天总结】${DEMO.local(said[0].time).slice(11)}–${DEMO.local(said.at(-1).time).slice(11)}，${v ? `${v} 条语音` : `${said.length} 条消息`}\n` + said.slice(-5).map(i => `· ${i.sender}：${withoutName(c, what(i)).slice(0, 26)}`).join("\n");
}
function botSays(c, text, extra = {}) { const item = {kind: "msg", time: now() + .001, type: "text", sender: `${botNames(c)[0]}（机器人）`, bot: true, text, ...extra}; add(c, item); post({type: "msg", chat: c, item: slim(item)}); }

let lastKey = 0; const keyOf = i => i._k ||= ++lastKey;  // names one message in both views
const slim = i => ({id: keyOf(i), type: i.type, sender: i.bot ? i.sender.replace(/（机器人）$/, "") : i.sender, bot: !!i.bot, text: i.type === "voice" ? i.mandarin || i._said || "" : i.text, seconds: i.seconds, duration: i.duration, image: i.image, video: i.video, sticker: i.emoji_img, packet: i.red_packet?.wishing, link: i.link, quote: i.quote, time: DEMO.local(i.time).slice(11)});
const FILES = {
  video: {type: "video", text: "[视频（5秒）]", more: {video: "clouds.mp4", duration: 5}, judged: true, steps: [["下载视频", .6], ["视频理解", 1.7]], brief: "清晨山顶的云海，太阳刚升到云层上方，云慢慢往两边流，远处露出几座深色山头，没有人声。"},
  note: {type: "app", text: "冬天阳台也能种的五种菜", link: {url: "https://www.xiaohongshu.com/explore/example", title: "冬天阳台也能种的五种菜", description: "不用补光，窗边就行", source: "小红书"}, steps: [["读取链接", .7], ["看图总结", 1.5]], brief: "六张图介绍五种耐冷的阳台蔬菜：小葱、菠菜、生菜、豌豆苗、香菜，配了播种到收获的天数，豌豆苗最快，十天能剪。"},
  clip: {type: "app", text: "饺子皮不破的三个小动作", link: {url: "https://www.douyin.com/video/example", title: "饺子皮不破的三个小动作", description: "", source: "抖音"}, more: {video: "steam.mp4"}, steps: [["读取链接", .6], ["下载视频", .5], ["视频理解", 1.6]], brief: "视频拍了一盘刚包好的饺子，讲三个要点：皮中间厚边上薄、馅里少放水、捏褶前边缘抹一点清水。"},
  link: {type: "app", text: "冬天泡脚，水温多少度合适？", link: {url: "https://mp.weixin.qq.com/s/example", title: "冬天泡脚，水温多少度合适？", description: "很多人一上来就把水烧得很烫", source: "生活小常识"},
  steps: [["读取链接", .8], ["写简介", 1.3]], brief: "文章说水温 38–42℃、泡 15 分钟左右就够；糖尿病人和静脉曲张的人要先问医生，饭后一小时内别泡。"},
  file: {type: "app", text: "[文件] 周六徒步装备清单.pdf（2 页，86 KB）", steps: [["找到文件", .3], ["读取文件", .7], ["写简介", 1.1]], brief: "一份两页的徒步装备清单，共 18 项，分穿着、照明、饮食、急救四类；雨衣重复列了两次。"}};

async function say({chat: c, who, text = "", kind = "text", image}) {
  const log = S.logs[c]; if (!log || !S.added.has(c)) return;
  const fl = flying[c] ||= {burst: [], busy: 0};
  if (!DEMO.busy()) DEMO.skip(70 + hash(text + who) % 100);  // chats have pauses
  const group = log.is_group, isOn = log.on, at = group && botNames(c).some(name => text.includes("@" + name));
  const item = {kind: "msg", time: Math.max(now(), (log.items.at(-1)?.time || 0) + .01), type: kind, sender: who, self: false, text, mentions_me: at};
  if (kind === "voice") Object.assign(item, {text: "", _said: text, key: `live-${S.id++}`, seconds: Math.max(2, Math.round(text.length / 4.2)), mandarin: null, stt_error: null, stt_meta: null, candidates: {}, stt_chain: null});
  if (kind === "image") Object.assign(item, {text: "[图片]", image});
  const doc = FILES[kind]; if (doc) Object.assign(item, {type: doc.type, text: doc.text, ...(doc.link ? {link: doc.link} : {}), ...(doc.more || {})});
  if (kind === "sticker") { const st = S.stickers.find(x => x.image === image) || S.stickers[0]; Object.assign(item, {type: "emoji", emoji_img: st.image, emoji_desc: st.summary, text: `[表情包] ${st.summary}`}); }
  if (kind === "packet") Object.assign(item, {type: "app", text: `[红包] ${text}`, red_packet: {wishing: text}});
  add(c, item); post({type: "msg", chat: c, item: slim(item)});
  fl.busy++;
  try {
    const called = kind === "voice" && addressed(c, text);
    const word = (group && !at && !called ? "" : withoutName(c, text)).replace(/[\s，,。.!！~～]/g, "");
    if (isOn && kind === "voice") {
      item.stt_chain = {state: "running", at: now(), steps: []}; await run(item.stt_chain, [["语音转写", .7 + text.length / 60]]);
      item.mandarin = text; spend("stt", "transcribe", "asr", "audio_transcriptions", 320, 40, 800, c);
      if (group && called && !["关闭", "开启", "打开"].includes(word)) {
        item.named = true;
        item.called_name = called;
      }
      bump(); post({type: "heard", chat: c});
    }
    if (["关闭", "开启", "打开"].includes(word) && (isOn || kind !== "voice")) {  // a command, whether on or off
      const on = word !== "关闭"; setSwitch(c, on, who); await wait(.5);
      const hint = group ? `@我 说「开启」。` : "发「开启」再打开。";
      botSays(c, on ? group ? `好的，已开启：语音会自动转成文字，@我就回复${section(c, "group").auto ? "；没 @ 我的时候，只在确实帮得上忙时才插一句。" : "。"}` : "好的，已开启：语音会自动转成文字，每条消息我都会回。发「关闭」可以关掉。" : `好的，已关闭：不再回复，也不再转写语音。${group ? "想打开就 " : ""}${hint}`);
      return;
    }
    if (!isOn || !log.on) return;
    if (["总结", "总结一下"].includes(word) && group) { await wait(1.6); botSays(c, summary(c)); spend("summary", "manual", "deepseek-flash", "chat_completions", 2100, 190, 2600, c); return; }
    if (kind === "packet") {
      const cfg = section(c, "red_packet"); if (!cfg.enabled) return;
      const yuan = (1 + hash(who + item.time) % 700 / 100).toFixed(2); item.progress = {state: "running", at: now(), steps: []};
      await run(item.progress, [["等待拆红包", 1.8, "延迟 1.8s"], ["拆红包", .4, `抢到 ¥${yuan}`]]); Object.assign(item.red_packet, {state: "claimed", yuan}); bump();
      if (cfg.reply_after === "llm") await reply(c, item); return;
    }
    if (doc) { item.progress = {state: "running", at: now(), steps: []}; await run(item.progress, doc.steps); item.briefs = [doc.brief]; post({type: "read", chat: c}); spend("links", "article_summary", "deepseek-flash", "chat_completions", 3600, 160, 1500, c); bump(); if (!group) await reply(c, item); if (!group || !doc.judged) return; }
    if (!group || at || item.named) { fl.burst = []; clearTimeout(fl.timer); await reply(c, item); return; }
    if (!section(c, "group").auto) { post({type: "quiet", chat: c}); return; }  // 主动发言 off: nothing is judged, as in the real one
    // nobody called it: let people answer each other first, then judge what came in as one burst
    fl.burst.push(item); clearTimeout(fl.timer); fl.timer = setTimeout(() => settle(c, fl), WAIT * (still ? 300 : 1000));
    post({type: "waiting", chat: c});
  } finally { fl.busy--; }
}
async function settle(c, fl) {
  const burst = fl.burst; fl.burst = []; if (!burst.length || !S.logs[c].on) return;
  fl.busy++;
  try {
    const last = burst.at(-1), d = judge(burst, c); last.decision = d; spend("group_judge", "judge", "deepseek-flash", "chat_completions", 1900, 40, 700, c); bump();
    const spoke = d.reply && !d.skipped && await reply(c, last, "", d.rule);
    post({type: "decided", chat: c, spoke: !!spoke, held: d.reply && !spoke});
  } finally { fl.busy--; }
}

// ---- the panel itself: say which chat is open, speak a voice aloud instead of playing a file, keep invented links closed
const selectChat0 = selectChat;
selectChat = (chat, layer) => {
  post({type: "open", chat});
  // Initial loadChats() can finish after the host has already requested the chat.
  if (parent !== window && !state.shown && !layer) layer = "page";
  return selectChat0(chat, layer);
};
play = el => {
  const i = cv.data?.items.find(x => x.key === el.dataset.key), say = i && (S.logs[state.sel].items.find(x => x.key === i.key)._said || i.mandarin);
  if (!say || !window.speechSynthesis) return toast("演示里没有这段录音");
  speechSynthesis.cancel(); const u = new SpeechSynthesisUtterance(say); u.lang = "zh-CN"; el.classList.add("playing"); u.onend = u.onerror = () => el.classList.remove("playing"); speechSynthesis.speak(u);
};
document.addEventListener("click", e => { const a = e.target.closest("a[href$='/example']"); if (a) { e.preventDefault(); toast("演示里的链接是虚构的"); } }, true);
const log = () => state.view === "chat" && state.tab === "chat" ? $("#log") : null;
const pair = pairScroll(log, () => [...log().querySelectorAll(":scope > [data-item]")].map(r => [cv.data?.items[+r.dataset.item]?._k, r]).filter(x => x[0]),
  pos => post({type: "scroll", chat: state.sel, pos}));
// main.js reveals the chat after the first resize into the panel's mobile layout.
phoneMode.addEventListener("change", () => pair.apply());
document.addEventListener("scroll", e => { if (e.target.id === "log") pair.moved(); }, {capture: true, passive: true});
document.addEventListener("load", e => { if (e.target.closest?.("#log")) pair.grown(); }, true);
DEMO.onswitch = (chat, on) => post({type: "switch", chat, on});

DEMO.onnames = () => post({type: "names", names: Object.fromEntries([...S.added].map(id => [id, botNames(id)]))});
const rooms = () => [...S.added].map(id => { const c = S.logs[id]; return {chat: id, names: botNames(id), name: c.name, group: c.is_group, on: c.on, who: c.is_group ? S.details[id].members.map(m => m.name) : [c.name], items: c.items.filter(i => i.kind === "msg" && !i.pending).map(slim)}; });
// In the home page's demo the panel scrolls only after a click in it; see phone.js. (.app: Safari on iOS sends no click
// to the document for a tap on plain text.)
const hold = on => document.documentElement.classList.toggle("held", on);
if (parent !== window) {
  const enter = () => { hold(false); post({type: "enter"}); };
  hold(true);
  $(".app").addEventListener("click", enter);
  $(".app").addEventListener("focusin", e => { if (e.target.matches(":focus-visible")) enter(); });
}
addEventListener("message", e => {
  const m = e.data; if (!m || m.wr !== 2) return;
  if (m.type === "hold") hold(m.on);
  if (m.type === "hello") post({type: "rooms", rooms: rooms(), sel: state.sel});
  if (m.type === "say") say(m);
  if (m.type === "scroll" && m.chat === state.sel) pair.apply(m.pos);
  if (m.type === "open" && S.added.has(m.chat)) {
    if (m.chat !== state.sel || state.view !== "chat" || (m.show && state.tab !== "chat")) selectChat0(m.chat, "page").then(() => setTab("chat"));
    else if (m.show) { showPhoneLayer("page"); pair.apply(m.pos); }  // already open: stay where the phone was read to
  }
});
post({type: "rooms", rooms: rooms(), sel: state.sel});
DEMO.busy = () => Object.values(flying).some(f => f.busy || f.burst.length);
}
