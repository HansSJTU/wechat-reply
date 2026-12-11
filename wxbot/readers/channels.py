"""视频号 (WeChat Channels) cards shared in a chat: the transport downloads the video (`finder_downloader`; the
local transport through WeChat-debug's CDN calls in `transport/local/channels_cdn.py`, agent-wechat through its
daemon), then wxbot/media/videos.py summarizes it with the author and caption as context, and `简介：...` is
appended to the message in bot.db and memory. Reads count for the 视频号 source in 系统插件.

Offline isolation: only called for 开启 chats (never for 关闭 chats).
"""
import threading
import time

from ai import usage

from ..core import schema
from ..core.log import log
from ..infra import runtime, textutil
from ..media import videos
from . import sites


def summarize(mp4_path: str, finder: dict, cfg=None, duration: int = 0, steps=runtime.NO_STEPS) -> str:
    """Summarize one downloaded Channels MP4 with the [video] model (summarize_video)."""
    s = videos.settings(cfg)
    base_prompt = (s.get("summary_prompt") or videos.SUMMARY_PROMPT).strip()
    dur = int(duration or finder.get("duration") or 0)
    who = finder.get("biz_nickname") or finder.get("nickname") or ""
    desc = " ".join((finder.get("desc") or "").split())
    ctx = "\n".join(p for p in (f"视频号作者：{who}" if who else "", f"原配文：{desc}" if desc else "") if p)
    prompt = f"{ctx}\n\n{base_prompt}" if ctx else base_prompt
    return videos.summarize_video(mp4_path, prompt, cfg, duration=dur, steps=steps)


def describe(download, chat: str, local_id, finder: dict, cfg, on_summary, steps=runtime.NO_STEPS) -> threading.Event | None:
    """In the background: `download(finder, out_path, cfg)` the Channels video to data/media, summarize it with the
    [video] model, and call `on_summary(summary, video_path)`. Returns an Event set once finished (or None
    if skipped: off, or the transport cannot download Channels videos)."""
    s = videos.settings(cfg)
    key = finder.get("object_id") or finder.get("message_id") or ""
    if not (s["enabled"] and sites.settings(cfg)["finder"]["enabled"] and download is not None and key):
        return None
    who = finder.get("biz_nickname") or finder.get("nickname") or ""
    desc = " ".join((finder.get("desc") or "").split())
    prompt_sig = textutil.short_hash(f"{who}|{desc}|{(s.get('summary_prompt') or videos.SUMMARY_PROMPT).strip()}|"
                                     f"{s.get('max_summary_chars', 600)}|{videos._video_model_sig(cfg)}|{videos._limits_sig(s)}")

    def work():  # the download counts for 视频号; the AI summary for 视频理解 (summarize_video)
        t0 = time.monotonic()
        with runtime.tracking("finder"):
            info = download(finder, runtime.media_path(chat, local_id, "ch", key), cfg)
        t1 = time.monotonic()
        sha = (info.get("sha256") or "").strip().lower() or videos._file_sha256(info.get("path") or "")
        ckey = f"ch_sha:{sha}:{prompt_sig}" if sha else ""

        def run_ai():
            with usage.scope(feature="video", action="channels", chat=chat):
                summary = summarize(info["path"], finder, cfg, duration=info["duration"], steps=steps)
            if summary:
                log(f"channels: {key} ({info['size'] // 1024} KB, dl {t1 - t0:.1f}s, ai {time.monotonic() - t1:.1f}s): "
                    f"{summary[:60]}")
            return summary

        return videos._summarize_with_content_cache(ckey, info, s, steps, run_ai)

    return videos._in_background("channels", f"{key}:{prompt_sig}", cfg, on_summary, work, steps)


# what the 系统设定 pages show of it: its settings, switch and login (panel/api/sources.py lists them)
CONFIG = schema.register_configurable(schema.Configurable(
    "finder", "视频号", "聊天里分享的视频号视频：下载后交给「视频理解」总结",
    section="links.finder"))
