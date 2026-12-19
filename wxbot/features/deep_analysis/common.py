"""Shared types, settings, constants, model readiness checks, and live progress I/O for `deep_analysis`."""
from __future__ import annotations

import dataclasses
import os
import re
import threading
from typing import Any

import ai
from ai import keys

from ...core import paths
from ...core.log import log
from ...infra import runtime, webrender
from .. import chat_plugin_cfg

ID = "deep_analysis"
NAME = "深度分析"
SECTION = "deep_analysis"
EFFORT_VALUES = ("", "minimal", "low", "medium", "high", "xhigh")

DEFAULTS = {
    "enabled": True,
    "model": "openai/gpt-6.2-sol",
    "effort": "high",
    "web_search": True,
    "timeout_seconds": 300,
    "max_source_chars": 80000,
    "audio_fallback": True,
    "max_audio_minutes": 90,
    "width": 440,
    "scale": 2,
}

_GENERIC_VIDEO_TITLES = ("聊天视频", "视频号")

_EXTERNAL_FOCUS_KEYWORDS = (
    "核实", "核查", "查证", "求证", "真假", "辟谣", "对不对",
    "调研", "延伸", "最新数据", "最新进展", "行业现状", "联网", "查一下外部", "对比最新", "fact",
)

# Per-chat active job guard (prevents concurrent duplicate runs in the same chat)
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_CHATS: set[str] = set()

# Running deep-analysis progress shown in the /agent chat view ({chat: {since, at, label, steps}})
LIVE_FILE = os.path.join(paths.DATA, "deep_analysis_live.json")
LIVE_KEEP = 900  # drop stale entry if the bot crashed mid-analysis


def clear_live(live_file: str | None = None) -> None:
    """Clear any stale live deep-analysis entries when the bot starts."""
    path = LIVE_FILE if live_file is None else live_file
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        log(f"deep_analysis live file not cleared: {type(e).__name__}: {e}")


def set_live(chat: str, entry: dict | None, live_file: str | None = None) -> None:
    """Update (`entry`) or remove (`None`) `chat`'s live deep-analysis progress for `/agent`."""
    path = LIVE_FILE if live_file is None else live_file
    try:
        runtime.update_live(path, chat, entry, LIVE_KEEP)
    except Exception as e:
        log(f"[{chat}] deep_analysis live progress not kept: {type(e).__name__}: {e}")


class AnalysisError(RuntimeError):
    """Readable error surfaced when a deep analysis job cannot complete."""


@dataclasses.dataclass
class AnalysisRequest:
    chat: str
    url: str = ""
    file_info: dict | None = None
    topic: str = ""
    focus: str = ""
    context_excerpt: str = ""
    settings: dict = dataclasses.field(default_factory=dict)
    media: dict | None = None   # a 视频号 or chat video: {kind, handle, video_path, title, summary, duration}
    label: str = ""             # what is analysed, named in the confirmation: a title or file name ('' unknown)
    download: Any = None        # the transport's downloader for `media` when it is not on disk: (handle, path, cfg)


@dataclasses.dataclass
class AnalysisOutcome:
    title: str
    draft: str
    images: list[webrender.RenderedImage]   # one long image, or the pages of a long report (sent as one set)
    history_text: str
    progress: dict | None
    searches: int = 0
    model_label: str = ""


def settings(cfg, chat: str | None = None, *, resolved=None) -> dict:
    """Global `[deep_analysis]` settings, optionally overlaid with the chat's plugin table."""
    base = {**DEFAULTS, **((cfg or {}).get(SECTION) or {})}
    if chat:
        ov = chat_plugin_cfg(cfg, chat, ID, resolved=resolved)
        for k in DEFAULTS:
            if k in ov and k != "enabled":
                base[k] = ov[k]
    return base


def enabled(cfg, chat: str, *, resolved=None, can_send: bool = True) -> bool:
    """True when transport can send images, `[deep_analysis] enabled` is on globally, and `chat` attached it."""
    if not can_send or not settings(cfg)["enabled"]:
        return False
    return bool(chat_plugin_cfg(cfg, chat, ID, resolved=resolved)["enabled"])


def resolve_model_spec(cfg: dict, s: dict) -> tuple[str, dict]:
    """Return `(role_or_spec, override_params)` for `ai.generate`."""
    raw = str(s.get("model") or "").strip()
    target = raw if raw else "reply"
    params: dict = {}
    effort = str(s.get("effort") or "").strip()
    if effort:
        params["effort"] = effort
    return target, params


def _check_model_ready(cfg: dict, s: dict) -> tuple[ai.Model, str, dict]:
    target, params = resolve_model_spec(cfg, s)
    try:
        m = ai.resolve(cfg, target)
    except ValueError as e:
        raise AnalysisError(f"深度分析模型配置有误：{e}") from None
    if not keys.get(m.key):
        raise AnalysisError(f"深度分析需要 {m.brand} 的 API Key（请在 /agent 模型与密钥中配置 {m.key}）")
    return m, target, params


def try_acquire_chat(chat: str) -> bool:
    with _ACTIVE_LOCK:
        if chat in _ACTIVE_CHATS:
            return False
        _ACTIVE_CHATS.add(chat)
        return True


def release_chat(chat: str) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_CHATS.discard(chat)


def _asks_to_look_up(s: dict, req: AnalysisRequest) -> bool:
    """Whether the request itself is for looking things up: an open topic, or checking / extending a source."""
    focus = (req.focus or "").lower()
    return bool(s.get("web_search", True)) and (bool(req.topic) or any(k in focus for k in _EXTERNAL_FOCUS_KEYWORDS))


def confirmation(req: AnalysisRequest) -> str:
    """The line that says the analysis was taken on. It names what is read, so a wrong pick shows at once, and
    promises to look things up only when the analysis will."""
    name = f"《{req.label}》" if req.label else ""
    look_up = _asks_to_look_up(req.settings, req)
    if req.topic:
        what = f"我查查{name + '的' if name else ''}资料" if look_up else f"我好好梳理一下{name}"
    else:
        what = f"我仔细读完{name}" + ("，再查查相关资料" if look_up else "")
    return f"收到，{what}，整理成研报长图发你，稍等一两分钟。"


def _short_title(title: str, limit: int = 30) -> str:
    """A title as it is named in a chat reply: one line, without #话题, clipped."""
    t = " ".join(re.sub(r"#[^\s#]+", " ", title or "").split()).strip("《》 ")
    return t if len(t) <= limit else t[:limit].rstrip() + "…"
