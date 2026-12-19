"""Load full unclipped articles, documents, subtitles, and video audio transcripts for deep analysis."""
from __future__ import annotations

import os
import tempfile
from urllib.parse import urlsplit

from ...infra import runtime, textutil
from ...media import long_audio
from .. import files, links
from .common import DEFAULTS, _GENERIC_VIDEO_TITLES, AnalysisError, AnalysisRequest

MEDIA_DOWNLOAD_MAX_BYTES = 2_000_000_000  # a long 视频号 talk; the [video] cap is for summarizing short clips


def load_source(req: AnalysisRequest, cfg: dict, *, steps: runtime.Steps = runtime.NO_STEPS) -> dict:
    """Load full unclipped material (article / Bilibili / YouTube / file / pure topic) for deep analysis."""
    s = req.settings
    max_chars = max(4000, int(s.get("max_source_chars") or DEFAULTS["max_source_chars"]))

    if req.url:
        steps.start("读取完整内容")
        res = links.fetch(req.url, cfg, clip=False)
        if res.get("error") and not res.get("text"):
            raise AnalysisError(f"链接读取失败：{res['error']}")

        canonical = res.get("url") or req.url
        title = (res.get("title") or "").strip()
        source = (res.get("source") or "").strip()
        date = (res.get("date") or "").strip()
        text = transcript_source = ""
        meta_lines: list[str] = [f"链接：{canonical}"]
        if title:
            meta_lines.append(f"标题：{title}")
        if source:
            meta_lines.append(f"来源：{source}")
        if date:
            meta_lines.append(f"发布日期：{date}")

        bili_data = res.get("bili") if isinstance(res.get("bili"), dict) else None
        yt_data = res.get("youtube") if isinstance(res.get("youtube"), dict) else None
        video_data = (
            ("bili", bili_data) if (bili_data and bili_data.get("kind") == "video")
            else ("youtube", yt_data) if (yt_data and yt_data.get("kind") == "video")
            else None
        )

        if video_data:
            vsite, vd = video_data
            dur = int(vd.get("duration") or 0)
            if dur > 0:
                meta_lines.append(f"视频时长：{long_audio.format_ts(dur)}（{dur} 秒）")
            if vd.get("video_desc"):
                meta_lines.append(f"视频简介：{vd['video_desc'][:800]}")
            if vd.get("chapters"):
                ch_lines = "；".join(f"{c['time']} {c['title']}" for c in vd["chapters"][:30])
                meta_lines.append(f"视频章节：{ch_lines}")

            text = (vd.get("full_transcript") or res.get("text") or "").strip()
            if text:
                lan = vd.get("subtitle_lan") or ""
                meta_lines.append(f"文稿来源：{'字幕（' + lan + '）' if lan else '视频字幕'}")
                steps.note(f"字幕 {len(text)} 字")
            elif s.get("audio_fallback", True):
                transcript_source = canonical  # transcribe_video_url caches by the URL it is given
                max_min = float(s.get("max_audio_minutes") or DEFAULTS["max_audio_minutes"])
                try:
                    tr = long_audio.transcribe_video_url(
                        canonical, cfg, duration_hint=dur, max_minutes=max_min, steps=steps,
                    )
                except long_audio.LongAudioError as e:
                    raise AnalysisError(str(e)) from None
                text = (tr.get("transcript") or "").strip()
                if tr.get("duration") and not dur:
                    meta_lines.append(f"视频时长：{long_audio.format_ts(tr['duration'])}")
                meta_lines.append(f"文稿来源：音轨自适应语音转写（共 {tr.get('chunks', 1)} 段）")
            else:
                raise AnalysisError(f"这个{'B站' if vsite == 'bili' else 'YouTube'}视频没有可用字幕，且未开启无字幕音轨转写")
        else:
            text = (res.get("text") or "").strip()
            if not text and res.get("description"):
                text = str(res["description"]).strip()
                meta_lines.append("注意：网页正文受限，仅获取到摘要描述，请结合联网调研补全背景与核心事实。")
            if not text:
                raise AnalysisError("未能从该链接提取到可供深度分析的正文内容")
            steps.note(f"全文 {len(text)} 字")

        sampled = textutil.sample_text(text, max_chars)
        if len(text) > max_chars:
            meta_lines.append(f"（原文共 {len(text)} 字，已保留头中尾精选 {len(sampled)} 字）")
        dur_s = int((video_data[1].get("duration") if video_data else 0) or 0)
        byline = [x for x in (source, date, long_audio.format_ts(dur_s) if dur_s else "") if x]
        return {
            "kind": "video" if video_data else "article",
            "title": title or canonical,
            "meta": "\n".join(meta_lines),
            "body": sampled,
            "category": "演讲精读" if video_data else "文章精读",
            "byline": " · ".join(byline),
            "source_label": title or (urlsplit(canonical).hostname or canonical),
            "source_detail": source,
            "check_title": bool(title),
            "transcript_source": transcript_source,
        }

    if req.media:
        return _load_media(req, cfg, steps=steps)

    if req.file_info:
        steps.start("读取完整文件")
        res = files.read(req.file_info, cfg, clip=False)
        if res.get("error"):
            raise AnalysisError(f"文件读取失败：{res['error']}")
        text = (res.get("text") or "").strip()
        if not text:
            raise AnalysisError("未能从该文件提取到可读文本")
        name = res.get("name") or req.file_info.get("name") or "未命名文件"
        meta_lines = [f"文件名：{name}"]
        if res.get("kind"):
            meta_lines.append(f"格式：{res['kind']}")
        for label_k, unit in (("pages", "页"), ("slides", "页幻灯片"), ("sheets", "个工作表")):
            if res.get(label_k):
                meta_lines.append(f"规模：{res[label_k]} {unit}")
        sampled = textutil.sample_text(text, max_chars)
        if len(text) > max_chars:
            meta_lines.append(f"（全文共 {len(text)} 字，已保留头中尾精选 {len(sampled)} 字）")
        steps.note(f"全文 {len(text)} 字")
        return {
            "kind": "file", "title": name, "meta": "\n".join(meta_lines), "body": sampled,
            "category": "文档精读", "byline": " · ".join(x for x in (name, res.get("kind") or "") if x),
            "source_label": name, "source_detail": res.get("kind") or "",
        }

    topic = (req.topic or "").strip()
    if not topic:
        raise AnalysisError("缺少要深度分析的链接、文件或主题")
    return {
        "kind": "topic", "title": topic[:48], "meta": f"调研主题：{topic}", "body": "",
        "category": "专题调研", "byline": "", "source_label": "", "source_detail": "",
    }


def _load_media(req: AnalysisRequest, cfg: dict, *, steps: runtime.Steps, no_speech: str = "") -> dict:
    """A 视频号 or chat video: its speech transcribed from the MP4 on disk (or fetched again through the transport),
    with the [video] model's 简介 alongside for what is shown rather than said. no_speech: why to go by the 简介 alone."""
    s, m = req.settings, req.media or {}
    max_chars = max(4000, int(s.get("max_source_chars") or DEFAULTS["max_source_chars"]))
    max_min = float(s.get("max_audio_minutes") or DEFAULTS["max_audio_minutes"])
    kind_name = "视频号" if m.get("kind") == "finder" else "聊天视频"
    handle = m.get("handle") or {}
    source = f"media:{m.get('kind')}:{handle.get('object_id') or handle.get('message_id') or m.get('video_path')}"

    def produce() -> dict:
        path = m.get("video_path") or ""
        if path and os.path.isfile(path):
            steps.start("读取本机视频")
            return long_audio.transcribe_media_file(path, cfg, duration=float(m.get("duration") or 0),
                                                    max_minutes=max_min, label=source, steps=steps)
        if req.download is None:
            raise AnalysisError(f"这条{kind_name}没有存在本机，当前通道也没法重新下载")
        dur = float(m.get("duration") or 0)
        if max_min > 0 and dur > max_min * 60 + 5:
            raise AnalysisError(f"视频时长 {int(dur // 60)} 分钟，超过音轨转写上限（{int(max_min)} 分钟）")
        vcfg = {**cfg, "video": {**(cfg.get("video") or {}), "max_duration_seconds": int(max_min * 60) + 5,
                                 "max_bytes": MEDIA_DOWNLOAD_MAX_BYTES, "download_timeout_seconds": 600}}
        with tempfile.TemporaryDirectory(prefix="wxbot_da_video_") as td:
            steps.start("下载视频")
            try:
                info = req.download(handle, os.path.join(td, "video.mp4"), vcfg)
            except Exception as e:
                raise AnalysisError(f"{kind_name}下载失败：{e}") from None
            steps.note(f"{int(info.get('size') or 0) // 1_000_000} MB")
            return long_audio.transcribe_media_file(info["path"], cfg, duration=float(info.get("duration") or dur),
                                                    max_minutes=max_min, label=source, steps=steps)

    summary, why_not = (m.get("summary") or "").strip(), no_speech
    try:
        tr = {} if no_speech else long_audio.cached_transcript(source, produce, steps=steps)
    except (long_audio.LongAudioError, AnalysisError) as e:
        if not summary:  # nothing to fall back on
            raise AnalysisError(str(e)) from None
        tr, why_not = {}, str(e)  # no speech, no audio track, can't fetch it: what the video model saw is left
        steps.note(f"转写不成，改用简介：{why_not[:40]}")
    transcript = (tr.get("transcript") or "").strip()
    who = handle.get("biz_nickname") or handle.get("nickname") or ""
    title = (m.get("title") or "").strip() or kind_name
    dur = int(tr.get("duration") or m.get("duration") or 0)
    meta_lines = [f"类型：{kind_name}" + (f"（{who}）" if who else ""), f"标题：{title}"]
    if dur:
        meta_lines.append(f"视频时长：{long_audio.format_ts(dur)}（{dur} 秒）")
    if summary:
        meta_lines.append(f"画面与内容简介（视频模型看片所写）：{summary[:1500]}")
    if transcript:
        meta_lines.append(f"文稿来源：音轨自适应语音转写（共 {tr.get('chunks', 1)} 段）")
        body = textutil.sample_text(transcript, max_chars)
        if len(transcript) > max_chars:
            meta_lines.append(f"（原文共 {len(transcript)} 字，已保留头中尾精选 {len(body)} 字）")
    else:
        meta_lines.append(f"注意：没能转写视频里的讲话（{why_not or '没有讲话'}），只有上面的简介，按简介如实总结，别编造简介里没有的内容。")
        body = summary
    if transcript:
        steps.note(f"文稿 {len(transcript)} 字")
    elif not why_not:
        steps.note("只有简介")
    return {
        "kind": "video", "title": title, "meta": "\n".join(meta_lines), "body": body,
        "category": "视频精读", "byline": " · ".join(x for x in (f"{kind_name}：{who}" if who else kind_name,
                                                             long_audio.format_ts(dur) if dur else "") if x),
        "source_label": title, "source_detail": f"{kind_name}" + (f" · {who}" if who else ""),
        "check_title": bool(transcript and (summary or title not in _GENERIC_VIDEO_TITLES)),
        "transcript_source": source if transcript else "",
    }
