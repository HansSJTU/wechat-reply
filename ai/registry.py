"""Which model a role uses: [models] in config.toml names it "provider/model" (or another role to follow), and
[providers] (on top of PROVIDERS below) says how to reach that provider.

    [models.reply]
    use = "openai/gpt-6.2-sol"      # the first "/" splits provider from model: "openrouter/google/gemini-x"
    effort = "low"
    [models.vision]
    use = "reply"                   # no "/": follow that role, its params under this role's own

A role's table is laid over its ROLES default, so `[models.video] thinking = true` keeps the default model;
a role the code doesn't know follows `reply`. [chat_profiles.<chat>.models.<role>] overrides a role per chat
(wxbot.core.config.chat_llm_cfg merges it into the `models` it hands over). Wherever a role is asked for, a
"provider/model" spec works too (one-off scripts name models directly).
"""
from dataclasses import dataclass, field
from typing import NamedTuple

# Known providers; [providers.<id>] in config.toml overrides any field or adds one. providers() fills in
# `key` (its name in secrets/keys.toml, default <id>_api_key). What a provider can do:
#   api        how `generate` talks to it: "responses" (OpenAI Responses API, POST {base_url}/responses) or
#              "chat" (OpenAI-compatible Chat Completions, POST {base_url}/chat/completions); unset: it has no
#              text model, only the other APIs below (火山豆包语音: transcription)
#   effort     how a chat API takes reasoning effort: "reasoning_effort" (default) or "reasoning" (OpenRouter)
#   thinking   how it switches thinking on / off: "type" ({"thinking": {"type": "enabled"}}: Ark, DeepSeek, Zhipu,
#              Hunyuan), "reasoning" ({"reasoning": {"enabled": true}}: OpenRouter), or "enable_thinking"
#              ({"enable_thinking": true}: DashScope, Qianfan); unset: the role's thinking is ignored
#   body       fields every Chat Completions request carries ({"reasoning_split": true}: MiniMax keeps its
#              thinking out of `content`)
#   web_search "tool" (Responses API built-in web_search), "plugin" (OpenRouter web plugin) or "deepseek"
#              (DeepSeek server-side deepseek_web_search tool); unset: none, and a request for it goes without
#   video      how its models take a video: "responses" (an input_video part: Ark), "chat" (a video_url part in
#              Chat Completions: OpenRouter) or "gemini" (Gemini's native generateContent, ai/gemini.py: its
#              OpenAI-compatible endpoint takes no video); unset: it can't be the 视频理解 model
#   files      it has a Files API for videos too big to send inline (Ark's /files, Gemini's resumable upload)
#   inline_max_mb  the largest video it takes inline (raw MB; [video] inline_max_mb caps it further)
#   pull_urls  it fetches a video URL itself (a domestic CDN link, instead of uploading the file)
#   decisions  its Decisions API dialect at decisions_url: "openai" (text and images) or "gemini" (text,
#              images and audio). A provider without one still serves a role that needs text decisions: ai.decide
#              asks its chat model for the probabilities instead (decisions.emulate, shown as 模拟打分)
#   transcribe its speech-to-text API: "openai" (POST {base_url}/audio/transcriptions), "deepseek"
#              (POST {base_url}/v1/tools/asr), "volc" (火山豆包语音 flash recognition) or "gemini"
#              (Gemini native generateContent with inline WAV audio)
#   suggest    {need: model id} the panel fills in when this provider is picked for a role that needs it
# label / help: how the /agent panel shows it.
PROVIDERS = {
    # Panel order: domestic first — tier one (DeepSeek, GLM, Kimi), then the rest by tier, aggregators last —
    # then abroad.
    "deepseek": {"label": "DeepSeek", "api": "chat", "base_url": "https://api.deepseek.com", "thinking": "type",
                 "web_search": "deepseek", "transcribe": "deepseek", "suggest": {"transcribe": "asr"},
                 "help": "platform.deepseek.com → API keys"},
    "zhipu": {"label": "智谱 GLM", "api": "chat", "base_url": "https://open.bigmodel.cn/api/paas/v4",
              "thinking": "type", "transcribe": "openai", "suggest": {"transcribe": "glm-asr"},
              "help": "open.bigmodel.cn → API Keys"},
    "moonshot": {"label": "月之暗面", "api": "chat", "base_url": "https://api.moonshot.cn/v1",
                 "help": "platform.moonshot.cn → API Key 管理"},
    "dashscope": {"label": "阿里云百炼", "api": "chat", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                  "thinking": "enable_thinking", "help": "百炼控制台 → API-KEY"},
    "ark": {"label": "火山方舟", "api": "responses", "base_url": "https://ark.cn-beijing.volces.com/api/v3",
            "thinking": "type", "video": "responses", "files": True, "pull_urls": True,
            "help": "火山引擎控制台 → 方舟 → API Key 管理"},
    "volcspeech": {"label": "火山豆包语音", "base_url": "https://openspeech.bytedance.com", "transcribe": "volc",
                   "suggest": {"transcribe": "bigmodel"},
                   "help": "火山引擎 豆包语音控制台（新版）→ API Key；要开通「录音文件识别极速版」"},
    "minimax": {"label": "MiniMax", "api": "chat", "base_url": "https://api.minimaxi.com/v1",
                "body": {"reasoning_split": True},
                "help": "platform.minimaxi.com → 账户管理 → 接口密钥"},
    "stepfun": {"label": "阶跃星辰", "api": "chat", "base_url": "https://api.stepfun.com/v1",
                "help": "platform.stepfun.com → 接口密钥"},
    "hunyuan": {"label": "腾讯混元", "api": "chat", "base_url": "https://tokenhub.tencentcloudmaas.com/v1",
                "thinking": "type",
                "help": "腾讯云控制台 → TokenHub → API Key 管理"},
    "qianfan": {"label": "百度千帆", "api": "chat", "base_url": "https://qianfan.baidubce.com/v2",
                "thinking": "enable_thinking",
                "help": "console.bce.baidu.com → 安全认证 → API Key"},
    "siliconflow": {"label": "硅基流动", "api": "chat", "base_url": "https://api.siliconflow.cn/v1",
                    "transcribe": "openai", "suggest": {"transcribe": "FunAudioLLM/SenseVoiceSmall"},
                    "help": "cloud.siliconflow.cn → API 密钥"},
    "openai": {"label": "OpenAI", "api": "responses", "base_url": "https://api.openai.com/v1", "web_search": "tool",
               "decisions": "openai", "transcribe": "openai",
               "help": "platform.openai.com → API keys"},
    "gemini": {"label": "Gemini", "api": "chat", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
               "decisions": "gemini", "video": "gemini", "transcribe": "gemini", "files": True, "inline_max_mb": 14,
               "suggest": {"video": "gemini-3.8-flash", "decisions:text": "gemini-decision-1",
                           "decisions:audio": "gemini-decision-1", "transcribe": "gemini-3.5-transcribe"},
               "help": "aistudio.google.com → Get API key"},
    "openrouter": {"label": "OpenRouter", "api": "chat", "base_url": "https://openrouter.ai/api/v1",
                   "effort": "reasoning", "thinking": "reasoning", "web_search": "plugin", "video": "chat",
                   "help": "openrouter.ai → Keys；账户里至少要有 1 美元余额才能传视频"},
}
APIS = ("responses", "chat")
DECISIONS_INPUT = {"openai": ("text",), "gemini": ("text", "audio")}  # what each Decisions dialect hears
TRANSCRIBE = ("openai", "deepseek", "volc", "gemini")
VIDEO = ("responses", "chat", "gemini")


class Role(NamedTuple):
    label: str
    description: str
    needs: str        # the API it needs: "generate" (text / images), "video", "decisions:text",
    default: dict     # "decisions:audio" or "transcribe"; default: its table when [models] doesn't set one
    follows: bool = True  # False: its `use` must name a model, not another role (视频理解: the others take no video)


# Every role the code asks for. config.toml's [models] lists the same tables (tests/test_ai.py checks it).
ROLES = {
    "reply": Role("回复", "开启的聊天里的回复", "generate", {"use": "deepseek/deepseek-flash", "effort": "low"}),
    "vision": Role("表情包识别", "识别、标注收到的表情包", "generate", {"use": "reply", "effort": "low"}),
    "link_summary": Role("链接摘要", "分享链接、文件、帖子和转发记录的配图、B站字幕的简介", "generate", {"use": "reply", "effort": "low"}),
    "judge": Role("发言判断（模型）", "群里没人叫它时判断要不要说话（判断模式选「模型判断」时用）", "generate",
                  {"use": "reply", "effort": "low"}),
    "summary": Role("语音总结", "把一串语音总结给没空听的人", "generate", {"use": "reply", "effort": "low"}),
    "memory": Role("长期记忆", "提取记忆、每日整理", "generate", {"use": "reply", "effort": "low"}),
    "proactive": Role("主动消息", "写提醒和插件消息，安排天气提醒的时间", "generate", {"use": "reply", "effort": "low"}),
    "video": Role("视频理解", "视频号、聊天视频、小红书 / 微博 / B站视频的总结", "video",
                  {"use": "ark/doubao-seed-2-1-lite-260915", "thinking": False}, follows=False),
    "decide": Role("发言判断（评分）", "群里没人叫它时给新消息打分、决定要不要说话（默认的判断模式），也用来筛选新闻、粗看「盯消息」的网页变化", "decisions:text",
                   {"use": "deepseek/deepseek-flash", "thinking": False}),
    "stt": Role("语音转写", "开启的聊天里的语音转写", "transcribe", {"use": "deepseek/asr"}),
}
NEEDS_LABEL = {"generate": "对话模型接口", "video": "能看视频的接口", "decisions:text": "看文字的 Decisions API",
               "decisions:audio": "听音频的 Decisions API", "transcribe": "语音转写接口"}


@dataclass(frozen=True)
class Model:
    role: str
    provider: str
    name: str                                   # the model id the provider knows
    api: str
    base_url: str
    key: str                                    # its API key's name in secrets/keys.toml
    params: dict = field(default_factory=dict)  # the role's settings besides `use` (effort, thinking, ...)
    options: dict = field(default_factory=dict)  # the provider's other fields (what it can do, label, help)

    @property
    def brand(self) -> str:
        """The provider's display name ("OpenRouter", "火山方舟")."""
        return self.options.get("label") or self.provider

    @property
    def label(self) -> str:
        return f"{self.brand} · {self.name}"


def providers(cfg) -> dict[str, dict]:
    """PROVIDERS with [providers] laid over them; every one with its `key` name and a base_url without a
    trailing "/"."""
    own = _cfg(cfg).get("providers") or {}
    out = {}
    for pid in {*PROVIDERS, *own}:
        p = {**PROVIDERS.get(pid, {}), **(own.get(pid) or {})}
        out[pid] = {**p, "key": p.get("key") or f"{pid}_api_key", "base_url": str(p.get("base_url") or "").rstrip("/")}
    return out


def load_config() -> dict:
    """The config for calls made with cfg=None. The bot always hands its config over; an app that relies on
    None (an outside script or service reusing ai/) replaces this with its own loader."""
    raise RuntimeError("ai: cfg=None needs ai.registry.load_config set to the app's config loader")


def _cfg(cfg) -> dict:
    return load_config() if cfg is None else cfg


def _entry(models: dict, role: str) -> dict:
    """The role's table over its ROLES default (a role the code doesn't know: over following reply)."""
    own = models.get(role)
    if own is not None and not isinstance(own, dict):
        raise ValueError(f"models.{role} 必须是表（use = \"供应商/模型\"）")
    default = ROLES[role].default if role in ROLES else {"use": "reply"}
    return {**default, **(own or {})}


def resolve(cfg, role: str) -> Model:
    """The model `role` uses with `cfg` (an [llm] dict from chat_llm_cfg, the whole config, or None for the
    config files): follows `use` through other roles, each one's params giving way to the ones nearer `role`.
    `role` may also be a "provider/model" spec."""
    cfg = _cfg(cfg)
    models = cfg.get("models") or {}
    seen, params, use = [], {}, role
    while "/" not in use:
        if use in seen:
            raise ValueError(f"[models] 循环引用：{' → '.join([*seen, use])}")
        seen.append(use)
        e = _entry(models, use)
        nxt = e.pop("use", "")
        if not isinstance(nxt, str) or not nxt.strip():
            raise ValueError(f"models.{use}.use 要写成 \"供应商/模型\" 或另一个用途名")
        if "/" not in nxt and use in ROLES and not ROLES[use].follows:
            raise ValueError(f"「{ROLES[use].label}」要单独指定能看视频的模型（use = \"供应商/模型\"），"
                             f"不能跟随「{ROLES[nxt.strip()].label if nxt.strip() in ROLES else nxt.strip()}」")
        params = {**e, **params}
        use = nxt.strip()
    pid, name = use.split("/", 1)
    if not pid or not name.strip():
        raise ValueError(f"[models.{role}] 用了 {use!r}：要写成 \"供应商/模型\"")
    p = providers(cfg).get(pid)
    if not p or not p["base_url"] or (p.get("api") not in APIS and not _special(p)):
        raise ValueError(f"[models.{role}] 用了 {use}：供应商 {pid} 没有配置（[providers.{pid}] 要有 api 和 base_url）")
    opts = {k: v for k, v in p.items() if k not in ("api", "base_url", "key")}
    return Model(role, pid, name.strip(), p.get("api") or "", p["base_url"], p["key"], params, opts)


def _special(p: dict) -> bool:
    """A provider without a text model that still has another API (火山豆包语音)."""
    return "api" not in p and (p.get("transcribe") in TRANSCRIBE or bool(p.get("decisions")))


def can(provider: dict, needs: str) -> bool:
    """Whether a provider (a providers() entry, or a Model's options plus "api") has the API a role needs
    (Role.needs): natively, or for text decisions through its chat model (decisions_mode "chat")."""
    kind, _, heard = needs.partition(":")
    if kind == "decisions":
        return decisions_mode(provider, heard) is not None
    if kind == "transcribe":
        return provider.get("transcribe") in TRANSCRIBE
    if kind == "video":
        return provider.get("video") in VIDEO
    return provider.get("api") in APIS


def decisions_mode(provider: dict, heard: str = "text") -> str | None:
    """How a provider answers Decisions questions about `heard` input: "native" (its Decisions API), "chat"
    (its chat model writes the probabilities: decisions.emulate; text only) or None."""
    if heard in DECISIONS_INPUT.get(provider.get("decisions"), ()):
        return "native"
    return "chat" if heard == "text" and provider.get("api") in APIS else None


def supports(m: Model, needs: str) -> bool:
    return can({**m.options, "api": m.api}, needs)


def effort_dropped(m: Model) -> bool:
    """The role turns thinking off on a provider that switches it, so its effort is not sent: a role that moved
    off OpenAI (default effort "low") would otherwise send contradictory fields. The Responses adapter only
    knows the "type" switch (Ark); Chat Completions knows every switch."""
    t = m.options.get("thinking")
    return ("thinking" in m.params and not m.params["thinking"]
            and (t == "type" or (m.api == "chat" and bool(t))))


def check(cfg) -> None:
    """Raise ValueError for a [models] / [providers] table that can't resolve, or a role whose provider lacks
    the API it needs (for wxbot.core.config.validate_config)."""
    models = cfg.get("models") or {}
    if not isinstance(models, dict):
        raise ValueError("[models] 必须是表")
    for pid, p in (cfg.get("providers") or {}).items():
        if not isinstance(p, dict):
            raise ValueError(f"[providers.{pid}] 必须是表")
        if "api" in p and p["api"] not in APIS:
            raise ValueError(f"providers.{pid}.api 只能是 {' / '.join(APIS)}")
    for role in {*models, *ROLES}:
        m = resolve(cfg, role)
        if role in ROLES and not supports(m, ROLES[role].needs):
            raise ValueError(f"「{ROLES[role].label}」要用{NEEDS_LABEL[ROLES[role].needs]}，{m.brand} 没有")
