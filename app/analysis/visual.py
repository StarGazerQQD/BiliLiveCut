# ruff: noqa: D100
from __future__ import annotations

import math
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from loguru import logger

from app.accelerators.dispatcher import visual_deltas
from app.core.cancellation import cancellation_requested, check_cancellation
from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.core.process_control import run_cancellable
from app.core.resource_governor import current_budget, ffmpeg_filter_args, ffmpeg_thread_args
from app.db.session import get_session
from app.recording.registered_media import TranscriptMediaError, registered_media

if TYPE_CHECKING:
    from pathlib import Path

    from app.db.entities import RawSegment

_FRAME = 160 * 90 * 3


@dataclass(frozen=True, slots=True)
class Change:
    """相邻缩略帧变化，时间相对原始文件。"""

    offset: float
    cut: float
    motion: float
    light: float

    @property
    def score(self) -> float:
        """限制纯量化边界变化的影响，保留大面积闪光。"""
        score = max(self.cut * 0.65 + self.motion * 1.5, self.motion * 2.5, self.light * 3)
        # 仅相当于 RGB 各通道平均变化一个量化级时，不向评分增加视觉权重。
        return min(1.0, score) if score > 2.5 / 255 else 0.0


def _identity(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=8)
def _scan(path: Path, identity: tuple[int, ...], duration: float, ffmpeg: str) -> tuple[Change, ...]:
    container = {
        ".mp4": "mov",
        ".mov": "mov",
        ".m4s": "mov",
        ".ts": "mpegts",
        ".flv": "flv",
        ".mkv": "matroska",
        ".webm": "matroska",
    }.get(path.suffix.lower())
    if not container:
        raise ValueError("不支持的原片容器")
    budget = current_budget()
    rows = []
    previous = b""
    # 两帧每秒，分批输出以限制峰值内存，跨批保留最后一帧。
    for start in range(0, math.ceil(duration), 90):
        check_cancellation()
        count = math.ceil(min(90, duration - start) * 2)
        result = run_cancellable(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                *ffmpeg_filter_args(budget),
                *ffmpeg_thread_args(budget),
                "-ss",
                str(start),
                "-protocol_whitelist",
                "file,pipe",
                "-f",
                container,
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-vf",
                "fps=2:start_time=0,scale=160:90:flags=area",
                "-frames:v",
                str(count),
                *ffmpeg_thread_args(budget),
                "-pix_fmt",
                "rgb24",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=90,
            cancel_check=cancellation_requested,
            check=True,
        )
        raw = result.stdout
        if not raw and previous:
            # 墙钟时长可能跨过批次边界，视频流已在上一批完整结束。
            break
        if not raw or len(raw) % _FRAME or len(raw) > count * _FRAME:
            raise ValueError("视觉缩略帧流无效")
        first = 0 if previous else 1
        rows.extend(Change(start + i / 2, *delta) for i, delta in enumerate(visual_deltas(previous + raw), first))
        if len(raw) < count * _FRAME:
            break
        previous = raw[-_FRAME:]
    if _identity(path) != identity:
        raise ValueError("扫描期间媒体发生变化")
    return tuple(rows)


def scan(segment: RawSegment, duration: float) -> tuple[Change, ...]:
    """独立于语音与云端权限的本地扫描，缓存只保存数值。"""
    if not settings.hotspot_visual_enabled or duration <= 0:
        return ()
    check_cancellation()
    try:
        with media_reference_scope():
            with get_session() as db:
                path = registered_media(db, segment)
            return _scan(path, _identity(path), duration, settings.ffmpeg_path)
    except (OSError, subprocess.SubprocessError, ValueError, TranscriptMediaError) as exc:
        logger.warning("本地视觉热点扫描不可用，分段 {}，异常类型 {}", segment.id, type(exc).__name__)
        return ()
