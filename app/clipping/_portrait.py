from __future__ import annotations

import json
import unicodedata
from dataclasses import replace

from sqlmodel import Session

from app.analysis.editorial_review import confirmed_clip_result
from app.analysis.room_config import PortraitPolicy, load_room_config
from app.clipping.models import ClipOptions
from app.db.entities import HighlightCandidate, LiveRoom, RecordingSession


def portrait_policy(db: Session, candidate: HighlightCandidate) -> PortraitPolicy:
    """只读取候选所属房间的画面设置。"""
    session = db.get(RecordingSession, candidate.session_id)
    room = db.get(LiveRoom, session.room_id) if session and session.room_id else None
    return PortraitPolicy.model_validate(load_room_config(room)["portrait"])


def short_title(text: str) -> str:
    """压成两行以内的普通标题，不允许控制字符。"""
    text = " ".join(text.split())
    text = "".join(c for c in text if not unicodedata.category(c).startswith("C"))
    return text if len(text) <= 24 else text[:23] + "…"


def _candidate_title(candidate: HighlightCandidate) -> str:
    try:
        features = json.loads(candidate.features_json or "{}")
    except (ValueError, TypeError, RecursionError):
        return ""
    if not isinstance(features, dict):
        return ""
    review = confirmed_clip_result(features.get("editorial_review"))
    if review and review.verdict == "recommend" and review.hook.strip():
        return short_title(review.hook)
    event = features.get("event")
    source = features.get("event_enrichment")
    if isinstance(event, dict) and isinstance(source, dict) and source.get("source") == "llm":
        title = event.get("title")
        if isinstance(title, str):
            return short_title(title)
    return ""


def portrait_options(db: Session, candidate: HighlightCandidate, options: ClipOptions) -> ClipOptions:
    """主片、派生版本和断点检查使用相同的画面参数。"""
    policy = portrait_policy(db, candidate)
    if policy.mode == "inherit":
        return options
    regions = tuple((r.x, r.y, r.w, r.h) for r in (policy.upper, policy.lower) if r and policy.mode == "split")
    return replace(
        options,
        vertical=True,
        portrait_mode=policy.mode,
        portrait_regions=regions,
        karaoke=policy.karaoke,
        hook=policy.hook,
        peak_cover=policy.cover,
        portrait_title=_candidate_title(candidate) if policy.hook or policy.cover else "",
    )


def portrait_filter(options: ClipOptions, prefix: str = "portrait") -> str:
    """在原片坐标系裁剪，每个输入使用单独的滤镜标签。"""
    if options.portrait_mode == "inherit":
        return "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black"
    a, b, c, d = (f"[{prefix}{s}]" for s in "abcd")
    split = f"split=2{a}{b};"
    if options.portrait_mode == "blur":
        return (
            split + f"{a}scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
            f"gblur=sigma=10,scale=1080:1920,setsar=1{c};"
            f"{b}scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1{d};"
            f"{c}{d}overlay=(W-w)/2:(H-h)/2,setsar=1"
        )
    chains = [split]
    for (x, y, w, h), src, dest, height in zip(options.portrait_regions, (a, b), (c, d), (672, 1248), strict=True):
        # 先从选区中心取目标宽高比，避免狭长选区缩放出数十万像素的中间帧。
        chains.append(
            f"{src}crop='max(2,trunc(iw*{w}/20000)*2)':'max(2,trunc(ih*{h}/20000)*2)':"
            f"trunc(iw*{x}/20000)*2:trunc(ih*{y}/20000)*2,"
            f"crop='max(2,trunc(min(iw,ih*1080/{height})/2)*2)':"
            f"'max(2,trunc(min(ih,iw*{height}/1080)/2)*2)',scale=1080:{height},setsar=1{dest};"
        )
    return "".join(chains) + f"{c}{d}vstack=inputs=2,setsar=1"
