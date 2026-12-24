"""SVG drawing reply tool: renders `<svg>` diagrams, sketches and cards to 2x PNG images and sends them to WeChat.

Per chat: `SvgPlugin` is a reply-tool `ChatAttachable` (`[chat_profiles.<chat>.plugins] svg = true`, category 回复工具;
needs no 主动消息). Globally: `[svg]` (`Configurable("svg", ...)`, on by default, under 系统设定 → 提醒与插件 → 回复工具).
While enabled on an image-capable transport:
  1. The reply model gets `send_svg(svg, title)`, which validates and rasterizes the SVG during the tool round so the
     model can fix any XML / layout error before replying.
  2. `finish_reply` renders any drawing (bare or in a code block) that still appears in the final reply text and
     strips its markup, so a drawing never reaches WeChat as code. Text that only mentions `<svg>` stays.
"""
from ..core import schema
from ..core.log import log
from ..infra import runtime
from ..infra.reply_steps import label, short
from ..media import svg as svg_media
from ..media.svg import RenderedSvg, SvgError
from . import (Ability, ChatAttachable, TurnContext, TurnContribution, TurnOutcome, chat_plugin_cfg, register_attachable,
               register_reply_feature)

ID = "svg"
NAME = "SVG 画图"
SECTION = "svg"
IMAGE_ONLY = "[仅图片]"
NOT_DRAWN = "图没画出来，再跟我说一声，我重画一张。"

DEFAULTS = {
    "enabled": True,
    "max_per_turn": 2,
    "scale": 2,
    "max_side": 2400,
}

LABELS = {
    "max_per_turn": {
        "label": "每次最多张数",
        "unit": "张",
        "help": "单次回复最多渲染并发送几张 SVG 图片（1～5）",
    },
    "scale": {
        "label": "渲染清晰度倍数",
        "unit": "倍",
        "help": "按 SVG 基准尺寸放大几倍光栅化（2 倍适合手机高清屏）",
        "advanced": True,
    },
    "max_side": {
        "label": "长边像素上限",
        "unit": "px",
        "help": "渲染后图片长边不超过该像素（400～4096）",
        "advanced": True,
    },
}

SEND_INSTRUCTIONS = (
    "本会话已开启 SVG 自动渲染发图：需要画示意图、流程图、结构草图、对比图、信息卡，或对方要求画图、把 SVG 转成图片时，"
    "调用 send_svg 提交完整的 <svg>...</svg>，系统会直接渲染成高清 PNG 图片发到微信。"
    "严禁在回复文字里粘贴任何 <svg> 源码或代码块，不要让对方“存成 .svg 文件用浏览器打开”，也不要说“我发不了图片/JPG”"
    "（即使历史消息里曾这样说过，现在已经能直接发图）。"
    "SVG 写法：带 xmlns=\"http://www.w3.org/2000/svg\"、明确的 viewBox 与 width/height，底层铺浅色背景 <rect>，"
    "中文设 font-family=\"sans-serif\"，文字只用 <text>/<tspan>（不支持 <foreignObject> 和外部图片链接）；"
    "若 send_svg 报错，按错误提示修正后重新调用。"
    "可以先写一两句自然简短的说明配合图片发送；若无需额外文字只发图，调用 send_svg 后直接只输出 [仅图片]；"
    "若决定不回复（输出 [不回]），不要调用 send_svg。"
)


def image_desc(title: str) -> str:
    """How a sent drawing reads in the chat history."""
    return f"[图片] {title}".strip()


def settings(cfg) -> dict:
    return {**DEFAULTS, **((cfg or {}).get(SECTION) or {})}


def enabled(cfg, chat: str, *, resolved=None, can_send: bool = True) -> bool:
    """True when `transport.can_send_images`, `[svg] enabled` is on globally, and `chat` enabled the `svg` plugin."""
    if not can_send or not settings(cfg)["enabled"]:
        return False
    return bool(chat_plugin_cfg(cfg, chat, ID, resolved=resolved)["enabled"])


def _recent_svg_context(history: list[dict] | None, limit: int = 2, max_chars: int = 12000) -> str:
    """Recent SVGs the bot drew in this chat window, so follow-up edits ('改宽一点') have the previous markup.
    A drawing somebody quoted from before the window comes first so newer ones do not crowd it out."""
    if not history:
        return ""
    order = ([i for i, h in enumerate(history) if h.get("quoted_old")]
             + [i for i in range(len(history) - 1, -1, -1) if not history[i].get("quoted_old")])
    picked: list[tuple[int, str]] = []
    used = 0
    for i in order:
        h = history[i]
        raw = h.get("svg") if h.get("role") == "assistant" else None
        if not raw or used + len(raw) > max_chars:
            continue
        title = (h.get("text") or "").removeprefix("[图片]").strip() or "未命名图稿"
        picked.append((i, f"--- {title} ---\n{raw}"))
        used += len(raw)
        if len(picked) >= limit:
            break
    if not picked:
        return ""
    picked.sort(key=lambda x: x[0])
    return ("【本会话最近发出的 SVG 图稿（对方要求修改原图时可在此基础上调整，勿在文字回复中贴出源码）】\n"
            + "\n\n".join(text for _, text in picked))


def build_tools(
    cfg,
    chat: str,
    *,
    resolved=None,
    can_send: bool = True,
    history: list[dict] | None = None,
) -> tuple[list[dict], dict, str, str, list[RenderedSvg]]:
    """Return `(tools, handlers, instructions, svg_context, planned_images)` for one reply turn."""
    if not enabled(cfg, chat, resolved=resolved, can_send=can_send):
        return [], {}, "", "", []
    s = settings(cfg)
    max_per_turn = max(1, int(s["max_per_turn"]))
    scale = float(s["scale"])
    max_side = int(s["max_side"])
    planned: list[RenderedSvg] = []

    def send_svg(svg: str, title: str):
        if len(planned) >= max_per_turn:
            return {"ok": False, "error": f"单次回复最多发送 {max_per_turn} 张 SVG 图片，本轮已达上限。"}
        try:
            rendered = svg_media.render_svg(svg, title=title, scale=scale, max_side=max_side)
        except SvgError as e:
            return {"ok": False, "error": str(e)}
        runtime.record(ID)
        if all(p.sha256 != rendered.sha256 for p in planned):
            planned.append(rendered)
        return {
            "ok": True,
            "width": rendered.width,
            "height": rendered.height,
            "title": rendered.title,
            "note": "已渲染为高清 PNG 图片，将随本次回复发出；回复文字中不要再贴 SVG 源码。若无需配文字说明，直接只输出 [仅图片]。",
        }

    spec = {
        "type": "function",
        "name": "send_svg",
        "description": "将一段完整的 <svg>...</svg> 渲染为高清 PNG 图片随本次回复发送（示意图、结构草图、流程图、对比卡等）。",
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["svg", "title"],
            "properties": {
                "svg": {
                    "type": "string",
                    "description": "完整的标准 <svg xmlns=\"http://www.w3.org/2000/svg\" ...>...</svg> 源码（不含 <foreignObject> 或外部图片链接）",
                },
                "title": {
                    "type": "string",
                    "description": "图片简短标题（如“自行车车架改装示意图”），用于聊天记录摘要",
                },
            },
        },
    }
    wrapped = label(
        send_svg,
        lambda a: {"name": f"画图 {short(a.get('title'))}".strip(), "tag": "SVG", "kind": "skill"},
        lambda res: f"{res['width']}×{res['height']}" if res.get("width") else "",
    )
    return [spec], {"send_svg": wrapped}, SEND_INSTRUCTIONS, _recent_svg_context(history), planned


def finish_reply(
    text: str,
    planned: list[RenderedSvg],
    *,
    cfg=None,
    chat: str = "",
    history: list[dict] | None = None,
    unprompted: bool = False,
) -> tuple[str, list[RenderedSvg]]:
    """Strip the drawings' markup from `text`, render those not yet in `planned`, and clean markers. A reply whose
    only drawing failed says so (NOT_DRAWN), unless nobody asked the bot to speak (`unprompted`)."""
    if not text:
        return "", []
    s = settings(cfg)
    max_per_turn = max(1, int(s["max_per_turn"]))
    scale = float(s["scale"])
    max_side = int(s["max_side"])

    images = list(planned)
    seen_sha = {img.sha256 for img in images}
    seen_svg = {img.svg for img in images}
    clean_text, raw_svgs = svg_media.extract_svgs(text)
    wanted = bool(raw_svgs) or IMAGE_ONLY in text
    for raw in raw_svgs:
        if len(images) >= max_per_turn:
            break
        try:
            rendered = svg_media.render_svg(raw, scale=scale, max_side=max_side)
        except SvgError as e:
            log(f"[{chat}] fallback svg render skipped: {e}")
            continue
        runtime.record(ID)
        if rendered.sha256 not in seen_sha and rendered.svg not in seen_svg:
            images.append(rendered)
            seen_sha.add(rendered.sha256)
            seen_svg.add(rendered.svg)

    # a line copying how an image of the bot's appears in the history is never sent as text; any other line
    # starting with [图片] is the reply's own words
    echoes = {"[图片]"} | {image_desc(img.title) for img in images} | {
        h["text"] for h in history or () if h.get("role") == "assistant" and h.get("image_path")}
    clean_text = "\n".join(line for line in clean_text.replace(IMAGE_ONLY, "").split("\n")
                           if line.strip() not in echoes).strip()
    if wanted and not images and not unprompted:
        clean_text = f"{clean_text}\n{NOT_DRAWN}".strip()
    return clean_text, images


schema.register(schema.Section(
    SECTION,
    (
        schema.Field("enabled", "bool"),
        schema.Field("max_per_turn", "num", lo=1, hi=5),
        schema.Field("scale", "num", lo=1, hi=4),
        schema.Field("max_side", "num", lo=400, hi=4096),
    ),
    defaults=DEFAULTS,
))

CONFIG = schema.register_configurable(schema.Configurable(
    ID,
    NAME,
    "回复需要画示意图、流程图、结构草图或卡片时，把 SVG 渲染成高清图片发出，不发源码。",
    section=SECTION,
    default_on=True,
    labels=LABELS,
))


class SvgPlugin(ChatAttachable):
    id = ID
    name = NAME
    description = "回复时把 SVG 示意图、流程图或结构草图自动渲染成高清图片发送，不在消息里发 SVG 源码"
    category = "回复工具"
    settings_page = f"proactive|source:{ID}"


register_attachable(SvgPlugin())


class _SvgFeature:
    id = ID
    order = 50
    abilities = (Ability(ID, "画图", "画示意图、流程图、结构草图，直接发成图片（画不了照片、写实插画）", tools=("send_svg",),
                         on=lambda ctx: enabled(ctx.cfg, ctx.chat, resolved=ctx.profiles, can_send=ctx.can_send_images)),)

    def prepare_turn(self, ctx: TurnContext) -> TurnContribution:
        svg_on = enabled(ctx.cfg, ctx.chat, resolved=ctx.profiles, can_send=ctx.can_send_images)
        s_tools, s_handlers, s_guide, s_ctx, planned_svgs = build_tools(
            ctx.cfg, ctx.chat, resolved=ctx.profiles, can_send=ctx.can_send_images, history=ctx.history,
        )

        def finish(outcome: TurnOutcome, declined: bool) -> None:
            if svg_on and (outcome.text or (planned_svgs and ctx.asked and not declined)):
                outcome.text, imgs = finish_reply(
                    outcome.text or IMAGE_ONLY,
                    planned_svgs,
                    cfg=ctx.cfg,
                    chat=ctx.chat,
                    history=ctx.history,
                    unprompted=not ctx.asked,
                )
                outcome.images.extend(imgs)

        return TurnContribution(
            specs=s_tools,
            handlers=s_handlers,
            guide=s_guide,
            context=s_ctx,
            shown_in_steps=True,
            allow_silent_marker=bool(s_tools),
            finish=finish if svg_on else None,
            finish_order=30,
        )


register_reply_feature(_SvgFeature())
