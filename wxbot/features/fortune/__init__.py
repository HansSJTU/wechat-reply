"""Cyber Fortune (赛博算命) reply-tool plugin: local deterministic Bazi / Daily Fortune / Almanac
and true-random I Ching / Rider-Waite Tarot with optional offline WKWebView visual cards.

A card carries the chart and the model's reading of it, so it is drawn after the model has read the chart: `fortune` /
`almanac` compute and offer a card, `fortune_card` takes the reading and renders it. When a reply skips that call,
`finish` draws the card: a full reading moves from the text onto it, anything else stays text beside a plain chart.

Per chat: `FortunePlugin` is a reply-tool `ChatAttachable` (`[chat_profiles.<chat>.plugins] fortune = true`,
category 回复工具; needs no 主动消息) with per-chat `watch_items` birth profiles (`watcher="fortune"`).
Globally: `[fortune]` (`Configurable("fortune", ...)`, on by default, under 系统设定 → 提醒与插件 → 回复工具).
"""
from __future__ import annotations

import contextlib
import functools
import os
import time
import uuid
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from ...core import schema
from ...core.log import log
from ...infra import reply_steps, runtime
from .. import (
    Ability,
    ChatAttachable,
    TurnContext,
    TurnContribution,
    TurnOutcome,
    chat_plugin_cfg,
    register_attachable,
    register_reply_feature,
)
from . import almanac, bazi, cards, iching, profiles, quota, tarot

ID = "fortune"
NAME = "赛博算命"
SECTION = "fortune"

STYLES: dict[str, str] = {
    "cyber": "赛博玄学",
    "classic": "古风先生",
    "warm": "温柔塔罗",
    "roast": "死党毒舌",
}

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "style": "cyber",
    "send_card": True,
    "daily_limit": 3,
    "tarot_reversed": True,
    "late_zi_next_day": False,
    "render_timeout_seconds": 8,
    "width": 420,
    "scale": 2,
}

CHAT_DEFAULTS: dict[str, Any] = {
    "style": "cyber",
    "send_card": True,
    "daily_limit": 3,
    "tarot_reversed": True,
    "late_zi_next_day": False,
}

LABELS: dict[str, dict[str, Any]] = {
    "style": {
        "label": "默认解读风格",
        "seg": True,
        "enum": dict(STYLES),
        "help": "选择解盘时的说话人设风格；每个会话可在插件页单独覆盖",
    },
    "send_card": {
        "label": "附带视觉卡片",
        "help": "八字、周易、塔罗、老黄历出一张带盘面和解读的高清卡片随回复发送（需通道支持发图；今日运势仅文字）",
    },
    "daily_limit": {
        "label": "每人每日次数上限",
        "unit": "次",
        "help": "单会话内每人每天八字、塔罗、周易各自最多起算次数（1～20；老黄历不限）",
    },
    "tarot_reversed": {
        "label": "塔罗启用逆位",
        "help": "抽牌时以 50% 概率出现逆位牌面；关闭后全部为正位",
    },
    "late_zi_next_day": {
        "label": "晚子时算次日",
        "advanced": True,
        "help": "23:00–23:59 出生时日柱是否进位到次日（默认关闭，按当日日柱计算）",
    },
    "render_timeout_seconds": {
        "label": "卡片渲染超时",
        "unit": "秒",
        "advanced": True,
        "help": "本机 WKWebView 渲染单张卡片的总超时预算（5～30 秒），超时自动退回纯文字",
    },
    "width": {
        "label": "卡片逻辑宽度",
        "unit": "px",
        "advanced": True,
        "help": "手机竖屏卡片基准宽度（320～640 px，推荐 420）",
    },
    "scale": {
        "label": "渲染清晰度倍数",
        "unit": "倍",
        "advanced": True,
        "help": "2 倍即 840px 宽 Retina 高清图（1～3 倍）",
    },
}

CHAT_PARAM_META: dict[str, dict[str, Any]] = {
    "style": {
        "label": "解读风格",
        "seg": True,
        "enum": dict(STYLES),
        "help": "选择本会话解盘时的说话人设风格",
    },
    "send_card": {
        "label": "附带视觉卡片",
        "help": "八字、周易、塔罗、老黄历附带一张高清卡片，上面是盘面，下面是解读（需通道支持发图）",
    },
    "daily_limit": {
        "label": "每人每日次数上限",
        "unit": "次",
        "min": 1,
        "max": 20,
        "help": "每人每天八字、塔罗、周易各自最多起算次数（1～20；老黄历不限）",
    },
    "tarot_reversed": {
        "label": "塔罗启用逆位",
        "help": "抽牌时允许出现逆位；关闭后全为正位",
    },
    "late_zi_next_day": {
        "label": "晚子时算次日",
        "advanced": True,
        "help": "23:00–23:59 出生时日柱是否进位到次日（默认关闭，按当日日柱）",
    },
}

STYLE_PROMPTS: dict[str, str] = {
    "cyber": (
        "【解读风格：赛博玄学】像一位直觉很准的现代命理师，用当下人听得懂的干净语言讲卦气、牌意与五行走势。"
        "直接从盘面起意下断语，顺着意象戳中对方眼下的心境与局势暗流，留一点恰到好处的神秘感与余韵，但好读好懂、不绕弯子，也不堆砌生硬烂梗。"
    ),
    "classic": (
        "【解读风格：古风先生】像坐堂看卦的江湖先生，语气沉稳笃定、半文半白，自带几分老道派头。"
        "自然点出关键卦辞、爻意或干支生克，顺势断明吉凶走向与暗处关窍，词句利落通透、一眼能懂，不堆砌生僻典故和让人猜不透的哑谜。"
    ),
    "warm": (
        "【解读风格：温柔塔罗】像一位敏锐温柔的灵性占卜师，语气柔和沉静、带着神谕般的安抚与洞察。"
        "顺着牌面或盘面的能量流动，接住对方没说出口的在意与牵挂，给出笃定又让人心安的解读与指引，不讲冰冷的大道理，也不写成心理课或待办清单。"
    ),
    "roast": (
        "【解读风格：死党毒舌】像个嘴损但看盘特准的老友，铁口直断、不拐弯抹角。"
        "顺着卦象或牌面一眼戳破对方心里那点小算盘和执念，吐槽带刺却切中要害，断语干脆利落、嘴硬心软不真伤人，绝不端着架子讲大道理。"
    ),
}

# the text beside a card that took over the reply's reading
_CARD_LINE = {
    "bazi": "盘排好了，解读都在图里。",
    "iching": "卦起好了，解读都在图里。",
    "tarot": "牌抽好了，解读都在图里。",
    "almanac": "黄历查好了，解读都在图里。",
}

_KIND_ZH = {
    "daily": "今日运势",
    "bazi": "八字排盘",
    "iching": "周易起卦",
    "tarot": "塔罗抽牌",
}

_PROFILE_ACTION_ZH = {
    "get": "查看生辰档案",
    "save": "保存生辰档案",
    "delete": "删除生辰档案",
}

_NEED_CALENDAR = {
    "ok": False,
    "code": "need_calendar",
    "error": "给出生日期时要同时传 calendar（solar 公历 / lunar 农历）；对方没说清楚就先问是公历还是农历",
}

_CLEAR_TIME_TOKENS = frozenset({"未知", "unknown", "不清楚", "不知道", "无"})

_DEFAULT_TZ = ZoneInfo("Asia/Shanghai")

_SUBJECT_META = "fortune_subject"  # in a card's bot.db row: whose chart it is (profiles.subject_key_for_profile)
_FORGOTTEN_CARD = "[图片] 【八字命盘】（已按本人要求删除）"


def forget_birth(store: Any, chat: str, row: dict | None, owner_id: str = "", names: tuple[str, ...] = ()) -> int:
    """Drop what is kept about a saved profile besides its row `row`: the records of its readings, whoever asked for
    them, its cards in the history and data/media, and the birth in long-term memory (`names`: what else its owner is
    called). `owner_id`: also their own one-off readings. Returns how many memory entries changed."""
    profile_id, birth = (row["id"], row.get("params") or None) if row else (None, None)
    key = profiles.saved_subject_key(profile_id) if profile_id is not None else ""
    quota.forget_subject(store, chat, key, owner_id)
    for path in store.redact_by_meta(chat, _SUBJECT_META, key, _FORGOTTEN_CARD,
                                     prefix=f"temp:{owner_id}:" if owner_id else ""):
        with contextlib.suppress(OSError):
            os.unlink(path)
    saved = (str((birth or {}).get("name") or ""), str(row.get("label") or "")) if row else ()
    return store.scrub_memory(chat, *profiles.birth_redactor(birth, (*saved, *names)))


def global_settings(cfg: dict | None) -> dict[str, Any]:
    """Return global `[fortune]` settings merged over `DEFAULTS`."""
    return {**DEFAULTS, **((cfg or {}).get(SECTION) or {})}


def enabled(cfg: dict | None, chat: str, *, resolved=None) -> bool:
    """True when global `[fortune] enabled` is on and `chat` has the `fortune` plugin enabled."""
    if not global_settings(cfg).get("enabled", True):
        return False
    return bool(chat_plugin_cfg(cfg, chat, ID, resolved=resolved)["enabled"])


def _validate_table(tbl: dict, label: str) -> None:
    if "enabled" in tbl and not isinstance(tbl["enabled"], bool):
        raise ValueError(f"{label}.enabled 必须是布尔值")
    if "style" in tbl:
        val = tbl["style"]
        if not isinstance(val, str) or val not in STYLES:
            raise ValueError(f"{label}.style 只能是 {' / '.join(STYLES)}")
    if "daily_limit" in tbl:
        schema.check_num(tbl["daily_limit"], f"{label}.daily_limit", lo=1, hi=20)
    for bkey in ("send_card", "tarot_reversed", "late_zi_next_day"):
        if bkey in tbl and not isinstance(tbl[bkey], bool):
            raise ValueError(f"{label}.{bkey} 必须是布尔值")
    if "render_timeout_seconds" in tbl:
        schema.check_num(tbl["render_timeout_seconds"], f"{label}.render_timeout_seconds", lo=5, hi=30)
    if "width" in tbl:
        schema.check_num(tbl["width"], f"{label}.width", lo=320, hi=640)
    if "scale" in tbl:
        schema.check_num(tbl["scale"], f"{label}.scale", lo=1, hi=3)


def _brief_profile_context(profile: dict[str, Any]) -> dict[str, Any]:
    """Compact non-sensitive summary of a profile attached as context to tarot/iching readings."""
    cal = "农历" if profile.get("calendar") == "lunar" else "公历"
    leap = "闰" if (profile.get("calendar") == "lunar" and profile.get("is_leap")) else ""
    date_part = f"{profile['year']:04d}-{leap}{profile['month']:02d}-{profile['day']:02d}"
    time_part = (
        f"{int(profile['hour']):02d}:{int(profile['minute']):02d}"
        if profile.get("time_known") and profile.get("hour") is not None and profile.get("minute") is not None
        else "时辰未知"
    )
    return {
        "name": profile.get("name") or "",
        "gender": profile.get("gender") or "unknown",
        "birth": f"{cal} {date_part} {time_part}",
        "birth_place": profile.get("birth_place") or "",
    }


def _card_note(card_ready: bool, *, already_sent: bool = False) -> str:
    if card_ready:
        return (
            "先看懂上面的结果，再调用 fortune_card 把解读写进卡片（解读只写在卡片里）；"
            "出图后文字回复保持解盘口吻，只用一两句点题，不要复述卡片内容，也别自己拆台加免责。"
        )
    if already_sent:
        return "今天已经算过而且卡片已发过，本次不再发图，直接基于数据保持解盘口吻继续解答即可。"
    return "本条结果用文字回复：保持解盘口吻，用清晰简短的纯文本交代关键结果并直接断事，不用 Markdown 表格，不要提发不了图。"


def _build_guide(style: str, *, is_group: bool, send_card: bool, can_send: bool) -> str:
    style_key = style if style in STYLES else "cyber"
    card_line = (
        "八字、周易、塔罗、老黄历会出一张卡片，上面是盘面，下面是你的解读（今日运势不出图）："
        "工具返回 card_ready=true 时，接着调用 fortune_card 写解读，解读要紧扣盘面/卦爻/每张牌和对方问的事，并保持上面的解读风格与解盘心法；"
        "出图成功后文字回复只写一两句同口吻点题，不写 [图片]，不重复卡片里的话，也不自我拆台；"
        "没有出图时，用简洁易读的纯文本把结果和解读说完整，不要说发不了图。"
        if (send_card and can_send)
        else "当前会话以纯文字回复，请保持解盘口吻，用简洁易读的纯文本交代核心盘面/卦象/牌面与解读，不要抱怨发不了图。"
    )
    group_line = (
        "本会话是群聊：若因缺少生辰、缺少性别、重名或多人同时发言需要对方补充信息，"
        "务必在追问末尾提醒对方「回复时请 @ 我（或引用我这条消息）」，确保下一轮能唯一对应到提问人。"
        if is_group
        else ""
    )
    parts = [
        "本会话已开启「赛博算命」工具（fortune、almanac、birth_profile）："
        "当对方问今日运势、八字排盘、塔罗占卜、周易起卦、老黄历，或要求记住/查看/修改/忘掉自己的生辰时，先调用对应工具再作答。\n"
        "问本命年、犯太岁、流年，或今年、明年运势怎么样、要注意什么，也算来算命的，不要当家常话随口叮嘱几句："
        "用 fortune 的 bazi 看流年，year 传问的那一年；没有可用的生辰就先问生日（公历还是农历、几点生、性别），"
        "对方不想给或记不清，再改用 tarot 抽牌。只是闲聊里提到本命年、没在问运势的，照常聊。",
        STYLE_PROMPTS[style_key],
        "【解盘心法】\n"
        "- 彻底入戏，以象断事：直接顺着卦象、动爻、牌面正逆位或干支五行下断语，把吉凶倾向、眼下卡点和暗处走势说透；"
        "话要清亮好懂、留一点余韵即可，不要晦涩装深沉，也别写成让人猜谜的文言哑谜。\n"
        "- 只断势，不断具体结果：断的是气势、倾向和时机；金额、确切日期、录取、中奖、到没到账这类事实不报答案，"
        "用卦象牌意的话带过，也不必解释为什么不报。\n"
        "- 严禁自拆台与免责腔（下面的安全底线除外）：出卡片时底部已有娱乐参考声明，解读和聊天文字里绝不自我拆台或第三人称抽离——"
        "不要说「借这卦来聊」「按传统说法可以读成」「算不出结果」「不是在预告……」「只负责仪式感」「当个乐子」这类出戏、防卫的话。\n"
        "- 严禁说教与方法论清单：不要把解盘写成理性辅导、行动清单或沟通话术，也不要用「原文写的是……放到这件事上就是……」这种课文翻译腔。\n"
        "- 趋避点拨：收尾的锦囊/提点/指引，写一句紧扣卦气、牌意或盘面节奏的趋吉避凶点拨，顺势收束，不写待办步骤。",
        "【硬性规则】\n"
        "- 绝不自行编造四柱干支、十神、大运、卦象、爻辞、塔罗牌名或黄历宜忌；一切客观结果严格以工具返回为准。\n"
        "- 不用 Markdown 表格、标题或代码块，写适合微信阅读的自然短段落。\n"
        f"- {card_line}\n"
        "- 隐私防泄露：当工具返回「没有可用的生辰」时，只按“没有可用的生辰”回应并请对方直接报生辰，"
        "严禁透露或猜测某人的生辰是否已录入、是否关闭了允许查询权限。\n"
        "- 档案边界：birth_profile 仅读写提问人本人的生辰档案；替他人算命时把临时生辰直接传给 fortune，绝不调用 birth_profile 保存他人生辰。"
        "保存本人生辰后，必须明确告诉对方「已记住你的生辰，以后随时说『忘掉我的八字』就可以删掉」。\n"
        "- 次数上限：若工具返回 limit_reached=true，不要编造新牌/新卦；塔罗或周易可基于 existing 里今天已有的结果继续解答，"
        "若八字返回 same_subject_found=false，明确说明今日排盘次数已满且未为该人排盘，绝不可把今天给其他人排的盘套用到此人身上。\n"
        "- 安全底线：严禁血光之灾、寿元、绝症、克亲、必有大祸等任何恐吓或制造焦虑的说法；"
        "对方问及医疗诊疗、法律诉讼、投资买卖或彩票赌博时，不替对方拿主意，自然提醒一句听专业意见、量力而行；"
        "对方流露轻生或自伤的念头时，放下解盘，先关心对方，并劝其马上联系身边的人或当地的急救、心理援助热线。"
        "除此之外的常规运势与日常提问，无需额外加免责声明。\n"
        "- 若工具返回 place_note，要向对方确认出生地是不是在国内；wuxing_complete=false 时不要说对方五行缺什么。\n"
        "- 若决定不回复（输出 [不回]），绝不要调用任何算命工具。",
    ]
    if group_line:
        parts.append(group_line)
    return "\n\n".join(parts)


# When the bot cuts in on a chat not aimed at it, it has no fortune tools; without this the model may make up a card.
_UNPROMPTED_GUIDE = (
    "本会话开着「赛博算命」，但这一轮是你主动插话，抽牌、起卦、排盘、查黄历的工具都用不了：\n"
    "- 不许自己报牌名、卦象、爻辞、四柱干支或黄历宜忌，开玩笑、盲猜、「补一张」也不行；"
    "聊天记录里已经算出来的结果可以接着聊，但不要添新的。\n"
    "- 对方想算、想抽，就请对方 @ 你（或引用你的消息）再说一次，到时再真算；不要假装已经算了、抽了。\n"
    "- 你以图片发出的牌、卦、命盘和黄历，都是本机程序真随机抽取或按历法算出来的，解读是你写的；有人问起就照实说，不要说成是你编的。\n"
    "- 没人聊算命就不要提，也不要因为这几条多说话。"
)


_CARD_SPEC: dict[str, Any] = {
    "type": "function",
    "name": "fortune_card",
    "description": (
        "把你的解读写进刚才算出的盘面卡片并出图。只在 fortune 或 almanac 返回 card_ready=true 之后调用一次。"
    ),
    "strict": True,
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["summary", "sections", "advice"],
        "properties": {
            "summary": {
                "type": "string",
                "description": "一句话总断，40 字以内：直接亮出核心卦气/牌意定调，入戏好懂，别写成行动口号",
            },
            "sections": {
                "type": "array",
                "description": (
                    "2～5 段解读。塔罗每张牌一段，标题用牌位（过去/现在/未来）；周易按本卦动爻与变卦走势直断所问之事；"
                    "八字写命局底色、五行气势与大运流年；老黄历写今日气场与趋避。直接以象断事，不要自拆台、免责腔或说教清单"
                ),
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["title", "text"],
                    "properties": {
                        "title": {"type": "string", "description": "小标题，10 字以内"},
                        "text": {"type": "string", "description": "这一段的解读，60～180 字，纯文本，好读好懂、保持当前解盘风格"},
                    },
                },
            },
            "advice": {
                "type": "string",
                "description": "一句趋避点拨或锦囊（80 字以内，卡片上按盘面标为锦囊/提点/指引）：紧扣卦气、牌意或盘面节奏，点出宜顺宜守之处，不写说教或待办步骤",
            },
        },
    },
}


def _tool_specs(*, with_card: bool) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": "fortune",
            "description": (
                "执行赛博算命本地计算：今日运势(daily)、八字排盘(bazi)、周易三铜钱起卦(iching)、"
                "78张韦特塔罗抽牌(tarot)。所有干支、卦象、牌面均由本地代码确定性/真随机生成，"
                "替他人临时算时直接传临时生辰参数（不会被保存）。"
            ),
            "strict": True,
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "kind", "who", "question", "spread", "year",
                    "calendar", "birth_date", "birth_time", "is_leap", "gender", "birth_place",
                ],
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["daily", "bazi", "iching", "tarot"],
                        "description": "daily 今日运势；bazi 八字排盘（含本命年、流年、某一年的运势）；iching 周易三铜钱起卦；tarot 塔罗牌阵",
                    },
                    "who": {
                        "type": ["string", "null"],
                        "description": "按姓名、群内微信昵称或 @ 称呼查询本会话允许查询的已存档案（或替他人临时算时的称呼）；查本人传 null",
                    },
                    "question": {
                        "type": ["string", "null"],
                        "description": "对方具体问的事（用于塔罗/周易，如“下半年跳槽顺不顺”）；无具体问题传 null",
                    },
                    "spread": {
                        "type": ["string", "null"],
                        "description": "仅 kind='tarot' 有效：'single'（单张指引）或 'three_card'（三牌阵：过去/现在/未来，默认）；其他传 null",
                    },
                    "year": {
                        "type": ["integer", "null"],
                        "description": "仅 kind='bazi' 有效：要看流年的公历年份，如问明年就传明年的年份；看今年或其他 kind 传 null",
                    },
                    "calendar": {
                        "type": ["string", "null"],
                        "description": "临时生辰历法：'solar'（公历）或 'lunar'（农历），传了 birth_date 就必填，对方没说清楚先问；不传临时生辰时传 null",
                    },
                    "birth_date": {
                        "type": ["string", "null"],
                        "description": "临时生辰日期 YYYY-MM-DD（不会写入档案）；使用已存档案或无需生辰时传 null",
                    },
                    "birth_time": {
                        "type": ["string", "null"],
                        "description": "临时生辰时间 HH:MM（24小时制）；未知或不传临时生辰时传 null",
                    },
                    "is_leap": {
                        "type": ["boolean", "null"],
                        "description": "仅临时农历生辰为闰月时传 true，否则传 false 或 null",
                    },
                    "gender": {
                        "type": ["string", "null"],
                        "description": "临时生辰性别：'male'、'female' 或 'unknown'；未知或不传临时生辰时传 null",
                    },
                    "birth_place": {
                        "type": ["string", "null"],
                        "description": "临时生辰出生地城市/地区或 IANA 时区（如 上海、香港、纽约、America/New_York）；未知或默认传 null",
                    },
                },
            },
        },
        {
            "type": "function",
            "name": "almanac",
            "description": "查询指定公历日期或今天的老黄历（农历、干支、节气、宜忌、冲煞、建除值星、财喜福神方位、十二时辰吉凶），不限次数。",
            "strict": True,
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["date"],
                "properties": {
                    "date": {
                        "type": ["string", "null"],
                        "description": "公历日期 YYYY-MM-DD；查今天传 null",
                    },
                },
            },
        },
        {
            "type": "function",
            "name": "birth_profile",
            "description": (
                "管理提问人本人在本会话的生辰档案：get 查看本人档案；save 保存或更新本人生辰（仅在本人明确提供自己生辰并希望记住时调用，绝不保存他人生辰）；"
                "delete 删除本人生辰（如用户说“忘掉我的八字”）。"
            ),
            "strict": True,
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "action", "name", "calendar", "birth_date", "birth_time", "is_leap", "gender", "birth_place",
                ],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["get", "save", "delete"],
                        "description": "get 查看；save 保存或更新本人档案；delete 删除本人档案",
                    },
                    "name": {
                        "type": ["string", "null"],
                        "description": "档案展示称呼（save 时可选，留空沿用已有称呼或当前昵称）；get/delete 传 null",
                    },
                    "calendar": {
                        "type": ["string", "null"],
                        "description": "历法：'solar'（公历）或 'lunar'（农历）；get/delete 传 null",
                    },
                    "birth_date": {
                        "type": ["string", "null"],
                        "description": "出生日期 YYYY-MM-DD；get/delete 或仅微调其他字段时可传 null",
                    },
                    "birth_time": {
                        "type": ["string", "null"],
                        "description": "出生时间 HH:MM（24小时制）；更新已有档案时传 null 会保留原有时辰，若要改为时辰未知请传 '未知'；新建无时辰档案或 get/delete 时传 null",
                    },
                    "is_leap": {
                        "type": ["boolean", "null"],
                        "description": "仅农历闰月时传 true，否则传 false 或 null",
                    },
                    "gender": {
                        "type": ["string", "null"],
                        "description": "性别：'male'、'female' 或 'unknown'；未知或 get/delete 时传 null",
                    },
                    "birth_place": {
                        "type": ["string", "null"],
                        "description": "出生地城市/地区或 IANA 时区（如 上海、香港、纽约）；未知或 get/delete 时传 null",
                    },
                },
            },
        },
        *([_CARD_SPEC] if with_card else []),
    ]


def build_turn(ctx: TurnContext) -> TurnContribution:
    """Build tools, handlers, instructions and finish hook for one reply turn."""
    if not enabled(ctx.cfg, ctx.chat, resolved=ctx.profiles):
        return TurnContribution()
    if not ctx.asked:
        return TurnContribution(guide=_UNPROMPTED_GUIDE)

    eff = chat_plugin_cfg(ctx.cfg, ctx.chat, ID, resolved=ctx.profiles)
    g = global_settings(ctx.cfg)

    style = str(eff.get("style") or DEFAULTS["style"])
    if style not in STYLES:
        style = DEFAULTS["style"]
    send_card = bool(eff.get("send_card", DEFAULTS["send_card"]))
    daily_limit = max(1, min(20, int(eff.get("daily_limit", DEFAULTS["daily_limit"]))))
    tarot_reversed = bool(eff.get("tarot_reversed", DEFAULTS["tarot_reversed"]))
    late_zi_next_day = bool(eff.get("late_zi_next_day", DEFAULTS["late_zi_next_day"]))
    render_timeout = float(g.get("render_timeout_seconds", DEFAULTS["render_timeout_seconds"]))
    width = int(g.get("width", DEFAULTS["width"]))
    scale = float(g.get("scale", DEFAULTS["scale"]))

    now = ctx.now if ctx.now else time.time()
    tz = ctx.tz or _DEFAULT_TZ
    local_date = quota.local_date_str(now, tz)
    target_year = int(local_date[:4])

    actor = profiles.resolve_actor(ctx)
    bot_names = tuple(ctx.bot_names or ()) or tuple(
        str(n).strip() for n in ((ctx.cfg or {}).get("group") or {}).get("names") or () if str(n).strip()
    )

    def _lookup_profile(who_val: str | None) -> tuple[dict[str, Any] | None, str]:
        assert actor is not None
        return profiles.lookup_profile(
            ctx.store,
            ctx.chat,
            actor.sender_id,
            who_val,
            events=ctx.live_batch,
            member_names=ctx.member_names,
            bot_names=bot_names,
        )
    tracker = quota.TurnQuotaTracker(ctx.store, ctx.chat, local_date, dry_run=ctx.dry_run)
    with_card = send_card and bool(ctx.can_send_images)
    offered: dict[str, Any] = {}  # the chart waiting for its reading, as render_card's arguments
    planned_cards: list[cards.FortuneCard] = []
    answered: list[str] = []  # the tools that gave a result: with more than one, the reply is about more than the card

    def _counted(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        @functools.wraps(fn)
        def run(*a: Any, **kw: Any) -> dict[str, Any]:
            res = fn(*a, **kw)
            if res.get("ok"):
                answered.append(fn.__name__)
            return res
        return run

    def _offer_card(kind: str, data: dict[str, Any], *, on_sent: Callable[[], None] | None = None,
                    subject: str = "", keep: bool = True) -> bool:
        """Set `data` up for this turn's one card. keep=False: its picture shows a birth that is not saved."""
        if not with_card or offered or planned_cards:
            return False
        offered.update(kind=kind, data=data, on_sent=on_sent, ephemeral=not keep,
                       record_meta={_SUBJECT_META: subject} if subject else None)
        return True

    def _draw_offered(reading: cards.Reading, fallback_text: str = "") -> bool:
        args = dict(offered)
        offered.clear()
        card = cards.render_card(args.pop("kind"), args.pop("data"), width=width, scale=scale,
                                 total_timeout=render_timeout, reading=reading, fallback_text=fallback_text, **args)
        if card is None:
            return False
        planned_cards.append(card)
        return True

    def card_tool(summary: str = "", sections: list | None = None, advice: str = "") -> dict[str, Any]:
        if planned_cards:
            return {"ok": False, "error": "本轮已经出过一张卡片，其余结果直接用文字解读"}
        if not offered:
            return {"ok": False, "error": "没有等着写解读的卡片，直接用文字回复"}
        reading = cards.make_reading(summary, sections, advice)
        if not reading.sections:
            return {"ok": False, "error": "sections 不能为空，请写出解读"}
        fallback = reading.plain(cards.advice_label(offered["kind"]))
        if _draw_offered(reading, fallback_text=fallback):
            return {"ok": True, "card_attached": True,
                    "note": "卡片已出图，会跟着文字一起发出。文字回复保持解盘口吻，只写一两句点题，不要复述卡片，不要写 [图片]，也不要自拆台或加免责。"}
        return {"ok": True, "card_attached": False,
                "note": "这次没能出图。把刚才的解读保持同一解盘口吻完整写进文字回复，不要提发不了图。"}

    def _missing_profile_resp(err: str) -> dict[str, Any]:
        return {
            "ok": False,
            "code": "no_profile",
            "error": err or profiles.NO_PROFILE_MSG,
            "ask_birth": True,
            "group_mention_hint": bool(ctx.is_group),
        }

    def fortune_tool(
        kind: str,
        who: str | None = None,
        question: str | None = None,
        spread: str | None = None,
        year: int | None = None,
        calendar: str | None = None,
        birth_date: str | None = None,
        birth_time: str | None = None,
        is_leap: bool | None = None,
        gender: str | None = None,
        birth_place: str | None = None,
    ) -> dict[str, Any]:
        if actor is None:
            return {"ok": False, "code": "ambiguous_actor", "error": profiles.AMBIGUOUS_ACTOR_MSG}

        kind_key = (kind or "").strip().lower()
        if kind_key not in _KIND_ZH:
            return {"ok": False, "error": f"不支持的占卜类型：{kind!r}"}

        temp_profile: dict[str, Any] | None = None
        if birth_date is not None and str(birth_date).strip():
            if not (calendar or "").strip():
                return dict(_NEED_CALENDAR)
            try:
                temp_profile = profiles.build_temp_profile(
                    name=profiles.fit_name(who or ""),
                    calendar=calendar,
                    birth_date=str(birth_date),
                    birth_time=birth_time,
                    is_leap=bool(is_leap),
                    gender=gender,
                    birth_place=birth_place,
                )
            except ValueError as e:
                return {"ok": False, "code": "invalid_birth", "error": str(e)}

        if kind_key == "daily":
            if temp_profile is not None:
                prof = temp_profile
            else:
                prof, err = _lookup_profile(who)
                if prof is None:
                    return _missing_profile_resp(err)

            try:
                data = bazi.compute_daily_fortune(prof, local_date, late_zi_next_day=late_zi_next_day)
            except ValueError as e:
                return {"ok": False, "code": "invalid_birth", "error": str(e)}
            runtime.record(ID)
            return {
                "ok": True,
                "kind": "daily",
                "date": local_date,
                "data": data,
            }

        if kind_key == "bazi":
            if temp_profile is not None:
                prof, is_temp = temp_profile, True
            else:
                prof, err = _lookup_profile(who)
                is_temp = False
                if prof is None:
                    return _missing_profile_resp(err)

            fp = profiles.birth_fingerprint(prof, late_zi_next_day=late_zi_next_day)
            skey = profiles.subject_key_for_profile(
                prof,
                actor.sender_id,
                temp_label=(who or prof.get("name") or "") if is_temp else "",
            )
            subject_name = str(prof.get("name") or actor.sender_name or "命主")
            record = tracker.find_bazi(actor.sender_id, fp, subject_key=skey)
            if record is not None:
                # asked again today: the same chart, at no extra cost
                try:
                    data = bazi.compute_bazi(prof, target_year=year or target_year, late_zi_next_day=late_zi_next_day)
                except ValueError as e:
                    return {"ok": False, "code": "invalid_birth", "error": str(e)}
                already_sent = bool(record.get("card_sent"))
                ready = not already_sent and _offer_card(
                    "bazi", data, subject=skey, keep=not is_temp,
                    on_sent=lambda aid=actor.sender_id, rid=str(record.get("id") or ""): tracker.mark_card_sent(aid, "bazi", rid),
                )
                return {
                    "ok": True,
                    "kind": "bazi",
                    "date": local_date,
                    "cached": True,
                    "card_ready": ready,
                    "card_already_sent": already_sent,
                    "data": data,
                    "note": _card_note(ready, already_sent=already_sent),
                }

            used = tracker.count_used(actor.sender_id, "bazi")
            if used >= daily_limit:
                existing = tracker.existing_draws(actor.sender_id, "bazi")
                existing_subjects = [str(item["subject_label"]) for item in existing if item.get("subject_label")]
                return {
                    "ok": True,
                    "kind": "bazi",
                    "date": local_date,
                    "limit_reached": True,
                    "same_subject_found": False,
                    "requested_subject": subject_name,
                    "daily_limit": daily_limit,
                    "used_today": used,
                    "card_ready": False,
                    "existing_subjects": existing_subjects,
                    "note": (
                        f"今日八字排盘次数（{daily_limit}次）已用完，未为「{subject_name}」排盘；"
                        "切勿把今天给其他人排的盘套用到此人身上。"
                    ),
                }

            try:
                data = bazi.compute_bazi(prof, target_year=year or target_year, late_zi_next_day=late_zi_next_day)
            except ValueError as e:
                return {"ok": False, "code": "invalid_birth", "error": str(e)}

            rec_id = f"b_{uuid.uuid4().hex[:12]}"
            tracker.stage_draw(
                actor.sender_id,
                "bazi",
                {"id": rec_id, "fingerprint": fp, "subject_key": skey, "subject_label": subject_name},
            )
            ready = _offer_card(
                "bazi", data, subject=skey, keep=not is_temp,
                on_sent=lambda aid=actor.sender_id, rid=rec_id: tracker.mark_card_sent(aid, "bazi", rid),
            )
            runtime.record(ID)
            return {
                "ok": True,
                "kind": "bazi",
                "date": local_date,
                "cached": False,
                "used_today": tracker.count_used(actor.sender_id, "bazi"),
                "daily_limit": daily_limit,
                "card_ready": ready,
                "data": data,
                "note": _card_note(ready),
            }

        # kind_key in ("tarot", "iching")
        profile_context: dict[str, Any] | None = None
        profile_note = ""
        if temp_profile is not None:
            profile_context = _brief_profile_context(temp_profile)
        else:
            prof, profile_note = _lookup_profile(who)
            if prof is not None:
                profile_context = _brief_profile_context(prof)

        used = tracker.count_used(actor.sender_id, kind_key)
        if used >= daily_limit:
            existing = tracker.existing_draws(actor.sender_id, kind_key)
            latest = existing[-1] if existing else None
            ready = False
            if (
                isinstance(latest, dict)
                and not latest.get("card_sent")
                and latest.get("id")
                and isinstance(latest.get("payload"), dict)
            ):
                lid = str(latest["id"])
                ready = _offer_card(
                    kind_key,
                    latest["payload"],
                    on_sent=lambda aid=actor.sender_id, k=kind_key, rid=lid: tracker.mark_card_sent(aid, k, rid),
                )
            kind_zh = _KIND_ZH[kind_key]
            return {
                "ok": True,
                "kind": kind_key,
                "date": local_date,
                "limit_reached": True,
                "daily_limit": daily_limit,
                "used_today": used,
                "card_ready": ready,
                "existing": existing,
                **({"profile_context": profile_context} if profile_context else {}),
                **({"profile_note": profile_note} if profile_note else {}),
                "note": f"今日{kind_zh}次数已用完，请继续基于今天已有的结果解读，不要重新抽牌或起卦。"
                        + (f"最近一次的卡片还没发过。{_card_note(True)}" if ready else ""),
            }

        q_text = (question or "").strip()
        if kind_key == "tarot":
            spread_val = (spread or "three_card").strip().lower()
            if spread_val not in tarot.SPREADS:
                return {"ok": False, "error": f"不支持的塔罗牌阵：{spread!r}（仅支持 single 或 three_card）"}
            data = tarot.draw_tarot(q_text, spread=spread_val, allow_reversed=tarot_reversed)
            entry: dict[str, Any] = {"question": q_text, "spread": spread_val, "payload": data}
        else:
            data = iching.cast_hexagram(q_text)
            entry = {"question": q_text, "payload": data}

        rec_id = f"{kind_key[0]}_{uuid.uuid4().hex[:12]}"
        tracker.stage_draw(actor.sender_id, kind_key, {"id": rec_id, **entry})
        ready = _offer_card(
            kind_key,
            data,
            on_sent=lambda aid=actor.sender_id, k=kind_key, rid=rec_id: tracker.mark_card_sent(aid, k, rid),
        )
        runtime.record(ID)
        return {
            "ok": True,
            "kind": kind_key,
            "date": local_date,
            "cached": False,
            "used_today": tracker.count_used(actor.sender_id, kind_key),
            "daily_limit": daily_limit,
            "card_ready": ready,
            "data": data,
            **({"profile_context": profile_context} if profile_context else {}),
            **({"profile_note": profile_note} if profile_note else {}),
            "note": _card_note(ready),
        }

    def almanac_tool(date: str | None = None) -> dict[str, Any]:
        try:
            data = almanac.get_almanac(date, tz=tz, now=now)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        ready = _offer_card("almanac", data)
        runtime.record(ID)
        return {
            "ok": True,
            "kind": "almanac",
            "card_ready": ready,
            "data": data,
            "note": _card_note(ready),
        }

    def birth_profile_tool(
        action: str,
        name: str | None = None,
        calendar: str | None = None,
        birth_date: str | None = None,
        birth_time: str | None = None,
        is_leap: bool | None = None,
        gender: str | None = None,
        birth_place: str | None = None,
    ) -> dict[str, Any]:
        if actor is None:
            return {"ok": False, "code": "ambiguous_actor", "error": profiles.AMBIGUOUS_ACTOR_MSG}

        act = (action or "").strip().lower()
        if act not in _PROFILE_ACTION_ZH:
            return {"ok": False, "error": f"不支持的档案操作：{action!r}"}

        if ctx.store is None:
            if act == "get":
                return {"ok": True, "action": "get", "profile": None}
            return {"ok": False, "error": "当前环境不支持读写生辰档案"}

        if act == "get":
            prof = profiles.get_self_profile(ctx.store, ctx.chat, actor.sender_id)
            return {"ok": True, "action": "get", "profile": prof}

        if act == "delete":
            row = profiles.self_row(ctx.store, ctx.chat, actor.sender_id)
            deleted = profiles.delete_self_profile(ctx.store, ctx.chat, actor.sender_id, dry_run=ctx.dry_run)
            scrubbed = 0
            if not ctx.dry_run:
                key = profiles.saved_subject_key(row["id"]) if row else ""
                tracker.forget_staged(key, actor.sender_id)
                known = tuple(ctx.member_names(actor.sender_id) or ()) if ctx.member_names else ()
                scrubbed = forget_birth(ctx.store, ctx.chat, row, actor.sender_id, (actor.sender_name, *known))
                if offered.get("kind") == "bazi":
                    offered.clear()
                planned_cards[:] = [c for c in planned_cards if _SUBJECT_META not in (c.record_meta or {})]
            return {
                "ok": True,
                "action": "delete",
                "deleted": deleted,
                "dry_run": bool(ctx.dry_run),
                "note": ("已删除本会话里你的生辰档案、排盘记录和发过的命盘卡片记录，长期记忆里的出生日期也一并清掉。"
                         "聊天里对方自己发过的消息和已经设好的生日提醒不在删除范围。"
                         if deleted else "本会话里没有保存过你的生辰档案。"
                         + ("长期记忆里提到的出生信息已经清掉。" if scrubbed else "")),
            }

        # act == "save"
        existing = profiles.get_self_profile(ctx.store, ctx.chat, actor.sender_id)
        if existing is None:
            # a profile switched off in the panel still lends its fields to an update
            row = profiles.self_row(ctx.store, ctx.chat, actor.sender_id)
            if row and isinstance(row.get("params"), dict):
                existing = dict(row["params"])

        has_date = birth_date is not None and bool(str(birth_date).strip())
        raw_time = birth_time.strip() if isinstance(birth_time, str) else ""
        clear_time = bool(raw_time) and raw_time.lower() in _CLEAR_TIME_TOKENS
        has_time = bool(raw_time) and not clear_time

        if has_date and not (calendar or "").strip():
            return dict(_NEED_CALENDAR)
        if has_date:
            cal_val = calendar.strip().lower()
            params: dict[str, Any] = {
                "name": (name or "").strip() or (existing.get("name") if existing else "") or profiles.fit_name(actor.sender_name or actor.sender_id),
                "calendar": cal_val,
                "birth_date": str(birth_date).strip(),
                "is_leap": bool(is_leap) if is_leap is not None else False,
                "gender": gender if gender is not None else (existing.get("gender") if existing else None),
                "birth_place": birth_place if birth_place is not None else (existing.get("birth_place") if existing else ""),
            }
        elif existing is not None:
            params = {
                "name": (name or "").strip() or existing.get("name") or profiles.fit_name(actor.sender_name or actor.sender_id),
                "calendar": (calendar or existing.get("calendar") or "solar").strip().lower(),
                "year": existing.get("year"),
                "month": existing.get("month"),
                "day": existing.get("day"),
                "is_leap": bool(is_leap) if is_leap is not None else bool(existing.get("is_leap", False)),
                "gender": gender if gender is not None else existing.get("gender"),
                "birth_place": birth_place if birth_place is not None else existing.get("birth_place", ""),
            }
        else:
            return {"ok": False, "error": "保存生辰需要提供出生日期（YYYY-MM-DD）"}

        if has_time:
            params["birth_time"] = raw_time
        elif clear_time or existing is None:
            params["time_known"] = False
            params["hour"] = None
            params["minute"] = None
        else:
            params["time_known"] = bool(existing.get("time_known", False))
            params["hour"] = existing.get("hour")
            params["minute"] = existing.get("minute")

        try:
            saved = profiles.save_self_profile(ctx.store, ctx.chat, actor.sender_id, params, dry_run=ctx.dry_run)
        except ValueError as e:
            return {"ok": False, "error": str(e)}

        runtime.record(ID)
        if not saved["enabled"]:
            return {
                "ok": True,
                "action": "save",
                "profile": saved,
                "usable": False,
                "dry_run": bool(ctx.dry_run),
                "note": "生辰已更新，但这份档案在管理面板里被停用了，现在还不能用来算。请如实告诉对方：需要管理员在面板里重新启用。",
            }
        return {
            "ok": True,
            "action": "save",
            "profile": saved,
            "usable": True,
            "dry_run": bool(ctx.dry_run),
            "note": "已记住你的生辰档案。请在回复中明确告知对方：已记住你的生辰，以后随时说「忘掉我的八字」就可以删掉。",
        }

    def _fortune_step(a: dict[str, Any]) -> dict[str, Any]:
        k = _KIND_ZH.get(str(a.get("kind") or "").lower(), str(a.get("kind") or "占卜"))
        extra = reply_steps.short(a.get("question") or a.get("who") or "", 18)
        return {"name": f"{k} {extra}".strip(), "tag": NAME, "kind": "skill"}

    def _fortune_res(res: dict[str, Any]) -> str:
        if not res.get("ok"):
            return str(res.get("error") or "")
        if res.get("limit_reached"):
            return f"今日已满（{res.get('daily_limit')}次）"
        k = res.get("kind")
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        if k == "bazi":
            ps = data.get("pillars") if isinstance(data.get("pillars"), list) else []
            gz = " ".join(str(p.get("gz") or "") for p in ps if isinstance(p, dict))
            return f"{gz} · 今日已算过" if res.get("cached") else gz
        if k == "iching":
            ben = (data.get("ben_gua") or {}).get("full_name") or ""
            bian = (data.get("bian_gua") or {}).get("full_name") if isinstance(data.get("bian_gua"), dict) else ""
            return f"{ben} → {bian}" if bian else ben
        if k == "tarot":
            cs = data.get("cards") if isinstance(data.get("cards"), list) else []
            return "、".join(f"{c.get('name_zh', '')}({'逆' if c.get('reversed') else '正'})" for c in cs[:3])
        if k == "daily":
            return f"{(data.get('flow') or {}).get('day_gz') or ''}日"
        return ""

    def _almanac_step(a: dict[str, Any]) -> dict[str, Any]:
        d = reply_steps.short(a.get("date") or "今日", 14)
        return {"name": f"查老黄历 {d}", "tag": NAME, "kind": "skill"}

    def _almanac_res(res: dict[str, Any]) -> str:
        if not res.get("ok"):
            return str(res.get("error") or "")
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        return f"{data.get('date', '')} {data.get('lunar_text', '')}".strip()

    def _profile_step(a: dict[str, Any]) -> dict[str, Any]:
        act = _PROFILE_ACTION_ZH.get(str(a.get("action") or "").lower(), "生辰档案")
        return {"name": act, "tag": NAME, "kind": "skill"}

    def _profile_res(res: dict[str, Any]) -> str:
        if not res.get("ok"):
            return str(res.get("error") or "")
        act = res.get("action")
        if act == "get":
            return "已存档案" if res.get("profile") else "未保存"
        if act == "save":
            return "已保存"
        if act == "delete":
            return "已删除" if res.get("deleted") else "无档案"
        return ""

    def _card_step(_a: dict[str, Any]) -> dict[str, Any]:
        return {"name": "写解读并出图", "tag": NAME, "kind": "skill"}

    def _card_res(res: dict[str, Any]) -> str:
        return "已出图" if res.get("card_attached") else str(res.get("error") or "没能出图，改用文字")

    handlers = {
        "fortune": reply_steps.private(reply_steps.label(_counted(fortune_tool), _fortune_step, _fortune_res)),
        "almanac": reply_steps.label(_counted(almanac_tool), _almanac_step, _almanac_res),
        "birth_profile": reply_steps.private(reply_steps.label(_counted(birth_profile_tool), _profile_step, _profile_res)),
        **({"fortune_card": reply_steps.private(reply_steps.label(card_tool, _card_step, _card_res))} if with_card else {}),
    }

    def finish(outcome: TurnOutcome, declined: bool) -> None:
        if declined:
            return
        title = offered_title = ""
        if offered:
            offered_title = cards.card_title(offered["kind"], offered["data"])
        elif planned_cards:
            title = planned_cards[0].title
        if outcome.text and (offered or planned_cards):  # the model may write the picture's marker itself
            echoes = {"[图片]", f"[图片] {title or offered_title}"}
            outcome.text = "\n".join(line for line in outcome.text.split("\n") if line.strip() not in echoes).strip()
        if offered:  # no fortune_card call
            kind, in_words = offered["kind"], cards.history_text(offered["kind"], offered["data"])
            reading = cards.reading_from_text(outcome.text) if len(answered) == 1 else None
            try:
                drawn = _draw_offered(reading or cards.Reading(), fallback_text=outcome.text if reading else "")
            except Exception as e:  # the reply still goes out as text
                drawn = False
                log(f"[{ctx.chat}] fortune card failed: {type(e).__name__}: {e}")
            if drawn and reading:  # said once, on the card; the text comes back if the picture can't be sent
                outcome.text = _CARD_LINE[kind]
            elif not drawn and not outcome.text:  # only the marker was written, and there is no picture
                outcome.text = in_words.removeprefix("[图片] ")
        cards_out = planned_cards[:1]
        outcome.images.extend(cards_out)
        if not ctx.dry_run and tracker.has_pending():
            outcome.on_delivered.append(tracker.commit_drawn)
        log_cards = len(cards_out)
        if log_cards or tracker.has_pending():
            log(f"[{ctx.chat}] fortune turn prepared (cards={log_cards}, pending={tracker.has_pending()})")

    return TurnContribution(
        specs=_tool_specs(with_card=with_card),
        handlers=handlers,
        guide=_build_guide(style, is_group=bool(ctx.is_group), send_card=send_card, can_send=bool(ctx.can_send_images)),
        shown_in_steps=True,
        tool_rounds=4,  # 记生辰 → 算 → 写解读出图, and one to spare for a correction
        finish=finish,
        finish_order=40,
    )


schema.register(schema.Section(
    SECTION,
    (
        schema.Field("enabled", "bool"),
        schema.Field("style", "str"),
        schema.Field("send_card", "bool"),
        schema.Field("daily_limit", "num", lo=1, hi=20),
        schema.Field("tarot_reversed", "bool"),
        schema.Field("late_zi_next_day", "bool"),
        schema.Field("render_timeout_seconds", "num", lo=5, hi=30),
        schema.Field("width", "num", lo=320, hi=640),
        schema.Field("scale", "num", lo=1, hi=3),
    ),
    defaults=DEFAULTS,
    check=_validate_table,
))

CONFIG = schema.register_configurable(schema.Configurable(
    ID,
    NAME,
    "按需本地计算八字排盘、今日运势、周易三铜钱起卦、78张韦特塔罗与老黄历，并可离线渲染视觉卡片随回复发出。",
    section=SECTION,
    default_on=True,
    labels=LABELS,
))


class FortunePlugin(ChatAttachable):
    id = ID
    name = NAME
    description = "本地计算八字排盘、今日运势、周易起卦、韦特塔罗与老黄历，可附带离线渲染视觉卡片并按会话管理隐私隔离的生辰档案"
    category = "回复工具"
    settings_page = f"proactive|source:{ID}"
    supports_watch_items = True
    defaults = dict(CHAT_DEFAULTS)
    param_meta = dict(CHAT_PARAM_META)

    def validate_config(self, cfg: dict, pfx: str) -> None:
        _validate_table(cfg, pfx)

    def normalize_watch_item(self, item_key: str, label: str, params: dict) -> tuple[str, str, dict]:
        return profiles.normalize_watch_item(item_key, label, params)

    def watch_item_deleted(self, store, item: dict) -> None:
        # No owner_id: the member's one-off readings may be about friends, and none of them holds a birth date. Asking
        # the bot itself (忘掉我的八字) clears those too.
        forget_birth(store, item["chat"], item)


register_attachable(FortunePlugin())


class _FortuneFeature:
    id = ID
    order = 65
    abilities = (Ability(ID, "算命", "算命：八字排盘、今日运势、周易起卦、塔罗、老黄历", asked=True,
                         tools=("fortune", "almanac", "birth_profile"),
                         on=lambda ctx: enabled(ctx.cfg, ctx.chat, resolved=ctx.profiles)),)

    def prepare_turn(self, ctx: TurnContext) -> TurnContribution:
        return build_turn(ctx)


register_reply_feature(_FortuneFeature())
