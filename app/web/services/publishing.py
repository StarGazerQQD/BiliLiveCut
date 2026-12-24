"""Publishing."""

from __future__ import annotations

import json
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
    transition_upload_task,
)
from app.publishing.uploader import confirmed_upload
from app.web.services.clips import ClipConflict


def _check_pending_publication(db: Session, clip_id: int, task_ids: set[int]) -> None:
    for job in iter_active_jobs_in_session(db):
        payload = job["payload"]
        if (job["type"] == "clip_upload" and payload.get("clip_id") == clip_id) or (
            job["type"] == "upload_retry" and payload.get("upload_task_id") in task_ids
        ):
            raise ClipConflict("成片仍有上传作业，请等待作业结束")
    for entry in journal.read_pending_entries():
        if entry.get("clip_id") == clip_id or entry.get("upload_task_id") in task_ids:
            raise ClipConflict("成片有尚未恢复的成功回执，请先核对")


@media_reference_scope()
def confirm_not_received(task_id: int, clip_id: int, generation: int, actor: str) -> None:
    """管理员核实平台未收稿后，原子结算本次尝试，不发起新上传。"""
    with get_session() as db:
        begin_publish_write_transaction(db)
        clip = db.get(FinalClip, clip_id)
        if clip is None or clip.status not in {ClipStatus.GENERATED, ClipStatus.READY, ClipStatus.REVIEWING}:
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
            if task.stage == TaskStatus.AWAITING_PUBLISH_CONFIRMATION and publication_matches_task(db, task, clip):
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
