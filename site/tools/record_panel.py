"""Build the demo's copy of the real /agent panel: site/panel/{index.html,static/,fixture.js}.

  uv run python site/tools/record_panel.py

The page is panel/ui itself, only its absolute paths made relative. The data is what the real panel code answers for
an invented family: the tracked files are copied to a temporary folder, invented chats are written into a fresh
bot.db there, and every API function the page calls is asked once. Nothing is read from data/, secrets/ or
config.local.toml, nothing listens on a port and no model is called. mock.js answers the page in the browser.
"""
import datetime
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "site" / "panel"
os.environ["TZ"] = "Asia/Shanghai"
time.tzset()
NOW = datetime.datetime(2026, 12, 10, 9, 33, 40).timestamp()  # the demo's clock starts here

HOME, HIKE, BOOK, VEG, OLD, XIAOHE = ("12345678@chatroom", "23456789@chatroom", "34567890@chatroom",
                                      "45678901@chatroom", "56789012@chatroom", "wxid_demo_xiaohe")
NAMES = {HOME: "家庭群", HIKE: "周末徒步小队", BOOK: "读书会", VEG: "阳台种菜小组", OLD: "老同学", XIAOHE: "小禾"}
CONFIG = f'''
chats = ["{XIAOHE}"]
mention = ["{HOME}", "{HIKE}", "{BOOK}"]
listen = ["{VEG}", "{OLD}"]

[group]
names = ["助手"]

[chat_profiles."{HOME}"]
memory = true
proactive = true
members = "妈妈、爸爸是长辈；小雨是女儿，平时最常用语音。"
places = "家 = 示例市东湖区梅园路 20 号\\n外婆家 = 示例市西岭县桂花路 8 号"
location = {{ name = "示例市", lat = 30.0, lon = 120.0 }}
plugins = {{ amap = true, weather = true, svg = true, fortune = {{ enabled = true, daily_limit = 2 }} }}
red_packet = {{ enabled = true, reply_after = "llm" }}

[chat_profiles."{HIKE}"]
memory = true
proactive = true
location = {{ name = "西岭", lat = 30.1, lon = 119.8 }}
plugins = {{ weather = true, amap = true, svg = true, deep_analysis = true }}

[chat_profiles."{BOOK}"]
memory = true
proactive = true
plugins = {{ deep_analysis = true, fortune = true, skill-writing-help = true }}

[chat_profiles."{XIAOHE}"]
memory = true
proactive = true
plugins = {{ fortune = true, market = true, news = true }}
'''
KEYS = ["deepseek_api_key", "openai_api_key", "ark_api_key", "amap_key", "qweather_host", "qweather_api_key", "agent_wechat_token"]


def at(day: int, hhmm: str, sec: int = 0) -> float:
    h, m = map(int, hhmm.split(":"))
    return datetime.datetime(2026, 12, day, h, m, sec).timestamp()


def step(name, t, secs, **kw):
    return {"name": name, "start": round(t, 1), "end": round(t + secs, 1), "state": "ok", **kw}


def done(*steps):
    return {"state": "done", "at": steps[-1]["end"], "steps": list(steps)}


def seed(root: Path, prompts):
    """The invented chats, in bot.db as the bot writes them."""
    from wxbot.core.store import CONFIG_APPLIED_KEY, SENDER_STATUS_KEY, Store
    from wxbot.features.fortune import profiles
    data = root / "data"
    media = data / "media"
    media.mkdir(parents=True, exist_ok=True)
    for f in (OUT / "media").iterdir():
        shutil.copy(f, media / f.name)
    st = Store(str(data / "bot.db"))
    show = json.loads((OUT / "showcase.js").read_text("utf-8").removeprefix("window.SHOW=").rstrip(";\n"))
    sticker = lambda f: hashlib.md5(f.encode()).hexdigest()  # noqa: E731
    msgs, lid = [], 100  # msgs: (event, its history row, how it was heard, the judge's verdict)
    th = {"answerable": .4, "life_chat": .65, "can_comment": .5, "opening": .8}
    base = dict(needs_response=.05, answerable=.04, share_to_group=.06, can_comment=.05, unanswered=.96, hot_topic=.02,
                opening=.1, life_chat=.4)

    def say(chat, t, who, text="", kind="text", judge=None, brief=None, progress=None, row=None, **kw):
        nonlocal lid
        lid += 1
        mid = heard = decision = None
        group = chat.endswith("@chatroom")
        m = {"chat": chat, "chat_name": NAMES[chat], "is_group": group, "time": t, "type": kind, "sender": f"wxid_{who}",
             "sender_name": who, "is_self": False, "text": text, "mentions_me": "@助手" in text, "local_id": lid,
             "reply": {XIAOHE: "always", VEG: "listen", OLD: "listen"}.get(chat, "mention"), **kw}
        if kind == "voice":
            key = f"demo_{lid}.wav"
            m.update(text="", voice_path=str(media / key), voice_ms=int(1000 * max(2, round(len(text) / 4.2))))
            secs = round(.5 + len(text) / 60, 2)
            heard = {"key": key, "provider": "openai", "text": text, "error": None,
                     "latency": secs, "steps": [{"name": "语音转写", "state": "ok", "seconds": secs, "note": ""}]}
        if brief or row:
            mid = st.add(chat, "user", f"[{who}] {m.get('title') or kind}" if brief else text, at=t, local_id=lid,
                         progress=progress, **(row or {}))
        if brief:
            st.add_brief(mid, brief)
        if judge:
            to, k, facts, skipped = judge
            facts = {**base, **facts}
            limits = {f: max(th.get(f, .75), .94 if kind == "voice" else 0) for f in facts}
            reply, rule = prompts.policy(to, k, facts, limits)
            need = prompts.WAYS[rule]["facts"] if rule else []
            weak = min(need, key=lambda f: facts[f] - limits[f], default=None)
            decision = {"at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t + 21)), "ids": [lid],
                        "skipped": skipped if reply else "judge: no", "verdict": {
                            "api": "decisions", "to": to, "kind": k, "reply": reply, "rule": rule, "reason": "",
                            "facts": facts, "need": need, "p": facts[weak] if weak else None,
                            "th": limits[weak] if weak else None, "voice": kind == "voice",
                            "conf": {"to": .99, "kind": .98}}}
        msgs.append((m, mid, heard, decision))

    def reply(chat, t, text, *steps, **meta):
        st.add(chat, "assistant", text, at=t, client_msg_id=f"demo{t}", **({"progress": done(*steps)} if steps else {}), **meta)

    def picture(chat, t, name, title, *steps, **meta):
        st.add(chat, "assistant", f"[图片] {title}", str(media / name), at=t, type="image", client_msg_id=f"demo{t}", **({"progress": done(*steps)} if steps else {}), **meta)

    def write(t, secs):
        return step("写回复", t, secs, kind="model", note=f"共 2 轮模型调用，{secs + .8:.1f}s")

    # 家庭群
    say(HOME, at(8, "19:12"), "爸爸", "阳台的番茄红了三个", "text", ("group", "share", dict(share_to_group=.93, can_comment=.78, life_chat=.91, opening=.5), None))
    say(HOME, at(8, "19:12", 20), "爸爸", "[图片]", "image", image_path=str(media / "tomato.jpg"))
    reply(HOME, at(8, "19:13", 5), "三个都红透了，留一个在枝上的话，过两天会更甜。", auto="share")
    say(HOME, at(9, "09:15"), "小雨", "@助手 周六去外婆家，帮忙看下老黄历")
    reply(HOME, at(9, "09:15", 9), "黄历查好了，解读都在图里。", step("查老黄历 2026-12-12", at(9, "09:15", 3), .1, tag="赛博算命", kind="skill", note="2026-12-12 丙午年冬月初四"),
          step("写解读并出图", at(9, "09:15", 4), 1.6, tag="赛博算命", kind="skill", note="已出图"), write(at(9, "09:15", 6), .9))
    picture(HOME, at(9, "09:15", 10), show["almanac"][0]["image"], show["almanac"][0]["title"])
    say(HOME, at(9, "11:40"), "爸爸", "", "app", app_type=2001, title="周末愉快", red_packet={"wishing": "周末愉快"}, row={"red_packet": {"state": "claimed", "yuan": "3.66"}},
        progress=done(step("等待拆红包", at(9, "11:40", 1), 2.4, note="延迟 2.4s"), step("拆红包", at(9, "11:40", 3), .4, note="抢到 ¥3.66")))
    reply(HOME, at(9, "11:40", 8), "谢谢爸爸，周末愉快！")
    say(HOME, at(9, "12:30"), "妈妈", "", "app", app_type=5, url="https://mp.weixin.qq.com/s/example", title="冬天泡脚，水温多少度合适？",
        description="很多人一上来就把水烧得很烫", source_name="生活小常识",
        brief="文章说水温 38–42℃、泡 15 分钟左右就够；糖尿病人和静脉曲张的人要先问医生，饭后一小时内别泡。",
        progress=done(step("读取链接", at(9, "12:30", 1), .7), step("写简介", at(9, "12:30", 2), 1.4)))
    say(HOME, at(9, "12:31"), "妈妈", "@助手 这个说得对不对？", mentions_me=True)
    reply(HOME, at(9, "12:31", 6), "大体靠谱。38–42℃、一刻钟左右没问题，爸要是有静脉曲张就别泡太烫。", step("读取链接 mp.weixin.qq.com", at(9, "12:31", 2), .5), write(at(9, "12:31", 3), 1.6))
    reply(HOME, at(9, "18:02"), "周六下午可能有小雨，去外婆家记得带伞。", proactive="weather")
    say(HOME, at(9, "20:05"), "小雨", "周五提醒我去取蛋糕", "voice", ("group", "other", {}, None))
    say(HOME, at(9, "20:05", 30), "小雨", "助手，周五下午四点提醒我取蛋糕", "voice")
    reply(HOME, at(9, "20:05", 36), "好，周五下午四点提醒你取蛋糕。")
    say(HOME, at(10, "09:32"), "妈妈", "周六去外婆家吃饭，你们几点到？", "text",
        ("group", "question", dict(answerable=.02, unanswered=.98, share_to_group=.08, can_comment=.03, hot_topic=.01, opening=.06, life_chat=.96, needs_response=.04), None))
    say(HOME, at(10, "09:33"), "小雨", "助手，从南站打车到外婆家要多久？", "voice")
    reply(HOME, at(10, "09:33", 8), "从南站打车到外婆家大约 25 分钟，车费约 32 元。",
          step("驾车路线", at(10, "09:33", 3), .6, tag="高德", kind="map", note="南站 → 外婆家\n14.2 公里 · 约 25 分钟"), write(at(10, "09:33", 4), 1.2))
    # 周末徒步小队
    say(HIKE, at(6, "07:05"), "阿南", "[视频]", "video", ("group", "share", dict(share_to_group=.94, can_comment=.83, life_chat=.92, opening=.7), None), video={"duration": 5, "md5": "demo"},
        brief="清晨山顶的云海，太阳刚升到云层上方，云慢慢往两边流，远处露出几座深色山头，没有人声。", row={"video_path": str(media / "clouds.mp4")},
        progress=done(step("下载视频", at(6, "07:05", 1), .8), step("视频理解", at(6, "07:05", 2), 3.1, note="doubao-seed-2-1-lite，内嵌上传 56 KB")))
    reply(HIKE, at(6, "07:05", 40), "云往两边散开那几秒太值了，这个点能到山顶，几点出发的？", auto="share")
    say(HIKE, at(8, "20:10"), "老周", "@助手 深度调研一下冬天走低山要注意什么")
    reply(HIKE, at(8, "20:10", 7), "收到，我查查资料，整理成研报长图发你，稍等一两分钟。", step("启动深度分析 冬天走低山要注意什么", at(8, "20:10", 3), .1, tag="深度分析", kind="skill", note="已派发（OpenAI · gpt-6.2-sol）"), write(at(8, "20:10", 4), 1.1))
    rep = show["report_hike"]
    picture(HIKE, at(8, "20:11", 44), rep["images"][0], f"【深度分析】{rep['title']}", step("高思考研读与撰写", at(8, "20:10", 8), 88, note=f"gpt-6.2-sol · 88.0s · {rep['chars']} 字 · 联网检索 6 次"),
            step("渲染研报长图", at(8, "20:11", 36), 1.9, note=rep["sizes"]), deep_analysis=True)
    say(HIKE, at(9, "21:10"), "老周", "这周六走哪条线？", "text", ("group", "question", dict(answerable=.06, opening=.7, life_chat=.82), None))
    say(HIKE, at(9, "21:12"), "小禾", "东边台阶太多了，阿南膝盖受不了", "text", ("member", "chat", dict(life_chat=.6), None))
    say(HIKE, at(9, "21:20"), "老周", "山顶日出是几点？", "text", ("group", "question", dict(answerable=.93, unanswered=.97, life_chat=.5), None))
    reply(HIKE, at(9, "21:20", 27), "周六日出大约 6:52，想在山顶等的话，6:30 前到比较稳。", step("搜索 12月12日 日出时间", at(9, "21:20", 23), 0, tag="联网", kind="web", note="12月12日 日出时间"), write(at(9, "21:20", 24), 1.7), auto="question")
    say(HIKE, at(10, "09:06"), "阿南", "那就走西边那条吧", "text", ("none", "other", {}, None))
    # 读书会
    say(BOOK, at(8, "21:02"), "小林", "", "app", app_type=5, url="https://mp.weixin.qq.com/s/example", title="一个读书会的十二周", description="14 个人，620 页，最后 11 个人读完", source_name="慢读笔记",
        brief="作者记录自己组织的读书会：14 人用十二周读完一本 620 页的小说，掉队集中在头两周，改成每周 50 页后基本稳定，最后 11 人读完。",
        progress=done(step("读取链接", at(8, "21:02", 1), .6), step("写简介", at(8, "21:02", 2), 1.5)))
    say(BOOK, at(9, "20:40"), "大宇", "三万字大概要读多久？", "text", ("group", "question", dict(answerable=.9, unanswered=.95), None))
    reply(BOOK, at(9, "20:40", 25), "按每分钟 400 字算，三万字大约 75 分钟。", auto="question")
    say(BOOK, at(10, "07:46"), "小林", "这周读到第三章", "text", ("group", "chat", dict(life_chat=.34, can_comment=.31, opening=.22), None))
    # 单聊、关闭的会话
    reply(XIAOHE, at(9, "10:12"), "【股市异动】示例科技 现涨 5.2%，过了你设的 5%。", proactive="market")
    say(XIAOHE, at(9, "22:20"), "小禾", "抽张塔罗，最近该不该开始新计划")
    reply(XIAOHE, at(9, "22:20", 9), "牌抽好了，解读都在图里。", step("塔罗抽牌 最近该不该开始新计划", at(9, "22:20", 2), .1, tag="赛博算命", kind="skill", note="权杖侍从(正)、圣杯十(逆)、星币四(正)"),
          step("写解读并出图", at(9, "22:20", 4), 1.8, tag="赛博算命", kind="skill", note="已出图"), write(at(9, "22:20", 6), .8))
    picture(XIAOHE, at(9, "22:20", 10), show["tarot"][0]["image"], show["tarot"][0]["title"])
    say(XIAOHE, at(9, "22:22"), "小禾", "", "emoji", emoji={"md5": sticker("love")})
    st.add(XIAOHE, "assistant", "[表情包] 小机器人笑得眼睛弯弯", at=at(9, "22:22", 6), type="emoji", emoji_md5=sticker("joy"), emoji_path=str(media / "sticker-joy.png"), client_msg_id="demo-sticker")
    say(XIAOHE, at(10, "08:38"), "小禾", "帮我记一下周五取蛋糕")
    reply(XIAOHE, at(10, "08:38", 5), "记下了。周五几点方便？不说的话我就早上八点提醒你。")
    say(XIAOHE, at(10, "08:39"), "小禾", "下午四点吧")
    reply(XIAOHE, at(10, "08:39", 4), "好，周五下午四点提醒你取蛋糕。")
    say(OLD, at(10, "08:13"), "大宇", "好久不见！")
    say(VEG, at(10, "07:19"), "陈叔", "小番茄红了")

    for m, mid, heard, decision in sorted(msgs, key=lambda x: x[0]["time"]):
        eid = st.event_add(m)
        if mid:
            st.event_recorded(eid, mid)
        if heard:
            st.event_heard(eid, heard)
        if decision:
            st.event_decided(eid, decision)

    # memory, reminders, logs
    for chat, rows in {
        HOME: [("member", "小雨", "不吃香菜"), ("member", "爸爸", "对虾过敏"), ("fact", "外婆家", "在桂花路 8 号，从南站打车过去最方便"),
               ("ongoing", "周六聚餐", "12 月 12 日中午去外婆家吃饭，还没定几点到"), ("preference", "妈妈", "回复里别用太多网络用语"),
               ("member", "妈妈", "每周三晚上去跳舞，九点后才看手机")],
        HIKE: [("member", "阿南", "膝盖不好，爬升尽量别超过 600 米"), ("fact", "集合点", "一般在东门停车场"), ("preference", "大家", "路线只要里程和爬升，不用写攻略")],
        BOOK: [("ongoing", "共读", "这周读到第三章"), ("fact", "讨论时间", "每周四晚上八点"), ("member", "小林", "负责做笔记")],
        XIAOHE: [("preference", "小禾", "提醒提前一小时说")],
    }.items():
        for i, (cat, subj, text) in enumerate(rows):
            fid = st.add_fact(chat, cat, text, subject=subj)
            st.db.execute("update memory_facts set created_at = ?, updated_at = ? where id = ?", (at(3 + i, "22:10"),) * 2 + (fid,))
    for chat, day, a, b, title, text, ents in [
        (HOME, 9, "12:30", "20:06", "泡脚文章和取蛋糕", "妈妈分享了一篇泡脚水温的文章，助手核对后说 38–42℃ 没问题。晚上小雨定了周五下午四点取蛋糕的提醒。", "妈妈 小雨 泡脚 蛋糕"),
        (HOME, 8, "19:12", "19:40", "阳台番茄红了", "爸爸晒了阳台上红了的三个番茄，说留一个在枝上再长两天。", "爸爸 番茄"),
        (HOME, 5, "18:20", "21:00", "周六去外婆家", "妈妈提议周六中午去外婆家吃饭，爸爸开车，小雨从南站过去。到达时间还没定。", "妈妈 外婆家 南站"),
        (HIKE, 9, "21:10", "21:40", "周六路线", "大家在东、西两条线之间选，阿南膝盖不好，倾向西边那条。周六日出约 6:52。", "阿南 老周 日出"),
        (BOOK, 9, "20:40", "21:30", "第二章讨论", "讨论了第二章的叙述者是否可信，小林整理了笔记。下周读第三章。", "小林 大宇 第二章"),
    ]:
        st.add_episode(chat, at(day, a), at(day, b), f"2026-12-{day:02d}", title, text, ents)
    for chat, kind, title, trig, who, cal, rule in [
        (HOME, "explicit", "取蛋糕", at(11, "16:00"), "小雨", "solar", None),
        (HOME, "implicit", "问问大家周六几点到外婆家", at(11, "20:00"), "妈妈", "solar", None),
        (HOME, "anniversary", "外婆生日", at(26, "08:00"), "外婆", "lunar", {"type": "yearly", "month": 11, "day": 18, "is_leap": False, "hour": 8, "minute": 0, "advance_days": [7, 1, 0]}),
        (HIKE, "explicit", "带头灯和热水", at(11, "21:00"), "大家", "solar", None),
        (BOOK, "explicit", "读书会讨论", at(10, "19:30"), "大家", "solar", {"type": "weekly", "weekday": 3, "hour": 19, "minute": 30}),
        (XIAOHE, "explicit", "取蛋糕", at(11, "16:00"), "小禾", "solar", None),
    ]:
        st.add_reminder(chat, kind, title, trig, who, cal, rule, pre_check=kind != "anniversary", at=at(9, "20:06"))
    for chat, src, status, text, why, t in [
        (HOME, "weather", "sent", "周六下午可能有小雨，去外婆家记得带伞。", "大幅降温 / 降雨", at(9, "18:02")),
        (HOME, "reminder", "sent", "爸，今天该给番茄浇水了。", "给番茄浇水", at(8, "08:00")),
        (HOME, "reminder", "cancelled_by_llm", "买周末的菜", "聊天里说已经买好了", at(6, "17:00")),
        (HOME, "weather", "skipped_quiet", "夜间大风蓝色预警", "免打扰 23:00–06:00", at(5, "23:40")),
        (HOME, "weather", "sent", "明早降到 2 度，出门多穿点。", "大幅降温 / 降雨", at(4, "19:10")),
        (HIKE, "weather", "sent", "周六早上山顶 1 度左右，风不大。", "大幅降温 / 降雨", at(9, "20:30")),
        (BOOK, "reminder", "sent", "半小时后讨论第二章，别忘了带书。", "读书会讨论", at(3, "19:30")),
    ]:
        st.log_proactive(chat, src, f"{src}:{t}", status, text, why, at=t)
    for i, (f, text, tags) in enumerate([("joy", "小机器人笑得眼睛弯弯", "开心 高兴 好耶"), ("shh", "小机器人一脸无语", "无语 沉默"),
                                         ("love", "小机器人比心", "喜欢 谢谢 爱你"), ("sleep", "小机器人睡着了", "困 晚安"),
                                         ("wow", "小机器人瞪大眼睛", "惊讶 真的吗"), ("rain", "小机器人撑伞", "下雨 带伞")]):
        p = media / f"sticker-{f}.png"
        st.upsert_sticker(sticker(f), source="wechat_fav", at=at(4, "10:00") + i, summary=text, tags=tags, media_path=str(p), file_len=p.stat().st_size)
    st.db.execute("update stickers set sent_count = 9 - rowid, last_sent_at = ?", (at(9, "21:00"),))

    st.upsert_watch_item(XIAOHE, "market", "DEMO", label="示例科技", params={"change_pct": 5})
    st.upsert_watch_item(XIAOHE, "news", "人工智能", label="人工智能")
    profiles.save_self_profile(st, HOME, "wxid_小雨", {"name": "小雨", "calendar": "solar", "birth_date": "1998-05-17", "birth_time": "08:20", "gender": "female", "birth_place": "成都"})
    st.log_proactive(XIAOHE, "market", "market:demo", "sent", "【股市异动】示例科技 现涨 5.2%，过了你设的 5%。", "涨跌幅阶梯", at=at(9, "10:12"))
    st.log_proactive(XIAOHE, "news", "news:demo", "skipped_cooldown", "某公司发布新一代模型", "插件消息间隔 30 分钟", at=at(9, "10:20"))
    # two weeks of model calls
    rnd = random.Random(7)
    rows = [("reply", "mention", "deepseek", "chat_completions", "deepseek-flash", 5200, 160, 2600),
            ("reply", "auto", "deepseek", "chat_completions", "deepseek-flash", 5600, 90, 2400),
            ("group_judge", "judge", "deepseek", "chat_completions", "deepseek-flash", 1900, 40, 700),
            ("stt", "transcribe", "deepseek", "audio_transcriptions", "asr", 320, 40, 800),
            ("links", "article_summary", "deepseek", "chat_completions", "deepseek-flash", 3800, 180, 1600),
            ("memory", "extract", "deepseek", "chat_completions", "deepseek-flash", 4200, 380, 4200),
            ("video", "douyin_video", "ark", "responses", "doubao-seed-2-1-lite-260915", 9800, 260, 9000)]
    for d in range(14):
        for _ in range(rnd.randint(34, 72)):
            f, act, prov, api_, model, i, o, ms = rnd.choices(rows, [14, 6, 34, 26, 5, 5, 2])[0]
            t = NOW - d * 86400 - rnd.random() * (9 if d == 0 else 15) * 3600
            k = rnd.uniform(.6, 1.5)
            st.record_usage({"at": t, "provider": prov, "api": api_, "model": model, "kind": "builtin", "feature": f, "action": act,
                             "chat": rnd.choices([HOME, HIKE, BOOK, XIAOHE], [6, 3, 2, 2])[0], "input_tokens": int(i * k), "output_tokens": int(o * k),
                             "cached_tokens": int(i * k * .55) if f in ("reply", "group_judge") else 0, "reasoning_tokens": 0, "latency_ms": int(ms * rnd.uniform(.7, 1.8)), "ok": 1})
        st.record_usage({"at": NOW - d * 86400 - 7200, "provider": "deepseek", "api": "chat_completions", "model": "deepseek-flash", "kind": "plugin",
                         "feature": "weather", "action": "timing", "chat": HOME, "input_tokens": 1400, "output_tokens": 70, "cached_tokens": 0,
                         "reasoning_tokens": 0, "latency_ms": 1500, "ok": 1})
    st.set_state("chat_names", NAMES)
    st.set_state("bot_account", "wxid_demo_bot")
    for chat in (HOME, HIKE, BOOK, XIAOHE):
        st.set_enabled(chat, True, at(1, "09:00"))
    st.db.commit()
    local = root / "config.local.toml"
    st.set_state(CONFIG_APPLIED_KEY, {"applied_at": NOW - 600, "local_mtime": local.stat().st_mtime, "base_mtime": (root / "config.toml").stat().st_mtime,
                                      "pid": os.getpid(), "ok": True, "error": ""})
    st.set_state(SENDER_STATUS_KEY, {"status": "ready", "at": NOW, "pid": os.getpid(), "transport": "agent-wechat"})
    st.db.close()


def compact(rows: list[dict]) -> dict:
    cols = list(rows[0])
    return {"cols": cols, "rows": [[round(r[c]) if c == "at" else r[c] for c in cols] for r in rows]}


def record(root: Path) -> dict:
    from panel import api, chat_view, usage_stats
    from panel.api import plugins as plugins_api
    from panel.api import shared
    from wxbot import features
    from wxbot.app import bootstrap
    from wxbot.core.config import load_config
    bootstrap.load_all()
    get = lambda route, /, **q: api.GET[route](q)  # noqa: E731
    st = shared.get_store()
    cfg = load_config()
    fx = {
        "now": NOW,
        "recent": chat_view.chats(),
        "chats": get("/api/agent/chats")["chats"],
        "config": get("/api/agent/config"),
        "logs": {c: chat_view.chat(c) for c in NAMES},
        "details": {c: get("/api/agent/chat", c=c) for c in NAMES},
        "stickers": get("/api/agent/stickers")["stickers"],
        "usage": compact(st.list_usage(0)),
        "usageLabels": {"features": {f"builtin:{k}": v for k, v in usage_stats.BUILTIN_FEATURES.items()}
                        | {f"plugin:{p.id}": (p.name, p.description) for p in features.attachables().values()},
                        "actions": usage_stats.ACTION_LABELS, "providers": usage_stats.PROVIDER_LABELS, "apis": usage_stats.API_LABELS},
        "wx": {"ok": True, "transport": "agent-wechat", "state": "ready", "authenticated": True, "url": "http://127.0.0.1:6174", "account": "demo",
               "alias": "bot", "username": "wxid_demo_bot", "nickname": "助手", "bound_account": "wxid_demo_bot"},
        "directory": [{"chat": c, "name": n, "is_group": c.endswith("@chatroom"), "at": NOW - 600 * i, "watched": True} for i, (c, n) in enumerate(NAMES.items())]
        + [{"chat": "67890123@chatroom", "name": "楼下羽毛球", "is_group": True, "at": NOW - 9000, "watched": False},
           {"chat": "wxid_demo_aqing", "name": "阿晴", "is_group": False, "at": None, "watched": False}],
        # each plugin as a chat shows it right after adding it
        "pluginCards": plugins_api.chat_plugins({**cfg, "chat_profiles": {HOME: {"proactive": True, "plugins": {p: True for p in features.attachables()}}}}, HOME,
                                                {"plugins": {p: True for p in features.attachables()}},
                                                {HOME: {"proactive": True, "plugins": {p: True for p in features.attachables()}}}, st=None),
        "skills": {s["name"]: get("/api/agent/skill", name=s["name"])["skill"] for s in get("/api/agent/config")["skills"]},
    }
    # the same page whether it is built on a Mac or by the Pages workflow on Linux, where liveness is a lock file:
    # the demo's bot runs on a Mac and has the config it was given
    fx["config"].update(platform="darwin", bot_running=True, bot_synced=True, bot_reload_error="")
    fx["skillFiles"] = {n: {f["path"] if isinstance(f, dict) else f: get("/api/agent/skill/file", name=n, path=f["path"] if isinstance(f, dict) else f)["text"]
                            for f in s.get("files") or []} for n, s in fx["skills"].items()}
    # Let chat_view recognize the recorded voice calls, then leave the alias field
    # free for the visitor. The demo account already has this WeChat nickname.
    for section in ("local", "shared", "shared_local"):
        fx["config"][section]["group"]["names"] = []
    return fx


def build_page():
    """panel/ui with relative paths, the dark palette always on, and mock.js ahead of the panel's own scripts."""
    static = OUT / "static"
    shutil.rmtree(static, ignore_errors=True)
    static.mkdir(parents=True)
    for f in (REPO / "panel" / "ui").iterdir():
        if f.suffix in (".js", ".css"):
            s = f.read_text("utf-8")
            if f.name == "chatlog.js":
                s = s.replace('语音里叫了「${esc(c.bot_name || "机器人")}」',
                              '语音里叫了「${esc(i.called_name || FIXTURE.wx.nickname)}」')
            if f.name == "avatars.js":  # invented people have no WeChat pictures
                assert s.count('if (!id) return "";') == 1
                s = s.replace('if (!id) return "";', 'return "";')
            s = re.sub(r"(?<=[\"'`(])/(static|media)/", r"\1/", s)
            if f.suffix == ".css":
                s = s.replace("(prefers-color-scheme: dark)", "(min-width: 0)")  # the page around it is dark
                # panel/ui stretches a report's thumbnail and leaves a wide picture's bubble too wide; drop once fixed there
                s += "\n.bub img { max-width: 220px; }\n.bub.da-img .cv-img { object-fit: cover; object-position: top; }\n"
            (static / f.name).write_text(s, "utf-8")
        elif f.suffix in (".png", ".svg", ".webp"):
            shutil.copy(f, static / f.name)
    s = (REPO / "panel" / "ui" / "index.html").read_text("utf-8").replace('"/static/', '"static/')
    assert s.count('<script src="static/core.js">') == 1 and s.count("</body>") == 1
    s = s.replace("</head>", '<link rel="stylesheet" href="demo.css?v=5">\n</head>')
    s = s.replace('<script src="static/core.js">', '<script src="fixture.js"></script>\n<script src="showcase.js"></script>\n<script src="mock.js"></script>\n<script src="static/core.js">')
    s = s.replace("</body>", '<script src="pair.js"></script>\n<script src="live.js"></script>\n</body>').replace('<html lang="zh-CN">', '<html lang="zh-CN" style="color-scheme:dark">')
    for script in ("fixture.js", "mock.js", "static/chatlog.js", "pair.js", "live.js"):
        s = s.replace(f'src="{script}"', f'src="{script}?v=5"')
    (OUT / "index.html").write_text(s, "utf-8")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(os.path.realpath(tmp)) / "repo"
        for f in subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True).stdout.decode().split("\0"):
            if f and (REPO / f).is_file():
                (root / f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(REPO / f, root / f)
        shutil.copytree(root / "examples" / "skills", root / "data" / "skills")
        (root / "config.local.toml").write_text(CONFIG, "utf-8")
        (root / "secrets").mkdir(mode=0o700)
        (root / "secrets" / "keys.toml").write_text("".join(f'{k} = "demo"\n' for k in KEYS), "utf-8")
        os.chdir(root)
        sys.path.insert(0, str(root))
        time.time = lambda: NOW
        from wxbot.app import prompts
        from wxbot.core import paths
        assert Path(paths.DATA).resolve() == (root / "data").resolve(), paths.DATA  # never the real data/
        seed(root, prompts)
        text = json.dumps(record(root), ensure_ascii=False, separators=(",", ":"), default=list)
    text = text.replace(str(root), "~/wechat-reply").replace("</", "<\\/")
    (OUT / "fixture.js").write_text("window.FIXTURE=" + text + ";\n", "utf-8")
    build_page()
    print(f"fixture.js {len(text) // 1024} KB")


if __name__ == "__main__":
    main()
