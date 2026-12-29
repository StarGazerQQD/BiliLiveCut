from __future__ import annotations

import hashlib
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4
from weakref import WeakValueDictionary

from app.core.cancellation import check_cancellation
from app.core.media_usage import media_reference_scope
from app.db.entities import HighlightCandidate, HighlightEvent

_LOCKS: WeakValueDictionary[int, threading.RLock] = WeakValueDictionary()
_GUARD = threading.Lock()
_RENDER_SLOTS = threading.BoundedSemaphore(2)


def peak_window(candidate: HighlightCandidate, event: HighlightEvent) -> tuple[datetime, datetime]:
    """预览和闪切使用完全相同的已调整区间。"""
    start = max(event.adjusted_start_ts or candidate.start_ts, candidate.peak_ts - timedelta(seconds=8))
    end = min(event.adjusted_end_ts or candidate.end_ts, candidate.peak_ts + timedelta(seconds=8))
    if (end - start).total_seconds() < 2:
        raise ValueError("峰值窗口与当前片段的交集不足 2 秒")
    return start, end


def preview_lock(candidate_id: int) -> threading.RLock:
    """返回候选级预览渲染锁，防止播放器和波形请求重复渲染。"""
    with _GUARD:
        return _LOCKS.setdefault(candidate_id, threading.RLock())


def _review_preview_root() -> Path:
    from app.core.paths import clips_dir

    root = Path(clips_dir()).resolve() / "review_previews"
    if root.resolve() != root:
        raise RuntimeError("审片预览缓存目录不能重定向")
    return root


def preview_path(candidate_id: int, start_ts: datetime, end_ts: datetime) -> Path:
    """返回受控目录内、仅由十六进制缓存键组成的预览路径。"""
    if candidate_id <= 0:
        raise ValueError("candidate_id 必须是正整数")
    candidate_key = hashlib.sha256(f"candidate:{candidate_id}".encode()).hexdigest()[:16]
    identity = f"source-preview-v2:{candidate_key}:{start_ts.isoformat()}:{end_ts.isoformat()}"
    boundary_key = hashlib.sha256(identity.encode()).hexdigest()[:16]
    preview_root = _review_preview_root()
    output_path = preview_root / f"{candidate_key}_{boundary_key}.mp4"
    if output_path.resolve() != output_path:
        raise RuntimeError("审片预览缓存路径越界")
    return output_path


@media_reference_scope()
def ensure_preview(candidate_id: int, start_ts: datetime, end_ts: datetime) -> Path:
    """按需渲染候选预览，并以原子替换方式写入专用缓存目录。"""
    from app.clipping.core import render_clip_to_file
    from app.clipping.models import ClipOptions
    from app.core.config import settings

    preview_root = _review_preview_root()
    preview_root.mkdir(parents=True, exist_ok=True)
    output_path = preview_path(candidate_id, start_ts, end_ts)
    with preview_lock(candidate_id):
        if output_path.is_file() and output_path.stat().st_size > 0:
            os.utime(output_path, None)
            return output_path
        temp_path = preview_root / f"{uuid4().hex}.partial.mp4"
        while not _RENDER_SLOTS.acquire(timeout=0.2):
            check_cancellation()
        try:
            check_cancellation()
            render_clip_to_file(
                candidate_id,
                temp_path,
                ClipOptions(
                    loudnorm=False,
                    remove_silence=False,
                    vertical=False,
                    subtitle=False,
                    max_duration_s=settings.clip_max_duration_s,
                    crf=23,
                    preset="veryfast",
                ),
                start_ts=start_ts,
                end_ts=end_ts,
                preview=True,
            )
            temp_path.replace(output_path)
        finally:
            _RENDER_SLOTS.release()
            temp_path.unlink(missing_ok=True)
        return output_path
