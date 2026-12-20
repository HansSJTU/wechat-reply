"""Draw what the plugins send in the demo, with the project's own code: charts cast and cards laid out by
wxbot/features/fortune, reports by features/deep_analysis/report.py, drawings by wxbot/media/svg.py. Only the words a
model would write (readings, reports, the SVG itself) are written here, and the page is captured by Playwright's
Chromium in place of the native helper. Also two short clips. Everything is invented. Run before record_panel.py:

  uv run --with playwright python site/tools/showcase.py     (needs Playwright's Chromium and ffmpeg)
"""
import datetime as dt
import json
import random
import struct
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "site" / "panel" / "media"
sys.path[:0] = [str(REPO), str(Path(__file__).parent)]
from wxbot.features.deep_analysis import report  # noqa: E402
from wxbot.features.fortune import almanac, bazi, cards, iching, profiles, tarot  # noqa: E402
from wxbot.infra import webrender  # noqa: E402
from wxbot.media import svg as svg_media  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
NOW = dt.datetime(2026, 12, 10, 9, 40, tzinfo=TZ).timestamp()
R = cards.make_reading
P = lambda *rows: [{"title": t, "text": x} for t, x in rows]  # noqa: E731

FORTUNE = {
    "almanac": [(lambda: almanac.get_almanac("2026-12-12", tz=TZ, now=NOW), R(
        "老黄历说诸事不宜，唯独宜扫舍。去外婆家吃饭不犯冲，顺手帮忙收拾屋子，正好应景。",
        P(("能做的", "打扫、清理旧物、修修补补都合适，陪外婆把阳台理一理就很好。"), ("先放放", "签合同、搬家、开工这类大事换个日子，不差这两天。")),
        "黄历图个乐，出门记得带伞。"))],
    "bazi": [(lambda: bazi.compute_bazi(profiles.build_temp_profile(name="小雨", calendar="solar", birth_date="1998-05-17", birth_time="08:20", gender="female", birth_place="成都"), target_year=2026), R(
        "甲木坐子水，根底稳、肯往上长；火旺爱表达，点子比耐心多一点。",
        P(("性子", "甲木直来直去，丁火透出，聊起喜欢的事停不下来。戊土两见，心里其实挺有主意。"), ("今年", "丙午流年食神当令，灵感多、想表现，适合把拖着的作品做完。火上加火，也容易上头，熬夜要克制。"),
          ("五行", "缺金，收尾和取舍是短板。别急着开新坑，先定一个截止日期。")),
        "这一年先求做完，再求做好。"))],
    "iching": [
        (lambda: iching.cast_hexagram("周末出门顺不顺", rng=random.Random(2)), R(
            "风山渐，讲的是一步一步来。能去，别赶。",
            P(("卦意", "山上有木，长得慢但站得稳。动在九五，前面有点小阻碍，耗一耗就过去了。"), ("落到周末", "路上可能堵，或者有人迟到，留出半小时就都不是事。变卦是贲，到了之后气氛不错，适合多拍几张照。")),
            "早点出门，比走得快管用。")),
        (lambda: iching.cast_hexagram("要不要换工作", rng=random.Random(8)), R(
            "泽地萃变雷风恒：先把人和事聚齐，再谈长久。",
            P(("卦意", "萃是聚，利见大人，说明关键在人：找信得过的前辈聊一次，比自己琢磨十天有用。"), ("往后看", "变卦是恒，不求快，求稳。真要动，看的是能不能待得住，别只看眼前多几成薪水。")),
            "先聊三个人，再做决定。")),
    ],
    "tarot": [
        (lambda: tarot.draw_tarot("最近该不该开始新计划", rng=random.Random(5)), R(
            "热情有了，安稳也想要，眼下卡在别人的期待里。",
            P(("过去", "权杖侍从：点子冒出来的时候你是真心兴奋，也真跟人说了。"), ("现在", "圣杯十逆位：家里或身边人未必反对，只是没听懂你想做什么，聊着聊着就冷了。"), ("未来", "星币四：会先守住手里的，再慢慢松开。这不是坏事，前提是别一直攥着。")),
            "先做一个周末就能完成的小样，拿给他们看。")),
        (lambda: tarot.draw_tarot("和朋友的误会怎么办", rng=random.Random(4)), R(
            "撑得太累了，其实对方也在等一个台阶。",
            P(("过去", "权杖九逆位：你防备了挺久，每句话都先想会不会吃亏。"), ("现在", "圣杯三：共同的朋友还在，热闹也还在，一顿饭就能坐到一起。"), ("未来", "死神：旧的相处方式会结束，换一种更轻松的。牌名吓人，说的是翻篇。")),
            "别解释太多，先约饭。")),
    ],
}

REPORTS = {
    "reading": dict(category="文章精读", source_meta="公众号：慢读笔记", sources=[{"label": "慢读笔记", "detail": "一个读书会的十二周（虚构文章）"}], md="""# 厚书能读完，靠节奏不靠毅力
> 一个 14 人读书会，用十二周读完一本 620 页的小说

作者记录了自己组织的读书会：14 个人，十二周，一本 620 页的小说，最后 11 人读完。文章想说的是，**读不完通常不是懒，是每周的量定错了。**

1. 前两周掉队最多，之后很少再有人退出。
2. 每周 50 页左右，是多数人跟得上的量。
3. 有人等着你聊，比打卡管用。

## 一、掉队都发生在最前面

开头两周就走了 3 个人，后面十周一个都没再少。作者认为，开头的量直接决定谁能留下：第一周定了 80 页，**超过一半的人没读完**，没读完的人不好意思来，于是越落越远。

```chart
{"kind": "line", "title": "每周读完当周内容的人数", "subtitle": "14 人中，单位：人", "labels": ["1周", "2周", "3周", "4周", "6周", "8周", "10周", "12周"], "series": [{"name": "读完人数", "values": [6, 7, 10, 11, 11, 10, 11, 11]}], "unit": "人", "footnote": "作者自己的记录"}
```

第三周起改成每周 50 页，读完的人数马上回到 10 人以上。

## 二、50 页是怎么定出来的

作者让大家记了一周的阅读时间，再倒推页数。

**三种定量方式的对比**

| 方式 | 每周页数 | 读完比例 |
|---|---|---|
| 按章节分 | 35 到 110 | 约一半 |
| 平均分 | 80 | 43% |
| 按时间倒推 | 50 | 79% |

按章节分最省事，但章节长短差三倍，碰上长的那周就崩。按时间倒推最麻烦，却最稳。

## 三、讨论要留一个没有答案的问题

每次讨论只准备一个问题，而且是作者自己也答不上来的。有标准答案的问题，读得快的人说完，别人就没话了。

读到不懂的地方 → 带着问题来 → 有人接着往下说 → 下周更想读

> “大家不是来交作业的，是来看看别人卡在哪。”

## 最值得带走的地方

把目标从“读完这本书”换成“下周四有话可说”，剩下的会自己发生。读书会如此，别的需要坚持几个月的事也一样：**先保证下一次能出现，再谈走多远。**"""),
    "hike": dict(category="专题调研", source_meta="", sources=[], md="""# 冬天走低山，先管住汗，再谈保暖
> 面向一天往返、海拔千米以下的周末徒步

冬季低山不算难，麻烦在于**出汗之后停下来**。这份整理按穿着、照明、饮食三块列出要点，最后给一张能直接照着装包的清单。

1. 分层穿，热了先脱中间层，别等湿透。
2. 天黑得早，头灯是必需品，不是备用品。
3. 阿南膝盖不好，登山杖优先级提前。

## 一、冷从哪里来

海拔每升高 100 米，气温大约降 0.6℃。山下 8℃，到 800 米的山顶大约只有 3℃，再加上风，体感更低。真正让人发抖的往往是湿衣服：

上坡出汗 → 山顶停下 → 湿衣服吸热 → 体温快速下降

```chart
{"kind": "bar", "title": "山下 8℃ 时，各海拔的大致气温", "subtitle": "按每 100 米降 0.6℃ 估算", "labels": ["山下", "200米", "400米", "600米", "800米"], "series": [{"name": "气温", "values": [8, 6.8, 5.6, 4.4, 3.2]}], "unit": "℃", "footnote": "估算值，未计风寒"}
```

## 二、三层怎么穿

| 层 | 作用 | 选什么 |
|---|---|---|
| 贴身层 | 排汗 | 速干衣，**不要纯棉** |
| 中间层 | 保暖 | 抓绒或薄羽绒 |
| 外层 | 挡风挡雨 | 冲锋衣 |

走起来只穿贴身层加外层，停下来立刻把中间层加上。帽子和手套很轻，作用却很大。

## 三、天黑之前下来

12 月天黑得早，**按下午四点前到山脚来倒推**。早上九点出发，中途休息一小时，来回就不要超过六个小时。头灯每人一只，不要指望手机。

## 四、装包清单

- 必带：头灯、热水一升、登山杖、备用袜子
- 穿着：速干衣、抓绒、冲锋衣、帽子手套
- 吃的：坚果、巧克力、一顿热食
- 急救：创可贴、弹性绷带、保温毯

## 最值得带走的地方

装备不用一次买齐。预算有限时，先买速干衣和头灯，这两样最便宜，也最难用别的东西代替。"""),
}

FONT = 'font-family="PingFang SC, Noto Sans SC, sans-serif"'
DRAWINGS = {
    "route": ("去外婆家怎么走", f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 520" width="760" height="520" {FONT}>
<rect width="760" height="520" fill="#f6f3ea"/><path d="M0 150C140 120 190 240 330 220S560 90 760 130V0H0Z" fill="#dfe9d6"/><path d="M0 420C150 380 300 470 460 430S660 380 760 410V520H0Z" fill="#cfe3ee"/>
<text x="40" y="58" font-size="30" font-weight="700" fill="#22303c">南站 → 外婆家</text><text x="40" y="88" font-size="17" fill="#5b6873">打车约 25 分钟，14.2 公里，车费约 32 元</text>
<path d="M110 330C210 330 210 250 320 250S450 330 540 300 620 200 660 200" fill="none" stroke="#fff" stroke-width="22" stroke-linecap="round"/><path d="M110 330C210 330 210 250 320 250S450 330 540 300 620 200 660 200" fill="none" stroke="#e8663d" stroke-width="10" stroke-linecap="round"/>
<g fill="#fff" stroke="#22303c" stroke-width="5"><circle cx="110" cy="330" r="15"/><circle cx="320" cy="250" r="11"/><circle cx="540" cy="300" r="11"/></g>
<g transform="translate(660 172)"><path d="M-34 8 0-24 34 8V42H-34Z" fill="#e8663d"/><rect x="-10" y="14" width="20" height="28" fill="#fff"/></g>
<g font-size="20" font-weight="600" fill="#22303c"><text x="80" y="376">南站东广场</text><text x="270" y="216">西岭大道高架</text><text x="486" y="346">桂花路口右转</text><text x="668" y="248">外婆家</text></g>
<g font-size="16" fill="#5b6873"><text x="80" y="400">在网约车区上车</text><text x="270" y="290">走最右侧车道</text><text x="486" y="370">看到小学就到了</text><text x="668" y="272">桂花路 8 号</text></g>
<rect x="40" y="446" width="680" height="44" rx="10" fill="#22303c"/><text x="60" y="475" font-size="18" fill="#fff">周六中午桂花路口容易堵，11 点前出发更稳。示意图，不按比例。</text></svg>'''),
    "profile": ("西线爬升剖面", f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 460" width="760" height="460" {FONT}>
<rect width="760" height="460" fill="#fff"/><text x="40" y="52" font-size="28" font-weight="700" fill="#1d2b3a">西线：全程 9.6 公里，爬升 540 米</text><text x="40" y="80" font-size="16" fill="#66727e">坡最陡的一段在 5 到 6 公里，台阶少，膝盖压力比东线小</text>
<g stroke="#dfe4e8" stroke-width="1.5"><path d="M80 340H720M80 280H720M80 220H720M80 160H720"/></g><g font-size="15" fill="#66727e" text-anchor="end"><text x="70" y="345">200</text><text x="70" y="285">400</text><text x="70" y="225">600</text><text x="70" y="165">800</text></g>
<path d="M80 346C140 340 170 322 220 312S310 300 350 280 420 196 470 176 520 170 550 190 640 300 720 342V380H80Z" fill="#cfe6d8"/><path d="M80 346C140 340 170 322 220 312S310 300 350 280 420 196 470 176 520 170 550 190 640 300 720 342" fill="none" stroke="#2f7d55" stroke-width="5" stroke-linejoin="round"/>
<path d="M350 280C375 262 405 215 430 196" fill="none" stroke="#e0552f" stroke-width="9" stroke-linecap="round"/>
<g fill="#fff" stroke="#1d2b3a" stroke-width="4"><circle cx="80" cy="346" r="8"/><circle cx="350" cy="280" r="8"/><circle cx="500" cy="171" r="8"/></g>
<g font-size="17" font-weight="600" fill="#1d2b3a"><text x="88" y="306">东门停车场</text><text x="240" y="266">半山亭</text><text x="472" y="146">山顶 780 米</text><text x="250" y="226" fill="#e0552f">最陡的 1 公里</text></g>
<g font-size="15" fill="#66727e" text-anchor="middle"><text x="80" y="404">0</text><text x="213" y="404">2</text><text x="347" y="404">4</text><text x="480" y="404">6</text><text x="613" y="404">8</text><text x="712" y="404">9.6 公里</text></g><text x="40" y="438" font-size="15" fill="#66727e">虚构路线，仅作演示。</text></svg>'''),
}


def clips(page, art):
    """Two five-second loops, drawn frame by frame from the stills of art.py."""
    w, h, n, fps = 640, 480, 120, 24
    clouds = art.CLOUDS.replace("<g fill=", '<g class="c" fill=')
    steam = "".join(f'<path class="s" d="M{x} 330q-26-40 0-80t0-80" stroke="#fff" stroke-width="22" stroke-linecap="round" fill="none"/>' for x in (270, 420, 560))
    move = {
        "clouds": (clouds, "document.querySelectorAll('.c').forEach((c, i) => c.setAttribute('transform', `translate(${(i % 2 ? 1 : -1) * (16 + i * 9) * Math.sin(t * 6.2832)} ${3 * Math.sin(t * 6.2832 + i)})`)); document.querySelector('circle').setAttribute('transform', `translate(0 ${-14 * t})`);"),
        "steam": (art.DUMPLINGS + steam, "document.querySelectorAll('.s').forEach((s, i) => { const p = (t * 2 + i / 3) % 1; s.setAttribute('transform', `translate(${12 * Math.sin(p * 6.28)} ${-110 * p})`); s.setAttribute('opacity', .34 * Math.sin(p * 3.1416)); });"),
    }
    with tempfile.TemporaryDirectory() as td:
        jobs = []
        for name, (body, step) in move.items():
            page.set_viewport_size({"width": w, "height": h})
            page.set_content(f'<body style="margin:0"><svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 900 675">{body}</svg>')
            page.evaluate("s => { window.step = new Function('t', s); }", step)
            for i in range(n):
                page.evaluate("t => step(t)", i / n)
                page.screenshot(path=f"{td}/{name}{i:03d}.jpg", type="jpeg", quality=90)
            jobs.append(subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-framerate", str(fps), "-i", f"{td}/{name}%03d.jpg", "-c:v", "libx264", "-crf", "26", "-preset", "slow",
                                          "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(OUT / f"{name}.mp4")]))
        assert all(j.wait() == 0 for j in jobs), "ffmpeg failed"


def main():
    import art
    show = {}
    with sync_playwright() as p:
        shell = next(Path.home().glob("Library/Caches/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell"))
        br = p.chromium.launch(executable_path=str(shell))

        def lay_out(html, width, scale):
            page = br.new_context(viewport={"width": int(width), "height": 900}, device_scale_factor=scale).new_page()
            page.set_content(html)
            return page

        def measure_html(html, *, width=440, timeout=0):
            page = lay_out(html, width, 1)
            out = page.evaluate("[document.documentElement.scrollHeight, [...document.querySelectorAll('[data-u]')].map(e => e.getBoundingClientRect().top)]")
            page.context.close()
            return out[0], out[1]

        def render_html(html, *, title="", width=440, scale=2.0, **_):
            page = lay_out(html, width, scale)
            pic = page.screenshot(full_page=True, type="jpeg", quality=86)
            height = page.evaluate("document.documentElement.scrollHeight")
            page.context.close()
            return types.SimpleNamespace(png=pic, width=int(width * scale), height=int(height * scale), title=title, sha256="", logical_width=width, logical_height=height)

        webrender.measure_html, webrender.render_html = measure_html, render_html
        for kind, rows in FORTUNE.items():
            show[kind] = []
            for i, (cast, reading) in enumerate(rows, 1):
                data = cast()
                card = cards.render_card(kind, data, reading=reading)
                assert card, kind
                name = f"fortune-{kind}-{i}.jpg"
                (OUT / name).write_bytes(card.png)
                show[kind].append({"image": name, "title": card.title, "question": data.get("question") or ""})
        for key, r in REPORTS.items():
            pages = report.render_report(r["md"], category=r["category"], source_meta=r["source_meta"], sources=r["sources"], generated_at="2026-12-10")
            names = []
            for i, pg in enumerate(pages, 1):
                names.append(f"report-{key}-{i}.jpg")
                (OUT / names[-1]).write_bytes(pg.png)
            show[f"report_{key}"] = {"title": report.parse_draft(r["md"])["title"], "images": names, "chars": len(r["md"]), "sizes": " + ".join(f"{x.width}×{x.height}" for x in pages)}
        for key, (title, src) in DRAWINGS.items():
            pic = svg_media.render_svg(src, title=title)
            (OUT / f"svg-{key}.png").write_bytes(pic.png)
            assert struct.unpack(">II", pic.png[16:24]) == (pic.width, pic.height)
            show[f"svg_{key}"] = {"image": f"svg-{key}.png", "title": title, "size": f"{pic.width}×{pic.height}"}
        clips(br.new_page(), art)
        br.close()
    (OUT.parent / "showcase.js").write_text("window.SHOW=" + json.dumps(show, ensure_ascii=False, indent=1) + ";\n", "utf-8")
    print(json.dumps(show, ensure_ascii=False))


if __name__ == "__main__":
    main()
