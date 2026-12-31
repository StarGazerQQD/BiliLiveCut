"""发布阶段 Worker — compute/commit 真正分离。

prepare_publish_attempt: 原子占用 UploadTask + 创建 PREPARED Attempt (generation-keys)
execute_remote_upload: 标记 IN_PROGRESS + 执行远程上传
commit_publish_result: 按 Attempt Token + Generation 提交结果 (状态机校验)
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from app.analysis.editorial_review_sources import media_validation_scope
from app.core.media_usage import media_reference_scope
from app.core.metrics import record_upload_time
from app.core.sanitize import sanitize_diagnostic
from app.core.settings_store import current_bool
from app.db.entities import (
    ClipStatus,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    SegmentTask,
    TaskStatus,
    UploadAttempt,
    UploadStatus,
    UploadTask,
)
from app.db.job_store import active_flash
from app.db.session import get_session
from app.jobs.contracts import JobAttempt
from app.pipeline.lease import TaskLease, approved_task_candidate, still_owns_lease
from app.pipeline.stage_result import enqueue_next, mark_completed, mark_failed, requeue_interrupted
from app.publishing.execution import UploadFile, bind_execution, read_execution
from app.publishing.state_machine import (
    BLOCKING_ATTEMPT_STATUSES,
    UPLOAD_ATTEMPT_TRANSITIONS,
    begin_publish_write_transaction,
    can_transition_attempt,
    can_transition_clip,
    can_transition_upload_task,
    is_claimable_upload_task,
    load_publish_attempt,
    load_publish_upload,
    normalize_attempt_outcome,
    schedule_upload_notification,
    transition_clip_published,
    transition_upload_task,
)

_logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.publishing.uploader import Uploader

# ── Status transition validation (delegates to centralized state_machine) ──

_VALID_TRANSITIONS: dict[str, set[str]] = {k: set(v) for k, v in UPLOAD_ATTEMPT_TRANSITIONS.items()}


def _validate_transition(current: str, target: str) -> bool:
    """验证状态转换是否合法（委托给 app.publishing.state_machine）。"""
    return can_transition_attempt(current, target)


def _generate_attempt_token() -> str:
    """生成追踪令牌 (仅用于追踪, 不承担业务排他)。"""
    return uuid.uuid4().hex[:16]


def _atomic_claim_upload_task(
    db: Session, upload_task_id: int, worker_id: str, *, retry_generation: int | None = None, scheduled: bool = False
) -> int | None:
    """原子占用 UploadTask — 使用条件 SQL UPDATE。

    永久失败只能由明确的人工重试领取，且代次必须与用户操作时一致。

    :param db: SQLModel Session。
    :param upload_task_id: UploadTask ID。
    :param worker_id: Worker ID。
    :returns: 新的 publish_generation, 或 None (占用失败)。
    """
    from sqlalchemy import text

    result = db.exec(
        text(
            """UPDATE upload_tasks SET
               status = 'preparing',
               claimed_by = :worker_id,
               publish_generation = publish_generation + 1
               WHERE id = :task_id
               AND ((:scheduled=1 AND status='scheduled' AND scheduled_at IS NOT NULL)
                    OR (:scheduled=0 AND scheduled_at IS NULL AND (status IN ('queued', 'failed', 'failed_retryable')
                    OR (status = 'failed_permanent' AND publish_generation = :retry_generation
                        AND coalesce(remote_id, '') = ''))))
               AND NOT EXISTS (
                   SELECT 1 FROM final_clips c WHERE c.id = upload_tasks.clip_id
                   AND (c.status='rejected' OR (c.status='published' AND :scheduled=0))
               )
               AND (claimed_by IS NULL OR claimed_by = '')
               AND NOT EXISTS (
                   SELECT 1 FROM upload_tasks other
                   WHERE other.clip_id = upload_tasks.clip_id AND other.id != upload_tasks.id
                   AND other.uploader != 'manual'
                   AND (other.status IN ('preparing', 'uploading','reconciliation_required','remote_result_unknown')
                      OR (:scheduled=0 AND other.status='scheduled')
                      OR (other.status='success' AND (:scheduled=0 OR other.scheduled_at IS NULL)))
               )
               RETURNING publish_generation"""
        ),
        params={
            "worker_id": worker_id,
            "task_id": upload_task_id,
            "retry_generation": retry_generation,
            "scheduled": int(scheduled),
        },
    )
    row = result.fetchone()
    if row is None:
        return None
    db.flush()
    return int(row[0]) if row[0] is not None else None


def _receipt_matches_task(db: Session, task: SegmentTask, clip_id: int) -> bool:
    clip = db.get(FinalClip, clip_id)
    candidate = db.get(HighlightCandidate, task.candidate_id) if task.candidate_id is not None else None
    event = db.get(HighlightEvent, task.event_id) if task.event_id is not None else None
    return (
        clip is not None
        and candidate is not None
        and event is not None
        and task.clip_id == clip.id
        and clip.candidate_id == candidate.id
        and candidate.session_id == task.session_id
        and event.candidate_id == candidate.id
        and event.session_id == task.session_id
    )


def _completed_upload(
    db: Session,
    clip_id: int,
    *,
    task_lease: TaskLease | None = None,
    job_attempt: JobAttempt | None = None,
) -> dict[str, object] | None:
    """恢复实际成功回执，仅核对归属及租约，不重新要求发送资格。"""
    receipt = db.exec(
        select(UploadTask, UploadAttempt)
        .select_from(UploadAttempt)
        .join(UploadTask, UploadTask.id == UploadAttempt.upload_task_id)
        .where(
            UploadAttempt.clip_id == clip_id,
            UploadTask.clip_id == clip_id,
            UploadAttempt.status == UploadStatus.SUCCESS,
            UploadAttempt.remote_id != None,  # noqa: E711
            UploadAttempt.remote_id != "",
        )
    ).first()
    if receipt is None:
        return None
    upload_task, success = receipt
    if task_lease is not None:
        if not still_owns_lease(db, task_lease):
            return {"error": "lease lost before receipt recovery", "permanent": False}
        task = db.get(SegmentTask, task_lease.task_id)
        assert task is not None
        if not _receipt_matches_task(db, task, clip_id):
            return {"error": "成功回执与发布任务来源不一致", "permanent": True}
    if job_attempt is not None:
        from app.publishing.job_recovery import bind_upload_job

        bind_upload_job(db, job_attempt, upload_task, success)
    return {
        "attempt_id": success.id,
        "attempt_token": success.attempt_token,
        "publish_generation": success.publish_generation,
        "clip_id": clip_id,
        "ready": True,
        "already_success": True,
        "remote_id": success.remote_id,
    }


@media_reference_scope()
def prepare_upload_attempt(
    upload_task_id: int,
    worker_id: str,
    lease_token: str | None = None,
    *,
    task_lease: TaskLease | None = None,
    job_attempt: JobAttempt | None = None,
    retry_generation: int | None = None,
    scheduled: bool = False,
) -> dict[str, Any]:
    """为 Web、CLI 和 Worker 原子领取同一上传任务并持久化请求前记录。"""
    from app.publishing.uploader import precheck_clip

    with get_session() as db:
        if job_attempt is not None:
            begin_publish_write_transaction(db)
        clip_snapshot, snapshot = load_publish_upload(db, upload_task_id)
        if snapshot is not None and not scheduled:
            if snapshot.scheduled_at is not None:
                return {"error": "请通过排班执行预约投稿", "permanent": True}
            completed = _completed_upload(db, snapshot.clip_id, task_lease=task_lease, job_attempt=job_attempt)
            if completed is not None:
                return completed
    precheck = precheck_clip(clip_snapshot.id) if clip_snapshot is not None else None
    file_proof = UploadFile.inspect(clip_snapshot.file_path) if precheck is not None and precheck.ok else None
    prepared_fingerprint = file_proof.fingerprint(clip_snapshot) if file_proof is not None else None
    validation = media_validation_scope(task_id=task_lease.task_id) if task_lease else nullcontext()
    with validation, get_session() as db:
        begin_publish_write_transaction(db)
        clip, upload_task = load_publish_upload(db, upload_task_id)
        if upload_task is None:
            return {"error": "上传任务不存在", "permanent": True}
        clip_id = upload_task.clip_id
        if clip is not None and active_flash(db, clip.candidate_id, own_attempt=job_attempt):
            return {"error": "成片仍有闪切投稿作业，请等待作业结束", "permanent": False}
        if scheduled and (
            upload_task.status != "scheduled"
            or upload_task.remote_id
            or upload_task.claimed_by
            or snapshot is None
            or upload_task.scheduled_at != snapshot.scheduled_at
            or upload_task.updated_at != snapshot.updated_at
        ):
            return {"error": "预约已取消或已领取", "permanent": True}
        if scheduled and upload_task.scheduled_at:
            from app.publishing import scheduler

            if scheduler.waiting_for_retry(upload_task.precheck_json, upload_task.scheduled_at, scheduler.utcnow()):
                return {"error": "预约仍在等待重新检查", "permanent": False}
        completed = (
            None if scheduled else _completed_upload(db, clip_id, task_lease=task_lease, job_attempt=job_attempt)
        )
        if completed is not None:
            return completed
        if task_lease is not None:
            error = _publish_source_error(db, task_lease, clip_id)
            if error:
                return {"error": error, "permanent": True}
        blocked = db.exec(
            select(UploadAttempt.id).where(
                UploadAttempt.clip_id == clip_id,
                UploadAttempt.status.in_(sorted(BLOCKING_ATTEMPT_STATUSES)),
                ((UploadAttempt.status != UploadStatus.SUCCESS) | (UploadAttempt.upload_task_id == upload_task_id))
                if scheduled
                else True,
            )
        ).first()
        if blocked is not None:
            return {"error": "上传执行中或需要核对平台结果，不能重复发起", "permanent": False}
        retry_permanent = (
            upload_task.status == "failed_permanent"
            and upload_task.publish_generation == retry_generation
            and not upload_task.remote_id
        )
        recheck_skipped = (
            task_lease is not None
            and upload_task.status == UploadStatus.SKIPPED
            and not upload_task.claimed_by
            and not upload_task.remote_id
        )
        if (
            not scheduled
            and not recheck_skipped
            and not is_claimable_upload_task(upload_task, retry_generation=retry_generation)
        ):
            return {"error": f"上传任务不能领取: {upload_task.status}", "permanent": True}
        if clip is None:
            upload_task.status = "failed_permanent"
            upload_task.last_error = "切片不存在"
            db.add(upload_task)
            return {"error": "切片不存在", "permanent": True}
        if clip.status == ClipStatus.REJECTED or (not scheduled and clip.status == ClipStatus.PUBLISHED):
            return {"error": "成片已被拒绝或发布", "permanent": True}
        if precheck is not None:
            report = {"ok": precheck.ok, "reasons": precheck.reasons}
            if scheduled and precheck.retry_at is not None:
                report["retry_at"] = precheck.retry_at.isoformat()
                report["quota_limit"] = precheck.quota_limit
            upload_task.precheck_json = json.dumps(report, ensure_ascii=False)
        if precheck is None or not precheck.ok:
            reason = ";".join(precheck.reasons) if precheck is not None else "切片不存在"
            if scheduled:
                if precheck is not None and precheck.retry_at is not None:
                    upload_task.last_error = reason
                    return {"error": reason, "permanent": False, "retry_at": precheck.retry_at}
                return {"error": f"预约未通过上传预检，{reason}", "permanent": True}
            if not retry_permanent:
                upload_task.status = UploadStatus.SKIPPED
            upload_task.last_error = reason
            db.add(upload_task)
            if task_lease is not None and precheck is not None and precheck.retry_at is not None:
                return {"error": upload_task.last_error, "permanent": False, "retry_at": precheck.retry_at}
            return {"error": upload_task.last_error, "permanent": True}
        assert file_proof is not None
        fingerprint = file_proof.fingerprint(clip)
        if fingerprint != prepared_fingerprint:
            return {"error": "上传预检期间成片内容或文案发生改变", "permanent": True}
        if scheduled:
            from app.publishing.scheduler import check_schedule

            check_schedule(db, upload_task, clip, fingerprint)
        if recheck_skipped:
            transition_upload_task(upload_task, UploadStatus.QUEUED)
            db.flush()
        generation = _atomic_claim_upload_task(
            db, upload_task_id, worker_id, retry_generation=retry_generation, scheduled=scheduled
        )
        if generation is None:
            return {"error": "同一成片的上传已被占用", "permanent": False}
        attempt = UploadAttempt(
            upload_task_id=upload_task_id,
            publish_generation=generation,
            attempt_token=_generate_attempt_token(),
            platform="bilibili" if upload_task.uploader == "biliup" else upload_task.uploader,
            clip_id=clip_id,
            status="prepared",
            started_at=datetime.now(UTC),
            request_fingerprint=fingerprint,
            created_by_worker=worker_id,
            lease_token=task_lease.lease_token if task_lease else lease_token,
        )
        db.add(attempt)
        db.flush()
        bind_execution(db, attempt, upload_task.uploader, task_lease=task_lease, job_attempt=job_attempt)
        if job_attempt is not None:
            from app.publishing.job_recovery import bind_upload_job

            bind_upload_job(db, job_attempt, upload_task, attempt)
        return {
            "attempt_id": attempt.id,
            "attempt_token": attempt.attempt_token,
            "publish_generation": generation,
            "clip_id": clip_id,
            "ready": True,
        }


def _publish_source_error(db: Session, lease: TaskLease, clip_id: int) -> str | None:
    """防止过期租约、人工拒绝或错误成片关联触发上传。"""
    if not still_owns_lease(db, lease):
        return "lease lost before prepare"
    task = db.get(SegmentTask, lease.task_id)
    assert task is not None
    try:
        candidate = approved_task_candidate(db, task)
    except ValueError as exc:
        return str(exc)
    clip = db.get(FinalClip, clip_id)
    if clip is None or task.clip_id != clip.id or clip.candidate_id != candidate.id:
        return "成片与发布任务来源不一致"
    if clip.status == ClipStatus.REJECTED:
        return "成片已被拒绝"
    from app.pipeline.approval import automatic_publish_error

    return automatic_publish_error(db, task)


def prepare_publish_attempt(lease: TaskLease) -> dict[str, Any]:
    """验证流水线租约和审核状态，再进入共用上传准备流程。"""
    from app.publishing.uploader import enqueue_upload, get_uploader

    with get_session() as db:
        task = db.get(SegmentTask, lease.task_id)
        if task is not None and task.clip_id is not None:
            completed = _completed_upload(db, task.clip_id, task_lease=lease)
            if completed is not None:
                return completed
    with media_validation_scope(task_id=lease.task_id), get_session() as db:
        begin_publish_write_transaction(db)
        clip_id = db.exec(select(SegmentTask.clip_id).where(SegmentTask.id == lease.task_id)).first()
        if clip_id is None:
            if not still_owns_lease(db, lease):
                return {"error": "lease lost before prepare", "permanent": False}
            return {"error": "任务不存在或缺少 clip_id", "permanent": True}
        clip = db.get(FinalClip, clip_id)
        completed = _completed_upload(db, clip_id, task_lease=lease)
        if completed is not None:
            return completed
        upload_task = db.exec(
            select(UploadTask)
            .where(UploadTask.clip_id == clip_id, UploadTask.uploader == get_uploader().name)
            .order_by(UploadTask.id)
        ).first()
        if not still_owns_lease(db, lease):
            return {"error": "lease lost before prepare", "permanent": False}
        if clip is None:
            return {"error": "成片与发布任务来源不一致", "permanent": True}
        error = _publish_source_error(db, lease, clip_id)
        if error:
            return {"error": error, "permanent": True}
    if upload_task is None:
        upload_task = enqueue_upload(clip_id)
    if upload_task.id is None:
        return {"error": "上传任务缺少 ID", "permanent": True}
    return prepare_upload_attempt(upload_task.id, lease.worker_id, lease.lease_token, task_lease=lease)


@media_reference_scope()
def execute_remote_upload(
    attempt_token: str,
    *,
    task_lease: TaskLease | None = None,
    job_attempt: JobAttempt | None = None,
    scheduled_uploader: Uploader | None = None,
) -> dict[str, Any]:
    """原子标记一次请求已发出，只调用上传器一次，保留不确定结果。"""
    from app.core.sanitize import safe_exception_summary
    from app.publishing.uploader import classify_upload_error, get_uploader

    uploader = scheduled_uploader or get_uploader()
    file_proof: UploadFile | None = None
    preflight_error: str | None = None
    with get_session() as db:
        snapshot = db.exec(select(UploadAttempt).where(UploadAttempt.attempt_token == attempt_token)).first()
        clip_snapshot = db.get(FinalClip, snapshot.clip_id) if snapshot and snapshot.status == "prepared" else None
    if clip_snapshot is not None:
        try:
            file_proof = UploadFile.inspect(clip_snapshot.file_path)
        except (OSError, ValueError) as exc:
            preflight_error = safe_exception_summary(exc)
    validation = media_validation_scope(task_id=task_lease.task_id) if task_lease else nullcontext()
    with validation, get_session() as db:
        begin_publish_write_transaction(db)
        clip, upload_task, attempt = load_publish_attempt(db, attempt_token)
        if attempt is None:
            return {"error": "attempt not found", "permanent": True}
        base = {
            "attempt_token": attempt_token,
            "publish_generation": attempt.publish_generation,
            "upload_task_id": attempt.upload_task_id,
            "clip_id": attempt.clip_id,
            "platform": attempt.platform,
        }
        if attempt.status == "success":
            return {**base, "outcome": "success", "remote_id": attempt.remote_id, "already_completed": True}
        if attempt.status != "prepared":
            return {**base, "error": f"attempt cannot execute: {attempt.status}", "permanent": False}
        error = preflight_error
        try:
            binding = read_execution(db, attempt)
            if upload_task is None or not binding.matches(attempt, upload_task):
                error = "上传占用身份或发布代次已改变"
            elif (
                (scheduled_uploader is None and not current_bool(db, "biliup_enabled"))
                or (scheduled_uploader is not None) != (upload_task.scheduled_at is not None)
                or uploader.name != binding.uploader
                or uploader.name == "manual"
            ):
                error = "自动上传设置已改变，当前尝试不能发送"
            elif (
                clip is None
                or clip.status == ClipStatus.REJECTED
                or (scheduled_uploader is None and clip.status == ClipStatus.PUBLISHED)
            ):
                error = "成片不存在、已被拒绝或已发布"
            elif file_proof is None or file_proof.fingerprint(clip) != attempt.request_fingerprint:
                error = "上传内容或文案与准备时的请求指纹不一致"
            else:
                if scheduled_uploader is not None:
                    from app.publishing.scheduler import check_schedule

                    check_schedule(db, upload_task, clip, attempt.request_fingerprint)
                error = error or binding.source_error(
                    db, task_lease=task_lease, job_attempt=job_attempt, request_fingerprint=attempt.request_fingerprint
                )
        except (OSError, ValueError) as exc:
            error = safe_exception_summary(exc)
        if error is not None:
            attempt.status = "failed_permanent"
            attempt.finished_at = datetime.now(UTC)
            attempt.error_type, attempt.error_message = "pre_send_validation", error
            db.add(attempt)
            if (
                upload_task is not None
                and upload_task.publish_generation == attempt.publish_generation
                and upload_task.claimed_by == attempt.created_by_worker
            ):
                upload_task.status, upload_task.last_error, upload_task.claimed_by = "failed_permanent", error, None
                db.add(upload_task)
            return {**base, "outcome": "failed_permanent", "error_message": error, "request_may_have_been_sent": False}
        assert clip is not None and upload_task is not None
        attempt.status, attempt.started_at = "in_progress", datetime.now(UTC)
        db.add(attempt)
        payload = {"id": clip.id, "file_path": clip.file_path, "title": clip.title, "description": clip.description}
        upload_task.status = UploadStatus.UPLOADING
        upload_task.attempts += 1
        upload_task.updated_at = datetime.now(UTC)
        db.add(upload_task)
    from app.publishing.heartbeat import UploadHeartbeat, UploadOwnershipLost
    from app.publishing.journal import write_remote_success

    heartbeat = UploadHeartbeat(binding)
    try:
        heartbeat.__enter__()
    except UploadOwnershipLost as exc:
        return {**base, "outcome": "failed_permanent", "error_message": str(exc), "request_may_have_been_sent": False}
    try:
        try:
            started = time.monotonic()
            result = uploader.upload(payload)
            if scheduled_uploader is not None:
                from app.publishing.uploader import UploadResult

                if (
                    not isinstance(result, UploadResult)
                    or result.success != (result.outcome == "success")
                    or result.outcome
                    not in {"success", "failed_permanent", "failed_retryable", "remote_result_unknown"}
                    or (result.success and (not isinstance(result.remote_id, str) or not result.remote_id.strip()))
                    or (result.remote_id is not None and not isinstance(result.remote_id, str))
                ):
                    return {
                        **base,
                        "outcome": "remote_result_unknown",
                        "error_message": "平台回执无效，需要人工核对",
                        "request_may_have_been_sent": True,
                    }
                if result.outcome in {"failed_permanent", "failed_retryable"} and (
                    result.request_may_have_been_sent or result.remote_id
                ):
                    return {
                        **base,
                        "outcome": "remote_result_unknown",
                        "remote_id": (result.remote_id or "").strip() or None,
                        "error_message": "平台报告失败但可能已收稿，需要人工核对",
                        "request_may_have_been_sent": True,
                    }
        except Exception as exc:  # noqa: BLE001 - 第三方上传器边界必须保留未知结果，不能重发
            if scheduled_uploader is not None:
                # 插件可能在收稿后查单失败，异常文本无法证明最初的请求尚未发出。
                return {
                    **base,
                    "outcome": "remote_result_unknown",
                    "error_type": "request_may_have_been_sent",
                    "error_message": safe_exception_summary(exc),
                    "request_may_have_been_sent": True,
                }
            classified = classify_upload_error(exc)
            return {
                **base,
                "outcome": classified.outcome,
                "error_type": classified.error_type,
                "error_message": classified.error_message,
                "request_may_have_been_sent": classified.request_may_have_been_sent,
            }
        remote_id = (result.remote_id or "").strip() or None
        if result.success:
            record_upload_time((time.monotonic() - started) * 1000)
            receipt = {**base, "remote_id": remote_id or ""}
            if not write_remote_success(**receipt):
                # 独立日志不可写时仍尝试保存同一成功事实，不重新调用上传器。
                commit_publish_result(
                    attempt_token,
                    base["publish_generation"],
                    {
                        **receipt,
                        "outcome": "success",
                    },
                )
    finally:
        heartbeat.__exit__()
    return {
        **base,
        "outcome": result.outcome,
        "remote_id": remote_id,
        "error_message": None if result.success else result.message,
        "request_may_have_been_sent": result.request_may_have_been_sent,
    }


def commit_publish_result(attempt_token: str, publish_generation: int, compute_result: dict[str, Any]) -> None:
    """按尝试令牌及代数持久化远程结果，数据库提交失败时记录成功日志。"""
    outcome = compute_result.get("outcome")
    if outcome is None or compute_result.get("publish_generation", publish_generation) != publish_generation:
        return
    with get_session() as db:
        begin_publish_write_transaction(db)
        clip, upload_task, attempt = load_publish_attempt(db, attempt_token, publish_generation)
        if attempt is None:
            return
        if (
            compute_result.get("clip_id", attempt.clip_id) != attempt.clip_id
            or compute_result.get("upload_task_id", attempt.upload_task_id) != attempt.upload_task_id
            or compute_result.get("attempt_token", attempt_token) != attempt_token
        ):
            _logger.error("投稿结果与登记的尝试不匹配，保留原状态 attempt_id=%s", attempt.id)
            return
        already_success = attempt.status == "success"
        if already_success:
            if outcome == "success" and (
                compute_result.get("remote_id") != attempt.remote_id
                or bool(
                    attempt.remote_url
                    and compute_result.get("remote_url")
                    and attempt.remote_url != compute_result["remote_url"]
                )
            ):
                _logger.error("publish_receipt_conflict: attempt=%s gen=%s", attempt_token, publish_generation)
                return
            outcome = "success"
            target = UploadStatus.SUCCESS
        else:
            if not _validate_transition(attempt.status, outcome):
                return
            outcome, target = normalize_attempt_outcome(
                outcome,
                request_may_have_been_sent=bool(compute_result.get("request_may_have_been_sent", False)),
            )
        now = datetime.now(UTC)
        attempt.status = target
        attempt.finished_at = attempt.finished_at if already_success else now
        if not already_success or compute_result.get("outcome") == "success":
            attempt.remote_id = attempt.remote_id or compute_result.get("remote_id")
            attempt.remote_url = attempt.remote_url or compute_result.get("remote_url")
        if not already_success:
            attempt.error_type = compute_result.get("error_type")
            error = compute_result.get("error_message")
            attempt.error_message = sanitize_diagnostic(str(error)) if error is not None else None
        if outcome == "success" and clip is not None and can_transition_clip(clip.status, ClipStatus.PUBLISHED):
            transition_clip_published(clip)
            db.add(clip)
        if (
            upload_task is not None
            and upload_task.publish_generation == publish_generation
            and can_transition_upload_task(upload_task.status, target)
        ):
            if not already_success and target == UploadStatus.SUCCESS:
                schedule_upload_notification(db, clip, upload_task, attempt.remote_id)
            transition_upload_task(
                upload_task,
                target,
                remote_id=attempt.remote_id,
                last_error=attempt.error_message,
                clear_claim=True,
                updated_at=attempt.finished_at or now,
            )
            if (
                target == "failed_retryable"
                and compute_result.get("request_may_have_been_sent") is False
                and not attempt.remote_id
                and not attempt.remote_url
                and (attempt.created_by_worker or "").startswith("scheduled-")
            ):
                from app.publishing.scheduler import defer_unsent_upload

                defer_unsent_upload(upload_task)
            db.add(upload_task)
        db.add(attempt)
        journal_data = {
            "attempt_token": attempt_token,
            "publish_generation": publish_generation,
            "upload_task_id": attempt.upload_task_id,
            "clip_id": attempt.clip_id,
            "platform": attempt.platform,
            "remote_id": attempt.remote_id or "",
            "remote_url": attempt.remote_url,
        }
        try:
            db.commit()
        except SQLAlchemyError:
            db.rollback()
            if outcome != "success":
                raise
            from app.publishing.journal import write_remote_success

            if not write_remote_success(**journal_data):
                _logger.critical("publish_result_not_saved: attempt=%s 必须人工核对平台结果", attempt_token)
                raise
            _logger.exception("publish_db_commit_failed: attempt=%s 已保留成功日志", attempt_token)
        else:
            if outcome == "success" and compute_result.get("outcome") == "success":
                from app.publishing.journal import mark_replayed

                mark_replayed(
                    attempt_token,
                    publish_generation,
                    remote_id=compute_result.get("remote_id"),
                    remote_url=compute_result.get("remote_url"),
                )


def commit_publish_and_advance(
    lease: TaskLease,
    attempt_token: str,
    publish_generation: int,
    compute_result: dict[str, Any],
) -> None:
    """仅根据已持久化的尝试结果推进仍由本租约拥有的任务。"""
    with get_session() as db:
        begin_publish_write_transaction(db)
        clip, _upload_task, attempt = load_publish_attempt(db, attempt_token, publish_generation)
        if clip is None or attempt is None:
            return
        if not still_owns_lease(db, lease):
            return
        task = db.get(SegmentTask, lease.task_id)
        if task is None or not _receipt_matches_task(db, task, attempt.clip_id):
            return
        if attempt.status == "success":
            mark_completed(task, 0)
            enqueue_next(task, TaskStatus.COMPLETED)
        elif attempt.status == "reconciliation_required":
            enqueue_next(task, TaskStatus.AWAITING_PUBLISH_CONFIRMATION)
            task.last_error = "平台结果未知，必须核对后确认，禁止自动重投"
        elif attempt.status in {"failed_permanent", "failed_retryable"}:
            mark_failed(task, attempt.error_message or "publish failed", permanent=attempt.status == "failed_permanent")
        else:
            return
        task.claimed_by = None
        task.lease_token = None
        db.add(task)


def run_publish(lease: TaskLease) -> None:
    """发布阶段入口 — prepare → execute → commit。

    心跳由 scheduler 的 heartbeat thread 管理。
    """
    prepared = prepare_publish_attempt(lease)
    if "error" in prepared:
        retry_at = prepared.get("retry_at")
        with get_session() as db:
            begin_publish_write_transaction(db)
            task = db.get(SegmentTask, lease.task_id)
            if task is None or not still_owns_lease(db, lease):
                return
            if retry_at is not None:
                requeue_interrupted(task, TaskStatus.QUEUED_FOR_PUBLISH)
                task.next_retry_at = retry_at
                task.last_error = prepared["error"]
            else:
                mark_failed(task, prepared["error"], permanent=prepared.get("permanent", True))
            db.add(task)
        if retry_at is not None:
            _logger.info("投稿达到频率上限，等待重新预检 task=%s retry_at=%s", lease.task_id, retry_at)
            return
        _logger.warning("publish_prepare_failed: task=%s %s", lease.task_id, prepared["error"])
        return
    if prepared.get("already_success"):
        token = prepared.get("attempt_token", "")
        gen = prepared.get("publish_generation", 0)
        commit_publish_result(token, gen, {"outcome": "success", "remote_id": prepared.get("remote_id")})
        commit_publish_and_advance(lease, token, gen, {"outcome": "success"})
        return

    # execute
    token = prepared.get("attempt_token", "")
    gen = prepared.get("publish_generation", 0)
    result = execute_remote_upload(token, task_lease=lease)
    commit_publish_result(token, gen, result)
    commit_publish_and_advance(lease, token, gen, result)
