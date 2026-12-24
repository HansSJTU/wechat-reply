"""What the bot can do in this chat, told to the reply model in every reply: one list built from what each feature
declares (features.Ability) and the chat's switches, so the model neither denies what it has nor promises what it
has not. Also declares the abilities of the layers below, which cannot import this one: search, images, voices,
videos and the voice summaries the pipeline posts.
"""
import ai

from ..core.config import chat_summary_cfg
from ..media import stt, videos
from . import Ability, TurnContext, TurnContribution, all_abilities, register_ability, register_reply_feature

RULES = (
    "别人问你会不会、能不能做什么，或者要你做一件事时，以这份为准；聊天记录和参考资料里说过你“不会”“不支持”的，可能已经过时。\n"
    "- 列在上面的，别说自己不会；没开的，就说这里没开，要用得让机器人主人打开。\n"
    "- 上面没有的功能，直说做不了，别答应，也别说以后会做。聊天、翻译、写东西、算数、出主意、总结聊天这些你本来就会，没列也照做。\n"
    "- 没人问就别介绍自己会什么。问你能做什么，挑两三样跟对方有关的说，别整份念出来。"
)


def _text(a: Ability, ctx: TurnContext) -> str:
    return a.text(ctx) if callable(a.text) else a.text


def guide(ctx: TurnContext) -> str:
    """The list for this turn: what it can do now, what needs somebody to ask, what it does by itself, what is off."""
    now, ask, auto, off, quiet, unset = [], [], [], [], [], []
    for a in all_abilities():
        on = a.on(ctx)
        if on is None:
            continue
        if not on:
            (quiet if a.auto else off).append(a.name)
        elif a.lacks and (missing := a.lacks(ctx)):
            unset.append(f"{a.name}（{missing}）")
        elif a.auto:
            auto.append(_text(a, ctx))
        elif a.asked and not ctx.asked:
            ask.append(a.name)
        else:
            now.append(_text(a, ctx))
    parts = ["【你在这个会话里会的】"]
    if now:
        parts.append("现在就能做：\n" + "\n".join(f"- {t}" for t in now))
    if ask:
        parts.append(f"这一轮是你自己插话，做不了；有人想要，就请对方 @ 你再说一次：{'、'.join(ask)}")
    if auto:
        parts.append("你会自己做，不用人叫：\n" + "\n".join(f"- {t}" for t in auto))
    if unset:
        parts.append(f"这里开着，但还缺设置，暂时不会动：{'、'.join(unset)}。要机器人主人在面板里补上，聊天里设不了")
    if off:
        parts.append(f"这里没开：{'、'.join(off)}")
    if quiet:  # 和风天气 off means no alerts, not that it can't look the weather up (if it can search: see above)
        parts.append(f"这里没开、不会主动做的：{'、'.join(quiet)}。只是不会主动做，有人问起相关的事，上面能做的照样做")
    return "\n".join([*parts, RULES])


def _searches(ctx: TurnContext) -> bool:
    if not ctx.lcfg.get("web_search", True):
        return False
    try:
        return bool(ai.resolve(ctx.lcfg, "reply").options.get("web_search"))
    except ValueError:  # a model that does not resolve: the reply itself says what is wrong
        return False


register_ability(Ability("web_search", "上网搜索", "上网搜索：天气、新闻、行情、价格等实时信息", on=_searches, covers=("llm",)))
register_ability(Ability("images", "看图", "看聊天里发的图片", on=lambda ctx: int(ctx.lcfg.get("max_images", 3)) > 0))
register_ability(Ability("stt", "听语音", "听语音：看到的是转写出来的文字，听不到原声",
                         on=lambda ctx: stt.settings(ctx.cfg)["provider"] == "http" or ai.ready(ctx.lcfg, "stt")))
register_ability(Ability("video", "看视频", "看视频：看到的是自动写的画面和声音简介",
                         on=lambda ctx: bool(videos.settings(ctx.cfg)["enabled"]) and ai.ready(ctx.lcfg, "video")))
register_ability(Ability("summary", "语音总结", "群里语音多了，过一阵自动发一条文字总结", auto=True,
                         on=lambda ctx: bool(chat_summary_cfg(ctx.cfg, ctx.chat, resolved=ctx.profiles).get("auto"))
                         if ctx.is_group else None))


class _AbilitiesFeature:
    id = "abilities"
    order = 0  # before the features' own instructions
    abilities = ()

    def prepare_turn(self, ctx: TurnContext) -> TurnContribution:
        return TurnContribution(guide=guide(ctx))


register_reply_feature(_AbilitiesFeature())
