"""Draw the demo's pictures (the photos and stickers the invented chats send) into site/panel/media.

  uv run --no-project --with playwright python site/tools/art.py     (needs Playwright's Chromium)
"""
import asyncio
import math
import random
from pathlib import Path

from playwright.async_api import async_playwright

OUT = Path(__file__).resolve().parents[1] / "panel" / "media"
R = random.Random(3)


def dumpling(x, y, a, s=1.0):
    folds = "".join(f'<path d="M{-58 + i * 19} {-17 - 17 * math.sin((i + 1) / 8 * math.pi):.0f}q7 13 3 27" stroke="#d9c39b" stroke-width="3" fill="none" stroke-linecap="round"/>' for i in range(7))
    return (f'<g transform="translate({x} {y}) rotate({a}) scale({s})"><ellipse cx="4" cy="30" rx="78" ry="20" fill="#7a5a3a" opacity=".28"/>'
            f'<path d="M-80 12C-74-34-34-52 0-52S74-34 80 12C60 40 30 44 0 44S-60 40-80 12Z" fill="url(#d)"/>'
            f'<path d="M-80 12C-60-14-30-24 0-24S60-14 80 12C58 2 30-4 0-4S-58 2-80 12Z" fill="#fffaf0" opacity=".85"/>{folds}</g>')


DUMPLINGS = ('<defs><radialGradient id="t" cx=".3" cy=".2" r="1.1"><stop stop-color="#c98f58"/><stop offset="1" stop-color="#7c4a28"/></radialGradient>'
             '<radialGradient id="p" cx=".4" cy=".35"><stop stop-color="#fff"/><stop offset=".8" stop-color="#e6ecf0"/><stop offset="1" stop-color="#b9c6cf"/></radialGradient>'
             '<linearGradient id="d" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#fff6e2"/><stop offset="1" stop-color="#e5cfa4"/></linearGradient></defs>'
             '<rect width="900" height="675" fill="url(#t)"/>' + "".join(f'<path d="M0 {y}q220 {R.randint(-16, 16)} 450 0t450 0" stroke="#5b3218" stroke-opacity=".22" stroke-width="{R.randint(2, 6)}" fill="none"/>' for y in range(30, 675, 46))
             + '<ellipse cx="452" cy="366" rx="356" ry="270" fill="#3d210f" opacity=".35"/><ellipse cx="440" cy="340" rx="350" ry="264" fill="url(#p)"/><ellipse cx="440" cy="340" rx="282" ry="206" fill="none" stroke="#7f9db4" stroke-width="5"/>'
             + "".join(dumpling(*d) for d in [(330, 220, -14), (500, 210, 10), (245, 330, -30, .95), (415, 325, 4, 1.05), (590, 318, 20), (330, 440, -8), (505, 440, 12, 1.02)])
             + '<g><ellipse cx="795" cy="560" rx="92" ry="74" fill="#3d210f" opacity=".35"/><ellipse cx="786" cy="548" rx="90" ry="72" fill="url(#p)"/><ellipse cx="786" cy="546" rx="66" ry="50" fill="#33150c"/><path d="M742 530q26-24 60-18" stroke="#a65c35" stroke-width="7" stroke-linecap="round" fill="none"/></g>')


def ridge(y, amp, color, seed):
    r = random.Random(seed)
    pts, x = [f"M0 {y}"], 0
    while x < 900:
        w = r.randint(70, 150)
        pts.append(f"q{w / 2} {-r.randint(amp // 3, amp)} {w} {r.randint(-12, 14)}")
        x += w
    return f'<path d="{" ".join(pts)}V675H0Z" fill="{color}"/>'


def cloud(y, color, seed, o=1.0):
    r = random.Random(seed)
    return f'<g fill="{color}" opacity="{o}">' + "".join(f'<ellipse cx="{x}" cy="{y + r.randint(-16, 16)}" rx="{r.randint(70, 130)}" ry="{r.randint(24, 46)}"/>' for x in range(-20, 960, 62)) + f'<rect y="{y}" width="900" height="300"/></g>'


CLOUDS = ('<defs><linearGradient id="s" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#4b74b8"/><stop offset=".4" stop-color="#f1b08f"/><stop offset=".62" stop-color="#ffe2ae"/></linearGradient><radialGradient id="o"><stop stop-color="#fffbe6"/><stop offset=".25" stop-color="#ffe9a8"/><stop offset="1" stop-color="#ffd48a" stop-opacity="0"/></radialGradient></defs>'
          '<rect width="900" height="675" fill="url(#s)"/><circle cx="610" cy="270" r="210" fill="url(#o)"/><circle cx="610" cy="270" r="38" fill="#fffdf0"/>'
          + ridge(345, 90, "#a77f93", 5) + cloud(375, "#f9d9c6", 1, .9) + ridge(440, 130, "#6c5a7d", 9) + cloud(470, "#f6e3da", 2) + ridge(560, 120, "#3d3a58", 12) + cloud(600, "#fff4ec", 4) + ridge(690, 90, "#1f2238", 21))


def tomato(x, y, r, c="#e23a28"):
    return (f'<g transform="translate({x} {y})"><circle r="{r}" fill="{c}"/><path d="M{-r * .95} {r * .3}A{r} {r} 0 0 0 {r * .95} {r * .3}A{r * 1.1} {r} 0 0 1 {-r * .95} {r * .3}" fill="#8e1a14" opacity=".45"/>'
            f'<ellipse cx="{-r * .35}" cy="{-r * .38}" rx="{r * .24}" ry="{r * .15}" fill="#fff" opacity=".65" transform="rotate(-30)"/>'
            + "".join(f'<path d="M0 {-r * .86}q{r * .24} {r * .1} {r * .5} {-r * .05}q{-r * .2} {-r * .24} {-r * .5} {r * .05}" fill="#3f8a3a" transform="rotate({a} 0 {-r * .86})"/>' for a in range(0, 360, 72)) + "</g>")


def leaf(x, y, a, s):
    return f'<g transform="translate({x} {y}) rotate({a}) scale({s})"><path d="M0 0C40-50 110-50 160 0C110 40 40 46 0 0Z" fill="#3c7f3d"/><path d="M0 0C40-50 110-50 160 0C110-6 50-8 0 0Z" fill="#5da352"/></g>'


TOMATO = ('<defs><linearGradient id="w" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#dff0f5"/><stop offset="1" stop-color="#9fc6cf"/></linearGradient></defs><rect width="900" height="675" fill="url(#w)"/><g fill="#fff" opacity=".35"><rect x="60" width="20" height="675"/><rect x="430" width="20" height="675"/><rect x="800" width="20" height="675"/></g>'
          '<path d="M470 675C450 480 500 300 430 60" stroke="#4a7d3a" stroke-width="18" fill="none"/>' + "".join(leaf(*v) for v in [(450, 150, -24, 1.5), (440, 170, 196, 1.4), (470, 330, -8, 1.6), (462, 380, 176, 1.6), (450, 560, 14, 1.5), (456, 580, 200, 1.3)])
          + '<path d="M470 290q-90 10-130 90M470 300q100 10 150 90M462 420q10 60 6 90" stroke="#4a7d3a" stroke-width="10" fill="none"/>' + tomato(330, 450, 92) + tomato(628, 460, 100, "#e8452c") + tomato(474, 566, 84, "#dd3325") + tomato(700, 250, 46, "#9cb84a"))

BODY = ('<rect x="112" y="26" width="16" height="36" fill="#d9e9e2"/><circle cx="120" cy="24" r="16" fill="#fff" stroke="#11243b" stroke-width="5"/><rect x="10" y="96" width="46" height="66" rx="22" fill="#d9e9e2" stroke="#11243b" stroke-width="5"/><rect x="184" y="96" width="46" height="66" rx="22" fill="#d9e9e2" stroke="#11243b" stroke-width="5"/>'
        '<rect x="28" y="50" width="184" height="156" rx="62" fill="#fff" stroke="#11243b" stroke-width="5"/><rect x="48" y="82" width="144" height="88" rx="40" fill="#11243b"/>')
FACE = {"joy": '<path d="M74 136q15-30 30 0M136 136q15-30 30 0"/>', "shh": '<path d="M74 126h28M138 126h28"/>',
        "love": '<path d="M74 136q15-30 30 0M136 136q15-30 30 0"/><path d="M196 214c-20-16-30-26-30-38a15 15 0 0 1 30-6 15 15 0 0 1 30 6c0 12-10 22-30 38Z" fill="#ff5c6c" stroke="#11243b" stroke-width="5"/>',
        "sleep": '<path d="M74 122q15 16 30 0M136 122q15 16 30 0"/><text x="176" y="52" font-size="46" font-weight="800" fill="#4b74b8" stroke="none" font-family="Arial">Z</text><text x="212" y="24" font-size="28" font-weight="800" fill="#4b74b8" stroke="none" font-family="Arial">z</text>',
        "wow": '<circle cx="89" cy="126" r="15"/><circle cx="151" cy="126" r="15"/>',
        "rain": '<path d="M74 136q15-30 30 0M136 136q15-30 30 0"/><path d="M14 62C30-14 210-14 226 62Z" fill="#ffc83d" stroke="#11243b" stroke-width="5"/><g stroke="#4b9be0" stroke-width="6"><path d="M8 84v18M232 80v18M6 190v18M234 186v18"/></g>'}


async def main():
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        br = await p.chromium.launch(executable_path=str(next(Path.home().glob("Library/Caches/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell"))))

        async def draw(name, w, h, body, **kw):
            pg = await br.new_page(viewport={"width": w, "height": h})
            await pg.set_content(f'<body style="margin:0;background:transparent"><svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">{body}</svg>')
            await pg.screenshot(path=OUT / name, **kw)
        photo = {"type": "jpeg", "quality": 84}
        await asyncio.gather(draw("dumplings.jpg", 900, 675, DUMPLINGS, **photo), draw("clouds.jpg", 900, 675, CLOUDS, **photo), draw("tomato.jpg", 900, 675, TOMATO, **photo),
                             *(draw(f"sticker-{k}.png", 240, 240, f'{BODY}<g stroke="#86ffd6" stroke-width="11" stroke-linecap="round" fill="none">{v}</g>', omit_background=True) for k, v in FACE.items()))
        await br.close()

if __name__ == "__main__":
    asyncio.run(main())
