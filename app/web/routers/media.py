"""媒体预览."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException

from app.core.paths import resolve_storage_path
from app.db.entities import FinalClip, HighlightCandidate
from app.db.session import get_session
from app.web.media_response import MediaFileResponse

router = APIRouter()


@router.get("/clips/{clip_id}/video")
def clip_video(clip_id: int) -> MediaFileResponse:
    """返回成品 MP4 以便页面内预览。"""
    return MediaFileResponse(str(clip_video_path(clip_id)), media_type="video/mp4")


def clip_video_path(clip_id: int, *, candidate_id: int | None = None) -> Path:
    """播放器和波形共用相同的成品路径及访问边界。"""
    from app.core.paths import clips_dir as _clips_dir

    clip = _get_clip(clip_id)
    if clip is None or not clip.file_path or (candidate_id is not None and clip.candidate_id != candidate_id):
        raise HTTPException(status_code=404, detail="视频不存在")
    # 路径遍历保护:确保文件在 clips 目录内。
    try:
        file_path = resolve_storage_path(clip.file_path)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="禁止访问") from exc
    clips_root = _clip_root(clip, _clips_dir().resolve())
    if not file_path.is_relative_to(clips_root):
        raise HTTPException(status_code=403, detail="禁止访问")
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="视频不存在")
    return file_path


@router.get("/clips/{clip_id}/cover")
def clip_cover(clip_id: int) -> MediaFileResponse:
    """返回成品封面图。"""
    from app.core.paths import clips_dir as _clips_dir

    clip = _get_clip(clip_id)
    if clip is None or not clip.cover_path:
        raise HTTPException(status_code=404, detail="封面不存在")
    # 路径遍历保护:确保文件在 clips 目录内。
    try:
        file_path = resolve_storage_path(clip.cover_path)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="禁止访问") from exc
    clips_root = _clip_root(clip, _clips_dir().resolve())
    if not file_path.is_relative_to(clips_root):
        raise HTTPException(status_code=403, detail="禁止访问")
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="封面不存在")
    return MediaFileResponse(str(file_path), media_type="image/jpeg")


def _clip_root(clip: FinalClip, default: Path) -> Path:
    from app.core.recording_storage import RecordingStorage
    from app.recording.session_storage import get_locations

    with get_session() as db:
        candidate = db.get(HighlightCandidate, clip.candidate_id)
        if candidate:
            location = get_locations(db, candidate.session_id)
            if location.source_session_id and location.source_clips:
                return RecordingStorage.base(location.source_clips, default)
    return default


def _get_clip(clip_id: int) -> FinalClip | None:
    """按主键读取成片，不让队列可见性规则影响审核媒体预览。"""
    with get_session() as db:
        return db.get(FinalClip, clip_id)
