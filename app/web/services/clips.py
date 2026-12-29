"""Clips."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, or_
from sqlmodel import Session, select

from app.clipping.drafts import is_collection_clip
from app.core import settings_store
from app.core.execution import run_sync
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
from app.jobs.contracts import JobAttempt
from app.pipeline.rejection import publication_protected, sync_chronicle_rejection
from app.web.services.review_workflow import begin_review_write


class ClipConflict(ValueError):
    """当前成片或发布状态不允许操作。"""


def _require_editable(db: Session, clip: FinalClip, *, flash_attempt: JobAttempt | None = None) -> None:
    if clip.status not in {ClipStatus.GENERATED, ClipStatus.REVIEWING, ClipStatus.READY}:
        raise ClipConflict("成片已发布或已拒绝")
    if publication_protected(db, clip, flash_attempt=flash_attempt):
        raise ClipConflict("成片正在发布或已有平台结果，请先核对投稿记录")


def _editable_clip(db: Session, clip_id: int, *, flash_attempt: JobAttempt | None = None) -> FinalClip:
    begin_review_write(db)
    clip = db.get(FinalClip, clip_id)
    if clip is None:
        raise ValueError(f"切片不存在: id={clip_id}")
    _require_editable(db, clip, flash_attempt=flash_attempt)
    return clip


@media_reference_scope()
def publish_clip(clip_id: int) -> dict[str, Any]:
    """把可发布的成品置为 ready 并导出清单，调用方负责提交后台作业。

    :param clip_id: 成品切片 id。
    :returns: 成片编号和就绪状态。
    :raises ValueError: 切片不存在时。
    """
    with get_session() as db:
        clip = _editable_clip(db, clip_id)
        clip.status = ClipStatus.READY
        db.add(clip)
    return _export_ready_clip(clip_id)


@media_reference_scope()
def publish_candidate(candidate_id: int) -> dict[str, Any]:
    """仅当候选有唯一成品时才允许按候选发布，避免猜测多版本的选择。"""
    with get_session() as db:
        begin_review_write(db)
        candidate = db.get(HighlightCandidate, candidate_id)
        if candidate is None or candidate.status in (
            CandidateStatus.REJECTED,
            CandidateStatus.CLEANED,
            CandidateStatus.MERGED,
        ):
            raise ValueError("候选不存在或当前状态不可发布")
        clips = db.exec(
            select(FinalClip).where(FinalClip.candidate_id == candidate_id, ~is_collection_clip()).limit(2)
        ).all()
        if len(clips) != 1:
            raise ValueError("候选尚无成品" if not clips else "候选有多个成品，请选择具体成品发布")
        clip = clips[0]
        clip_id = clip.id
        if clip_id is None:
            raise ValueError("成品当前状态不可发布")
        _require_editable(db, clip)
        clip.status = ClipStatus.READY
        db.add(clip)
    return _export_ready_clip(clip_id)


def _export_ready_clip(clip_id: int) -> dict[str, Any]:
    from app.publishing.copywriter import export_manifest

    export_manifest(clip_id)

    return {"clip_id": clip_id, "uploaded": False, "status": "ready"}


def _check_upload(clip_id: int) -> None:
    with get_session() as db:
        _editable_clip(db, clip_id)


async def submit_clip_upload(clip_id: int, owner: str) -> dict[str, Any]:
    """通过同一个后台作业入口去重，上传前仍会在领取事务内复核状态。"""
    from app.web.services.background_jobs import web_job_manager

    await run_sync(lambda: _check_upload(clip_id))
    job = await web_job_manager.enqueue(
        "clip_upload",
        {"clip_id": clip_id},
        label=f"成片 #{clip_id} 上传",
        owner=owner,
        dedup_key=f"clip-upload:{clip_id}",
        cancellable_while_running=False,
    )
    return {"status": "accepted", "job": job}


async def submit_publication(item_id: int, owner: str, *, candidate: bool = False) -> dict[str, Any]:
    """导出就绪成片的清单，按配置提交后台上传作业。"""
    prepare = publish_candidate if candidate else publish_clip
    result = await run_sync(lambda: prepare(item_id))
    if await run_sync(settings_store.upload_active):
        result.update(await submit_clip_upload(result["clip_id"], owner))
    else:
        result["note"] = "上传模块未开启,已导出待上传清单。"
    return result


# --------------------------------------------------------------------------- #
# 设置开关 / 上传队列 / 目录
# --------------------------------------------------------------------------- #


def _check_upload_task(task_id: int) -> None:
    from app.db.entities import UploadTask
    from app.publishing.state_machine import UNCERTAIN_UPLOAD_STATUSES

    with get_session() as db:
        upload = db.get(UploadTask, task_id)
        if upload is None:
            raise ValueError(f"上传任务不存在: id={task_id}")
        if upload.scheduled_at is not None:
            raise ClipConflict("预约任务请在排班中取消或重新安排")
        if upload.status in UNCERTAIN_UPLOAD_STATUSES:
            raise ClipConflict("请先核对平台是否收到稿件")


async def submit_upload_retry(task_id: int, owner: str) -> dict[str, Any]:
    """统一通过后台作业入口提交上传重试并按任务编号去重。"""
    from app.web.services.background_jobs import web_job_manager

    await run_sync(lambda: _check_upload_task(task_id))
    job = await web_job_manager.enqueue(
        "upload_retry",
        {"upload_task_id": task_id},
        label=f"上传任务 #{task_id} 重试",
        owner=owner,
        dedup_key=f"upload-retry:{task_id}",
        cancellable_while_running=False,
    )
    return {"status": "accepted", "job": job}


async def enqueue_clip_upload(clip_id: int, owner: str = "system") -> dict[str, Any]:
    """将单成片上传收口至 ``web_job_manager`` 后台作业模型（避免同步阻塞 HTTP 线程池）。"""
    return await submit_clip_upload(clip_id, owner)


async def retry_upload(task_id: int, owner: str = "system") -> dict[str, Any]:
    """将上传任务重试收口至 ``web_job_manager`` 后台作业模型（避免同步阻塞 HTTP 线程池）。"""
    return await submit_upload_retry(task_id, owner)


def open_clips_directory(
    *, session_id: int | None = None, unknown_session: bool = False, allow_desktop: bool = False
) -> str:
    """返回所选成品目录，仅在本机授权时打开文件管理器。

    :returns: 切片目录路径。
    """
    if session_id is not None:
        with get_session() as db:
            if db.get(RecordingSession, session_id) is None:
                raise ValueError("录制场次不存在")
    path = str(session_clips_dir(session_id) if session_id is not None or unknown_session else clips_dir())
    if allow_desktop:
        open_path(path)
    return path


@media_reference_scope()
def reject_clip(clip_id: int) -> None:
    """拒绝成品切片。

    :param clip_id: 成品切片 id。
    """
    with get_session() as db:
        clip = _editable_clip(db, clip_id)
        clip.status = ClipStatus.REJECTED
        db.add(clip)
        sync_chronicle_rejection(db, clip)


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
            "created_at": c.created_at,
            "file_size": None,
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
