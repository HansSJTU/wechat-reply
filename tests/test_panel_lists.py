"""A chat's lists in the panel (核心记忆 / 情景日志 / 提醒与纪念日 / 推送日志 / 插件): one look for buttons, tags and states,
what each row offers, deleting asks first, and adding a plugin stays on 添加插件."""
import os
import re
import unittest

from helpers import run_ui_js

from panel import server

SETUP = """
const calls = [], said = [], asked = [];
let answer = true;
api = async (url, body) => { calls.push([url, body]); return { ok: true, chats: [] }; };
toast = m => { said.push(m); };
refresh = async () => { calls.push(["refresh"]); };
_openUiDialog = async (kind, opts) => { asked.push(opts); return answer; };
renderTab = renderHeader = renderSidebar = () => {};
const row = (html, text) => html.split("<tr").find(x => x.includes(text)) || "";
"""


def fail(js: str) -> str:
    return f"(async () => {{ {js} }})().catch(e => {{ console.error(e.stack || e); process.exit(1); }});"


class TestOneLook(unittest.TestCase):
    def test_every_button_tag_and_state_is_the_shared_one(self):
        """.ios-btn, .ios-seg, tagHtml and stateHtml (core.js): no page draws its own again."""
        for name in server.SCRIPTS:
            with open(os.path.join(server.UI, name), encoding="utf-8") as f:
                js = f.read()
            for old in ("btn", "chip", "pill", "seg", "sb-st", "chat-st", "set-tag"):
                self.assertIsNone(re.search(rf'class="{old}[ "$]', js), f"{name}: class {old}")
        with open(os.path.join(server.UI, "style.css"), encoding="utf-8") as f:
            css = f.read()
        self.assertRegex(css, r"\n\.ios-btn \{")
        self.assertIsNone(re.search(r"\.(btn|chip|pill|seg|sb-st|chat-st|set-tag)\b(?!-)", css))

    def test_every_dot_is_drawn_by_one_function_in_one_size(self):
        """dotHtml (core.js) and .dot: a page picks the color and where the words are, never a size of its own."""
        for name in server.SCRIPTS:
            with open(os.path.join(server.UI, name), encoding="utf-8") as f:
                self.assertEqual(f.read().count('class="dot'), int(name == "core.js"), name)
        with open(os.path.join(server.UI, "style.css"), encoding="utf-8") as f:
            css = f.read()
        rules = re.findall(r"([^{}]*\.dot\b[^{}]*)\{([^}]*)\}", css)
        self.assertGreater(len(rules), 5)
        for selector, body in rules:
            selector = selector.split("*/")[-1].strip()
            if selector != ".dot":
                self.assertIsNone(re.search(r"\b(width|height|box-shadow|border|transform)\b", body), f"{selector}: {body}")

    def test_a_push_state_has_the_same_words_and_tone_in_every_list(self):
        run_ui_js(self, SETUP + """
const all = Object.keys(PUSH_STATES);
for (const st of all) {
  const html = pushStateHtml(st);
  must(html.includes(PUSH_STATES[st][0]) && html.includes(`class="state ${PUSH_STATES[st][1]}"`), st + ": " + html);
  must(STATE_DOT[PUSH_STATES[st][1]], st + ": no such tone");
}
must(pushStateHtml("error").includes("dot red") && pushStateHtml("skipped_quiet").includes("dot gray"), "red is for what failed");
must(pushStateHtml("skipped_no_seed").includes('class="state warn"'), "what WeChat could not send is no quiet skip");
must(pushStateHtml("<new>").includes("&lt;new&gt;") && pushStateHtml("<new>").includes("dot gray"), "an unknown one still shows");
rem.ended = true;
rem.chat = undefined;
const d = { timezone: "Asia/Shanghai", today: "2026-03-04", available_plugins: [], plugins: {}, reminders: [
  { id: 1, kind: "explicit", title: "甲", status: "error", trigger_at: 1, calendar_type: "solar", trigger_local: "x", days: ["1970-01-01"], time: "08:00" }],
  proactive_log: [{ time_local: "x", source: "reminder", status: "error", summary: "甲" }] };
must(viewReminders(d).includes(pushStateHtml("error")) && viewLogs(d).includes(pushStateHtml("error")), "one look in both lists");
""")


class TestRows(unittest.TestCase):
    REM = """
const later = Date.now() / 1000 + 9e4, past = 1e9;
const rm = more => ({ kind: "explicit", calendar_type: "solar", status: "pending", trigger_at: later, trigger_local: "2026-03-05 08:00",
  days: ["2026-03-05"], time: "08:00", often: false, payload: {}, ...more });
const page = (...reminders) => { state.detail = { chat: "c1", timezone: "Asia/Shanghai", today: "2026-03-04", reminders };
  return viewReminders(state.detail); };
const it = (html, text) => html.split('<div class="rem-it').find(x => x.includes(text)) || "";
const part = (html, title) => (html.split("<section").find(x => x.includes(`<h3>${title}`)) || "").split("rem-ended")[0];
"""

    def test_a_reminder_offers_only_what_can_work(self):
        run_ui_js(self, SETUP + self.REM + """
const rows = [rm({ id: 1, title: "还没到" }), rm({ id: 2, title: "停着没到", status: "disabled" }),
  rm({ id: 3, title: "停着已过", status: "disabled", trigger_at: past }),
  rm({ id: 4, title: "每天的", status: "disabled", trigger_at: past, often: true, repeat_rule: { type: "daily", hour: 8, minute: 5 } }),
  rm({ id: 5, title: "降温", kind: "weather", source_key: "w1" })];
page(...rows);
rem.ended = true;
const opened = key => { rem.open = key; return page(...rows); }, has = (html, t, what) => it(html, t).includes(what);
must(has(opened("s1"), "还没到", "remSwitch([1]") && has(opened("s1"), "还没到", " checked") && has(opened("s1"), "还没到", "remDelete([1])")
     && has(opened("s1"), "还没到", "改时间"), "pending: on, and it can go or move");
must(has(opened("s2"), "停着没到", "remSwitch([2]") && !has(opened("s2"), "停着没到", " checked") && it(page(...rows), "停着没到").startsWith(" off"), "off, greyed, its time still to come");
const over = opened("e3").split("rem-ended")[1];
must(over.includes("停着已过") && !over.includes("remSwitch") && !over.includes("改时间") && over.includes("remDelete([3])"), "its time has passed: turning it on could only fail");
must(has(opened("r4"), "每天的", "remSwitch([4]") && has(opened("r4"), "每天的", "每天 08:05"), "a repeating one says so, and can go on again");
must(has(opened("s5"), "降温", "remSwitch([5]") && !has(opened("s5"), "降温", "remDelete") && !has(opened("s5"), "降温", "改时间"), "a plugin's own row: only its switch");
""")

    def test_empty_history_only_and_finished_status_column(self):
        run_ui_js(self, SETUP + self.REM + """
const empty = page();
must(empty.includes("还没有提醒") && !empty.includes("rem-ended"), "an unused list");
const done = rm({ id: 8, title: "去车站接人", target_who: "🌵阿禾", status: "sent", trigger_at: past,
  trigger_local: "2026-03-02 07:30", repeat_rule: { type: "daily" } });
const gone = rm({ id: 9, title: "大风", kind: "weather", source_key: "wind", status: "cancelled_by_source" });
const folded = page(done, gone);
must(folded.includes("暂无待发送的提醒") && !folded.includes("还没有提醒") && folded.includes("已结束 2 条"), "history only");
must(!folded.includes("大风") && !folded.includes("去车站接人"), "folded");
rem.ended = true;
const history = page(done, gone), sent = it(history, "去车站接人");
must(!history.includes("remSwitch(") && !history.includes("接下来 7 天"), "a cancelled forecast stays ended");
must(sent.includes("🌵阿禾") && sent.includes('<span class="rem-tail"><span class="rem-at">07:30</span>' + pushStateHtml("sent")),
  "the scheduled time and result are together, separate from the name");
must(sent.includes("<b>2</b>") && !sent.includes("08:00"), "history uses the recorded date, not a projected recurrence");
""")

    def test_paused_dates_and_overdue_one_offs(self):
        run_ui_js(self, SETUP + self.REM + """
const solar = rm({ id: 1, title: "外婆公历生日", kind: "anniversary", status: "disabled",
  repeat_rule: { type: "yearly", month: 3, day: 5 } });
const lunar = rm({ id: 2, title: "外婆农历生日", kind: "anniversary", calendar_type: "lunar", time: "19:30",
  days: ["2026-03-08"], repeat_rule: { type: "yearly", month: 1, day: 20 } });
const waiting = rm({ id: 3, title: "昨天没发", days: ["2026-03-03"], trigger_at: past });
const noDate = rm({ id: 4, title: "等通知", days: [], trigger_at: null, trigger_local: "", time: "" });
const html = page(solar, lunar, waiting, noDate);
const birthdays = part(html, "生日和纪念日");
must(birthdays.includes("部分启用") && birthdays.includes("<b>8</b>") && birthdays.includes("19:30") && !birthdays.includes("08:00"),
  "the upcoming birthday supplies both date and time");
must(part(html, "已过提醒时间").includes("昨天没发") && !part(html, "接下来 7 天").includes("昨天没发"), "overdue");
must(part(html, "时间未定").includes("等通知") && !part(html, "7 天之外").includes("等通知"), "undated");
rem.open = "b1"; rem.edit = true;
must(part(page(solar, lunar), "生日和纪念日").includes('value="19:30"'), "edit opens at the enabled time");
const off = page(solar);
must(off.includes("已停用") && !off.includes("还有 1 天") && !off.includes("rem-empty"), "paused rows are still accessible");
""")

    def test_where_each_reminder_stands(self):
        run_ui_js(self, SETUP + self.REM + """
const html = page(rm({ id: 1, title: "复查" }), rm({ id: 2, title: "续保", days: ["2026-03-11"] }),
  rm({ id: 3, title: "倒垃圾", repeat_rule: { type: "weekly", weekday: 3, hour: 20, minute: 0 }, days: ["2026-03-05", "2026-03-12"] }),
  rm({ id: 4, title: "量血压", repeat_rule: { type: "daily", hour: 8, minute: 0 }, often: true }),
  rm({ id: 5, title: "外婆 农历生日", kind: "anniversary", calendar_type: "lunar", repeat_rule: { type: "yearly", month: 2, day: 16 }, days: ["2026-04-03"] }),
  rm({ id: 6, title: "外婆 阳历生日", kind: "anniversary", repeat_rule: { type: "yearly", month: 3, day: 8 }, days: ["2026-03-08"] }));
const week = part(html, "接下来 7 天");
must(["复查", "倒垃圾", "外婆"].every(t => week.includes(t)) && !week.includes("续保") && !week.includes("量血压"), "7 days, and nothing that comes every day: " + week);
must(week.includes("3月4日 – 3月10日") && it(week, "复查").includes("<b>5</b><i>明天</i>") && it(week, "外婆").includes("<b>8</b><i>周日</i>"), "the days: " + week);
must(["量血压", "倒垃圾"].every(t => part(html, "固定重复").includes(t)), "both repeating ones are with the repeating ones");
const people = part(html, "生日和纪念日");
must(people.split('<div class="rem-it').length === 2 && people.includes("农历二月十六 · 3月8日") && people.includes("remSwitch([6,5]"), "one person, one row: " + people);
must(part(html, "7 天之外").includes("续保") && !part(html, "7 天之外").includes("外婆"), "further off");
const cell = day => html.split("<button").find(x => x.includes(`remPick('${day}')`));
must(cell("2026-03-05").includes("dot once") && cell("2026-03-05").includes("dot rep") && cell("2026-03-08").includes("dot bd") && cell("2026-03-03").includes("disabled"), "the calendar's dots");
must(!cell("2026-03-06").includes('class="dot '), "an everyday one has none");
""")

    def test_day_includes_frequent_rules_sorted_by_that_days_time(self):
        run_ui_js(self, SETUP + self.REM + """
const html = page(rm({ id: 1, title: "吃药", repeat_rule: { type: "daily" }, often: true }),
  rm({ id: 2, title: "早餐", days: ["2026-03-06"], time: "07:30" }),
  rm({ id: 3, title: "看新闻", days: ["2026-03-04", "2026-03-06"], time: "18:00",
       day_times: { "2026-03-06": "07:00" }, repeat_rule: { type: "cron", expr: "0 7,18 * * 3,5" }, often: true }));
must(html.includes('aria-current="date"'), "today is marked");
const contents = day => remOnDay(state.detail, day).map(r => r.title + r.time).join(" ");
must(contents("2026-03-04") === "看新闻18:00", "no daily dose left today");
must(contents("2026-03-05") === "吃药08:00", "no cron on Thursday");
must(contents("2026-03-06") === "看新闻07:00 早餐07:30 吃药08:00", "Friday, in time order");
must(contents("2026-03-04") === "看新闻18:00", "the next time is unchanged");
""")

    def test_return_to_chat_month_clears_day_filter_across_years(self):
        run_ui_js(self, SETUP + self.REM + """
const body = { scrollTop: 250 };
document.querySelector = s => s === "#body" ? body : null;
const d = state.detail = { chat: "ny", timezone: "America/New_York", today: "2026-12-31",
  reminders: [rm({ id: 1, title: "跨年聚餐", days: ["2026-12-31"] })] };
must(!viewReminders(d).includes("回到本月"), "hidden in the current month");
remMonth(1); remMonth(1);
remPick("2027-02-05");
const future = viewReminders(d);
must(future.includes("2027 年 2 月") && future.includes("回到本月") && future.includes("看全部"), "available in day view");
remThisMonth();
const reset = viewReminders(d);
must(rem.month === "2026-12" && !rem.sel && reset.includes("跨年聚餐"), "back to the chat month and the full list");
must(!reset.includes("回到本月") && !reset.includes("看全部"), "no stale controls");
""")

    def test_the_pages_day_is_the_chats_not_the_browsers(self):
        with open(os.path.join(server.UI, "reminders.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIsNone(re.search(r"new Date\(\)|\.get(Date|Day|Month|FullYear|Hours)\(", js))

    def test_changing_a_time_sends_what_the_rule_takes(self):
        run_ui_js(self, SETUP + self.REM + fail("""
page(rm({ id: 1, title: "a" }), rm({ id: 2, title: "b", repeat_rule: { type: "cron", expr: "30 7 * * 1-5" } }),
  rm({ id: 3, title: "c", repeat_rule: { type: "cron", expr: "0 8-20/2 * * *" } }), rm({ id: 4, title: "d", repeat_rule: { type: "yearly", month: 1, day: 2 } }));
const box = { value: "x", focus() {} };
document.querySelector = s => s === "#remWhen" ? box : null;
for (const [ids, key] of [[[1], "trigger_local"], [[2], "time"], [[3], "cron_expr"], [[4, 5], "time"]]) {
  calls.length = 0;
  await remSave(ids);
  must(calls.length === ids.length + 1 && calls.slice(0, -1).every((c, i) => c[1].action === "update" && c[1].id === ids[i] && c[1][key] === "x"), JSON.stringify(calls));
}
"""))

    def test_a_deleted_reminder_can_be_brought_back(self):
        run_ui_js(self, SETUP + self.REM + fail("""
let act;
toast = (m, o = {}) => { said.push(m); act = o.act; };
page(rm({ id: 3, title: "取蛋糕" }));
await remDelete([3]);
must(!asked.length && calls[0][1].action === "delete" && calls[0][1].id === 3 && said.at(-1) === "已删除「取蛋糕」" && act[0] === "撤销", JSON.stringify([calls, said]));
calls.length = 0;
await act[1]();
must(calls[0][1].action === "restore" && calls[0][1].id === 3 && calls[1][0] === "refresh", JSON.stringify(calls));
"""))

    def test_a_cron_rule_reads_as_words_where_it_can(self):
        run_ui_js(self, """
for (const [expr, want] of [["0 8 * * 1-5", "周一至周五 08:00"], ["30 19 * * 1,3,5", "周一、周三、周五 19:30"], ["5 7 * * *", "每天 07:05"],
    ["0 9 1,15 * *", "每月 1、15 日 09:00"], ["0 9 * * 0", "周日 09:00"], ["0 9 * * 7", "周日 09:00"], ["0 9 * * 0-6", "每天 09:00"],
    ["0 8-20/2 * * *", "cron 0 8-20/2 * * *"], ["0 9 1 * 1", "cron 0 9 1 * 1"], ["0 24 * * *", "cron 0 24 * * *"], ["@daily", "cron @daily"]])
  must(fmtRepeatRule({ type: "cron", expr }, "公历") === want, expr + ": " + fmtRepeatRule({ type: "cron", expr }, "公历"));
""")

    def test_deleting_asks_first_and_names_the_row(self):
        run_ui_js(self, SETUP + fail("""
state.detail = { chat: "c1", facts: [{ id: 1, content: "不吃香菜" }], episodes: [{ id: 2, title: "周六聚餐" }],
  watch_items: [{ id: 4, watcher: "market", item_key: "sh600000", label: "示例银行" }] };
const rows = [[delFact, 1, "不吃香菜", "/api/agent/fact"], [delEpisode, 2, "周六聚餐", "/api/agent/episode"],
              [delWatch, 4, "示例银行", "/api/agent/watch"]];
for (const [del, id, name, url] of rows) {
  answer = false;
  calls.length = asked.length = 0;
  await del(id);
  must(!calls.length, url + ": nothing happens on 取消");
  must((asked[0].title + asked[0].body).includes(name) && asked[0].danger, url + " names the row: " + JSON.stringify(asked[0]));
  answer = true;
  await del(id);
  must(calls[0][0] === url && calls[0][1].action === "delete" && calls[0][1].id === id && calls[1][0] === "refresh", url + JSON.stringify(calls));
}
api = async () => { throw new Error("库锁着"); };
await delFact(1);
must(said.at(-1) === "删除失败：库锁着", said.at(-1));
"""))

    def test_memory_list_groups_by_subject_and_keeps_archives_separate(self):
        run_ui_js(self, SETUP + """
const d = {chat:"c", is_group:true, cursor:{last_msg_id:1}, facts:[
  {id:1,subject:"<妈妈>", category:"member", content:"周三跳舞", status:"active"},
  {id:2,subject:"<妈妈>", category:"preference", content:"少糖", status:"active"},
  {id:3,subject:"", category:"fact", content:"去看日出", status:"archived"}]};
const html = viewFacts(d);
must(html.includes("card mem-people") && html.split('class="mem-person"').length === 2
  && html.includes("2 条记忆") && html.includes("&lt;妈妈&gt;"), html);
must(!html.includes("去看日出") && !html.includes("<妈妈>"), "archive hidden and name escaped");
factPage.q = "少糖";
must(!factList(d).includes("周三跳舞") && factList(d).includes("少糖"), "search within subjects");
factPage.q = ""; factPage.archive = true;
must(factList(d).includes("全群") && factList(d).includes("去看日出"), "unnamed shared memory");
must(viewFacts({...d,chat:"other",facts:[]}).includes("还没有核心记忆"), "clear filters on chat change");
""")

    def test_memory_initials_only_for_people(self):
        run_ui_js(self, SETUP + """
const d = {chat:"c", is_group:true, members:[{name:"周宁"}], profile:{places:"• 外婆家 ＝ 桂花路 8 号"},
  facts:[["周六聚餐","ongoing"],["外婆家","fact"],["读书清单","fact"],["周宁","ongoing"],
    ["妈妈","member"],["妈妈","ongoing"],["称呼:小雨","preference"],["小雨","ongoing"],["","fact"]]
    .map(([subject,category],id)=>({id,subject,category,content:"内容",status:"active"}))};
const html = viewFacts(d);
const face = (list,name) => list.split('data-person="'+name+'"')[1].split('</span>')[0];
for (const [name,kind] of [["周六聚餐","plan"],["外婆家","place"],["读书清单","topic"],["全群","shared"]])
  must(face(html,name).includes(SUBJECT_ICONS[kind]), name);
factPage.category = "ongoing";
const filtered = factList(d);
for (const name of ["周宁","妈妈","小雨"])
  must(face(filtered,name).endsWith(">"+name[0]), name);
must(factGroups({is_group:false, name:"小禾", facts:[]}).kind("小禾") === "person", "direct chat");
""")

    def test_a_persons_topics_are_grouped_under_them(self):
        run_ui_js(self, SETUP + """
const d = {chat:"c", is_group:true, members:[{name:"周宁"},{name:"Lee"},{name:"小雨"}], bot_names:["助手"], profile:{places:"小雨家 = 桂花路 8 号"},
  facts:[["周宁","member"],["周宁公司的系统","fact"],["周宁 的 体检","ongoing"],["称呼:周宁","preference"],["奶奶的作息","member"],["奶奶腌菜","fact"],
    ["助手的名字","fact"],["周宁和小雨的旅行","ongoing"],["Leeds的天气","fact"],["小雨家","fact"],["小雨点","fact"],["小雨妈妈","member"],["周六聚餐","ongoing"],["","fact"]]
    .map(([subject,category],id)=>({id,subject,category,content:"内容"+id,status:"active"}))};
const g = factGroups(d), at = d.facts.map(f => { const o = g.of(f); return [f.subject, g.kind(o.name), o.name, o.topic].join("|"); });
const want = ["周宁|person|周宁|","周宁公司的系统|person|周宁|公司的系统","周宁 的 体检|person|周宁|体检","称呼:周宁|person|周宁|",
  "奶奶的作息|person|奶奶|作息","奶奶腌菜|person|奶奶|腌菜","助手的名字|bot|助手|名字","周宁和小雨的旅行|plan|周宁和小雨的旅行|",
  "Leeds的天气|topic|Leeds的天气|","小雨家|place|小雨家|","小雨点|topic|小雨点|","小雨妈妈|person|小雨妈妈|","周六聚餐|plan|周六聚餐|","|shared|全群|"];
must(JSON.stringify(at) === JSON.stringify(want), JSON.stringify(at));

const html = viewFacts(d), people = html.indexOf("<h3>成员</h3>"), rest = html.indexOf("<h3>计划与主题</h3>");
must(people > 0 && people < html.indexOf('data-person="奶奶"') && html.indexOf('data-person="奶奶"') < rest
  && rest < html.indexOf('data-person="周六聚餐"') && rest < html.indexOf('data-person="全群"'), "people first, in their own section");
must(html.includes("<b>公司的系统</b>内容1") && html.includes('<optgroup label="成员">'), "the topic is on the row");
const card = name => html.split('data-person="'+name+'"')[1].split("</section>")[0];
must(card("周宁").includes("4 条记忆") && card("周宁").includes("foldFacts"), "several fold");
must(!card("小雨家").includes("条记忆") && !card("小雨家").includes("foldFacts"), "a single one does not");
factPage.folded.add("小雨家");
must(factList(d).includes("内容9"), "nor stays hidden when the others are gone");
let subject;
state.detail = d; factFields = (_, f) => { subject = f.subject; return ""; };
await newFact(1).catch(() => {});  // no dialog here
must(subject === "周宁", "+ adds to the person, not the topic");
""")

    def test_member_subjects_do_not_create_spurious_people(self):
        run_ui_js(self, SETUP + """
const d = {chat:"c", is_group:true, members:["小雨","爸爸","可爱的猫"].map(name => ({name})),
  facts:[["小雨周日去外婆家","member"],["小雨和爸爸的旅行","member"],["小雨跟爸爸的旅行","member"],
    ["可爱的猫","member"],["可爱的猫的体检","member"],["可爱的狗","fact"],["小雨妈妈","member"],
    ["小雨妈妈的生日","member"],["小雨和爸爸的旅行计划","ongoing"],["可爱的猫和爸爸的旅行","member"],
    ["小雨妈的生日","member"]]
    .map(([subject,category],id)=>({id,subject,category,content:"内容"+id,status:"active"}))};
for (const facts of [d.facts, [...d.facts].reverse()]) {
  const g = factGroups({...d,facts});
  const actual = d.facts.map(f => {
    const {name,topic} = g.of(f);
    return [g.kind(name),name,topic];
  });
  const expected = [["person","小雨","周日去外婆家"],["topic","小雨和爸爸的旅行",""],["topic","小雨跟爸爸的旅行",""],
    ["person","可爱的猫",""],["person","可爱的猫","体检"],["topic","可爱的狗",""],["person","小雨妈妈",""],
    ["person","小雨妈妈","生日"],["plan","小雨和爸爸的旅行计划",""],["topic","可爱的猫和爸爸的旅行",""],
    ["person","小雨妈","生日"]];
  must(JSON.stringify(actual) === JSON.stringify(expected), JSON.stringify(actual));
}
const kin = factGroups({is_group:true, members:[{name:"小雨"}], facts:["小雨舅舅","小雨表姐的生日","王和平的饮食","小林和阿南","小雨工作、学校近况"]
  .map((subject,id)=>({id,subject,category:"member"}))});
must(["小雨舅舅","小雨表姐","王和平"].every(name => kin.kind(name) === "person") && kin.kind("小林和阿南") === "topic"
  && kin.of({subject:"小雨工作、学校近况"}).name === "小雨", "relatives, a name with 和 in it, several people");
resetFacts(d.chat);
factPage.person = "小雨";
const list = factList(d);
must(list.includes("<b>周日去外婆家</b>内容0") && !list.includes("旅行") && !list.includes("小雨妈妈"), list);
""")

    def test_member_list_folding_filtering_and_dates(self):
        run_ui_js(self, SETUP + """
const d = state.detail = {chat:"c", today:"2026-12-10", is_group:true, facts:[
  {id:1, subject:"爸爸", category:"member", content:"周三跳舞", updated_at:1, status:"active"},
  {id:2, subject:"小雨", category:"ongoing", content:"周末聚餐", updated_at:2, status:"active",
    valid_until_local:"2026-12-12 23:00"},
  {id:3, subject:"称呼：小雨", category:"preference", content:"雨姐", updated_at:3, status:"active",
    updated_local:"2026-12-09 20:00"}]};
const html = viewFacts(d), box = {};
must(html.split('class="mem-face"').length === 3 && html.includes("2 条记忆"), "one avatar per member");
must(html.indexOf("雨姐") < html.indexOf("周末聚餐") && html.indexOf("周末聚餐") < html.indexOf("周三跳舞"), "latest first");
must(html.includes("昨天更新") && html.includes("12月12日到期"), "relative to chat day");
must(factSubject(d.facts[2]) === "小雨" && d.facts[2].subject === "称呼：小雨", "preserve original subject");
document.querySelector = s => s === "#factList" ? box : null;
foldFacts("小雨");
must(!factList(d).includes("雨姐") && factList(d).includes("周三跳舞"), "collapse a single member");
filterFacts("person", "小雨");
must(box.innerHTML.includes("雨姐") && !box.innerHTML.includes("周三跳舞"), "filter reveals folded matches");
filterFacts("category", "ongoing");
must(box.innerHTML.includes("周末聚餐") && !box.innerHTML.includes("雨姐"), "combine person and category");
must(viewFacts({...d, chat:"other", is_group:false, facts:[{...d.facts[0],subject:""}]}).includes("本会话"), "reset on chat change");
""")

    def test_journal_fetches_partial_days_and_ignores_late_answers(self):
        run_ui_js(self, SETUP + fail("""
const d = state.detail = {chat:"c",today:"2026-12-01",episode_days:{"2026-11-30":2},
  episodes:[{id:1,day:"2026-11-30",title:"晚餐",summary:"周六"}]};
state.sel = d.chat; state.tab = "episodes";
const body = {};
document.querySelector = k => k === "#body" ? body : null;
viewEpisodes(d); journalMonth(-1);
const cal = viewEpisodes(d);
must(cal.includes("回到本月") && cal.includes("11月30日，有日志的日期"), cal);
let finish;
api = url => new Promise(resolve => { calls.push(url); finish = resolve; });
const wait = journalPick("2026-11-30");
must(calls[0].includes("day=2026-11-30"), "the rest of that day was requested");
journalThisMonth();
finish({episodes:[{id:2},d.episodes[0]]}); await wait;
must(!journal.sel && !journal.rows && journal.month === "2026-12", "a late answer cannot reopen a day");
api = async () => ({episodes:[{...d.episodes[0],id:2,title:"早餐"},d.episodes[0]]});
await journalPick("2026-11-30");
must(journalFeed(d).includes("早餐") && findEpisode(2).title === "早餐", "older episodes open too");
"""))

    def test_journal_stays_put_when_the_same_chat_loads_again(self):
        run_ui_js(self, SETUP + fail("""
const row = (id, day) => ({id, day, title:"t" + id, summary:"s"});
const load = (chat, episodes) => ({chat, today:"2026-12-10", timezone:"Asia/Shanghai", facts:[], episodes});
const body = {}, d = state.detail = load("c", [row(1,"2026-11-30"), row(2,"2026-11-30")]);
state.sel = "c"; state.tab = "episodes";
document.querySelector = k => k === "#body" ? body : null;
viewEpisodes(d); journalMonth(-1); await journalPick("2026-11-30");
journal.source = "auto"; journal.draft = {q:"没搜的词", spk:"", days:""};
must(viewEpisodes(d).includes('value="没搜的词"'), "words not searched yet survive a redraw");
viewEpisodes(state.detail = load("c", [row(2,"2026-11-30")]));
must(journal.sel === "2026-11-30" && journal.month === "2026-11" && journal.source === "auto", "same place");
must(journal.rows.length === 1 && journal.counts["2026-11-30"] === 1, "without the deleted row");
viewEpisodes(state.detail = load("other", []));
must(!journal.sel && !journal.source && !journal.draft && journal.month === "2026-12", "another chat starts afresh");
state.searchRes = {q:"医院，复查", episodes:[], messages:[]};
must(logTerms().join() === "医院,复查", "terms split as the server does: " + logTerms());
"""))

    def test_cancelling_a_journal_delete_goes_back_to_the_summary(self):
        run_ui_js(self, SETUP + fail("""
state.detail = {chat:"c", timezone:"Asia/Shanghai", facts:[], episodes:[
  {id:1, day:"2026-12-01", title:"晚餐", summary:"周六", source_type:"auto", period_start:1, period_end:2}]};
loadEpisodeText = () => {};  // no dialog on this page to fill
answer = false;
await dropEpisode(1);
must(asked.map(o => o.title).join() === "删除「晚餐」？,日志详情", asked.map(o => o.title).join());
asked.length = 0; answer = true;
await dropEpisode(1);
must(asked.length === 1 && calls.some(c => c[1]?.action === "delete"), "deleted: nothing opens again");
"""))

    def test_a_memory_cannot_be_saved_already_expired(self):
        run_ui_js(self, SETUP + fail("""
state.detail = {chat:"c", today:"2026-12-10", facts:[]};
const box = {"#fContent":{value:"x"}, "#dlgInput":{value:"x"}, "#fExp":{value:"2026-12-09"}, "#fCat":{value:"fact"}, "#fSubj":{value:""}};
document.querySelector = k => box[k] || null;
refresh = async () => {};
api = async (url, b) => { calls.push(b); return {ok:true}; };
await addFact("c");
must(!calls.length, "a new memory with a past date");
const old = {id:1, valid_until_local:"2026-12-09 23:00"};
await addFact("c", old, true);
must(!calls.length, "restoring with the date that passed");
await addFact("c", old);
must(calls.length === 1 && !("valid_until" in calls[0]), "editing the text of an archived one leaves its date");
box["#fExp"].value = "2026-12-10"; await addFact("c", old, true);
must(calls[1].valid_until === "2026-12-10" && calls[1].status === "active", JSON.stringify(calls[1]));
"""))

    def test_a_search_keeps_what_was_asked_in_its_boxes(self):
        run_ui_js(self, SETUP + fail("""
const boxes = { "#sQ": { value: "蛋糕 <b>", focus() { said.push("focus"); } }, "#sSpk": { value: "小雨" }, "#sDays": { value: "7" } };
document.querySelector = s => boxes[s] ?? null;
state.detail = { chat: "c1", episodes: [] };
api = async url => { calls.push(url); return { episodes: [{ day: "2026-01-02", title: "取蛋糕", summary: "周五" }], messages: [] }; };
await runSearch();
const html = viewEpisodes(state.detail);
must(html.includes('value="蛋糕 &lt;b&gt;"') && html.includes('value="小雨"') && html.includes('value="7"'), html);
must(html.includes("取蛋糕") && said.at(-1) === "focus", "the results, and the box ready for the next word");
state.searchRes = null;
must(viewEpisodes(state.detail).includes('id="sQ" class="grow" value=""'), "nothing asked: empty");
"""))

    def test_a_form_says_what_is_missing_instead_of_guessing_it(self):
        run_ui_js(self, SETUP + fail("""
const box = value => ({ value, checked: false, focus() { said.push("focus"); } });
const form = { "#rTitle": box(""), "#rWho": box(""), "#rDate": box(""), "#rMonth": box("2"), "#rDay": box("16"), "#rLunar": box(""), "#rLeap": box(""),
  "#rTime": box("08:00"), "#rAdv": box("1,0"), "#rCron": box(""), "#rQuiet": box(""), "#rLook": box(""), "#fContent": box(" "), "#mSym": box(""), "#nKey": box("") };
let rep = "birthday";
document.querySelector = s => s.startsWith("input[name=") ? { value: rep } : form[s] ?? null;
state.detail = { chat: "c1" };
const stopped = async (fn, word) => {
  must(!(await fn()), word + ": a form stays open");
  must(!calls.length && said.at(-2).includes(word) && said.at(-1) === "focus", word + ": " + JSON.stringify([said, calls]));
};
await stopped(addReminder, "事项");
form["#rTitle"].value = "外婆生日";
await stopped(addReminder, "日期");  // it used to become 1 月 1 日
rep = "cron";
await stopped(addReminder, "cron");
for (const [fn, word] of [[addFact, "记住"], [saveMarket, "代码"], [addNews, "关键词"]]) await stopped(fn, word);
const sent = async () => { calls.length = 0; must(await addReminder(), "saved"); return calls[0][1]; };
rep = "daily";
must((await sent()).repeat_type === "daily", "a daily one needs no date");
form["#rDate"].value = "2026-03-05";
rep = "weekly";
must((await sent()).weekday === 3, "a date gives the weekday, 0 = 周一: " + JSON.stringify(calls[0]));
rep = "none";
must((await sent()).trigger_local === "2026-03-05 08:00", JSON.stringify(calls[0]));
rep = "birthday";
form["#rLunar"].checked = true;
const x = await sent();
must(x.kind === "anniversary" && x.repeat_type === "yearly" && x.calendar_type === "lunar" && x.month === 2 && x.day === 16, JSON.stringify(x));
"""))

    def test_a_watched_stock_is_changed_in_the_form_it_was_added_with(self):
        run_ui_js(self, SETUP + fail("""
const form = Object.fromEntries(["#mSym", "#mLbl", "#mPct", "#mAbove", "#mBelow", "#mSave", "#mCancel"].map(k => [k, { value: "", focus() {} }]));
document.querySelector = s => form[s] ?? null;
const x = { id: 7, watcher: "market", item_key: "usAAPL", label: "苹果", params: { change_pct: 3 }, enabled: false };
state.detail = { chat: "c1", watch_items: [x], plugins: {} };
const page = renderPluginBody(state.detail, "market", { snapshot: null, params: {} });
must(row(page, "usAAPL").includes("editMarket(7)") && row(page, "usAAPL").includes("delWatch(7)"), "a row can be changed and removed");
editMarket(7);
must(form["#mSym"].value === "usAAPL" && form["#mSym"].readOnly && form["#mPct"].value === 3 && form["#mSave"].textContent === "保存", "filled");
form["#mAbove"].value = "700";
await saveMarket();
const { item_key, label, params, enabled } = calls[0][1];
must(item_key === "usAAPL" && label === "苹果" && params.change_pct === 3 && params.target_above === 700, JSON.stringify(calls));
must(enabled === false && said.at(-1) === "已保存", "a switched-off one stays off");
form["#mSym"].readOnly = false;
await saveMarket();
must(calls.filter(c => c[1])[1][1].enabled === true, "a new one is on");
"""))

    def test_enter_in_a_form_presses_its_button_but_not_while_an_ime_is_open(self):
        run_ui_js(self, SETUP + """
let pressed = 0;
const card = { querySelector: s => s === ".form > .ios-btn.pri" ? { click() { pressed++; } } : null };
const key = more => ({ key: "Enter", preventDefault() {}, ...more,
  target: { matches: s => s === ".form input:not([type=checkbox])", closest: () => card } });
onConfigKeydown(key({ isComposing: true }));
onConfigKeydown(key({ repeat: true }));
must(pressed === 0, "picking a pinyin candidate, or a key held down, adds nothing");
onConfigKeydown(key({}));
must(pressed === 1, "Enter is the form's button");
""")

    def test_an_extraction_says_what_it_did_in_words(self):
        run_ui_js(self, SETUP + """
must(extractText({ episode: true, facts_added: 2, facts_updated: 0, facts_archived: 1, reminders_added: 0 })
     === "整理完成：记下一段经历、新增记忆 2 条、归档记忆 1 条", "counts in words");
must(extractText({ episode: false, facts_added: 0 }) === "整理完成，没有值得记的新内容", "nothing new");
must(extractText({ skipped: "busy" }).includes("正在整理") && extractText({ skipped: "odd" }).includes("odd"), "why not");
""")


class TestAddingPlugins(unittest.TestCase):
    PLUGINS = """
const plug = (id, name) => ({ id, name, description: name, reply_tool: true, param_meta: {}, secrets_ready: true });
const all = [plug("a", "甲插件"), plug("b", "乙插件"), plug("c", "丙插件")];
const on = ids => ({ chat: "c1", name: "家", proactive_enabled: true, available_plugins: all, profile: {},
  plugins: Object.fromEntries(ids.map(id => [id, { ...all.find(p => p.id === id), raw_enabled: true, params: {} }])) });
const dotted = () => Object.keys(state.detail.plugins).filter(id =>
  plugNavHtml(state.detail, plugSel(state.detail)).split("<button").find(x => x.includes(`data-plug="${id}"`)).includes("dot new"));
Object.assign(state, { view: "chat", tab: "plugins", sel: "c1", shown: "c1", config: { sources: [] }, detail: on([]) });
api = async (url, body) => {
  if (url.startsWith("/api/agent/chat?c=")) return state.detail;
  if (!body?.plugin) return { chats: [], sources: [] };
  const have = Object.keys(state.detail.plugins);
  return { config: state.config, bot_running: true, applied_live: true,
           detail: on(body.action === "add" ? [...have, body.plugin] : have.filter(id => id !== body.plugin)) };
};
"""

    def test_the_page_stays_and_the_list_marks_the_new_ones(self):
        run_ui_js(self, SETUP + self.PLUGINS + fail("""
await addChatPlugin("a", {});
must(plugSel(state.detail) === PLUG_ADD, "even the first one added does not open its page: " + plugSel(state.detail));
await addChatPlugin("b", {});
must(plugSel(state.detail) === PLUG_ADD && dotted().join() === "a,b", "both are marked: " + dotted());
const item = plugNavHtml(state.detail, PLUG_ADD).split("<button").find(x => x.includes('data-plug="a"'));
must(/dot new"[^>]*><\\/span><span class="truncate">甲插件</.test(item), "the dot is right before the name: " + item);
must(!viewPluginCatalog(state.detail).includes("addChatPlugin('a'"), "and they have left the catalog");
await plugNavClick("a");
must(plugSel(state.detail) === "a" && dotted().join() === "b", "opening one clears its dot only: " + dotted());
await setTab("facts");
await setTab("plugins");
must(!dotted().length, "gone after another tab");
"""))

    def test_how_one_stands_is_said_in_words_and_the_only_dot_is_a_new_one(self):
        run_ui_js(self, SETUP + self.PLUGINS + fail("""
state.detail.plugins = {
  a: { name: "甲地图", raw_enabled: true, secrets_ready: false, reply_tool: true }, b: { name: "乙天气", raw_enabled: true, secrets_ready: false },
  c: { name: "丙插件", raw_enabled: false, secrets_ready: false }, d: { name: "丁插件", raw_enabled: true } };
const item = id => plugNavHtml(state.detail, PLUG_ADD).split("<button").find(x => x.includes(`data-plug="${id}"`));
const note = id => (item(id).match(/class="sb-n[^>]*>([^<]*)/) || [])[1] || "";
must([..."abcd"].map(note).join() === "缺 Key,缺凭据,已暂停,", "said at the right: " + [..."abcd"].map(note));
must(![..."abcd"].some(id => item(id).includes('class="dot')), "no dot for how it stands");
plugNew.add("a");
must(item("a").split('class="dot').length === 2 && item("a").includes("dot new") && note("a") === "缺 Key", "new and without its key");
must(!item("d").includes("class=\\"dot") && !note("d"), "nothing at all while it simply works");
"""))

    def test_the_marks_go_with_another_chat_and_with_the_settings(self):
        run_ui_js(self, SETUP + self.PLUGINS + fail("""
loadConfig = async () => {};
renderSystemHeader = renderSystemTab = () => {};
await addChatPlugin("a", {});
await selectSystem("overview");
must(!plugNew.size, "系统设定 opened");
Object.assign(state, { view: "chat", tab: "plugins", sel: "c1", shown: "c1", detail: on([]) });
await addChatPlugin("b", {});
renderChatTab = () => {};
await selectChat("c2");
must(!plugNew.size, "another chat opened");
"""))

    def test_a_late_answer_marks_nothing_once_the_page_was_left(self):
        run_ui_js(self, SETUP + self.PLUGINS + fail("""
const reply = api;
let release;
const held = new Promise(res => { release = res; });
api = async (url, body) => { if (body?.plugin) await held; return reply(url, body); };
const adding = addChatPlugin("a", {});
state.tab = "facts";
release();
await adding;
must(!plugNew.size, "nobody was looking at the list any more");
"""))

    def test_removing_one_goes_to_where_it_can_be_added_again(self):
        run_ui_js(self, SETUP + self.PLUGINS + fail("""
state.detail = on(["a", "b"]);
state.plugSel = { chat: "c1", id: "b" };
await removeChatPlugin("b", {});
must(asked[0].title.includes("乙插件") && plugSel(state.detail) === PLUG_ADD, "not some other plugin's page: " + plugSel(state.detail));
must(viewPluginCatalog(state.detail).includes("addChatPlugin('b'"), "it is in the catalog again");
"""))


if __name__ == "__main__":
    unittest.main()
