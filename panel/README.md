# panel — the local management panel (`/agent`)

```
uv run panel/server.py serve     # http://127.0.0.1:8766/agent — local only
scripts/install.sh panel         # or keep it running in the background under launchd (log: data/panel.log)
uvx wechat-reply panel           # from the installed package; `setup` keeps it running in the background
```

One sidebar, Agent管理面板: every recorded chat (newest first; + in the header opens a WeChat-style picker of the bot
account's chats, read live from the transport by `/api/agent/directory`: recent conversations, then groups and
friends, the watched ones marked 已添加, with a typed ID as the fallback) and 系统设定 pinned at
the bottom, and per chat the tabs 聊天, 核心记忆, 情景日志,
提醒与纪念日, 插件 (a list on the left as 系统设定 has: 添加插件, which stays open as plugins are added, then each plugin
the chat has, whose settings open on the right; a light-blue dot before the name marks the ones just added, 缺 Key and 已暂停 stand in words at the right), 推送日志, 配置. 系统设定 has 概览, 模型与密钥, 对话与人设, 群聊与语音, 媒体与内容 (链接解析 / 文件 / 视频理解 / 公众号 / 小红书 / 抖音 / B站 / 微博 / 知乎 / 豆瓣 / 今日头条 / 腾讯新闻 / 视频号:
switches, parameters, QR-code login and their last read), 记忆, 提醒, 抢红包, 插件 (推送插件; 回复工具: 高德地图 / Google 地图 with their key, SVG 画图; 技能: the skills in data/skills, made, imported and edited here), 存储与高级, 表情包库 (the sticker catalog in
bot.db: each sticker's description, tags and whether the bot may send it) and 用量统计 (model calls and tokens).

- **核心记忆** (`ui/memory.js`) has a section for 成员 and one for 计划与主题 (which has the shared entries, under 全群 / 本会话). A subject that starts
  with a person's or the bot's name (小雨的体检) is grouped under that name, with the rest in bold before the text; so is 称呼.
  Only recognized people get initials. Plans, configured places and other topics use distinct icons.
  A group of several folds, and each has a + button to add a memory for it. A row opens for 编辑, 归档 and 删除;
  the filters show 已归档, and restoring one whose 有效期 has passed asks for a new date first. 回复预览 shows what a reply carries.
- **头像** (`avatars.py`, `ui/avatars.js`): people and groups show their WeChat picture in the chat log, 核心记忆 and 「添加会话」.
  Each is fetched through the bot's transport the first time it is on screen, one at a time, kept in `data/avatars/` and
  fetched again after 7 days. Until then, and for someone without one, the page shows initials. A memory gets a picture
  only when its name is one that a single member has had. The bot keeps its icon.
- **情景日志** (`ui/memory.js`) is the summaries by day beside a month with a dot on each day that has some. The page starts with the
  newest 80; an older day is fetched when it is picked. A summary opens next to the chat messages of the same time span, all in
  the chat's timezone.
- **提醒与纪念日** (`ui/reminders.js`) is one column: 已过提醒时间 (still on, its day has passed), 接下来 7 天, 固定重复, 生日和纪念日
  (one person's 农历 and 公历 days are one row, matched by the title without those words), 7 天之外, 时间未定, and what has ended, folded.
  A wide page has a month at its left with a dot per kind. Frequent reminders skip the dots and 接下来 7 天 but still appear on each matching day, sorted by
  the first remaining time that day. A row opens for 改时间 and 删除 (undo from the bubble for 8 seconds).
  新建 offers common schedules directly and Cron under 高级重复.
  The days come from the server in the chat's timezone (`wxbot/core/lunar.py` `upcoming`).
- **聊天** is a WeChat-style view of the chat (`chat_view.py`): each chat's 开启/关闭 state, the messages and the
  bot's replies, a strip of 开启/关闭 periods with a tick per switch, a marker at every switch, under each voice
  the transcription, step timeline (live while the voice waits or goes through it), and any details returned by
  an external STT service, and in groups the judge's card for each burst nobody @-ed the bot in. Follows the
  bot within a second (a cheap `/api/chat/stamp` poll; the whole chat reloads only when it moves).
- **配置** and 系统设定 write `config.local.toml` (comments kept); the running bot hot-reloads it. Site sessions,
  refresh tokens, and API keys go to `secrets/keys.toml` and are never shown back. Bilibili, Weibo, and Zhihu use
  the generic QR-code login and logout endpoints (`/api/agent/source/qr/start`, `/api/agent/source/qr/poll`,
  `/api/agent/source/qr/cancel`, `/api/agent/source/logout`); Bilibili renders an inline QR code, while Weibo and
  Zhihu share an isolated native macOS WKWebView login window (`wxbot/infra/web_login.m`, capturing their allowlisted
  session cookies on confirmation). Bilibili and Weibo reject manual cookie paste, while Zhihu keeps a manual
  `z_c0` paste field as a fallback.

### GitHub Star invitations

The existing 10 s `/api/chats` refresh carries the current invitation and reply count across all chats.
The first one appears above 系统设定 from 10 replies on. Closing it allows one more, in 概览, once there are
100 replies and at least 5 days have passed. Closing that one ends reminders. Manual messages, unconfirmed sends,
proactive pushes, stickers and accompanying images do not count. The decision lives in `bot.db` under
`panel.star_invite` and applies across browsers.

Before showing a card the panel uses its host's optional `gh` to check the active GitHub account and whether
it already starred HansSJTU/wechat-reply. No chat data or usage counts go to GitHub. Only the explicit 一键 Star
button requests a star. Without an available account, or when that request fails, the card links to GitHub
instead. A successful star, an
existing star or following that link ends reminders.

### Files

| file | what |
|---|---|
| `server.py` | the HTTP server (`/agent`, `/static/*`, `/api/agent/*`, `/api/chat(s)`, `/media/*`) |
| `api/` | data and actions behind the tabs, one module per resource: `config` (系统设定 and a chat's 设置, saved to config.local.toml), `chats`, `memory`, `reminders`, `plugins`, `skills`, `models`, `credentials` (keys, site logins), `wechat` (assistant WeChat account status, inline QR login and sign-out), `star` (GitHub Star invitations), `stickers`, `usage`; `shared` holds what they all use. Each declares its `GET` / `POST` routes, `api/__init__.py` gathers them for `server.py` |
| `toml_edit.py` | editing config.local.toml in place, keeping its comments |
| `chat_view.py` | data for the 聊天 tab: a chat's events and history from bot.db, with what is in progress |
| `usage_stats.py` | the 统计 aggregation over `model_usage` in bot.db |
| `ui/index.html`, `ui/style.css` | the page |
| `ui/*.js` | the page's scripts, loaded in the order `index.html` lists them (`SCRIPTS` in `server.py` reads it): `core`, `avatars`, `stats`, `tabs`, `reminders`, `memory`, `schema`, the settings (`logos`, `widgets`, `nav`, `autosave`, `config`, `qr`, `wxlogin`, `contacts`), `skills`, `star`, `overview`, `stickers`, `chatlog`, `actions`, `main` (start-up, last) |

One look for each thing, so a page draws none of its own: `.ios-btn` (plain, `.pri`, `.tint`, `.danger`, `.sm`), `switchHtml`
for on / off, `.ios-seg` for one of several, `tagHtml` for what something is, `stateHtml` for the state it is in (a dot and a
word or two; `ok` / `busy` / `warn` / `bad` / `idle`). Every dot comes from `dotHtml`: one size, right before the words it is
about, light blue for something new. A row's 删除 comes last and asks first (`delRow`). The lists on the left (系统设定, a chat's
plugins) are drawn by `sideRowHtml` and `sideGroupHtml`: inset groups on a desktop and on a phone.

The scripts are plain `<script>` files sharing globals (no build step). The tests load all but `main.js` under
node (`server.ui_js()`) and render the views with fixture data.
