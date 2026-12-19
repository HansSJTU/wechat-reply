# wxbot 架构重构方案（2026-12-10）

> 修订：已并入 2026-12-10 三轮讨论定下的决定，见第 5 节。第 1–4 步已完成，实际落地情况见第 6 节。

## 1. 现状：病根在哪

把 `wxbot/` 的 import（顶层 import 加函数内 import）画成依赖图，结果是 **20 个模块落在同一个强连通环里**：

```
config  plugins  transport  sites  links  sources  channels  emoji  skills  reply_steps
weblogin  maps  bili  zhihu  weibo  xhs  douban  douyin  toutiao  tencent_news
```

函数内（延迟）import 一共 108 处。最多的几条反向边：`bili→links` 15 处，`weibo→links` 8 处，`zhihu→links` 6 处，`toutiao→links` 5 处，`config→plugins` 4 处，`sites→links/channels/llm` 6 处。

**环里连 `config` 都有。** 全库被 import 最多的模块，反过来又在函数里 import `plugins`、`emoji`、`transport`。

这不是某几个文件写得乱，而是三个结构性原因叠加。

### 根因 1：底层模块混进了编排逻辑，形成反向依赖

`sites.py`（约 700 行）被当成「工具箱」，里面混着三个层次的东西：

| 层次 | 内容 | 依赖 |
|---|---|---|
| 纯工具 | `strip_html`、`meta`、`div_inner`、`js_object`、cookie 解析、`format_size` | 无 |
| 运行时设施 | `Cache` 单飞缓存、`Steps`、`media_path`、`atomic_write`、live 文件 | paths |
| **编排** | `summarize_images`（下载图片 → 调视觉模型）、`summarize_video`、`Reader` / `Post` 描述符 | **links、llm、channels** |

最后一行让本该在最底层的 `sites` 依赖了最上层的 `links`。

`links.py` 的问题方向相反、性质相同：它既是**最高层的编排**（fetch → describe → read_link 工具），又是**最底层的 HTTP 设施**（`_request`、SSRF 检查、UA、重定向）。所有爬虫都要发请求，于是全都得 import `links`；而 `links` 顶层又 import 了全部爬虫（经由 `sources`），只能靠延迟 import 绕开循环。

### 根因 2：注册表 import 具体实现，没有反过来让实现去注册

- `sources.py` 在顶层 import 全部 8 个爬虫，好收集它们的 `READER`。
- `config.validate_config` 在函数里 import `plugins`、`emoji`、`transport`，好校验它们各自的配置段。
- `links.py` 直接 import `bili`，在 fetch / describe / tool 三处写死 B 站分支。

依赖方向全反了：**通用层知道具体实现**。每加一个站点或插件，都得回头改通用层。

### 根因 3：按「机制」组织代码，而不是按「功能」组织

一个功能被拆在好几个按机制划分的注册表里：

| 功能 | 分散在 |
|---|---|
| 高德地图 | `sources.py`（Key、全局开关、检测）+ `plugins/amap.py` + `plugins/_maps.py`（按聊天挂载、回复工具）+ `maps/amap.py`（实现）+ `config.toml`（`[amap]`）+ `panel/ui/schema.js`（表单） |
| 小红书 | `xhs.py`（爬虫）+ `sources.py`（开关、标签）+ `links.py` 的 `DEFAULTS`（`xhs_images`、`xhs_max_images` 等 6 个键）+ `schema.js` |
| 视频理解 | `channels.py`（引擎和视频号混在一起）+ `sites.summarize_video` + `sources.py` 的 `video` / `finder` |

「系统插件（`Source`）」和「聊天插件（`ProactivePlugin`）」其实是**同一类东西的两个侧面**：前者是全局设置、Key 和健康状态，后者是按聊天挂载和行为。现在却是两套互不相干的类层次，于是地图只能用 `reply_tool = True` 硬塞进一个叫 Proactive 的基类。

---

## 2. 目标架构

### 2.1 分层（依赖只能向下）

```
 L5  app       main · bootstrap · pipeline · scheduler · understand · chat(回复/裁判/群聊总结)
 L4  features  content(链接) · files · emoji(挑选/冷却/send_sticker) · memory · skills · maps
               · news · weather · market · path
 L3  readers   web(通用文章) · bili · zhihu · weibo · xhs · douban · douyin · toutiao · tencent_news · finder
 L2  media     videos(压缩+视频模型) · images(识别+看图) · emoticons(表情包文件/校验/打标) · docs · stt
 L1  infra     net(HTTP/SSRF/UA/cookie) · markup(页面解析) · textutil(文本工具) · runtime(Cache/Steps/media 路径/原子写/健康记录)
               · llm(单轮调用/清洗) · reply_steps · weblogin(+web_login.m)
 L0  core      paths · log · notify · config(加载/合并/按聊天取值) · store · schema · lunar · cron · pb
     ai/       (已是独立底层包，不动)
 ─────────────────────────────────────────────────────────────
 transport/    只依赖 L0–L2（表情包改走 media/emoticons，聊天视频设置改走 media/videos）
 panel/        L6，最高层：可以往下 import L0–L5 和 transport，只是不得 import wxbot.transport.local；
               wxbot/ 里任何模块都不得 import panel
```

**规则**：上层可以 import 下层，反过来一律不行；同层之间尽量不互相 import。下层需要上层的东西时，靠**注册**（上层把自己登记进下层的注册表），不靠 import。注册由唯一的 `app/bootstrap.py` 统一完成（见 2.10）。

几个容易放错层的模块，归属按实际调用方来定：

| 模块 | 放在 | 理由 |
|---|---|---|
| `llm.py` 的 `complete`、`structured`、`decide_predicates`、`_clean`、`MEMBERS_HEAD`、`members_note` | L1 `infra/llm.py` | 只依赖 `ai` 和 `log`；被 L2（看图、视频）、L3（B 站字幕）、L4（content、files、emoji、memory）调用。`members_note` 被 memory、pipeline、scheduler 共用 |
| `llm.py` 的 `reply`、`generate`、`judge`、`summarize`、`build_input`、`finish`、`wechat_emoji`、`EMOJI_HINT`、`policy` 等 | L5 `app/prompts.py` | 拼聊天历史、群聊裁判、微信表情替换，只有 pipeline 和 scheduler 用。`generate` 只有 scheduler 调用（插件拿到的是运行时传进来的 `scheduler.generate`，不是 import），而且依赖 `EMOJI_HINT` → `finish` → `wechat_emoji` 这一串，跟 `reply` 放在一起 |
| `llm.WEEKDAYS` | 删掉 | 与 L0 的 `lunar.WEEKDAYS` 重复；`memory` 改用 `lunar.WEEKDAYS`（weather 已经在用） |
| `reply_steps.py` | L1 | 只依赖 `paths`、`log` 和 `update_live`，跟 `Steps` 同属步骤追踪设施；L4 的工具和面板的 `chat_view` 都读它 |
| `weblogin.py` + `web_login.m` | L1 | 只依赖 `paths`，被 L3 的 weibo、zhihu 调用 |
| `notify.py` | L0 | 被两套 transport 和 pipeline 调用 |
| 健康记录（现 `sources.tracking` / `record`） | L1 `infra/runtime.py` | L2 的 `media/videos` 要用 `@tracking("video")`。`Configurable` 切片只声明要不要记，面板负责读出来展示 |
| 表情包的存储、MD5 校验、视觉打标 | L2 `media/emoticons.py` | transport 有 8 处 import emoji（`emoticon`、`source`、`stickers`、`media`、`send` 都在用）。拆下去以后 transport 对它的依赖就是顺向的 |

### 2.2 目录结构

```
wxbot/
  core/        paths.py log.py notify.py config.py store.py schema.py(Field / Configurable / Auth + 注册表)
               lunar.py cron.py pb.py
  infra/       net.py markup.py textutil.py runtime.py llm.py reply_steps.py weblogin.py web_login.m
  media/       videos.py images.py emoticons.py docs.py stt.py
  readers/     sites.py(Reader / Post / Describe + 站点设置)  web.py  bili.py  zhihu.py  weibo.py
               xhs.py  douban.py  douyin.py  toutiao.py  tencent_news.py  channels.py(视频号)
  features/    __init__.py(ChatAttachable / ToolProvider / Pusher + 注册表)
               links.py(读链接的编排：预读、简介、read_link)  files.py  emoji.py  memory.py  skills.py
               maps/(amap.py google.py common.py)  news.py  weather.py  market.py  path.py
  app/         bootstrap.py main.py pipeline.py scheduler.py understand.py prompts.py housekeeping.py
  transport/   (结构不变)
```

6 个子包全部建，分层直接体现在目录上。**跟着迁移步骤逐个建**，不一次性全搬：第 1 步建 `core/`、`infra/`，第 2 步建 `media/`，第 3 步建 `readers/`、`features/`，`app/` 随之收尾。用 `git mv` 搬文件，`git log --follow` 能接上历史（仓库 2026-12-04 刚压成一个提交，可丢的历史本来就不多）。每一步都要同步改测试里 `patch("wxbot.links....")` 这类路径，工作量不小，但都是机械替换。

`ai/`、`transport/`、`pipeline` / `memory` / `scheduler` 的内部逻辑基本不用动，要动的主要是它们**依赖谁**。

### 2.3 拆分：三个「两面派」模块一分为二

| 现在 | 拆成 | 说明 |
|---|---|---|
| `sites.py` | `infra/net.py` + `infra/markup.py` + `infra/textutil.py` + `infra/runtime.py` + `media/images.py`（看图）+ `readers/__init__.py`（Reader / Post） | 编排部分移到上层，`sites` 这个名字不再保留 |
| `links.py` | `infra/net.py`（`_request`、`resolve_url`、`get_bytes`、`_public`、cookie）+ `readers/web.py`（通用文章抽取：`extract`、`article_text`、公众号）+ `features/links.py`（fetch / describe / read_link 编排） | `net` 的 UA 不再反查 `sources`，改由各 Reader 把 `host → ua` 登记进 `net` 的注册表 |
| `channels.py` | `media/videos.py`（压缩、视频模型、内容缓存、聊天视频）+ `readers/channels.py`（视频号卡片） | 聊天视频走 `media/videos` 加 transport 提供的下载函数，不再算到视频号头上 |
| `llm.py` | `infra/llm.py`（通用单轮调用）+ `app/prompts.py`（回复、裁判、群聊总结） | 见 2.1 的归属表 |
| `emoji.py` | `media/emoticons.py`（文件、校验、打标）+ `features/emoji.py`（挑选、冷却、`send_sticker` 工具） | transport 只依赖前者 |

### 2.4 融合 1：按 `id` 关联的切片协议，取代 Source + ProactivePlugin + 多处注册

**不做一个 7 个字段的大 `Feature` 类。** 那样定义它的模块就得认识所有机制的类型，成为新的耦合中心。改成几个窄的切片，消费方只依赖自己那一面：

| 切片 | 内容 | 谁消费 |
|---|---|---|
| `Configurable` | 名字、分类、全局设置 Schema、`auth`（Key 粘贴 / 扫码 / Cookie，`check()`、`logout()`）、要不要记健康状态 | `validate_config`、系统设定页 |
| `ChatAttachable` | 每个聊天的设置 Schema、默认开不开 | 聊天插件页、`config.chat_*` |
| `ToolProvider` | 给回复模型的工具（地图、技能、read_link） | `pipeline` |
| `Pusher` | 主动推送（新闻、天气、行情、PATH） | `scheduler` |
| `Reader` | 内容来源（站点） | `content` |

- **切片是轻量的 frozen dataclass，不是厚重的类。** 原本是纯函数的爬虫和工具保持纯函数，切片里只放对它们的引用。
- **同一个功能的几个切片共用一个 `id`，写在同一个文件里。** 例如 `maps/amap.py` 同时注册 `Configurable("amap", …)`、`ChatAttachable("amap", …)`、`ToolProvider("amap", …)`。面板按 `id` 把系统设定页上的 Key 和开关状态，与聊天插件页上的挂载卡片关联起来。地图从此只在一个文件里，`_maps.py` 这样的适配层可以删掉。
- **注册表做一致性检查。** 名字和分类放在 `Configurable` 上（没有设置的功能，由 `ChatAttachable` 自带）。同一个 `id` 的几个切片，名字或分类冲突就在启动时报错。
- **站点设置跟着各自的 Reader 走。** 例如小红书的字段在 `readers/xhs.py` 里，用 L0 的 `core/schema` 声明一个 `Configurable`，L3 不需要 import L4。TOML 路径改成 `[links.xhs]`（见 2.6）。

**切片按层归位**：谁要用，就放在不高于所有使用者的那一层。

| 放在 | 定义的切片和注册表 | 为什么在这层 |
|---|---|---|
| L0 `core/schema.py` | `Configurable`、`Auth`，以及全局设置的注册表 | L0 的 `validate_config`、L2 的 `media/videos` 和 `media/stt`、L3 各站点的设置和扫码登录都要用。`Auth` 里只放 `check`、`logout` 这类回调，放在 L0 没问题 |
| L3 `readers/__init__.py` | `Reader`、`Post`，以及站点注册表 | L3 的各站点和 L4 的 `content` 要用 |
| L4 `features/__init__.py` | `ChatAttachable`、`ToolProvider`、`Pusher` | 都是按聊天挂载的行为，只有 L4 和 L5 用 |

一条硬规则：这三个文件只定义协议和注册表，**不 import 任何具体功能**；收集交给 `app/bootstrap.py`（见 2.10）。

### 2.5 融合 2：Reader 协议补齐钩子，`content` 不再认识任何站点

`links` 里现在所有的 `if bili` / `if zhihu` 都改成 Reader 上的可选钩子：

| 钩子 | 取代的特判 |
|---|---|
| `extract(url, page)` | 现在靠「模块里有没有叫 `extract` 的函数」隐式路由，`tencent_news` 只好改名 `extract_rain` |
| `fetch(url, cfg)` | 已有 |
| `media_summary(res, cfg, steps)` | B 站字幕简介 / 短视频、小红书和微博的视频或图片（现在 `describe` 里 140 行嵌套闭包） |
| `summary_prompt(res)` | 知乎问题切换成问答 Prompt |
| `after_fetch(res)` | B 站 Cookie 失效检测（`bili.cookie_error`、`on_cookie_error`） |
| `media_keys(res)` / `read_label(res)` | 已有，统一挂到协议上 |

`features/content.py` 只剩一个通用循环：找 Reader → fetch → 若有 `media_summary` 就调 → 写简介。

**`Post` 提供 `media_summary` 的默认实现，公共流程不散回各站点。** 小红书、微博、知乎、头条、腾讯新闻现在共用 `links.describe` 里的 `post_media`：先试短视频，再试看图，配文短于 `SHORT_CAPTION` 就不写文字简介（防止模型凭标签编内容），并把 `Skipped` 记进步骤。

- 这段流程放进 `readers/__init__.py` 里 `Post` 的默认 `media_summary(res, llm_cfg, cfg, chat, local_id, allow_video, steps)`，往下调 `media/videos` 和 `media/images`。
- 5 个图文 / 短视频站点仍然只填声明式的 `Post(...)`，只有 B 站覆盖自己的 `media_summary`（字幕 → 短视频 → 长视频不下载）。
- 先定好返回约定，比如 `(简介, 视频路径, 失败原因)`。现在 `post_media` 靠 `describe` 里闭包共享的 `notes` 和 `attempt` 传递这些，搬出来以后要显式化。

### 2.6 融合 3：配置 Schema 只保留一份

`core/schema.py` 定义 `Field(path, type, default, min, max, label, help, per_chat, flat_alias, check)`。字段表的真正价值是**前后端同源**：默认值、类型和范围校验、面板写回、前端表单渲染，都用同一份元数据。

- core 和每个 `Configurable` / `ChatAttachable` 切片声明自己的字段，由 bootstrap 汇总成一张表。
- **不做成迷你 Pydantic。** 约八成配置项是标准的标量或列表，靠 `Field` 的类型和范围就能覆盖。剩下两成是多态或跨字段的逻辑，交给 `Field` 和 `Schema` 上可选的 `check: Callable[[Any], None]` 钩子写成普通代码，例如：
  - `[models.<role>].use` 的引用环检测；
  - `[plugins.path].windows` 的时间窗语法。

  这样 `core/schema.py` 能控制在 150 行左右。跨字段约束前端表单本来就用不上，硬做成表达式 DSL 只会造出难读的迷你 Pydantic。
- **只内建一种复合类型 `bool_or_table`**：「写成 bool 就是开关，写成表就是覆盖」，如 `[chat_profiles.<chat>.plugins.<id>]`、`[chat_profiles.<chat>.emoji]`。十几行代码，其余特殊规则全进 `check` 钩子。
- **配置格式一次性理顺：站点设置改用二级子表 `[links.<site>]`，`[channels]` 拆成 `[video]` 加 `[links.finder]`。**
  - 现在 `[links]` 下平铺了 49 个键，逼出了 `sources.py` 里 `prefix` / `keys` / 「没写前缀的认领剩下的键」这套绕弯的认领逻辑。`[channels]` 的 19 个键里，除了 `finder_enabled`，都是通用的视频理解设置。
  - 改成 `[links.xhs] enabled = true`、`images = true` 这样，每个 `Configurable` 恰好对应一个 TOML 表路径，`prefix` 认领逻辑整段删掉。`[links]` 自己只留通用键（`enabled`、`max_chars`、`timeout_seconds`……）。
  - 选二级子表，不选在顶层平铺 `[xhs]`、`[zhihu]`：顶层已经有 `[plugins.<id>]`、`[models.<role>]`、`[providers.<id>]` 这种二级惯例，顶层命名空间也更干净。
  - 迁移：按 no-legacy-compat，用 `tomlkit` 写一次性脚本转换本机的 `config.local.toml`，注释完整保留，不留兼容读取。目前本机只有 3 个相关键（`[channels] max_duration_seconds`、`[links] zhihu_question_answers`、`bili_enabled`），`[chat_profiles]` 里也没有按聊天覆盖 `links` 或 `channels` 的写法。真正的成本在约 15 个测试文件里的配置字典，以及 `config.toml` 里注释和默认值的重排。
  - 放在第 4 步和 Schema 一起做，让路径只变一次。
- `validate_config`（现 231 行手写分支）改成遍历这张表。`config` 不再需要 import `plugins`、`emoji`、`transport`，**环从根上断开**。
- 面板保存（`save_chat_config` 的 170 行 if/elif）改成按表应用。`_FLAT_SHADOWS` 就是 `flat_alias`。
- 前端通过 `/api/agent/schema` 拿这张表，`schema.js` 里手写的字段、范围和 `FLAT` 都删掉。

### 2.7 面板

- **后端** `panel/agent_panel.py`（1,479 行）按资源拆开：`panel/api/{config,chats,memory,reminders,features,skills,models,stickers}.py`，加 `panel/toml_edit.py`（`_sync` / `_toml_item`，这部分设计本身没问题，只是挪个位置）。`server.py` 的路由表从各模块的 `ROUTES` 汇总。
- **前端只拆文件，先不改 ES modules。** `config.js`（2,256 行）拆成 `widgets/`（表单控件）、`nav.js`（折叠和推页动画）、`autosave.js`、`qr.js`、`contacts.js`、`logos.js`（约 23KB 品牌 SVG）。新文件照现在的做法加进 `index.html` 的 `<script>` 列表，表单改由后端的 Schema 驱动。这两步就能解决前端维护痛点的大部分。
- 不改 ES modules 的原因：
  1. `server.py` 的 `STATIC` 白名单是用正则从 `index.html` 的 `<script src>` 里提取的。改 ESM 后 `index.html` 只剩一个入口，其他模块的请求会全部 404，静态路由要重写。
  2. 测试里有 24 处调用 `run_ui_js`，分布在 11 个文件。ESM 的静态 `import` 会先于入口顶部挂上的 `document` / `window` 桩求值，测试要用到的内部函数也都得被迫 `export`。
  3. `test_panel_server.py` 已经有 `test_scripts_load_one_by_one_in_page_order`，在 Node 的 `vm` 里按顺序逐个执行脚本，加载顺序问题已经有测试兜着。

  脚本里多余的 `typeof x === "function"` 判断直接删掉就行。

### 2.8 依赖与打包

**不按进程分组，也不改启动命令。** 两个 `.app` 启动器（`scripts/launcher.c`、`scripts/panel_launcher.c`）里写死的是 `uv run -q <脚本>`。`install.sh` 刻意在源码没变时不重编，因为重编、重签以后，macOS 绑在签名上的「完全磁盘访问」和「文稿文件夹」授权会失效，要手动重新授权。分组的方案还有一个坑：两个 KeepAlive 进程用不同的组跑 `uv run`，会往同一个 `.venv` 里互相装、卸依赖。

做法：

- 全部运行时依赖（含 `frida==17.26.3`、`pilk`、`trafilatura`、`pypdf`、`segno`……）放进 `pyproject.toml` 的 `[project.dependencies]`；测试和开发依赖放进 `[dependency-groups] dev`；生成一份 `uv.lock` 并提交。
- 删掉 `monitor.py`、`panel/server.py`、`tests/run.py`、`derive_image_key.py` 脚本头里的 `# /// script` 块。启动器、`setup.sh` 和 LaunchAgent 原有的 `uv run -q monitor.py`、`uv run -q panel/server.py serve` 一字不改，不用重编，授权全部保住。两个进程共用同一个锁定的 `.venv`。
- 同时把 `monitor.py`、`panel/server.py`、`tests/run.py` 第一行的 shebang 从 `#!/usr/bin/env -S uv run --script` 改成 `#!/usr/bin/env -S uv run`（`derive_image_key.py` 没有 shebang）。留着 `--script` 的话，uv 会把文件当独立脚本跑、不读 `pyproject.toml`，直接执行 `./tests/run.py` 会进入一个没装依赖的环境。改完用 `./tests/run.py` 实际跑一次确认。
- 「面板不得引入 `local.sender`」本来就不靠环境里没装 frida：`test_imports_without_the_bots_sender` 是用 `sys.modules['frida'] = None` 在内存里模拟缺包，它本身就跑在装了 frida 的测试环境里。所以统一一个 `.venv` 不影响这条隔离；分层测试再加一条断言「`panel/` 不得 import `wxbot.transport.local`」，双重保险。

要注意的三点：

- `uv run` 默认会带上 `dev` 组，测试依赖也会装进运行环境。无害，但心里要有数。
- 以后改了 `pyproject.toml` 却忘了更新 `uv.lock`，下次启动时 uv 会自己重新锁定，可能需要联网。提交时记得把 `uv.lock` 一起更新。
- 环境会从 uv 缓存搬到项目里的 `.venv`。首次启动要下载 frida 等依赖、重建环境，会慢一些。

### 2.9 守住结构：加一个分层测试

`tests/test_layers.py` 解析所有 import，断言两件事：

1. 没有向上的 import。`panel/` 按 L6（最高层）处理：可以往下 import L0–L5 和 `transport`，只禁止 import `wxbot.transport.local`；反过来，`wxbot/` 里任何模块都不得 import `panel`。面板现在实际就 import 了 `understand`、`housekeeping`（L5）、`memory`（L4）、`stt`、`channels`（L2）、`reply_steps`（L1）和 `transport.base`，原先「只通过 L4 和 L0」的限制不符合实际，也没有必要。
2. 没有函数内 import，或者只出现在一份**只减不增**的白名单里。

重构期间白名单逐步清零；之后谁再写出反向依赖，测试就会失败。没有这一步，几个月后又会长回现在的样子。

### 2.10 注册表：唯一的启动入口

如果各个注册表（`net` 的 UA 表、`readers`、`core/schema`、`features`）分别由 `main.py` 和 `panel/server.py` 去 import、去填，会有两个问题：

- 两份清单早晚会改漏一份。
- 单元测试或离线脚本直接调用 `validate_config(cfg)`、`net.request_text(url, ua=None)` 时，注册表是空的，会悄悄退化：用错 UA，或者漏掉没加载的配置段的校验。

做法：

- `app/bootstrap.py` 提供幂等的 `load_all()`，这里维护**唯一一份**内置 readers 和 features 的模块清单。`main.py`、`panel/server.py`、`tests/run.py` 都调用它。
- L0–L4 的模块在顶层绝不向上 import，这条硬规则不变。
- `validate_config`、`content.fetch` 这类入口检查注册表是否已经加载，没加载就 `raise RuntimeError("registries not loaded: call bootstrap.load_all()")`。**不用 `assert`**，因为 `python -O` 会把它去掉。
- 检查的对象是「注册表已加载」，不是「这个 host 已注册」。没注册的普通网站本来就该用默认 UA，这是正常行为。

---

## 3. 迁移步骤

每一步都能单独合并，合并时测试全绿。按 [no-legacy-compat] 的约定，模块搬家后直接改所有 import，不留转发用的兼容层。

| 步 | 内容 | 消掉什么 | 风险 / 工作量 |
|---|---|---|---|
| 1 | **分层测试**（先带白名单）+ `app/bootstrap.py`；拆 `sites` → `infra/markup`、`infra/textutil`、`infra/runtime`（含健康记录）；把 HTTP 从 `links` 抽到 `infra/net`，加 UA 注册表；`llm` 的通用部分 → `infra/llm`；`reply_steps`、`weblogin` → infra，`notify` → core | 爬虫和 `sites` 里 50 处延迟 `import links/channels` 的大部分；`sites↔links` 的环；各层 → `llm` 的反向依赖 | 低 / 中。纯搬家，行为不变 |
| 2 | `media/`：`channels` 的引擎 → `media/videos`，`sites.summarize_images` → `media/images`，表情包的存储、校验、打标 → `media/emoticons`；视频号 → `readers/channels` | `sites→channels/llm`、爬虫→`channels`、transport→`emoji` / `channels` | 低 / 中。表情包拆分涉及 transport 的 8 处 import |
| 3 | `readers/` 包、Reader 协议钩子、`Post` 的默认 `media_summary`；`links` 余下部分 → `readers/web` + `features/content` | `links` 里的 B 站、知乎特判，`extract_rain` 这种命名约定，140 行的 `describe` | 中 / 中。`describe` 的行为要靠现有测试兜住 |
| 4 | `core/schema` + 声明式字段（带 `check` 钩子和 `bool_or_table`）；`validate_config`、面板保存、前端表单都改由它驱动；配置改成 `[links.<site>]` + `[video]` + `[links.finder]`，附一次性转换脚本 | `config→plugins/emoji/transport` 的环；配置维护三份；`sources.py` 的 `prefix` 认领逻辑 | 中 / 大。字段要逐个迁移，可以按配置段分批做；本机配置只需转 3 个键，测试约 15 个文件要改配置字典 |
| 5 | 切片协议（`Configurable` / `ChatAttachable` / `ToolProvider` / `Pusher` / `Reader`）取代 `Source` + `ProactivePlugin`；地图、站点设置各回各的文件 | 两套插件概念，地图分在三处 | 中 / 中。面板的两个页面要改成按 `id` 读同一个注册表 |
| 6 | 面板后端按资源拆分；前端拆 `config.js`（`logos.js`、表单控件等），不改 ES modules | 两个巨石文件 | 低 / 中 |
| 7 | `pyproject.toml`（运行时依赖统一放一处，`dev` 组放测试依赖）+ `uv.lock`；删掉 4 个脚本头的 `# /// script`，3 个 shebang 去掉 `--script` | 依赖列表漂移，版本没锁 | 低 / 小。启动命令不变，`.app` 不用重编，授权保留；首次启动要重建 `.venv` |

**建议的顺序是 1 → 2 → 3**：这三步完成后环基本就断了，延迟 import 也会从 108 处降到个位数（启动组装集中在 `bootstrap`，那里本来就该按需 import）。第 4、5 步是收益最大、也最费工夫的「融合」，等前三步把边界理清以后再做会顺很多。第 6、7 步跟其他步骤独立，什么时候做都行。

## 4. 不需要动的地方

- `ai/`：已经是干净的底层包，统一处理 14 家厂商和 4 种模态。
- `transport/` 的两套实现：结构合理，只需要收紧依赖（表情包改走 `media/emoticons`，视频设置改走 `media/videos`）。
- `pipeline`、`memory`、`scheduler` 的内部逻辑：它们的问题只在依赖了谁，不在自身。
- `pb.py`、`wxcrypto.py`、`livedb.py` 这些协议层的「轮子」：造得值，保留。

## 5. 修订记录

**2026-12-10**：并入讨论定下的六条意见。

1. `llm.py` 拆成两半：通用单轮调用下沉到 L1 `infra/llm.py`，聊天相关的放进 L5 `app/chat.py`。`reply_steps` 改放 L1。原方案把两者整块放在 L5，会让 L2–L4 反向依赖它们。
2. 表情包的存储、校验、视觉打标拆到 L2 `media/stickers.py`，让 transport 的依赖变成顺向。补上 `weblogin`（L1）、`notify`（L0）和健康记录（L1 `infra/runtime`）的归属。
3. 打包：运行时依赖统一放进 `[project.dependencies]`，删掉脚本头的 `# /// script`，启动命令一字不改。原来按进程分组的方案会让两个进程在同一个 `.venv` 里互相装卸依赖，改启动命令还要重编 `.app`、丢掉 macOS 授权。
4. 新增唯一的启动入口 `app/bootstrap.py: load_all()`；注册表没加载就 `raise`，不用 `assert`。
5. `Post` 提供 `media_summary` 的默认实现，只有 B 站自己覆盖；返回约定要显式化。
6. Schema 留 `check` 钩子，不做成迷你 Pydantic；`Field.path` 保持现有的 TOML 路径，用户配置文件不用迁移（收回「站点设置搬到 `[xhs]` 段」的提议）。

**2026-12-10（第二轮）**：

1. 6 个子包全部建，跟着迁移步骤逐个建，不一次性全搬。
2. Feature 拆成按 `id` 关联的切片协议（`Configurable`、`ChatAttachable`、`ToolProvider`、`Pusher`、`Reader`），切片是轻量的 frozen dataclass；注册表检查同一 `id` 的名字和分类一致。原 2.4 的待定项就此定下。
3. **推翻第一轮第 6 条「TOML 路径不变」**：站点设置改为 `[links.<site>]`，`[channels]` 拆成 `[video]` + `[links.finder]`，删掉 `prefix` 认领逻辑；用一次性 `tomlkit` 脚本转换本机配置，放在第 4 步做。
4. Schema 内建 `bool_or_table` 这一种复合类型，其余特殊规则进 `check` 钩子。
5. 前端只拆文件、由 Schema 驱动表单，先不改 ES modules。
6. 打包方案不变。更正 2.8 里的一句错误说法：面板与 frida 的隔离靠的是测试在内存里模拟缺包，不是环境里没装。

**2026-12-10（第三轮）**：

1. 切片按层归位：`Configurable` 和 `Auth` 放 L0 `core/schema.py`，`Reader` 和 `Post` 放 L3 `readers/__init__.py`，`ChatAttachable`、`ToolProvider`、`Pusher` 放 L4 `features/__init__.py`。修正了原文「站点用 L0 声明 `Configurable`」和「`features/__init__.py` 定义全部切片」两处说法的矛盾。
2. `llm.generate` 改放 L5 `app/chat.py`；`MEMBERS_HEAD`、`members_note` 改放 L1 `infra/llm.py`；`llm.WEEKDAYS` 与 `lunar.WEEKDAYS` 重复，直接删掉，memory 改用 `lunar.WEEKDAYS`。
3. 分层测试把 `panel/` 按 L6 处理：可以往下 import L0–L5 和 transport，只禁止 `wxbot.transport.local`；`wxbot` 不得反向 import `panel`。
4. 第 7 步同时把三个入口的 shebang 去掉 `--script`。

## 6. 实施记录

### 第 1 步（2026-12-10，分支 `refactor/layers-step1`）

**做了什么**

- `core/`：`paths`、`log`、`notify`、`config`、`store`、`lunar`、`cron`、`pb` 搬入。`paths.ROOT` 多上一层目录。
- `infra/`：
  - 从 `sites` 拆出 `net`（主机匹配、cookie、UA、`download_mp4`）、`markup`（`<meta>`、`strip_html`、`div_inner`、`js_object` 等）、`textutil`（`text_length`、`format_ts`、`format_size`、`sample_text`、`short_hash`）、`runtime`（`Steps`、`Cache`、大小上限、media 路径、原子写、live 文件）。
  - 从 `links` 拆出 HTTP 底座（`_request`、`request_text` / `json`、`resolve_url`、`get_bytes`、SSRF 检查）进 `net`。
  - 从 `llm` 拆出 `complete`、`structured`、`decide_predicates`、`_clean`、`members_note` 进 `infra/llm`。
  - 健康记录（`record`、`tracking`、`forget_error`、`HEALTH_KEY`、`set_store`）从 `sources` 搬进 `runtime`，**改成按 id 传**（`runtime.record("files", …)`），因为 L1 不认识 `Source` 对象。
  - `reply_steps`、`weblogin` 和 `web_login.m` 整体搬入。
- `llm.py` 的剩余部分改名为 `prompts.py`（暂时平铺，第 3 步后随 `app/` 一起搬）。`llm.WEEKDAYS` 删掉，改用 `lunar.WEEKDAYS`。
- `bootstrap.py`（暂时平铺）的 `load_all()` 把各站点 Reader 的 UA 表装进 `net.set_ua_lookup`。`monitor.py`（经 `main`）、`panel/server.py`、`tests/run.py` 都调用它；没调用就发请求会 `raise RuntimeError`。
- `tests/test_layers.py`：分层规则和一份只减不增的白名单（每条注明哪一步消除它）。
- 函数内的延迟 import 从 108 处降到 46 处，其余的都已提到顶层，或随模块搬家而消失。剩下的 46 处里：
  - 有意保留的 26 处：`main`、`bootstrap` 的启动组装 20 处，transport 按运行时选实现 6 处（只有 local 才加载 frida）。
  - 另外 20 处在白名单里，注明了由第 2–5 步消除：transport → `emoji` / `channels`、爬虫 → `links.extract`、`core.config` → `plugins` / `emoji` / `transport`、`bili` → `sources`。
- 依赖环从 20 个模块缩到 12 个，剩下的靠 `core.config → plugins/emoji/transport`（第 4 步）、爬虫 → `links.extract`（第 3 步）、`bili → sources`（第 5 步）这几条边维持。

**和原计划不同的命名**

- `infra/html.py` 改叫 `markup.py`，文本工具另放 `textutil.py`：`html` 和标准库同名，代码里已有 7 个文件 import 标准库 `html`、8 处变量叫 `html`；`text` 更是有 150 处局部变量和参数。
- `app/chat.py` 改叫 `app/prompts.py`：`chat` 是全库最常见的参数名（283 处），函数一带这个参数，模块名就会被遮住。
- `sites.py` 暂时保留，只剩各站点共用的上层部分：`[links]` 设置（`DEFAULTS`、`settings()`，原在 `links`）、看图 / 视频简介、`Reader` / `Post`。第 3 步它变成 `readers/__init__.py`。

**检查过的**

- 560 个离线测试全过（含新增的 3 个分层测试）。
- `ruff` 的 F 类检查全过。
- `monitor.py --version` 和 `monitor.py transport` 正常。
- 面板在 worktree 里起在 8799 端口，`/agent` 和几个 API 都返回 200；`?days=abc` 返回 400 JSON。
- 正在运行的 bot 和面板（main 目录）没有动过。

**一个要留意的坑**

把函数内 import 提到顶层时，如果写成 `from .source import account_dir`，名字会在导入时绑死，测试再 patch 模块属性就失效了，而且读到了本机真实的微信账号目录（只读）。凡是测试会 patch 的名字，都改成经由模块访问（`source.account_dir()`）。

### 第 2 步（2026-12-10，同一分支）

**做了什么**

- `media/`（L2）：
  - `images`、`docs`、`stt` 搬入。
  - `channels` 的视频引擎拆成 `media/videos.py`：压缩、视频模型、内容缓存，以及聊天视频的后台简介。
  - `emoji` 的表情包媒体部分拆成 `media/emoticons.py`：解析 XML、下载解密、`data/media` 里的文件、视觉打标。`emoji.py` 只留回复模型的 `send_sticker` 工具、冷却和回复文本清理。
  - `sites.summarize_images` 并进 `media/images`。它改成接收调用方传入的 `[links]` 设置，不再自己去 `sites` 取，否则 L2 又会往上依赖 L3。
- `readers/channels.py`（L3）：只剩视频号卡片的读取（`summarize`、`describe`），模块名沿用 `channels`，「Channels」就是视频号的英文名。
- transport 不再往上依赖：
  - 表情包改走 `media/emoticons`，视频设置改走 `media/videos`。
  - 本地 transport 解析小程序卡片原本要遍历站点 Reader 的 `WeApp` 表（往上依赖 L4），现在改由 `transport.base.set_weapp_resolver` 接收，和 UA 表一样由 bootstrap 装入。
- 白名单里第 2 步的条目全部删掉。延迟 import 从 46 处降到 42 处。原来 12 个模块的大环拆成两个互不相连的小环：
  - `config` / `plugins` / `skills` / `maps` / `transport`，第 4 步处理；
  - 爬虫 / `links` / `sources`，第 3 步处理。
- 560 个测试全过，`ruff` 全过。

**和原计划不同的命名**

- `media/video.py` 叫 `media/videos.py`：`video` 有 16 处局部变量和参数。
- `media/stickers.py` 叫 `media/emoticons.py`：`pipeline._deliver_stickers` 有个参数就叫 `stickers`，函数里还要调用这个模块，会被遮住。「emoticon」也正是微信给表情包用的名字（`emoticon.db`）。
- `readers/finder.py` 叫 `readers/channels.py`：`finder` 有 15 处局部变量。

**工具上的一个教训**

拆分脚本最初用一张全局表记录「哪个名字搬去了哪里」。第 2 步同时拆 `channels` 和 `sites`，两边都有 `settings` 和 `summarize_video`，后处理的覆盖了先处理的，把 `channels` 里的引用错指到了 `sites`。测试当场抓到。我把工作区恢复到第 1 步的提交，改成按来源文件分别解析后重做。第 1 步没有同名情况，不受影响。

### 第 3 步（2026-12-10，同一分支）

**做了什么**

- 8 个站点模块（bili、zhihu、weibo、xhs、douban、douyin、toutiao、tencent_news）搬进 `readers/`。原来的 `sites.py` 也搬进来，作为站点共用的部分。
- `links.py` 拆成两半：
  - `readers/web.py`（L3）：普通网页和公众号文章的读取与正文抽取。原来的 `_get`、`_body` 改成公开的 `get_page`、`article_text`，站点读不懂页面时退回调用后者。
  - `features/links.py`（L4）：预读、简介、`read_link` 工具，以及「先问站点、再按普通网页读」的分派。
- 站点分派改成显式声明：Reader 上的 `fetcher="fetch"`、`parser="extract"` 写明用模块里哪个函数，调用时再按名字取，测试的 `patch.object(zhihu, "fetch")` 照样生效。原来靠「模块里有没有叫 `extract` 的函数」隐式分派，腾讯新闻只好把函数叫 `extract_rain` 来躲开，现在改回了 `extract`。
- `links` 里的站点特判全部改成 Reader 钩子，`features/links.py` 不再 import 任何具体站点：
  - `media_summary`：B 站的「字幕 → 短视频 → 长视频不下载」。
  - `after_fetch`：B 站 Cookie 失效检测，并立即触发续期。
  - `summary_prompt`：知乎问题改用问答 Prompt，上限 300 字（Prompt 也搬进了 `zhihu.py`）。
  - `read_link`：B 站视频在 `read_link` 回答里的字段和提示。
- `Post` 有了默认的 `media_summary` 和 `read_link_view`：「先试视频、再试看图、配文太短不写文字简介」和图文贴的 `read_link` 提示都在这里，5 个图文站点只填声明。原来 `describe` 里共享的 `notes` / `failures` / `attempt` 闭包，改成显式的 `sites.Describe` 对象传给钩子。
- 效果：
  - `describe` 从约 140 行降到约 60 行。
  - 白名单里第 3 步的条目全部删掉，爬虫和 `links` 之间的环消失。
  - 剩下两个小环：`bili ↔ sources`（第 5 步）和 `config` 那组（第 4 步）。
  - 延迟 import 降到 39 处。
- 560 个测试全过，`ruff` 全过。

**和原计划不同的命名**

- 站点共用的 `Reader` / `Post` / 设置没有放进 `readers/__init__.py`，而是 `readers/sites.py`。原因有两个：一是站点模块从自己所在包的 `__init__` 里 import 并不顺手；二是模块不改名，各站点原有的 `sites.X` 写法都不用动。`base` 这个名字有 31 处局部变量，也排除了。
- 编排部分叫 `features/links.py`，不叫 `content.py`：`content` 有 19 处局部变量，而且 `links` 这个名字原本就是它的。

### 第 4 步 · 第一批（4a）：声明式校验，切断 config 的环

第 4 步按配置段拆成三批，各自提交：

- **4a**：Schema 与校验（本批）。
- **4b**：配置格式改成 `[links.<site>]` + `[video]`。
- **4c**：面板保存和前端共用这份 Schema。

**4a 做了什么**

- `core/schema.py`（约 150 行）：
  - `Field`：类型（bool / num / str / strlist / table / bool_or_table）、上下限，以及写特殊规则的 `check` 钩子。
  - `Section`：一个配置表的字段、默认值，加整表的 `check`；`per_chat` 指明会话可以在 `[chat_profiles.<chat>]` 里覆盖哪张表，`per_chat_bool` 表示会话也可以只写 true / false 当开关。
  - 注册表，以及 `register_check`（对整份配置的检查）。
  - 没加载完就校验会 `raise`，避免漏检。
- 配置表由它们的主人模块各自登记：
  - `core/config.py`：`[reply]`、`[llm]`、`[group]`、`[summary]`、`[proactive]`；
  - `transport/base.py`：`[wechat]`；
  - `media/stt.py`：`[stt]`；
  - `media/emoticons.py`：`[emoji]`，带默认值；
  - `files.py`：`[files]`；
  - `memory.py`：`[memory]`；
  - `maps`：`[amap]`、`[google_maps]`；
  - `plugins`：`[plugins]` 和各会话的插件表，用 `register_check` 登记。
- `validate_config` 从约 230 行降到约 50 行，只保留 `config` 自己的部分：整体结构、`[models]`、各会话 profile 里的单项、旧键迁移提示。
- `config` 不再 import `plugins`、`emoticons` 和 `transport`：
  - `plugin_global_cfg`、`chat_attached_plugins`、`chat_plugin_cfg` 搬进 `plugins/__init__.py`，它们本来就是插件自己的事；
  - `chat_emoji_cfg` 的默认值改从注册表取。
- `bootstrap.BUILTIN` 是这些登记模块的唯一清单，`load_all()` 按清单 import，然后才允许校验。
- 效果：
  - `config` / `transport` 那组环消失，剩下 `maps / plugins / skills` 三个同层模块（第 5 步），和 `bili ↔ sources`（第 5 步）。
  - 延迟 import 降到 31 处。
  - 新增 `tests/test_schema.py`，测试共 565 个，全过。

**和计划不同之处**

`Configurable` / `Auth` 还没有放进 `core/schema.py`：它们要取代 `sources.Source`，属于第 5 步。4a 先用 `Section` 描述「一张表长什么样」，第 5 步再把 `Section` 挂到 `Configurable` 上。

### 第 4 步 · 第二批（4b）：每个站点一张表，`[channels]` 改为 `[video]`

**做了什么**

- 配置格式（`config.toml` 已改，注释保留）：
  - `[links]` 下按前缀平铺的站点设置拆成 `[links.mp]`、`[links.xhs]`、`[links.douyin]`、`[links.bili]`、`[links.weibo]`、`[links.zhihu]`、`[links.douban]`、`[links.toutiao]`、`[links.tencent]`，去掉前缀，比如 `xhs_images` 变成 `[links.xhs] images`。
  - `[channels]` 改名为 `[video]`。
  - 视频号的开关 `finder_enabled` 移到 `[links.finder] enabled`。
- 代码读法：
  - `sites.settings(cfg)` 返回 `[links]` 的通用设置，每个站点作为嵌套字典挂在下面（`s["xhs"]["images"]`）。站点默认值在 `sites.SITE_DEFAULTS`。
  - `videos.settings` 读 `[video]`。
- `sources.py`：`prefix` / `keys` / 「没写前缀的认领剩下的键」这套逻辑整段删掉。每个来源的 `section` 就是它那张表（默认 `links.<id>`），开关统一叫 `enabled`。「链接解析」卡片显示 `[links]` 里不属于任何子表的通用设置。
- Schema 登记了 `[links]`、每个 `[links.<site>]` 和 `[video]`：
  - 原来这两段完全没有校验。
  - 没转换的旧写法会被明确指出，例如「`links.zhihu_question_answers` 已移到 `links.zhihu.question_answers`」「`[channels]` 已改名为 `[video]`」。
- 前端 `paramMeta` 改成按来源的 `section` 前缀匹配，支持 `links.xhs` 这样的多级路径。面板实测：在小红书卡片关掉「图片识别」，写入的是 `[links.xhs] images = false`。
- 一次性转换脚本 `scripts/convert_config_tables.py`：
  - 用 tomlkit 改写，保留注释，重复运行不会再改动。
  - 在本机 `config.local.toml` 的副本上验证过：3 个键正确迁移，结果通过新校验；没转换的原文件会被明确报错。
- 测试：约 120 处配置字面量按新格式改写（只替换变化的那一小段，原有排版不动）。565 个测试全过。

**上线时要做的事**

`config.local.toml` 在 main 目录，正在运行的旧版 bot 会热加载它，所以这一步没有动它。合并上线时按这个顺序：

1. 停 bot；
2. 合并；
3. 运行 `uv run scripts/convert_config_tables.py`；
4. 启动 bot 和面板。

### 第 4 步 · 第三批（4c）：面板与后端共用一份定义

**做了什么**

- 扁平别名（会话里的 `system_prompt = …` 就是它的 `llm.system_prompt`）只在 `config.FLAT_KEYS` 定义一次：
  - 原来 `config.py` 的三个函数、`agent_panel._FLAT_SHADOWS`、`config.js` 的 `FLAT` 各有一份；
  - 现在 `config.py` 用它，面板保存直接引用它，前端从 `config_view` 的 `flat_keys` 拿。
- 数字的取值范围只在 Schema 里写：
  - `schema.bounds()` 由 `config_view` 下发；前端渲染数字框时用它，并按 `scale` 换算成显示单位（字节按 MB 显示时，1000 字节就是 0.001 MB）。
  - `schema.js` 里手写的 9 处 `min` / `max` 删掉了（数值都和后端一致）。
  - 原来前端没写范围的字段（如「发言延迟」「语音总结」）现在也有了。
- transport 里两处函数内 `import config` 提到顶层：它们原来就是为了躲开 `config → transport` 那个环，现在环已经没了。
- 新增 2 个测试，用后端真实的 `config_view` 喂给前端，确认两边是同一份。共 567 个测试，全过。
- 面板实测：「群聊与语音」页的阈值框 `min=0` / `max=1`，其余数字框也带上了后端的范围；页面没有新的报错。

**刻意没做的**

- **`save_chat_config` 没改成按表驱动。** 它的分支大多在规整面板编辑器传来的输入（空串就删键、按默认值类型转换、清洗坐标、插件开关简写），而不是在重复 Schema 的校验规则。硬塞进字段表，得给 Schema 加一套「规整」钩子，风险大、收益小。原来真正重复的是扁平别名，已经合并。
- **`schema.js` 保留。** 它描述的是面板的页面布局：分页、分节、顺序、文案和显示条件。这属于前端展示，不是 Schema 的重复。


### 第 5 步（5a / 5b / 5c）：切片协议取代 `Source` 和 `ProactivePlugin`

**5a：系统插件由各模块自己声明**

- `core/schema.py` 加了 `Configurable` 和 `Auth`（普通 dataclass：测试要 patch `auth` 上的回调，所以没设 frozen）及其注册表。`Configurable` 管名字、说明、站点域名、对应的 Reader、配置表（默认 `links.<id>`）、开关键和默认开关、设置标签；`Auth` 管 Key 粘贴、扫码、Cookie 检测和登录 / 登出回调。
- 每个站点、`readers/web`（链接解析、公众号）、视频号、视频理解、文件、高德、Google 地图都在自己的文件末尾声明 `CONFIG = schema.register_configurable(...)`。
- `sources.py` 只剩给面板用的视图：按 `ORDER` 排序、`descriptor`、密钥状态、`check`。它不再 import 任何站点，`bili ↔ sources` 的环随之消失。`sites.readers()` 从已注册的 `Configurable` 里取 Reader。
- 顺带修了 4b 留下的 bug：知乎、今日头条、腾讯新闻的图片设置在面板里显隐失灵，原因是显示条件写成了 `links.<站点>_.images`。新测试检查每个设置标签的条件都指向这张表里真实存在的键。

**5b：会话插件拆成三个切片**

- `features/__init__.py` 定义 `ChatAttachable`（会话能添加的；全局设置、单会话设置、面板描述）、`Pusher`（轮询或排提醒；要开主动消息）、`ToolProvider`（给回复模型的工具）和它们的注册表，不 import 任何功能。原来 `plugins/__init__.py` 里的配置辅助函数和 `[plugins]` 校验也搬了过来。
- 「这个插件要不要开主动消息」原来靠 `reply_tool = True` 标记，现在由它是不是 `Pusher` 推出来；面板拿到的 `reply_tool` 字段不变。
- 天气、行情、新闻、PATH 各自登记为 attachable 和 pusher。地图在 `features/maps/__init__.py` 登记两个 attachable（高德、Google）和一个 tool provider；技能在 `features/skills.py` 登记一组会变的 attachable（跟着 `data/skills/` 走，面板新建的技能不用重启就出现）和一个 tool provider。`plugins/_maps.py`、`amap.py`、`google_maps.py`、`_skills.py` 删掉了，`maps → plugins → skills` 的环随之消失。
- 消费方只看自己那一面：调度器只看 pushers（不再跳过 `reply_tool`），回复流程依次调用每个 tool provider（技能需要的额外工具轮数由 provider 的 `tool_rounds` 给出），面板只看 attachables。
- `bootstrap.load_all()` 最后跑 `features.check_slices()`：每个 pusher 都必须是 attachable；和某个 `Configurable` 同 `id` 的 attachable 名字必须一致（高德的 `Configurable` 和会话插件都叫「高德地图」）。

**5c：功能模块搬进 `features/`**

- `git mv`：`plugins/{weather,market,news,path}.py`、`maps/`、`skills.py`、`emoji.py`、`files.py`、`memory.py` → `features/`，`wxbot/plugins/` 整个删掉。包内模块直接从本包导入切片（`from . import ChatAttachable, Pusher, …`）。
- README 的「可插拔主动插件」改了写法：原来写的是「目录下放个 `.py` 并导出 `PLUGIN` 就自动注册」，现在要继承切片、在模块末尾登记，再加进 `bootstrap.BUILTIN`。

**和第 2.4 节设计不一样的地方**

- **`ChatAttachable` 和 `Pusher` 是基类，不是 frozen dataclass。** 推送插件本来就是带方法的对象（`check`、`draft_event`、`test_chat`），换成 dataclass 只会多一层转发。`Configurable` 和 `Auth` 是 dataclass，但没设 frozen，原因见 5a。
- **地图的切片没有全写在 `amap.py` 里。** `Configurable` 在 `amap.py` / `google.py`（它们的 Key 和全局设置）；两个 `ChatAttachable` 和工具在 `maps/__init__.py`，因为工具是两家共用的（都加时按在不在中国大陆挑一家），所以只有一个 tool provider `maps`，不是每家一个。
- **一致性检查只比名字。** `Configurable` 没有分类字段（系统设定页按 `ORDER` 分组），所以没有分类可比。
- **`sources.py` 还在 `wxbot/` 顶层**，分层测试里按 L4 算。它是面板的视图，第 6 步拆面板后端时再决定归属。

**结果**

- `wxbot/` 的依赖图里没有环了（第 1 步前是一个 20 个模块的大环）。
- 函数内 import 只剩 `main.py` 按命令组装各部分（10 处），这正是 2.10 节说的「启动组装集中一处」。分层测试的白名单只剩 `main` 和 transport 按模式选实现这两类。（更正：当时的统计和分层测试都只看 import wxbot 模块的边，漏了 4 处函数内的 `from ai import …`，见下文「评审修复」。）
- 568 个测试全过。面板实测：提醒与插件页的 4 个推送插件、2 个地图、技能都在各自分组；插件描述和 main 上正在跑的旧版面板逐字段对比，只有 `secrets_ready` 不同（worktree 里没有 `secrets/`），临时复制进来的技能描述完全一致。

### 第 6 步：面板按资源拆分

**后端**

- `panel/agent_panel.py`（1,475 行）拆成 `panel/api/` 下按资源分的模块，外加 `panel/toml_edit.py`：
  - `config`（系统设定和会话设置的视图与保存）、`chats`、`memory`、`reminders`、`plugins`、`skills`、`models`、`credentials`（API Key、插件凭据、站点登录检测、扫码登录与登出）、`stickers`、`usage`；
  - `shared` 放大家都用的：面板的 `Store`、会话名表、解析后的会话配置（`request_context`）、等 bot 热加载生效（`wait_for_bot_sync`）；
  - `toml_edit.py` 是原地改 `config.local.toml`（tomlkit，保留注释）和按点路径读写嵌套表。
- 最大的模块是 `config.py`（318 行）。跨模块用到的辅助函数去掉了下划线（`shared.chat_name_map`、`toml_edit.coerce_value` 等），它们现在是模块的对外接口。
- 每个模块在末尾声明自己的路由：`GET`（路径 → 处理查询参数的函数）和 `POST`（路径 → 处理 JSON 请求体的函数）。`panel/api/__init__.py` 汇总，`server.py` 不再列路由，只剩聊天页的三个。
- 拆分用 AST 脚本完成，函数体原样搬走，只把跨模块的名字改成 `模块.名字`。测试里的 patch 目标改成实际读这个名字的模块（比如 `load_config` 现在分别被 `shared`、`chats`、`credentials`、`config` 读取）。`SAMPLES` 的路径原来基于 `__file__`，搬进 `api/` 后多退一级。

**拆分中发现并修掉的问题**

- 路由表在 import 时就存了函数对象。测试用 `patch.object(config_api, "save_system_config", …)` 把写入导到临时目录，但路由还在调原函数，于是按默认的 `root=ROOT` 写进了 worktree 自己的 `config.local.toml`。原来的 `server.py` 每次请求都现取 `agent_panel.X`，没有这个问题。
- 修法：`api/__init__.py` 的 `_late` 让指向模块自身函数的路由在调用时才按名字查。新增测试 `test_every_route_is_one_modules_and_reaches_a_patched_handler`。
- 再加一道保险：`tests/run.py` 在整轮测试前后对比仓库的 `config.toml` 和 `config.local.toml`，有变化就让整轮失败。bot 会热加载 `config.local.toml`，测试写错地方就等于改了线上 bot 的行为。

**前端**

- `config.js`（2,265 行）按关注点切成 7 个文件，仍是共享全局变量的普通 `<script>`，按原来的先后顺序加进 `index.html`：
  - `logos.js`：厂商、站点、插件的 logo 和配色；
  - `widgets.js`：字段元数据、各类编辑控件、卡片式布局的积木；
  - `nav.js`：按条件显隐（schema 的 `when`）、折叠动画、子页推入推出；
  - `autosave.js`：改了就存、写入排队、顶栏保存状态、密钥粘贴；
  - `config.js`：各设置页本身（781 行）；
  - `qr.js`：站点扫码登录；
  - `contacts.js`：「+」添加会话的联系人选择器。
- 切分前后逐行比对过：原文件的每一行都在、没有重复，新增的只有每个文件开头的说明注释。
- `core.js` 里两处防加载顺序的 `typeof stopSourceQr === "function"` / `typeof finishNav === "function"` 删掉了。`qr.js` 里防 `fetch` / `window` 不存在的判断是给 Node 测试环境用的，保留。

**和第 2.7 节设计不一样的地方**

- 设计里写的是 `panel/api/features.py`，实际叫 `plugins.py`，另外多了 `credentials.py`、`usage.py`、`shared.py`：`features`、`skills`、`models` 这些名字和 wxbot 里的模块或局部变量重名，所以跨模块引用时用 `config_api`、`plugins_api` 这样的别名。
- 「表单控件」没有建 `widgets/` 目录，只是一个 `widgets.js`：一个目录只放一个文件没有意义。
- 「表单改由后端的 Schema 驱动」在 4c 已经做了能做的部分（取值范围、扁平别名），`schema.js` 里的页面布局保留，理由见 4c。

**结果**

- 569 个测试全过（新增 1 个）。
- 面板实测：概览、模型与密钥 → DeepSeek 子页 → 高级设置折叠页 → 返回，媒体与内容（logo 正常）→ 小红书页关掉「图片识别」，写入的是 `[links.xhs] images = false`（测完删掉了），「+」联系人选择器能打开、能关掉。当前页面没有新的控制台错误。

### 第 7 步：`pyproject.toml` + `uv.lock`

**做了什么**

- 新增 `pyproject.toml`：14 个运行时依赖统一列在 `[project.dependencies]`，每个都注明用途；`frida==17.26.3` 照旧固定版本。`[tool.uv] package = false`：这是在项目目录里运行的应用，不是要构建、安装的库。
- 生成并提交 `uv.lock`：35 个包，全部来自 PyPI，里面没有本机路径。
- 删掉 5 个文件的 `# /// script` 块：`monitor.py`、`panel/server.py`、`tests/run.py`、`derive_image_key.py`，以及第 4b 步加的 `scripts/convert_config_tables.py`（设计里只算了前 4 个）。它们第一行的 shebang 去掉了 `--script`（`derive_image_key.py` 没有 shebang）。
- 新增 `tests/test_packaging.py`（3 个测试）：
  - `pyproject.toml` 的 `version` 和 `wxbot.__version__` 一致。uv 要求 `[project]` 写版本号，而应用没有安装，`wxbot` 读不到包的元数据，所以两处都写，由测试保证不分叉；
  - 代码里 import 的每个第三方包都在 `pyproject.toml` 里，`pyproject.toml` 里的每个包也都有代码在用（`jwt` 对应 PyJWT；`lldb` 由 Xcode 提供；`private_io` 这类本仓库模块不算）。这条防的就是这一步要解决的「依赖列表漂移」；
  - 5 个入口文件里不再有 `# /// script`，第一行也不带 `--script`。
- README 的仓库结构表加了一行 `pyproject.toml · uv.lock`。

**启动方式没变**

- 两个 `.app` 启动器先 `chdir(PROJECT_DIR)` 再执行 `uv run -q …/monitor.py`、`uv run -q …/panel/server.py serve`。uv 是从当前目录找 `pyproject.toml` 的，所以能用上项目环境，启动器不用重编，macOS 授权保留。
- `setup.sh` 开头就 `cd` 到项目目录，它调用的 `uv run -q panel/server.py --help`、`monitor.py transport`、`monitor.py --version` 都实测过。
- 限制：在别的目录用绝对路径执行 `uv run /…/monitor.py`，uv 找不到项目，会在没有依赖的环境里运行。README 里的命令都是在项目目录里执行的，没有受影响。

**和第 2.8 节设计不一样的地方**

- **没有建 `dev` 组。** 测试用到的第三方包全是运行时本来就要的，开发工具（ruff）一直用 `uvx` 临时跑，没有需要单独分组的依赖。等真有了再加。
- **没法用 `./tests/run.py` 直接执行来验证。** 这几个文件本来就没有可执行位，平时都是 `uv run tests/run.py`。改为用 `uv run tests/run.py`（等价于新 shebang 的命令）跑了全套测试。

**结果**

- 572 个测试全过（新增 3 个）。时间敏感的 `test_follow_up_to_the_bot_skips_the_group_wait` 有一轮偶发失败，单独重跑和再跑全量都通过，和这一步无关（之前就偶发过）。
- `uv run monitor.py --version` 显示 `wechat-reply 0.1.1`；`monitor.py transport`、面板 `--help`、转换脚本（在示例配置的副本上）都在项目环境里正常运行。

**上线时要做的事（第 1–7 步一起）**

1. 停 bot 和面板；
2. 合并分支；
3. 运行 `uv run scripts/convert_config_tables.py`：本机 `config.local.toml` 里有 3 个键要搬到新的表里；
4. 启动 bot 和面板。第一次启动时，uv 会在项目目录建 `.venv` 并下载依赖（包括 frida），需要联网，也会慢一些。`.venv/` 已经在 `.gitignore` 里。

### 评审修复（Gemini 4 Carbon High 评审后）

用 `agy`（`gemini-4-carbon-high`，只读）评审了整个分支，9 条发现逐条对照代码核实，全部成立；其中「数值下限是 0」不是回归（这些表原来完全没有校验），严重程度被高估了。都已修掉：

- **旧配置升级后不再静默失效。**
  - bot 启动时从不校验配置（main 上也一样，只有热加载时才校验）。配置格式改了以后，没转换的旧配置会被悄悄忽略，`[links] xhs_enabled = false` 这类关闭开关全部变回默认开启。
  - 现在 `ConfigReloader.record_start` 在启动时校验：出错就记日志，并把错误报给面板顶栏和概览页（和热加载失败走同一个通道）。bot 仍然启动，改好配置文件后错误自动消失。
  - `scripts/setup.sh`（安装和 `update` 都会跑）在准备好 Python 环境后自动运行一次转换脚本，它是幂等的。
- **数值范围按字段的实际含义收紧。** `[video]` 和各站点表原来统一是 `lo=0`，现在只在 0 表示「不限 / 不压缩 / 不等」的字段上允许 0；其余按代码能处理的范围给下限，比如 `max_bytes` ≥ 1 MB、`fps` ≥ 0.2、超时 ≥ 1 秒、`compress_crf` 在 18～40、`question_answers` 在 1～20。新测试检查每个默认值都在自己的范围内。
- **转换脚本：**
  - 被搬动的键带着行尾注释一起走；
  - 空的 `[channels]` 表头也会被删掉并写盘，原来会提示「nothing to convert」，校验却照样报错；
  - `[channels]` 里已经迁到 `[models.video]` 的旧键（`provider`、`model` 等）不再搬进 `[video]` 变成死键，而是留在原处并提示手动迁移；`config.MOVED` 也补上了它们在 `[video]` 下的写法；
  - 不再凭空建空的 `[video]` 表。
  - 新增 `tests/test_convert_config.py`（5 个测试），原来这个脚本没有测试。
- **分层测试：**
  - `"wxbot": 0` 只算 `wxbot/__init__.py`，不再兜住所有没登记的 `wxbot.*` 模块；新增 `"ai": -1`；
  - 边的检查扩到 wxbot、panel、ai 三个包，查出 4 处函数内的 `from ai import …`（`main.py` 两处，`agent_wechat/client.py`、`agent_wechat/stickers.py` 各一处），都已提到文件顶部；
  - 除了 transport 的分派入口，任何模块都不得 import `wxbot.transport.local`（原来只拦面板）；
  - 面板「不装 frida 也能启动」的测试现在会调用 `bootstrap.load_all()`。
- **版本号三处一致。** `tests/test_packaging.py` 同时检查 `uv.lock` 里的版本；发版工作流 `release.yml` 也核对 `pyproject.toml` 和 `uv.lock`（本地按 Actions 的 `bash -eo pipefail` 跑过：版本一致时通过，改错一处时拦下）；README 的发版步骤改成「两处改版本号，运行 `uv lock`，一起提交」。
- **打包测试的豁免范围收窄**：只算能按裸名 import 的模块（仓库根目录、`tests/`、`scripts/`、本地 transport 的 `setup/` 目录），包里的 `maps/google.py` 不再掩盖一个叫 `google` 的第三方包。
- **面板写配置**：只有 `[links.<site>]` 子表时，不再多写一行空的 `[links]`；之后加上普通键会正确补出表头。
- 两处测试夹具改成新格式，两处测试注释和 `ai/registry.py` 的一处注释里的 `[channels]` 改成 `[video]`。

顺带修了那个偶发失败的 `test_follow_up_to_the_bot_skips_the_group_wait`：测试里用户「回答」的时间取的是测试开始时的整秒，而 bot 的回复由后台线程稍后记录，跨过整秒时回答就显得早于回复，不算跟进。改成取回复发出之后的时间，代码本身没问题。

581 个测试全过（新增 9 个）。上线步骤不变；`uv run scripts/convert_config_tables.py` 这一步现在由 `setup.sh` 自动做，手动运行也没问题。


### 第 8 步：`app/` 收尾，`sources.py` 拆开

**做了什么**

- `git mv`：`bootstrap`、`main`、`pipeline`、`scheduler`、`understand`、`prompts`、`housekeeping` → `wxbot/app/`，新增 `app/__init__.py`，说明这 7 个模块各管什么。`wxbot/` 下面现在只剩 `__init__.py`（版本号）和 7 个子包：`core`、`infra`、`media`、`readers`、`features`、`app`、`transport`。
- `sources.py` 拆成两半，因为它的两半给不同的人用：
  - **链接归谁、开没开**（`reader_for_host`、`for_url`、`blocked`、`check_enabled`、`Off`）→ `readers/sites.py`（L3）。这是 bot 读链接时用的，`features/links` 和 `bootstrap` 的 UA 表都调它；放在 L3 正合适，因为它只看 `schema` 里登记的 `Configurable` 和 `sites.readers()`。
  - **面板怎么展示系统插件**（`ORDER`、`all_sources`、`descriptor`、健康和登录检测、密钥脱敏）→ `panel/api/sources.py`（L6）。它没有路由，跟 `shared.py` 一样不进 `api.MODULES`。
  - `features/links` 里的 `sources.get("web")` 改成 `schema.configurable("web")`。
- 分层测试：`LAYERS` 里的 7 条模块级条目合成一条 `"wxbot.app": 5`，`"wxbot.sources": 4` 删掉。`wxbot/` 下再新加平铺的模块，`test_every_module_has_a_layer` 会失败。
- 各处注释、文档字符串、`config.toml` 注释、README、测试里写在字符串中的 import（子进程代码）都改成新路径。README 的仓库结构表把 `wxbot/` 一行拆成 `wxbot/app/` 和下面几层。

**和设计不一样的地方**

- 设计（2.1、2.3）把 `sources.py` 只看成「给面板用的视图」，实际上 `features/links` 每读一个链接都要用它判断链接归哪个站点、站点开没开，所以拆成两半，而不是整个搬进面板。

**结果**

- `wxbot/` 的依赖图没有环（当时 `panel/api/` 同层有一个：`config` → `chats` → `plugins` → `config`，都只引用模块名，不影响运行；后续已将 `mutate_chat_plugin` 迁入 `panel/api/config.py` 解开该环，且 `tests/test_layers.py` 已强制全仓 DAG 无环）；函数内 import 仍只有 `app/main.py` 按命令组装和 transport 按模式选实现，分层测试的白名单只是改了模块名。
- 581 个测试全过。`monitor.py --version`、`monitor.py transport`、`panel/server.py --help` 都正常。
- 上线步骤和第 7 步相同，这一步不改配置、不改数据。

### 整体评审修复（第 8 步之后）

拿 main 和整个分支逐个比对改动过的函数、常量和默认值，又用 143 种错误配置对照两边的校验，没有发现会挡住上线的问题。修了 6 处：

- **转换脚本**（`scripts/convert_config_tables.py`）：
  - `links.xhs_images = false`、`links = {…}` 这类写法原来会让 tomlkit 报错，现在把涉及的表重新写出来（这几张表里的注释只留在备份里）。转换结果必须和「直接转换解析后的值」一致才会写盘。
  - 改写之前把原文件留成 `config.local.toml.bak`（重名就用 `.bak2`），退回旧版时用得上；`.gitignore` 加了 `/config.local.toml.*`。
  - 同一设置新旧写法都有时，保留新值（原来旧值会覆盖新值）。
  - 文件不是合法的 TOML 时，给一句说明就退出，不动文件。
- **`setup.sh`**：转换挪到安装后台服务之前，先停掉旧 bot 再转换，转完马上启动新版。原来转换后还要装 agent-wechat、等扫码，这期间旧 bot 会热加载它不认识的新格式。转换失败不再中断安装。
- **B站 cookie 失效**：先记录错误，再触发刷新（和第 3 步之前一样）。`Reader.after_fetch` 拆成 `read_error` 和 `on_read_error`。
- `readers/sites.py` 开头过时的说明改了。

585 个测试全过（新增 4 个）。`setup.sh` 用替身命令跑过，转换成功和失败两种情况的步骤顺序都对。

### 外部评审的补充（整体评审之后）

- **`[media]`、`[housekeeping]` 补了校验**（`transport/base.py`、`app/housekeeping.py`），面板的数字框随之有了下限。原来 `log_max_mb` 写成字符串能通过校验，却会让清理线程一启动就退出，B站登录的自动续期（挂在同一个线程上）也跟着停。现在除了校验会拦，线程本身遇到坏值也只跳过那一项。`config.toml` 里以后再加没登记的表，`test_every_owner_registered_its_table` 会失败。
- 注释、文档和报错里残留的旧路径（`wxbot/web_login.m`、`wxbot.config`、`agent_panel` 等）改成了新路径。
- 当时 `panel/api/` 的同层环没有动：只挪 `plugin_defaults` 解不开，要解得把 `mutate_chat_plugin` 挪进 `config.py`。（后续已按此方案将 `mutate_chat_plugin` 迁入 `panel/api/config.py` 解开该环，并在 `tests/test_layers.py` 新增 `test_no_import_cycles_anywhere` 强制全仓 DAG 无环。）

586 个测试全过（新增 1 个）。

### 升级路径的补充

- **没转换的旧配置不会启动 bot。** 旧写法没有代码再读，直接启动会把用户关掉的功能按默认值打开。`run()` 在启动后台任务和传输层之前，发现 `[links]` 的旧平铺键或 `[channels]` 的设置就停下来等（`ConfigReloader.wait_until_converted`），日志和面板写明要运行的命令，转换后自动继续。只认转换脚本会搬的键：其他校验错误（比如写错一个数字）仍然照常启动并提示。等待时进程不退出，因为面板只显示活着的 bot 报的错。
- **放宽取值范围。** 超出范围的值会让面板什么都存不了，而 main 上这些表没有校验。所以代码本来就会夹紧的值（CRF、压缩分辨率和帧率、识图数量、知乎回答数、豆瓣回复数、日志份数），以及 0 或负数有含义的值（最大帧数、内联上传上限、B站短视频时长、字幕长度、每条消息的链接数、保留天数），现在都放行，只拒绝真正会出错的。
- 没有改：`links = { … }` 行内表里，面板存不了新的站点子表（会报错，不会悄悄丢）。模板和脚本都不会生成这种写法。

590 个测试全过（新增 4 个）。
