// Every setting the panel shows, in one place: its name, plain-words help, unit, and where it lives.
// The 6 系统设定 categories and a chat's single-page 配置 are drawn directly from these lists.
//
// f(path, label, opts): path is the key in config.toml ("reply.debounce_seconds"). opts:
//   help         one sentence under the name
//   unit         shown after the number ("秒", "分钟", "MB")
//   scale        stored value = shown value × scale (bytes shown as MB: 1e6)
//   enum         {value: label} for a picker
//   seg          true to draw a short enum as a segmented control on system pages
//   kind         an editor of its own (bool, longstr, strlist, search_location, quiet_hours, fact_thresholds, geo, model, time)
//   advanced     folded under 高级设置 inside a chat section
//   nav          true to render a chat longstr as a 1-line disclosure row opening its own editor sub-page
//   chat         the key in a chat's [chat_profiles.<chat>] when a chat can set it for itself
//   chatOnly     only exists per chat (no global default); pair with `empty` (value when unset)
//   placeholder, list (a <datalist> id; "tzList" becomes the TZ_ENUM picker), step (a number's min / max
//   come from the server's schema, wxbot/core/schema.py)
//   when         shown only while the settings it depends on allow it: {path: value} must all hold (a list of
//                values: any of them), and a list of such objects means any one of them. nav.js checks it
//                against the saved values, and again against the controls on the page as they change
const f = (path, label, opts = {}) => ({ path, label, ...opts });

// The timezone picker's choices (a value set by hand outside them is still shown and kept)
const TZ_ENUM = {
  "Asia/Shanghai": "北京时间（Asia/Shanghai）", "Asia/Hong_Kong": "香港（Asia/Hong_Kong）",
  "Asia/Taipei": "台北（Asia/Taipei）", "Asia/Tokyo": "东京（Asia/Tokyo）", "Asia/Seoul": "首尔（Asia/Seoul）",
  "Asia/Singapore": "新加坡（Asia/Singapore）", "Asia/Bangkok": "曼谷（Asia/Bangkok）",
  "Asia/Kolkata": "印度（Asia/Kolkata）", "Asia/Dubai": "迪拜（Asia/Dubai）",
  "Europe/London": "伦敦（Europe/London）", "Europe/Paris": "巴黎（Europe/Paris）",
  "Europe/Berlin": "柏林（Europe/Berlin）", "Europe/Moscow": "莫斯科（Europe/Moscow）",
  "America/New_York": "美东·纽约（America/New_York）", "America/Chicago": "美中·芝加哥（America/Chicago）",
  "America/Denver": "美山地·丹佛（America/Denver）", "America/Los_Angeles": "美西·洛杉矶（America/Los_Angeles）",
  "America/Toronto": "多伦多（America/Toronto）", "America/Vancouver": "温哥华（America/Vancouver）",
  "Australia/Sydney": "悉尼（Australia/Sydney）", "Pacific/Auckland": "奥克兰（Pacific/Auckland）",
  "UTC": "UTC",
};

// Rows that only matter in some modes
const STT_HTTP = { "stt.provider": "http" };                                // the external service is called
const STT_CLOUD = [{ "stt.provider": "openai" }, { "stt.fallback": "openai" }];  // 内置转写 runs (maybe as fallback)
const GROUP_AUTO = { "group.auto": true };                                   // the judge runs
const GROUP_SCORED = { "group.auto": true, "group.judge_api": "decisions" };  // …and scores against thresholds
const SUMMARY_AUTO = { "summary.auto": true };
const EMOJI_ON = { "emoji.enabled": true };
const EMOJI_SEND = { "emoji.enabled": true, "emoji.send_enabled": true };
const RED_PACKET_ON = { "red_packet.enabled": true };
const AGENT_WECHAT = { "wechat.transport": "agent-wechat" };
const LOCAL = { "wechat.transport": "local" };                                // the official client (key capture + Frida)

const EFFORT_LABELS = { "": "默认", minimal: "最低", low: "低", medium: "中", high: "高" };
const RED_PACKET_DIST = { lognormal: "拟人偏快", uniform: "均匀随机", normal: "居中正态" };
const RED_PACKET_REPLY = { off: "安静不说话（推荐）", llm: "按人设顺口道谢" };
const ZERO_OFF = "0 = 不限";

// ---- 系统设定's settings categories (模型与密钥 is rendered from server models_view; 媒体与内容 / 插件 /
// 存储与高级 combine their schema sections below with sources, plugins, and developer switches). ----
const SYS_PAGES = {
  chat: {
    title: "对话与人设", sub: "机器人叫什么、怎么说话、支持哪些回复能力与开关指令",
    sections: [
      { title: "身份与人设", fields: [
        f("group.names", "机器人别名", { kind: "strlist", placeholder: "输入别名后回车添加…",
          help: "除微信昵称外大家怎么叫它，会自动加入语音识别词表（单聊和群聊都生效）" }),
        f("llm.system_prompt", "回复提示词", { kind: "longstr", help: "机器人是谁、怎么说话；每个会话可在自己的「配置」里替换" }),
        f("llm.style_prompt", "风格提示词", { kind: "longstr", help: "会接在每条回复和主动消息的提示词后面" }),
        f("llm.group_prompt", "群聊补充提示词", { kind: "longstr", help: "只在群聊里接在回复提示词后面" }),
      ] },
      { title: "回复能力", fields: [
        f("llm.web_search", "联网搜索", { help: "天气、新闻、价格等实时问题先上网查（OpenAI / OpenRouter 支持）" }),
        f("llm.location", "默认搜索地区", { kind: "search_location", help: "问「今天天气」时默认按哪里查；每个会话可单独覆盖" }),
        f("llm.wechat_emoji", "使用微信表情", { help: "回复里用 [微笑] 这类微信自带表情，不用 emoji 字符" }),
        f("reply.typing", "显示「正在输入…」", { when: AGENT_WECHAT, help: "单聊里写回复时，对方手机上能看到；群聊没有这个状态" }),
        f("reply.think_effort", "深度思考", { seg: true, enum: { "": "不调高", medium: "中", high: "高", xhigh: "最高" },
          help: "对方明确说「深度思考」「认真想想」「仔细重画」时，这一轮回复改用这个推理强度：同一个模型，更慢也更贵" }),
      ] },
      { title: "微信内控制指令", footer: "单聊直接发，群聊先 @ 机器人再发。语音里说这些词也能生效。", fields: [
        f("reply.on_words", "开启指令", { kind: "strlist", placeholder: "添加开启词…" }),
        f("reply.off_words", "关闭指令", { kind: "strlist", placeholder: "添加关闭词…" }),
      ] },
      { title: "高级回复策略", folded: true, summary: "合并等待、上下文时长、频率限制与暂停文件", fields: [
        f("reply.debounce_seconds", "合并等待时间", { unit: "秒", help: "对方连发几条时，等最后一条之后再合并成一次回复" }),
        f("reply.history_hours", "上下文时长", { unit: "小时", help: "回复时带上多久之内的聊天记录" }),
        f("reply.max_age_seconds", "消息过期时间", { unit: "秒", help: "机器人停过一阵后，早于这么久的消息不再回" }),
        f("reply.max_per_minute", "每分钟回复上限", { unit: "条" }),
        f("reply.pending_ttl_seconds", "发送等待超时", { unit: "秒", help: "发送功能还没就绪时，回复最多等这么久" }),
        f("llm.timeout_seconds", "请求超时", { unit: "秒" }),
        f("reply.stop_file", "全局暂停文件", { help: "此文件存在时所有会话暂停回复（删掉即恢复）" }),
      ] },
    ],
  },
  group: {
    title: "群聊与语音", sub: "群里什么时候主动插话、语音如何识别与自动总结",
    sections: [
      { title: "群聊主动发言", footer: "被 @ 或引用时一定会回；每个群可以在自己的「配置」里单独调整阈值。", fields: [
        f("group.auto", "主动发言", { help: "关掉后只在被 @ 或引用时回复" }),
        f("group.quote_reply", "被插话时引用原消息", { when: AGENT_WECHAT, help: "要回的那条后面又有别人或机器人自己的消息时，就引用它，看得清在回谁" }),
        f("group.judge_api", "判断模式", { seg: true, when: GROUP_AUTO, enum: { decisions: "打分", responses: "模型判断" } }),
        f("group.reply_threshold", "发言阈值", { step: 0.05, when: GROUP_SCORED, help: "0～1，越高越安静" }),
        f("group.voice_reply_threshold", "语音消息阈值", { step: 0.01, when: GROUP_SCORED,
          help: "新消息全是语音时用更高阈值，少打断大家" }),
        f("group.wait_seconds", "发言延迟", { unit: "秒", when: GROUP_AUTO, help: "给群里其他人先回答的时间" }),
      ] },
      { title: "语音识别", footer: "各会话的人名与常用专有名词，在对应会话的「配置」里填写。", fields: [
        f("stt.provider", "识别模式", { seg: true, help: "默认直接调用「模型与密钥 → 语音转写」；也可以接入自定义外部 HTTP 语音服务", enum: {
          openai: "直接转写（推荐）",
          http: "外部 HTTP 服务",
        } }),
        f("stt.url", "外部服务地址", { placeholder: "http://127.0.0.1:8767/transcribe", when: STT_HTTP,
          help: "外部语音服务的 POST 接口" }),
        f("stt.offline", "关闭时本机听「开启」", { when: STT_HTTP,
          help: "会话关闭时，语音也交给上面的外部服务（必须是本机地址），只听有没有「开启」；绝不降级到云端" }),
        f("stt.fallback", "外部服务失败时降级", { seg: true, when: STT_HTTP, enum: {
          openai: "自动降级到内置转写",
          "": "不降级",
        } }),
        f("stt.languages", "语言提示", { kind: "strlist", placeholder: "如 zh、en，留空自动识别…", when: STT_CLOUD,
          help: "传给内置转写模型的语言代码；留空由模型自动识别" }),
        f("stt.prompt", "转写提示词", { when: STT_CLOUD, help: "用于引导标点和简繁体风格；会话的人名词表会自动追加在后面" }),
        f("stt.timeout_seconds", "识别超时", { unit: "秒" }),
      ] },
      { title: "群语音总结", fields: [
        f("summary.auto", "自动总结", { help: "攒够语音且大家停下来后自动发一条总结" }),
        f("summary.min_voices", "触发条数", { unit: "条", when: SUMMARY_AUTO, help: "攒够这么多条语音才总结" }),
        f("summary.wait_seconds", "静默等待时间", { unit: "秒", when: SUMMARY_AUTO, help: "语音停下这么久之后再总结" }),
        f("summary.words", "总结指令", { kind: "strlist", placeholder: "添加总结指令…", help: "@机器人加这个词，或语音里叫它的名字说这个词" }),
      ] },
      { title: "高级群聊与总结设置", folded: true, summary: "冷却时间、分项阈值、判断与总结提示词", fields: [
        f("group.cooldown_minutes", "发言冷却时间", { unit: "分钟", when: GROUP_AUTO, help: ZERO_OFF }),
        f("group.share_cooldown_minutes", "分享回应冷却时间", { unit: "分钟", when: GROUP_AUTO, help: ZERO_OFF }),
        f("group.fact_thresholds", "分项阈值", { kind: "fact_thresholds", when: GROUP_SCORED,
          help: "某一项判断用自己的阈值，没写的用发言阈值" }),
        f("group.topics", "主动插话的话题", { when: GROUP_AUTO,
          help: "群里聊到这些话题、而且留了话头时，机器人会插一句" }),
        f("group.judge_context", "判断上下文行数", { unit: "行", when: GROUP_AUTO }),
        f("group.judge_prompt", "发言判断提示词", { kind: "longstr", when: GROUP_AUTO }),
        f("group.mention_prompt", "被 @ 回复指令", { kind: "longstr" }),
        f("group.auto_prompt", "主动发言指令", { kind: "longstr", when: GROUP_AUTO }),
        f("summary.max_hours", "语音总结回溯时长", { unit: "小时", help: "最多总结这么久之内的语音" }),
        f("summary.prompt", "总结提示词", { kind: "longstr" }),
        f("summary.timeout_seconds", "总结请求超时", { unit: "秒" }),
      ] },
    ],
  },
  media: {
    title: "媒体与内容", sub: "机器人如何查看聊天里的图片、表情包、网页链接、文件和视频",
    sections: [
      { title: "图片与表情包", fields: [
        f("llm.max_images", "附带图片数量", { unit: "张", help: "回复时带上聊天里最新的几张图" }),
        f("media.fetch_full", "自动下载原图", {
          help: "打开后自动拉聊天原图看得更清；关掉只看缩略图或已有缓存" }),
        f("media.record_max_images", "转发记录看图数量", { unit: "张", when: AGENT_WECHAT,
          help: "转发的聊天记录里最多看几张图，每条带图的记录多一次模型调用；0 = 不看" }),
        f("emoji.enabled", "识别收到的表情包", { help: "看懂表情包画面和文字；关掉后也不收录、不发送表情包。管理素材请去左侧「表情包库」" }),
        f("emoji.send_enabled", "允许发送表情包", { when: EMOJI_ON, help: "单个会话可在其「配置」里单独关掉" }),
        f("emoji.collect_received", "自动收录表情包", { when: EMOJI_ON, help: "把开启会话里收到的表情包加进库，以后机器人也能发" }),
        f("emoji.sync_emoticon_db", "同步收藏表情", { when: EMOJI_ON, help: "启动时导入机器人微信号收藏的表情和表情商店的包" }),
        f("emoji.auto_judge", "表情包触发发言", { when: EMOJI_ON, help: "群里有梗的表情包可能让机器人接一句或斗图" }),
      ] },
      { title: "高级图片与表情包设置", folded: true, summary: "原图超时、表情包冷却与上限、文件大小限制", fields: [
        f("media.fetch_timeout_seconds", "原图下载超时", { unit: "秒", when: { "media.fetch_full": true }, help: "超时就用缩略图" }),
        f("media.image_wait_seconds", "原图等待时间", { unit: "秒", when: LOCAL }),
        f("emoji.min_gap_seconds", "发送冷却时间", { unit: "秒", when: EMOJI_SEND }),
        f("emoji.reply_to_sticker_cooldown_seconds", "回应冷却时间", { unit: "秒", when: EMOJI_SEND,
          help: "对方刚发了表情包时，用这个更短的间隔" }),
        f("emoji.max_per_hour", "每小时发送上限", { unit: "个", when: EMOJI_SEND }),
        f("emoji.max_per_turn", "单次回复上限", { unit: "个", when: EMOJI_SEND }),
        f("emoji.wait_seconds", "识别等待时间", { unit: "秒", when: EMOJI_ON }),
        f("emoji.download_timeout_seconds", "下载超时", { unit: "秒", when: EMOJI_ON }),
        f("emoji.vision_timeout_seconds", "识别超时", { unit: "秒", when: EMOJI_ON }),
        f("emoji.max_bytes", "文件大小上限", { unit: "MB", scale: 1e6, when: EMOJI_ON }),
      ] },
    ],
  },
  memory: {
    title: "记忆", sub: "从聊天里整理出事实和每天的经历，回复时作为背景",
    sections: [
      { title: "整理", footer: "长期记忆按会话开关：在会话的「配置 → 基本开关」里打开。", fields: [
        f("memory.extract_idle_seconds", "整理静默时长", { unit: "秒", help: "聊天安静这么久之后整理一次" }),
        f("memory.extract_max_messages", "整理消息条数", { unit: "条", help: "没等到安静，攒够这么多条也整理" }),
        f("memory.daily_compact_hour", "每日整理时间", { unit: "点", help: "每天这个时候把当天的经历汇总成一段" }),
      ] },
      { title: "回复时带入", fields: [
        f("memory.core_max_items", "核心记忆上限", { unit: "条", help: "回复时最多带上这么多条关于这个会话的事实" }),
        f("memory.recent_episodes_hours", "近期经历时长", { unit: "小时", help: "回复时带上这么久之内的经历" }),
        f("memory.recent_episodes_limit", "近期经历条数", { unit: "段" }),
      ] },
      { title: "高级记忆设置", folded: true, summary: "请求超时", fields: [
        f("memory.timeout_seconds", "记忆请求超时", { unit: "秒" }),
      ] },
    ],
  },
  proactive: {
    title: "提醒", sub: "定时提醒和主动消息的全局设置",
    sections: [
      { title: "主动消息与提醒", fields: [
        f("proactive.dry_run", "主动消息试运行", { help: "只记录到「推送日志」不真发到微信（不影响正常对话回复）" }),
        f("proactive.timezone", "默认时区", { enum: TZ_ENUM, help: "会话没设时区时用这个" }),
        f("proactive.quiet_hours", "免打扰时段", { kind: "quiet_hours", help: "红橙色天气预警和明确要求的夜间提醒除外" }),
        f("memory.default_reminder_hour", "默认提醒时间", { unit: "点", help: "没说具体几点时按这个时间提醒" }),
      ] },
      { title: "高级提醒设置", folded: true, summary: "隐式提醒置信度、提醒前检查、重复提醒间隔与检查间隔", fields: [
        f("memory.implicit_min_confidence", "隐式提醒置信度", { step: 0.05, help: "群聊里没明说的提醒，把握超过这个才记下；0～1，越高越少误记" }),
        f("proactive.pre_check_hours", "提醒前检查时长", { unit: "小时", help: "发提醒前先看这段时间的聊天，事情已办就不再提醒" }),
        f("proactive.cron_min_gap_minutes", "重复提醒最小间隔", { unit: "分钟" }),
        f("proactive.reminder_interval_seconds", "提醒检查间隔", { unit: "秒" }),
        f("proactive.timeout_seconds", "主动消息请求超时", { unit: "秒" }),
      ] },
    ],
  },
  red_packet: {
    title: "抢红包", sub: "收到红包后自动去拆的全局设置",
    sections: [
      { title: "", footer: "仅在连接方式为 agent-wechat 时生效；单个会话可在其「配置 → 抢红包」里单独开关或覆盖参数。", fields: [
        f("red_packet.enabled", "自动抢红包", { help: "默认关闭；打开后所有已开启的群聊和单聊默认都会抢普通红包与拼手气红包" }),
        f("red_packet.when_chat_off", "暂停回复的会话也抢", { when: RED_PACKET_ON,
          help: "会话关掉「启用机器人」（仅潜水记录、不回复）时是否照常抢红包" }),
        f("red_packet.min_delay_seconds", "最短延迟", { unit: "秒", step: 0.5, when: RED_PACKET_ON,
          help: "收到红包后至少等这么久再去拆，避免机械秒抢" }),
        f("red_packet.max_delay_seconds", "最长延迟", { unit: "秒", step: 0.5, when: RED_PACKET_ON,
          help: "随机等待的上限时间" }),
        f("red_packet.distribution", "随机节奏", { seg: true, when: RED_PACKET_ON, enum: RED_PACKET_DIST,
          help: "拟人偏快：多数集中在前中段、偶有慢半拍长尾，贴近真人手速分布" }),
        f("red_packet.probability", "抢包概率", { unit: "%", step: 5, when: RED_PACKET_ON,
          help: "100% 为逢包必抢；调低会随机放过一部分红包" }),
        f("red_packet.quiet_hours", "夜间休眠不抢", { kind: "quiet_hours", when: RED_PACKET_ON,
          help: "休眠时段内收到的红包静默放过（按会话时区）" }),
        f("red_packet.skip_words", "跳过祝福语关键词", { kind: "strlist", placeholder: "添加关键词后回车…", when: RED_PACKET_ON,
          help: "红包封面写着这些词时不抢（防止误抢专属包或测试包）" }),
      ] },
      { title: "高级抢红包设置", folded: true, summary: "冷却间隔、每日上限、过期时间、排除发送者与抢后互动", fields: [
        f("red_packet.cooldown_seconds", "两次抢包间隔", { unit: "秒", step: 0.5, when: RED_PACKET_ON, help: ZERO_OFF }),
        f("red_packet.max_per_day", "单会话每日上限", { unit: "个", when: RED_PACKET_ON, help: ZERO_OFF }),
        f("red_packet.max_age_seconds", "过期红包放弃时间", { unit: "秒", when: RED_PACKET_ON,
          help: "机器人刚启动或重连后，早于这么久的旧红包不再去拆" }),
        f("red_packet.skip_senders", "不抢特定发送者", { kind: "strlist", placeholder: "输入微信名、备注或 wxid 后回车…",
          when: RED_PACKET_ON, help: "这些人发的红包一律不抢" }),
        f("red_packet.reply_after", "抢到后互动", { seg: true, when: RED_PACKET_ON, enum: RED_PACKET_REPLY,
          help: "选「按人设顺口道谢」会在会话开启且真抢到金额后触发一句简短回复" }),
      ] },
    ],
  },
  plugins: {
    title: "插件", sub: "推送插件、回复工具和技能的全局设置",
    sections: [
      { title: "推送", fields: [
        f("proactive.min_gap_minutes", "插件消息间隔", { unit: "分钟", help: "同一会话里降雨、行情、新闻这类推送之间的间隔" }),
      ] },
      { title: "高级插件设置", folded: true, summary: "轮询间隔", fields: [
        f("proactive.check_interval_seconds", "插件轮询间隔", { unit: "秒" }),
      ] },
    ],
  },
  storage: {
    title: "存储与高级", sub: "怎么连到微信、本机媒体与日志的清理策略，以及配置文件调试选项",
    sections: [
      { title: "微信连接", footer: "改完要重启机器人才生效。", fields: [
        f("wechat.transport", "连接方式", { seg: true, enum: {
          "agent-wechat": "agent-wechat（扫码登录）",
          local: "本机微信（抓密钥）",
        }, enumNonMac: {
          "agent-wechat": "agent-wechat（扫码登录）",
        }, localOnlyLabel: "本机微信（仅 macOS）",
          help: "agent-wechat：助手号直接在面板扫码登录；本机微信：读这台 Mac 上调试版微信的数据库",
          helpNonMac: "agent-wechat：助手号直接在面板扫码登录（本机微信通道仅支持 macOS）" }),
        f("wechat.agent_wechat_url", "agent-wechat 地址", { placeholder: "http://127.0.0.1:6174",
          when: { "wechat.transport": "agent-wechat" } }),
        f("wechat.agent_wechat_account", "agent-wechat 账号", { placeholder: "留空：唯一账号（多账号时必填）",
          when: { "wechat.transport": "agent-wechat" } }),
      ] },
      { title: "自动清理周期", fields: [
        f("housekeeping.image_days", "图片保留时长", { unit: "天", help: "0 = 一直保留" }),
        f("housekeeping.video_days", "视频保留时长", { unit: "天", help: "0 = 一直保留" }),
        f("housekeeping.voice_days", "语音保留时长", { unit: "天", help: "0 = 一直保留" }),
        f("housekeeping.emoji_days", "表情包保留时长", { unit: "天", help: "0 = 一直保留（表情包库要用）" }),
      ] },
      { title: "日志轮转设置", folded: true, summary: "单个日志文件大小上限与保留份数", fields: [
        f("housekeeping.log_max_mb", "日志轮转大小", { unit: "MB" }),
        f("housekeeping.log_keep", "日志保留份数", { unit: "份" }),
      ] },
    ],
  },
};

// ---- A chat's single-page 配置: grouped logically without a nested secondary sidebar ----
const CHAT_SECTIONS = [
  { id: "basics", title: "基本开关", fields: [
    f("memory", "长期记忆", { chat: "memory", chatOnly: true, kind: "bool", empty: false,
      help: "整理这个会话的事实与经历，回复时带入" }),
    f("proactive", "主动消息", { chat: "proactive", chatOnly: true, kind: "bool", empty: false,
      help: "允许发送提醒、纪念日和天气等插件推送" }),
    f("emoji.send_enabled", "发送表情包", { chat: "emoji.send_enabled", when: EMOJI_ON }),
    f("proactive.timezone", "时区", { chat: "timezone", enum: TZ_ENUM }),
    f("proactive.quiet_hours", "免打扰时段", { chat: "quiet_hours", kind: "quiet_hours" }),
  ] },
  { id: "red_packet", title: "抢红包", agentOnly: true, fields: [  // agentOnly: only agent-wechat can open packets
    f("red_packet.enabled", "自动抢红包", { chat: "red_packet.enabled", help: "是否在这个会话自动抢普通红包与拼手气红包" }),
    f("red_packet.min_delay_seconds", "最短延迟", { chat: "red_packet.min_delay_seconds", unit: "秒", step: 0.5, when: RED_PACKET_ON }),
    f("red_packet.max_delay_seconds", "最长延迟", { chat: "red_packet.max_delay_seconds", unit: "秒", step: 0.5, when: RED_PACKET_ON }),
    f("red_packet.distribution", "随机节奏", { chat: "red_packet.distribution", enum: RED_PACKET_DIST, when: RED_PACKET_ON }),
    f("red_packet.probability", "抢包概率", { chat: "red_packet.probability", unit: "%", step: 5, when: RED_PACKET_ON }),
    f("red_packet.quiet_hours", "夜间休眠不抢", { chat: "red_packet.quiet_hours", kind: "quiet_hours", when: RED_PACKET_ON }),
    f("red_packet.skip_words", "跳过祝福语关键词", { chat: "red_packet.skip_words", kind: "strlist",
      placeholder: "输入关键词后回车…", when: RED_PACKET_ON }),
    f("red_packet.when_chat_off", "暂停回复的会话也抢", { chat: "red_packet.when_chat_off", advanced: true, when: RED_PACKET_ON,
      help: "此会话关掉「启用机器人」时是否照常抢红包" }),
    f("red_packet.cooldown_seconds", "两次抢包间隔", { chat: "red_packet.cooldown_seconds", unit: "秒", step: 0.5,
      advanced: true, when: RED_PACKET_ON, help: ZERO_OFF }),
    f("red_packet.max_per_day", "每日抢包上限", { chat: "red_packet.max_per_day", unit: "个", advanced: true,
      when: RED_PACKET_ON, help: ZERO_OFF }),
    f("red_packet.skip_senders", "不抢特定发送者", { chat: "red_packet.skip_senders", kind: "strlist",
      placeholder: "输入微信名、备注或 wxid 后回车…", advanced: true, when: RED_PACKET_ON }),
    f("red_packet.reply_after", "抢到后互动", { chat: "red_packet.reply_after", enum: RED_PACKET_REPLY,
      advanced: true, when: RED_PACKET_ON }),
  ] },
  { id: "context", title: "背景与称呼", fields: [
    f("members", "群成员说明", { chat: "members", chatOnly: true, kind: "longstr", empty: "", group: true,
      placeholder: "每行写一个人怎么称呼、和其他人是什么关系，比如：爸爸 = 张建国",
      help: "告诉机器人群里谁是谁。群消息里的人显示为「微信名（群昵称）」，这里用微信名写，群昵称改了也不用跟着改" }),
    f("stt_terms", "语音专有名词", { chat: "stt_terms", chatOnly: true, kind: "strlist", empty: [],
      placeholder: "输入词条后回车添加…", help: "常说的人名、小名和地名，可加说明如「大强：张建国的小名」" }),
  ] },
  { id: "reply", title: "回复与模型", fields: [
    f("models.reply", "回复模型", { chat: "models.reply", kind: "role", role: "reply" }),
    f("llm.system_prompt", "回复提示词", { chat: "system_prompt", kind: "longstr", nav: true }),
    f("llm.group_prompt", "群聊补充提示词", { chat: "group_prompt", kind: "longstr", nav: true, group: true }),
    f("llm.location", "搜索地区", { chat: "search_location", kind: "search_location" }),
    f("llm.web_search", "联网搜索", { chat: "llm.web_search", advanced: true }),
    f("llm.wechat_emoji", "使用微信表情", { chat: "llm.wechat_emoji", advanced: true }),
    f("llm.max_images", "附带图片数量", { chat: "llm.max_images", unit: "张", advanced: true }),
    f("llm.timeout_seconds", "请求超时", { chat: "llm.timeout_seconds", unit: "秒", advanced: true }),
  ] },
  { id: "group", title: "群聊规则", group: true, fields: [
    f("group.auto", "主动发言", { chat: "group.auto", help: "关掉后只在被 @ 或引用时回复" }),
    f("group.reply_threshold", "发言阈值", { chat: "group.reply_threshold", step: 0.05, when: GROUP_SCORED,
      help: "0～1，越高越安静" }),
    f("group.quote_reply", "被插话时引用原消息", { chat: "group.quote_reply", advanced: true, when: AGENT_WECHAT }),
    f("summary.auto", "自动总结语音", { chat: "summary.auto" }),
    f("summary.min_voices", "语音总结触发条数", { chat: "summary.min_voices", unit: "条", when: SUMMARY_AUTO }),
    f("group.names", "机器人别名", { chat: "group.names", kind: "strlist", placeholder: "输入别名后回车添加…", advanced: true }),
    f("group.voice_reply_threshold", "语音消息阈值", { chat: "group.voice_reply_threshold", step: 0.01,
      advanced: true, when: GROUP_SCORED }),
    f("group.wait_seconds", "发言延迟", { chat: "group.wait_seconds", unit: "秒", advanced: true, when: GROUP_AUTO }),
    f("group.cooldown_minutes", "发言冷却时间", { chat: "group.cooldown_minutes", unit: "分钟", advanced: true, when: GROUP_AUTO }),
    f("group.share_cooldown_minutes", "分享回应冷却时间", { chat: "group.share_cooldown_minutes", unit: "分钟", advanced: true,
      when: GROUP_AUTO }),
    f("group.topics", "主动插话的话题", { chat: "group.topics", advanced: true, when: GROUP_AUTO }),
    f("group.judge_api", "判断模式", { chat: "group.judge_api", advanced: true, when: GROUP_AUTO,
      enum: { decisions: "打分", responses: "模型判断" } }),
    f("group.judge_prompt", "发言判断提示词", { chat: "judge_prompt", kind: "longstr", advanced: true, when: GROUP_AUTO }),
    f("group.mention_prompt", "被 @ 回复指令", { chat: "mention_prompt", kind: "longstr", advanced: true }),
    f("group.auto_prompt", "主动发言指令", { chat: "auto_prompt", kind: "longstr", advanced: true, when: GROUP_AUTO }),
    f("summary.wait_seconds", "语音总结静默等待", { chat: "summary.wait_seconds", unit: "秒", advanced: true, when: SUMMARY_AUTO }),
    f("summary.prompt", "总结提示词", { chat: "summary_prompt", kind: "longstr", advanced: true }),
  ] },
];

// Static path lookups (avoid per-render mutable registries)
const SYS_SCHEMA = Object.fromEntries(
  Object.values(SYS_PAGES).flatMap(p => p.sections.flatMap(s => s.fields)).map(fd => [fd.path, fd])
);
// a setting's key in a chat's [chat_profiles.<chat>], by its config path (what a `when` names)
const CHAT_KEY = Object.fromEntries(CHAT_SECTIONS.flatMap(s => s.fields).map(fd => [fd.path, fd.chat]));
const CHAT_SCHEMA = {
  ...Object.fromEntries(CHAT_SECTIONS.flatMap(s => s.fields).map(fd => [fd.chat, fd])),
  location: { label: "地点", kind: "geo", help: "查这里的天气；经纬度可以在地图上查，比如北京是 39.90、116.40" },
  // on the 高德地图 / Google 地图 plugin pages (both use the one list)
  places: { label: "常用地点", kind: "longstr", chat: "places", chatOnly: true, empty: "",
    placeholder: "每行一个：名字 = 地址，比如：\n家（爸妈）= XX市XX区XX小区\n外婆家 = XX县XX镇XX村",
    help: "有人说「回家」「去外婆家」时直接按这里的地址查，不用再问；几个人的家可在括号里写是谁的" },
};
