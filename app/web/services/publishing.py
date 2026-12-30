"""Publishing."""

from __future__ import annotations

import json
from datetime import UTC
from typing import Any

from sqlmodel import Session, col, or_, select

from app.core.media_usage import media_reference_scope
from app.db.entities import (
    ClipStatus,
    FinalClip,
    SegmentTask,
    SystemLog,
    TaskStatus,
    UploadAttempt,
    UploadStatus,
    UploadTask,
    utcnow,
)
from app.db.job_store import iter_active_jobs_in_session
from app.db.session import get_session
from app.pipeline.stage_result import mark_failed
from app.pipeline.stale_recovery import publication_matches_task
from app.publishing import journal
from app.publishing.state_machine import (
    UNCERTAIN_UPLOAD_STATUSES,
    begin_publish_write_transaction,
    can_transition_attempt,
    is_publish_chain_busy,
    released_schedule,
    transition_upload_task,
)
from app.publishing.uploader import confirmed_upload
from app.web.services.clips import ClipConflict


def _check_pending_publication(db: Session, clip_id: int, task_ids: set[int]) -> None:
    clip = db.get(FinalClip, clip_id)
    for job in iter_active_jobs_in_session(db):
        payload = job["payload"]
        if job["type"] == "flash_publish" and clip is not None and payload.get("candidate_id") == clip.candidate_id:
            raise ClipConflict("成片仍有闪切投稿作业，请等待作业结束")
        if (job["type"] == "clip_upload" and payload.get("clip_id") == clip_id) or (
            job["type"] == "upload_retry" and payload.get("upload_task_id") in task_ids
        ):
            raise ClipConflict("成片仍有上传作业，请等待作业结束")
    for entry in journal.read_pending_entries():
        if entry.get("clip_id") == clip_id or entry.get("upload_task_id") in task_ids:
            raise ClipConflict("成片有尚未恢复的成功回执，请先核对")


def manual_confirmation_records(
    db: Session,
    clip_id: int,
    submission_id: str | None,
    platform: str | None = None,
    *,
    upload_task_id: int | None = None,
    publish_generation: int | None = None,
) -> tuple[list[UploadTask], list[UploadAttempt], list[SegmentTask]]:
    """持有发布写锁时核对上传任务、平台回执与待确认的投稿代次。"""
    uploads = list(db.exec(select(UploadTask).where(UploadTask.clip_id == clip_id)))
    targets = {u.id: u for u in uploads if u.id is not None}
    released = {u.id for u in uploads if released_schedule(db, u)}
    uploads = [u for u in uploads if u.id not in released or (u.uploader == platform and u.status != "cancelled")]
    if any(u.scheduled_at is not None for u in uploads):
        selected = [
            u
            for u in uploads
            if u.uploader == platform and u.scheduled_at and (u.status in UNCERTAIN_UPLOAD_STATUSES or u.id in released)
        ]
        if len(selected) != 1 or not submission_id:
            raise ClipConflict("请按待核对预约的平台标识和稿件号单独确认")
        uploads = selected
    if upload_task_id is not None or publish_generation is not None:
        if (
            len(uploads) != 1
            or not uploads[0].scheduled_at
            or (uploads[0].id, uploads[0].publish_generation) != (upload_task_id, publish_generation)
        ):
            raise ClipConflict("预约任务或投稿次数已变化，请刷新后核对")
    _check_pending_publication(db, clip_id, set(targets))
    attempts = list(
        db.exec(
            select(UploadAttempt).where(
                or_(UploadAttempt.clip_id == clip_id, col(UploadAttempt.upload_task_id).in_(targets))
            )
        )
    )
    tasks = list(db.exec(select(SegmentTask).where(SegmentTask.clip_id == clip_id)))
    if is_publish_chain_busy(tasks, uploads, attempts):
        raise ClipConflict("成片正在处理，不能确认手动投稿")
    if any(u.scheduled_at is not None for u in uploads):
        attempts = [a for a in attempts if a.upload_task_id == uploads[0].id]
    for attempt in attempts:
        owner = targets.get(attempt.upload_task_id)
        if owner is None or attempt.clip_id != clip_id:
            raise ClipConflict("投稿尝试与成片不匹配，请核对上传记录")
        if owner.status == "cancelled" and (
            attempt.status in UNCERTAIN_UPLOAD_STATUSES or attempt.status == UploadStatus.SUCCESS
        ):
            raise ClipConflict("取消的预约仍有待核对的回执")
        if attempt.status in UNCERTAIN_UPLOAD_STATUSES:
            if owner.publish_generation != attempt.publish_generation:
                raise ClipConflict("历史投稿尝试尚未核对")
            if owner.uploader != "manual" and (
                not submission_id or (attempt.remote_id and attempt.remote_id != submission_id)
            ):
                raise ClipConflict("请填写与平台回执一致的稿件号")
    for upload in uploads:
        if upload.uploader == "manual":
            continue
        if (upload.status != UploadStatus.SUCCESS or not upload.remote_id) and not submission_id:
            raise ClipConflict("请填写已核对的远程投稿稿件号")
        if submission_id and upload.remote_id and submission_id != upload.remote_id:
            raise ClipConflict("稿件号与已保存的远程回执冲突")
    return uploads, attempts, tasks


@media_reference_scope()
def confirm_not_received(task_id: int, clip_id: int, generation: int, actor: str) -> None:
    """管理员核实平台未收稿后，原子结算本次尝试，不发起新上传。"""
    with get_session() as db:
        begin_publish_write_transaction(db)
        clip = db.get(FinalClip, clip_id)
        if clip is None or clip.status not in {
            ClipStatus.GENERATED,
            ClipStatus.READY,
            ClipStatus.REVIEWING,
            ClipStatus.PUBLISHED,
        }:
            raise ClipConflict("成片不存在或已经发布、拒绝")
        uploads = db.exec(select(UploadTask).where(UploadTask.clip_id == clip_id)).all()
        upload = next((u for u in uploads if u.id == task_id), None)
        if (
            upload is None
            or upload.uploader == "manual"
            or upload.publish_generation != generation
            or upload.status not in UNCERTAIN_UPLOAD_STATUSES
        ):
            raise ClipConflict("上传任务或投稿次数已变化，请刷新后核对")
        ids = {u.id for u in uploads if u.id is not None}
        attempts = db.exec(
            select(UploadAttempt).where(
                or_(UploadAttempt.clip_id == clip_id, col(UploadAttempt.upload_task_id).in_(ids))
            )
        ).all()
        tasks = db.exec(select(SegmentTask).where(SegmentTask.clip_id == clip_id)).all()
        if is_publish_chain_busy(tasks, uploads, attempts):
            raise ClipConflict("成片正在处理，不能确认未收稿")
        _check_pending_publication(db, clip_id, ids)
        if upload.scheduled_at is not None:
            uploads = [upload]
            attempts = [a for a in attempts if a.upload_task_id == task_id]
        elif clip.status == ClipStatus.PUBLISHED:
            raise ClipConflict("成片已经发布")
        for record in uploads:
            if record.uploader == "manual" and record.remote_id == "manual":
                continue
            if (
                record.remote_id
                or record.status == UploadStatus.SUCCESS
                or (record.id != task_id and record.status in UNCERTAIN_UPLOAD_STATUSES)
            ):
                raise ClipConflict("成片已有平台回执或其他待核对的投稿")
        if any(a.remote_id or a.remote_url or a.status == UploadStatus.SUCCESS for a in attempts):
            raise ClipConflict("成片已有平台回执，无法确认未收稿")

        # 旧版可能只有任务记录。有尝试记录时必须能唯一定位本次待核对的请求。
        pending = [a for a in attempts if a.status in UNCERTAIN_UPLOAD_STATUSES]
        if pending or any(a.upload_task_id == task_id for a in attempts):
            if len(pending) != 1:
                raise ClipConflict("无法唯一确认待核对的投稿尝试")
            attempt = pending[0]
            if (
                attempt.clip_id != clip_id
                or attempt.upload_task_id != task_id
                or attempt.publish_generation != generation
                or not can_transition_attempt(attempt.status, "failed_permanent")
            ):
                raise ClipConflict("投稿尝试与任务不匹配")
            attempt.status = "failed_permanent"
            attempt.finished_at = attempt.finished_at or utcnow()
        message = "管理员已核实平台未收稿，可手动重试或淘汰成片"
        transition_upload_task(upload, "failed_permanent", last_error=message)
        for task in tasks:
            if (
                upload.scheduled_at is None
                and task.stage == TaskStatus.AWAITING_PUBLISH_CONFIRMATION
                and publication_matches_task(db, task, clip)
            ):
                mark_failed(task, message, permanent=True)
        db.add(
            SystemLog(
                module="web",
                event="upload_not_received_confirmed",
                message=message,
                context_json=json.dumps(
                    {"actor": actor, "clip_id": clip_id, "task_id": task_id, "publish_generation": generation}
                ),
            )
        )


def list_uploads(limit: int = 50) -> list[dict[str, Any]]:
    """列出上传任务(按更新时间降序)。

    :param limit: 数量上限。
    :returns: 上传任务字典列表。
    """
    with get_session() as db:
        rows = db.exec(
            select(UploadTask, confirmed_upload())
            .outerjoin(FinalClip, FinalClip.id == UploadTask.clip_id)
            .order_by(UploadTask.updated_at.desc())
            .limit(limit)
        ).all()
    return [
        {
            "id": t.id,
            "clip_id": t.clip_id,
            "uploader": t.uploader,
            "scheduled_at": t.scheduled_at.replace(tzinfo=UTC) if t.scheduled_at else None,
            "status": UploadStatus.MANUAL_EXPORT_READY
            if t.uploader == "manual" and t.status == UploadStatus.SUCCESS and not confirmed
            else t.status,
            "attempts": t.attempts,
            "publish_generation": t.publish_generation,
            "created_at": t.created_at,
            "updated_at": t.updated_at,
            "remote_id": None if t.uploader == "manual" and t.remote_id == "manual" else t.remote_id,
            "last_error": t.last_error,
            "precheck": json.loads(t.precheck_json) if t.precheck_json else None,
        }
        for t, confirmed in rows
    ]
