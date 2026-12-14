"""Clips."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from sqlalchemy import func, or_
from sqlmodel import select

from app.core import settings_store
from app.core.media_usage import media_reference_scope
from app.core.osutil import open_path
from app.core.paths import clips_dir, session_clips_dir
from app.db.entities import (
    CandidateStatus,
    ClipStatus,
    FinalClip,
    HighlightCandidate,
    RecordingSession,
)
from app.db.session import get_session


@media_reference_scope()
def publish_clip(clip_id: int) -> dict[str, Any]:
    """人工发布:把成品置为 ready 并导出清单;上传模块开启时入队上传。

    :param clip_id: 成品切片 id。
    :returns: 结果摘要(是否进入上传)。
    :raises ValueError: 切片不存在时。
    """
    with get_session() as db:
        clip = db.get(FinalClip, clip_id)
        if clip is None:
            raise ValueError(f"切片不存在: id={clip_id}")
        clip.status = ClipStatus.READY
        db.add(clip)
    return _export_ready_clip(clip_id)


@media_reference_scope()
def publish_candidate(candidate_id: int) -> dict[str, Any]:
    """仅当候选有唯一成品时才允许按候选发布，避免猜测多版本的选择。"""
    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        if candidate is None or candidate.status in (
            CandidateStatus.REJECTED,
            CandidateStatus.CLEANED,
            CandidateStatus.MERGED,
        ):
            raise ValueError("候选不存在或当前状态不可发布")
        clips = db.exec(select(FinalClip).where(FinalClip.candidate_id == candidate_id).limit(2)).all()
        if len(clips) != 1:
            raise ValueError("候选尚无成品" if not clips else "候选有多个成品，请选择具体成品发布")
        clip = clips[0]
        clip_id = clip.id
        if clip_id is None or clip.status not in (ClipStatus.GENERATED, ClipStatus.REVIEWING, ClipStatus.READY):
            raise ValueError("成品当前状态不可发布")
        clip.status = ClipStatus.READY
        db.add(clip)
    return {"clip_id": clip_id, **_export_ready_clip(clip_id)}


def _export_ready_clip(clip_id: int) -> dict[str, Any]:
    from app.publishing.copywriter import export_manifest

    export_manifest(clip_id)

    if settings_store.upload_active():
        from app.publishing.uploader import enqueue_and_upload

        task = enqueue_and_upload(clip_id)
        return {"uploaded": True, "task_status": task.status}
    return {"uploaded": False, "note": "上传模块未开启,已导出待上传清单。"}


# --------------------------------------------------------------------------- #
# 设置开关 / 上传队列 / 目录
# --------------------------------------------------------------------------- #


async def enqueue_clip_upload(clip_id: int) -> dict[str, Any]:
    """手动把某成品加入上传队列并执行(线程池运行)。

    :param clip_id: 成品切片 id。
    :returns: 任务状态摘要。
    """
    from app.publishing.uploader import enqueue_and_upload

    task = await asyncio.to_thread(enqueue_and_upload, clip_id)
    return {"task_id": task.id, "status": task.status, "error": task.last_error}


async def retry_upload(task_id: int) -> dict[str, Any]:
    """重试一个上传任务(线程池运行)。

    :param task_id: 上传任务 id。
    :returns: 任务状态摘要。
    """
    from app.publishing.uploader import process_upload_task

    task = await asyncio.to_thread(process_upload_task, task_id, explicit_retry=True)
    return {"task_id": task.id, "status": task.status, "error": task.last_error}


def open_clips_directory(*, session_id: int | None = None, unknown_session: bool = False) -> str:
    """在本机文件管理器打开切片目录(供"打开目录"按钮使用)。

    :returns: 切片目录路径。
    """
    if session_id is not None:
        with get_session() as db:
            if db.get(RecordingSession, session_id) is None:
                raise ValueError("录制场次不存在")
    path = str(session_clips_dir(session_id) if session_id is not None or unknown_session else clips_dir())
    open_path(path)
    return path


def reject_clip(clip_id: int) -> None:
    """拒绝成品切片。

    :param clip_id: 成品切片 id。
    """
    with get_session() as db:
        clip = db.get(FinalClip, clip_id)
        if clip is not None:
            clip.status = ClipStatus.REJECTED
            db.add(clip)


# --------------------------------------------------------------------------- #
# 查询(读)
# --------------------------------------------------------------------------- #


def clip_session_counts(*, q: str = "", status: str | None = None) -> dict[int | None, int]:
    """按有效场次统计筛选后的成品，缺少关联的数据保留在 None 分组。"""
    statement = (
        select(RecordingSession.id, func.count(FinalClip.id))
        .select_from(FinalClip)
        .outerjoin(HighlightCandidate, HighlightCandidate.id == FinalClip.candidate_id)
        .outerjoin(RecordingSession, RecordingSession.id == HighlightCandidate.session_id)
        .where(FinalClip.status != ClipStatus.REJECTED)
        .group_by(RecordingSession.id)
    )
    if status:
        statement = statement.where(FinalClip.status == status)
    if q.strip():
        statement = statement.where(
            or_(
                FinalClip.title.contains(q.strip(), autoescape=True),
                FinalClip.description.contains(q.strip(), autoescape=True),
            )
        )
    with get_session() as db:
        return {session_id: int(count) for session_id, count in db.exec(statement)}


def list_clips(
    limit: int = 50,
    *,
    offset: int = 0,
    session_id: int | None = None,
    unknown_session: bool = False,
    q: str = "",
    status: str | None = None,
) -> list[dict[str, Any]]:
    """列出未拒绝的成品切片(按创建时间降序)。

    :param limit: 数量上限。
    :returns: 成品字典列表。
    """
    from app.web.services.source_identity import source_identities_for_sessions, unknown_source_identity

    # 展示序号在完整场次集合上计算，筛选、分页和拒绝状态不改变编号。
    numbered = (
        select(
            FinalClip.id.label("clip_id"),
            RecordingSession.id.label("session_id"),
            func.row_number().over(partition_by=RecordingSession.id, order_by=FinalClip.id).label("display_number"),
        )
        .select_from(FinalClip)
        .outerjoin(HighlightCandidate, HighlightCandidate.id == FinalClip.candidate_id)
        .outerjoin(RecordingSession, RecordingSession.id == HighlightCandidate.session_id)
        .subquery()
    )
    statement = (
        select(FinalClip, numbered.c.session_id, numbered.c.display_number)
        .join(numbered, numbered.c.clip_id == FinalClip.id)
        .where(FinalClip.status != ClipStatus.REJECTED)
    )
    if session_id is not None:
        statement = statement.where(numbered.c.session_id == session_id)
    if unknown_session:
        statement = statement.where(numbered.c.session_id.is_(None))
    if status:
        statement = statement.where(FinalClip.status == status)
    if q.strip():
        statement = statement.where(
            or_(
                FinalClip.title.contains(q.strip(), autoescape=True),
                FinalClip.description.contains(q.strip(), autoescape=True),
            )
        )
    with get_session() as db:
        rows = db.exec(
            statement.order_by(FinalClip.created_at.desc(), FinalClip.id.desc()).offset(offset).limit(limit)
        ).all()
        sources = source_identities_for_sessions(db, (sid for _, sid, _ in rows if sid is not None))
    return [
        {
            "id": c.id,
            "candidate_id": c.candidate_id,
            "session_id": sid,
            "display_number": int(ordinal) if sid is not None else None,
            **sources.get(sid, unknown_source_identity()),
            "title": c.title,
            "description": c.description,
            "tags": json.loads(c.tags_json) if c.tags_json else [],
            "duration_s": c.duration_s,
            "status": c.status,
            "file_path": c.file_path,
            "cover_path": c.cover_path,
            "publish_suggestion": c.publish_suggestion,
        }
        for c, sid, ordinal in rows
    ]
