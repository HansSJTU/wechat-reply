# site — the home page

GitHub Pages serves this folder at https://hanssjtu.github.io/wechat-reply/ (`.github/workflows/pages.yml`). Everything is static: the scroll story
(`index.html`, `night.css`, `night.js`, `particles.js`), the simulated phone (`phone.css`, `phone.js`) and, in an
iframe, the real `/agent` panel running on invented chats in the browser.

| file | what |
|---|---|
| `panel/mock.js` | answers the panel's `/api/` calls from `fixture.js`; edits stay in memory until a reload |
| `panel/live.js` | the bot, scripted: judge, cooldown, tools and replies, on the panel's own settings |
| `panel/pair.js` | keeps the phone and the panel scrolled to the same message |
| `panel/media/`, `panel/showcase.js` | the invented pictures, clips and plugin outputs (`tools/art.py`, `tools/showcase.py`) |
| `panel/index.html`, `panel/fixture.js`, `panel/static/` | built, not committed: `tools/record_panel.py` |

Nothing here calls a model, reads `data/` or `secrets/`, or talks to WeChat.

```bash
uv run python site/tools/record_panel.py                      # the panel's copy (run after changing panel/ui)
uv run --with playwright python site/tools/showcase.py        # cards, reports, drawings, clips (Chromium, ffmpeg)
uv run --no-project --with playwright python site/tools/art.py  # photos and stickers
python3 -m http.server -d site 8000                           # then open http://127.0.0.1:8000
```
