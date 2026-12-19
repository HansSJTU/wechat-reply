"""Deep analysis reply tool: a high-thinking model writes a faithful, detailed Markdown summary, rendered as one
continuous mobile-friendly editorial PNG long image (native macOS WKWebView) and sent as an original-quality WeChat image.

Per chat: `DeepAnalysisPlugin` is a reply-tool `ChatAttachable` (`[chat_profiles.<chat>.plugins] deep_analysis = true`,
category 回复工具; needs no 主动消息). Globally: `[deep_analysis]` (`Configurable`, under 系统设定 → 提醒与插件 → 回复工具).
Model & reasoning effort live directly inside `[deep_analysis]` (self-contained reply tool, no extra `[models.*]` role).

Flow when enabled on an image-capable transport:
  1. The fast `[models.reply]` gets `deep_analyze(url, file_name, topic, focus)` (not on unprompted group turns).
  2. Calling `deep_analyze` validates the target and model key immediately and queues a background job; the fast
     model sends a brief natural confirmation right away so the chat stays responsive.
  3. The background worker loads the full unclipped article / document / Bilibili or YouTube transcript (falling
     back to adaptive silence-split audio STT via `wxbot/media/long_audio.py` when a video has no subtitles), and
     the configured high-thinking model (default `openai/gpt-6.2-sol`, `effort = "high"`; web search only for thin
     sources, open topics or an explicit fact-check focus) writes a free-form Markdown summary in ONE call. No JSON
     schema: a strict schema with tight length caps had squeezed long talks into slogans and the analyst's own
     framing. `wxbot/features/deep_analysis/report.py` renders that Markdown deterministically (tables → three-line
     tables, `A → B → C` → flow diagrams, ```chart blocks → SVG charts) and only the long image is sent; a report
     taller than one image WeChat decodes well is split at block boundaries and its pages go out together as one set.
  4. A compact text digest of the report is saved in `bot.db` alongside the image so follow-up questions in WeChat
     retain every key figure, table, and takeaway.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from ...core import schema
from ...infra import reply_steps
from .. import (ChatAttachable, TurnContext, TurnContribution, TurnOutcome,
                register_attachable, register_reply_feature)
from . import common, run
from . import report as report
from .common import (
    _ACTIVE_CHATS,
    _ACTIVE_LOCK,
    DEFAULTS,
    EFFORT_VALUES,
    ID,
    LIVE_FILE,
    NAME,
    SECTION,
    AnalysisError,
    AnalysisRequest,
    _asks_to_look_up,
    _check_model_ready,
    confirmation,
    enabled,
    settings,
)
from .common import LIVE_KEEP as LIVE_KEEP
from .common import AnalysisOutcome as AnalysisOutcome
from .common import _short_title as _short_title
from .common import release_chat as release_chat
from .common import resolve_model_spec as resolve_model_spec
from .common import try_acquire_chat as try_acquire_chat
from .run import MISMATCH as MISMATCH
from .run import MISMATCH_RULE as MISMATCH_RULE
from .run import WRITER_SYSTEM_PROMPT as WRITER_SYSTEM_PROMPT
from .run import _build_user_prompt as _build_user_prompt
from .run import _should_use_web_search as _should_use_web_search
from .run import run_analysis as run_analysis
from .source import MEDIA_DOWNLOAD_MAX_BYTES as MEDIA_DOWNLOAD_MAX_BYTES
from .source import _load_media as _load_media
from .source import load_source as load_source
from .targets import COMMENT_SECONDS as COMMENT_SECONDS
from .targets import DIRECT_QUOTE_SECONDS as DIRECT_QUOTE_SECONDS
from .targets import FALLBACK_SECONDS as FALLBACK_SECONDS
from .targets import JUST_SHARED_SECONDS as JUST_SHARED_SECONDS
from .targets import QUOTE_LOOKBACK_SECONDS as QUOTE_LOOKBACK_SECONDS
from .targets import QUOTE_NOTE as QUOTE_NOTE
from .targets import TargetPicker
from .targets import _media_of as _media_of
from .targets import _names_page as _names_page
from .targets import _pick_url as _pick_url
from .targets import _recent_excerpt as _recent_excerpt
from .targets import _same_url as _same_url
from .targets import _Shares as _Shares
from .targets import summary_targets_content as summary_targets_content

LABELS = {
    "model": {
        "label": "分析模型",
        "placeholder": "openai/gpt-6.2-sol（留空跟随主力回复模型）",
        "help": "写成「供应商/模型」（如 openai/gpt-6.2-sol）；留空则跟随主力回复模型，仍使用下方推理强度",
    },
    "effort": {
        "label": "推理强度",
        "seg": True,
        "enum": {"": "默认", "minimal": "最低", "low": "低", "medium": "中", "high": "高"},
        "help": "深度调研与研报提炼建议保持「高」",
    },
    "web_search": {
        "label": "联网辅助调研",
        "help": "分析时允许模型按需联网补充背景资料或查证公开数据（需模型供应商支持联网搜索）",
    },
    "audio_fallback": {
        "label": "无字幕视频音轨转写",
        "help": "B站 / YouTube 演讲视频没有字幕时，自动用 yt-dlp + ffmpeg 抽音轨并按 STT 供应商能力自适应分段转写",
    },
    "max_audio_minutes": {
        "label": "音轨转写时长上限",
        "unit": "分钟",
        "advanced": True,
        "when": {"deep_analysis.audio_fallback": True},
        "help": "超过该时长的无字幕视频不做音轨转写（5～240 分钟）",
    },
    "max_source_chars": {
        "label": "原文读取上限",
        "unit": "字",
        "advanced": True,
        "help": "喂给深度分析模型的文章、文件或字幕最大字数（绕开日常聊天的短截断）",
    },
    "timeout_seconds": {
        "label": "模型超时时间",
        "unit": "秒",
        "advanced": True,
        "help": "高思考撰写 + 联网调研的接口超时上限（30～600 秒）",
    },
    "width": {
        "label": "长图逻辑宽度",
        "unit": "px",
        "advanced": True,
        "help": "手机竖屏阅读基准宽度（推荐 420～460 px）",
    },
    "scale": {
        "label": "渲染清晰度倍数",
        "unit": "倍",
        "advanced": True,
        "help": "2 倍即 880px 宽 Retina 高清图（1～3 倍）",
    },
}

TOOL_INSTRUCTIONS = (
    "本会话已开启「深度分析」高思考研报长图工具（deep_analyze）："
    "当对方分享了长文章、公众号、PDF/文档、B站或 YouTube 演讲视频、视频号或聊天里的视频，并要求深度总结、详细分析、拆解核心观点、"
    "整理成报告/长图，或者提出需要系统联网调研与数据对比的复杂问题时，调用 deep_analyze 启动后台高思考分析。"
    "调用后工具会立即返回，按工具结果里 note 的说法，自然简短地回复一句“收到，我仔细读完整理成研报长图发你，稍等一两分钟”之类的话"
    "（提不提查资料以 note 里那句为准：那句没说要查，就别说要查背景、查数据）"
    "（不要自己再用文字大段总结一遍，也不要说发不了长图）。"
    "注意：平时闲聊、一句话能答完的简单事实查询，或对方只是随口问一句“这讲啥的”，不要调用 deep_analyze，直接简短回复即可。"
    "若决定不回复（输出 [不回]），绝不要调用 deep_analyze。"
)


def clear_live() -> None:
    """Clear any stale live deep-analysis entries when the bot starts."""
    common.clear_live(LIVE_FILE)


def set_live(chat: str, entry: dict | None) -> None:
    """Update (`entry`) or remove (`None`) `chat`'s live deep-analysis progress for `/agent`."""
    common.set_live(chat, entry, LIVE_FILE)


def launch_analysis(
    req: AnalysisRequest,
    cfg: dict,
    lcfg: dict,
    *,
    to=None,
    tz=None,
    deliver_images,
    deliver_text,
    is_stopped,
    is_chat_on,
) -> bool:
    """Run a queued deep analysis in the background and deliver ONLY the resulting long image(s)."""
    return run.launch_analysis(
        req, cfg, lcfg,
        to=to, tz=tz,
        deliver_images=deliver_images, deliver_text=deliver_text,
        is_stopped=is_stopped, is_chat_on=is_chat_on,
        _run=run_analysis, _set_live=set_live,
    )


def build_tools(
    cfg: dict,
    chat: str,
    *,
    resolved=None,
    can_send: bool = True,
    history: list[dict] | None = None,
    unprompted: bool = False,
    media_downloader=None,
    live_batch: list[dict] | None = None,
    tz=None,
) -> tuple[list[dict], dict, str, list[AnalysisRequest]]:
    """Return `(tools, handlers, instructions, planned_requests)` for one reply turn. media_downloader(kind, handle):
    the transport's downloader for a 视频号 ("finder") or chat video ("video"), or None. tz: the chat's timezone."""
    if unprompted or not enabled(cfg, chat, resolved=resolved, can_send=can_send):
        return [], {}, "", []

    s = settings(cfg, chat, resolved=resolved)
    planned: list[AnalysisRequest] = []
    picker = TargetPicker(
        cfg, chat, s, history,
        media_downloader=media_downloader, live_batch=live_batch, tz=tz,
    )

    def deep_analyze(url: str | None = None, file_name: str | None = None, video: str | None = None,
                     topic: str | None = None, focus: str | None = None) -> dict:
        if planned:
            return {"ok": False, "error": "本轮已经提交了一个深度分析任务，无需重复调用。"}
        with _ACTIVE_LOCK:
            if chat in _ACTIVE_CHATS:
                return {"ok": False, "error": "当前会话已有一份深度分析长图正在后台生成中，请等这份发完再发起新的。"}

        err, req = picker.resolve(url=url, file_name=file_name, video=video, topic=topic, focus=focus)
        if err is not None or req is None:
            return err or {"ok": False, "error": "缺少要深度分析的链接、文件或主题"}

        try:
            m, _, _ = _check_model_ready(cfg, s)
        except AnalysisError as e:
            return {"ok": False, "error": str(e)}

        planned.append(req)
        look_up = _asks_to_look_up(req.settings, req)
        return {
            "ok": True,
            "queued": True,
            "model": m.label,
            "target": req.url or (req.file_info["name"] if req.file_info else "")
            or (req.media["title"] if req.media else "") or req.topic,
            "note": (
                "深度分析后台任务已受理，完成后会自动将高清研报长图直接发到微信。"
                + f"现在请简短自然地回复对方一句“{confirmation(req)}”即可"
                + ("，保留书名号里的名字让对方知道分析的是哪一条" if req.label else "")
                + ("；不要自己展开长文总结。" if look_up else
                   "；不要说要查背景、查数据，也不要自己展开长文总结。")
            ),
        }

    spec = {
        "type": "function",
        "name": "deep_analyze",
        "description": (
            "启动后台高思考深度分析，把内容整理成研报长图，完成后直接发到微信。"
            "适用于对方丢来长文章、PDF/文档、B站/YouTube 演讲视频、视频号或聊天里的视频，并要求深度总结/分析/整理研报；"
            "或要求系统联网调研对比某主题。对方引用了一条消息说“深度分析一下”时，分析的就是被引用的那条，不能换成别的。"
            "拿不准对方指哪一条时先问，不要猜。"
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["url", "file_name", "video", "topic", "focus"],
            "properties": {
                "url": {
                    "type": ["string", "null"],
                    "description": "聊天中出现过的文章或 B站/YouTube 视频完整网址；不是分析链接则传 null",
                },
                "file_name": {
                    "type": ["string", "null"],
                    "description": "聊天中出现过的文件名（如 report.pdf）；不是分析文件则传 null",
                },
                "video": {
                    "type": ["string", "null"],
                    "description": "聊天里的视频号或视频消息：填它标题、作者或简介里的几个字，对方引用的或最近的那条可填“最近”；不是分析视频则传 null",
                },
                "topic": {
                    "type": ["string", "null"],
                    "description": "非针对特定链接/文件/视频时的纯开放调研主题；分析或结合某个链接/文件/视频做延伸调研或核实时，填对应对象参数并把要求写进 focus，这里传 null",
                },
                "focus": {
                    "type": ["string", "null"],
                    "description": "仅当用户在本条消息里明确提出特定追问角度、逐条核实或结合原资料延伸调研某方向时填写；如果用户只是让深度分析/总结整篇内容（即便同一链接之前分析过），必须传 null，不要自行发挥",
                },
            },
        },
    }
    wrapped = reply_steps.label(
        deep_analyze,
        lambda a: {
            "name": f"启动深度分析 {reply_steps.short(a.get('topic') or a.get('file_name') or a.get('video') or (urlsplit(a.get('url') or '').hostname or ''), 24)}".strip(),
            "tag": "深度分析",
            "kind": "skill",
        },
        lambda res: f"已派发（{res['model']}）" if res.get("queued") else (res.get("error") or ""),
    )
    return [spec], {"deep_analyze": wrapped}, TOOL_INSTRUCTIONS, planned


def _validate_table(tbl: dict, label: str) -> None:
    if "effort" in tbl:
        eff = tbl["effort"]
        if not isinstance(eff, str) or eff not in EFFORT_VALUES:
            raise ValueError(f"{label}.effort 只能是 {' / '.join(v or '(空)' for v in EFFORT_VALUES)}")
    if "model" in tbl:
        val = tbl["model"]
        if not isinstance(val, str):
            raise ValueError(f"{label}.model 必须是字符串")
        s = val.strip()
        if s and "/" in s:
            pid, name = s.split("/", 1)
            if not pid.strip() or not name.strip():
                raise ValueError(f"{label}.model 要写成 \"供应商/模型\" 或留空")


schema.register(schema.Section(
    SECTION,
    (
        schema.Field("enabled", "bool"),
        schema.Field("model", "str"),
        schema.Field("effort", "str"),
        schema.Field("web_search", "bool"),
        schema.Field("timeout_seconds", "num", lo=30, hi=600),
        schema.Field("max_source_chars", "num", lo=4000, hi=300000),
        schema.Field("audio_fallback", "bool"),
        schema.Field("max_audio_minutes", "num", lo=5, hi=240),
        schema.Field("width", "num", lo=320, hi=800),
        schema.Field("scale", "num", lo=1, hi=3),
    ),
    defaults=DEFAULTS,
    check=_validate_table,
))

CONFIG = schema.register_configurable(schema.Configurable(
    ID,
    NAME,
    "遇到长文、PDF 或 B站/YouTube 演讲视频需要深度总结调研时，后台调用高思考模型联网调研并生成手机友好的杂志研报长图。",
    section=SECTION,
    default_on=True,
    keyed=True,
    labels=LABELS,
))


class DeepAnalysisPlugin(ChatAttachable):
    id = ID
    name = NAME
    description = "按需后台调用高思考模型对文章、文件、B站/YouTube 演讲做联网深度分析，直接发送研报风数据长图"
    category = "回复工具"
    settings_page = f"proactive|source:{ID}"

    def validate_config(self, cfg: dict, pfx: str) -> None:
        _validate_table(cfg, pfx)


register_attachable(DeepAnalysisPlugin())


class _DeepAnalysisFeature:
    id = ID
    order = 60

    def prepare_turn(self, ctx: TurnContext) -> TurnContribution:
        da_tools, da_handlers, da_guide, planned_analyses = build_tools(
            ctx.cfg,
            ctx.chat,
            resolved=ctx.profiles,
            can_send=ctx.can_send_images,
            history=ctx.history,
            unprompted=ctx.unprompted,
            media_downloader=ctx.media_downloader,
            live_batch=ctx.live_batch,
            tz=ctx.tz,
        )
        if not da_tools:
            return TurnContribution()

        def finish(outcome: TurnOutcome, declined: bool) -> None:
            analyses = [] if (declined or ctx.unprompted) else list(planned_analyses)
            hooks = ctx.delivery
            if not analyses or hooks is None:
                return
            if not outcome.text:
                outcome.text = confirmation(analyses[0])
            for req in analyses:
                outcome.after_send.append(lambda req=req: launch_analysis(
                    req,
                    ctx.cfg,
                    ctx.lcfg,
                    to=ctx.reply_to,
                    tz=ctx.tz,
                    deliver_images=hooks.deliver_images,
                    deliver_text=hooks.deliver_text,
                    is_stopped=hooks.is_stopped,
                    is_chat_on=hooks.is_chat_on,
                ))

        return TurnContribution(
            specs=da_tools,
            handlers=da_handlers,
            guide=da_guide,
            shown_in_steps=True,
            finish=finish,
            finish_order=10,
        )


register_reply_feature(_DeepAnalysisFeature())
