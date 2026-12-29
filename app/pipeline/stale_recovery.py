"""Stale 任务恢复 — 心跳超时回退 + 孤立片段发现 + Clip PENDING 恢复。"""

from __future__ import annotations

from datetime import UTC, timedelta

from loguru import logger
from sqlalchemy import union
from sqlmodel import Session, or_, select

from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.db.entities import (
    ClipVariant,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    RawSegment,
    RenderStatus,
    SegmentTask,
    TaskStatus,
    UploadAttempt,
    UploadStatus,
    UploadTask,
)
from app.db.entities import SegmentStatus as OldStatus
from app.db.session import get_session
from app.pipeline.lifecycle import now_utc
from app.pipeline.recovery_budget import consume_recovery, has_saved_asr
from app.pipeline.stage_result import (
    enqueue_next,
    make_stage_key,
    record_queue_entry,
    release_lease,
    requeue_interrupted,
)
from app.publishing.state_machine import (
    PUBLISH_TASK_STAGES as _PUBLISH_STAGES,
)
from app.publishing.state_machine import (
    begin_publish_write_transaction,
    can_transition_clip,
    can_transition_publish_segment,
    can_transition_upload_task,
    transition_clip_published,
    transition_upload_task,
)


def resume_stage(failed_stage: str | None) -> str:
    """根据失败阶段返回应回退到的排队阶段。

    :param failed_stage: 失败时的活跃阶段。
    :returns: 正确的排队阶段。
    """
    if failed_stage is None:
        return TaskStatus.QUEUED_FOR_TRANS
    mapping = {
        TaskStatus.QUEUED_FOR_ANALYSIS: TaskStatus.QUEUED_FOR_ANALYSIS,
        TaskStatus.QUEUED_FOR_RENDER: TaskStatus.QUEUED_FOR_RENDER,
        TaskStatus.QUEUED_FOR_PUBLISH: TaskStatus.QUEUED_FOR_PUBLISH,
        TaskStatus.APPROVED_WAITING_RENDER: TaskStatus.QUEUED_FOR_RENDER,
        TaskStatus.AWAITING_PUBLISH_CONFIRMATION: TaskStatus.AWAITING_PUBLISH_CONFIRMATION,
        TaskStatus.REVIEWED_WAITING_ACTION: TaskStatus.REVIEWED_WAITING_ACTION,
        TaskStatus.AWAITING_REVIEW: TaskStatus.AWAITING_REVIEW,
        TaskStatus.APPROVED: TaskStatus.QUEUED_FOR_RENDER,
        TaskStatus.TRANSCRIBING: TaskStatus.QUEUED_FOR_TRANS,
        TaskStatus.ANALYZING: TaskStatus.QUEUED_FOR_ANALYSIS,
        TaskStatus.RENDERING: TaskStatus.QUEUED_FOR_RENDER,
        TaskStatus.PUBLISHING: TaskStatus.QUEUED_FOR_PUBLISH,
        TaskStatus.TRANSCRIBED: TaskStatus.QUEUED_FOR_ANALYSIS,
        TaskStatus.CANDIDATE_CREATED: TaskStatus.CANDIDATE_CREATED,
        TaskStatus.RENDERED: TaskStatus.RENDERED,
    }
    return mapping.get(failed_stage, TaskStatus.QUEUED_FOR_TRANS)


def recover_stale() -> None:
    """心跳超时的活跃任务回退到排队状态。

    发布任务特殊处理:
    - 已有 UploadAttempt 且状态为 in_progress/reconciliation_required → 不重新排队
    - 仅 PREPARED 或无限 attempt → 允许重新排队
    """
    stale_threshold = now_utc() - timedelta(seconds=settings.stale_timeout_s)

    with get_session() as db:
        # 在读取心跳前锁定 SQLite 写事务，避免读取后心跳刷新或租约转移仍被回收。
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        active = db.exec(
            select(SegmentTask).where(
                SegmentTask.stage.in_(
                    [
                        TaskStatus.TRANSCRIBING,
                        TaskStatus.ANALYZING,
                        TaskStatus.RENDERING,
                        TaskStatus.PUBLISHING,
                        TaskStatus.CANCELLING,
                    ]
                ),
            )
        ).all()
        # 比较实际 UTC 时刻，不依赖 SQLite TEXT 的分隔符或时区表示。
        stale = [
            task
            for task in active
            if (last_seen := task.heartbeat_at or task.claimed_at or task.started_at or task.created_at) is not None
            and (last_seen.replace(tzinfo=UTC) if last_seen.tzinfo is None else last_seen.astimezone(UTC))
            < stale_threshold
        ]

        published_skipped = 0
        cleanup_pending = 0
        for task in stale:
            if task.stage == TaskStatus.CANCELLING:
                from app.analysis.transcription.process_pool import get_process_pool
                from app.pipeline.lifecycle import _WORKER_ID, execution_active

                if (
                    task.claimed_by == _WORKER_ID
                    and task.lease_token
                    and (
                        execution_active(task.id, task.lease_token)
                        or get_process_pool().has_active_task(task.id, task.lease_token)
                    )
                ):
                    cleanup_pending += 1
                    continue
                enqueue_next(task, TaskStatus.CANCELLED)
                db.add(task)
                logger.info("stale_cancellation_settled task={} session={}", task.id, task.session_id)
                continue
            # 发布任务特殊处理: 检查 UploadAttempt
            if task.stage == TaskStatus.PUBLISHING and task.clip_id is not None:
                last_attempt = db.exec(
                    select(UploadAttempt.attempt_token, UploadAttempt.status)
                    .where(
                        UploadAttempt.clip_id == task.clip_id,
                    )
                    .order_by(UploadAttempt.id.desc())
                ).first()

                if last_attempt is not None and last_attempt.status in (
                    "in_progress",
                    UploadStatus.RECONCILIATION_REQUIRED,
                ):
                    logger.warning(
                        "stale_publish_skipped: task={} clip={} attempt={} status={}",
                        task.id,
                        task.clip_id,
                        last_attempt.attempt_token,
                        last_attempt.status,
                    )
                    # 不重新排队 — 等待人工处理
                    published_skipped += 1
                    continue

                # RECONCILIATION_REQUIRED 的 attempt 不重排队
                if last_attempt is not None and last_attempt.status == UploadStatus.RECONCILIATION_REQUIRED:
                    published_skipped += 1
                    continue

            from app.analysis.transcription.process_pool import get_process_pool
            from app.pipeline.lifecycle import _WORKER_ID, execution_active

            if (
                task.claimed_by == _WORKER_ID
                and task.lease_token
                and (
                    execution_active(task.id, task.lease_token)
                    or get_process_pool().has_active_task(task.id, task.lease_token)
                )
            ):
                cleanup_pending += 1
                continue
            if consume_recovery(db, task, "活动执行心跳超时，恢复前未发现仍存活的所属执行"):
                from app.pipeline.scheduler import _continue_without_asr
                from app.pipeline.stage_result import mark_failed

                reason = f"连续崩溃恢复预算耗尽（{task.max_retries} 次）"
                if task.stage == TaskStatus.TRANSCRIBING and not has_saved_asr(db, task):
                    _continue_without_asr(task, reason)
                else:
                    mark_failed(task, reason, permanent=True)
                db.add(task)
                logger.error("recovery_budget_exhausted task={} session={}", task.id, task.session_id)
                continue
            res = resume_stage(task.stage)
            task.stage = res
            record_queue_entry(task)
            task.stage_key = make_stage_key(task.segment_id, res)
            task.claimed_by = None
            task.claimed_at = None
            task.heartbeat_at = None
            task.lease_token = None
            task.next_retry_at = None
            db.add(task)

        # 修复历史失败路径留下的租约；只清理已结算的终态，不接管活动任务。
        terminal = db.exec(
            select(SegmentTask).where(
                SegmentTask.stage.in_(
                    [TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.COMPLETED, TaskStatus.TRANSIENT_FAILED]
                ),
                or_(
                    SegmentTask.claimed_by.is_not(None),
                    SegmentTask.claimed_at.is_not(None),
                    SegmentTask.heartbeat_at.is_not(None),
                    SegmentTask.lease_token.is_not(None),
                ),
            )
        ).all()
        for task in terminal:
            if any((task.claimed_by, task.claimed_at, task.heartbeat_at, task.lease_token)):
                logger.warning(
                    "terminal_lease_released task={} session={} stage={}", task.id, task.session_id, task.stage
                )
                release_lease(task)
                db.add(task)
        if stale:
            skipped_msg = f" (跳过 {published_skipped} 个发布任务)" if published_skipped else ""
            logger.warning(
                "recover_stale: 回退或结算 {} 个心跳超时任务。{} 等待取消资源收尾={}",
                len(stale) - published_skipped - cleanup_pending,
                skipped_msg,
                cleanup_pending,
            )
        db.commit()


@media_reference_scope()
def recover_orphans() -> None:
    """恢复孤立任务: stale 恢复 + 孤立片段任务创建。"""
    recover_stale()
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        restore_recorded_tasks(db)


def restore_recorded_tasks(db: Session, *, session_id: int | None = None) -> int:
    """在调用者的写事务中补建遗漏任务，保留所有既有任务及历史阶段。"""
    from app.pipeline.stage_result import make_pipeline_key
    from app.recording.intents import allow_task_recovery

    assigned = select(SegmentTask.segment_id).where(SegmentTask.segment_id == RawSegment.id).exists()
    missing = select(RawSegment.id, RawSegment.session_id).where(RawSegment.status == OldStatus.RECORDED, ~assigned)
    if session_id is not None:
        missing = missing.where(RawSegment.session_id == session_id)
    segments = db.exec(missing.order_by(RawSegment.session_id, RawSegment.seq)).all()
    disabled = {sid for sid in {sid for _, sid in segments} if not allow_task_recovery(db, sid)}
    created = 0
    for identity, sid in segments:
        if sid in disabled:
            continue
        db.add(
            SegmentTask(
                segment_id=identity,
                session_id=sid,
                stage=TaskStatus.RECORDED,
                pipeline_key=make_pipeline_key(identity),
                stage_key=make_stage_key(identity, TaskStatus.RECORDED),
            )
        )
        created += 1
    if created:
        db.flush()
        logger.info("补建录制分段处理任务 session={} count={}", session_id, created)
    return created


def release_stopped_computations(worker_id: str) -> int:
    """撤销关闭宽限后转写、分析和渲染的写入权，保留尚待核实的投稿。"""
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        tasks = db.exec(
            select(SegmentTask).where(
                SegmentTask.claimed_by == worker_id,
                SegmentTask.stage.in_([TaskStatus.TRANSCRIBING, TaskStatus.ANALYZING, TaskStatus.RENDERING]),
            )
        ).all()
        for task in tasks:
            logger.warning(
                "shutdown_lease_revoked task={} segment={} session={} stage={} worker={} lease={} started_at={}",
                task.id,
                task.segment_id,
                task.session_id,
                task.stage,
                worker_id,
                task.lease_token,
                task.started_at,
            )
            requeue_interrupted(task, resume_stage(task.stage))
            db.add(task)
        return len(tasks)


@media_reference_scope()
def recover_pending_clips() -> int:
    """预检中断产物；有效产物留待新任务租约提交，不仅凭文件存在标记完成。"""
    from app.pipeline.render_checkpoint import read_checkpoint

    recovered = 0
    with get_session() as db:
        pending_variants = db.exec(select(ClipVariant).where(ClipVariant.render_status == RenderStatus.QUEUED)).all()
    for snapshot in pending_variants:
        with get_session() as db:
            if (
                db.exec(
                    select(SegmentTask.id).where(
                        SegmentTask.event_id == snapshot.event_id,
                        SegmentTask.stage.in_([TaskStatus.RENDERING, TaskStatus.CANCELLING]),
                    )
                ).first()
                is not None
            ):
                continue
            record = read_checkpoint(db, snapshot)
        valid = False
        if record is not None:
            try:
                record.verify()
                valid = True
            except (OSError, ValueError) as exc:
                from app.core.sanitize import safe_exception_summary

                logger.warning("render_recovery_invalid variant={} detail={}", snapshot.id, safe_exception_summary(exc))
        with get_session() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            variant = db.get(ClipVariant, snapshot.id)
            if (
                variant is None
                or variant.generation != snapshot.generation
                or variant.file_path != snapshot.file_path
                or variant.render_status != RenderStatus.QUEUED
            ):
                continue
            if (
                db.exec(
                    select(SegmentTask.id).where(
                        SegmentTask.event_id == snapshot.event_id,
                        SegmentTask.stage.in_([TaskStatus.RENDERING, TaskStatus.CANCELLING]),
                    )
                ).first()
                is not None
            ):
                continue
            if not valid:
                variant.render_status = RenderStatus.FAILED
                db.add(variant)
            recovered += 1
            logger.info("render_recovery_checked variant={} reusable={}", variant.id, valid)
    return recovered


def _active_publications(db: Session) -> set[int]:
    """写锁内核对本进程实际在执行的发布，避免心跳迟到时提前释放。"""
    from app.pipeline.lifecycle import _WORKER_ID, execution_active
    from app.publishing.execution import active_upload_workers

    rows = db.exec(
        select(SegmentTask.id, SegmentTask.lease_token, SegmentTask.clip_id).where(
            SegmentTask.stage == TaskStatus.PUBLISHING,
            SegmentTask.claimed_by == _WORKER_ID,
            SegmentTask.clip_id.is_not(None),
            SegmentTask.lease_token.is_not(None),
        )
    )
    active = {clip for task, token, clip in rows if token and execution_active(task, token)}
    workers = active_upload_workers()
    if workers:
        active.update(db.exec(select(UploadTask.clip_id).where(UploadTask.claimed_by.in_(workers))))
    return active


def recover_stale_upload_attempts() -> int:
    """恢复过期尝试：未发出的 PREPARED 可重试，IN_PROGRESS 需核对。

    当 Attempt 超过阈值仍处于 IN_PROGRESS, 不得直接重试。
    必须转为 RECONCILIATION_REQUIRED (不能证明平台未成功)。

    Returns: 恢复的 Attempt 数量。
    """
    from datetime import UTC, datetime

    from app.publishing.heartbeat import last_activity

    threshold = datetime.now(UTC) - timedelta(seconds=settings.upload_attempt_stale_s)

    with get_session() as db:
        begin_publish_write_transaction(db)
        stale_attempts = db.exec(
            select(UploadTask, UploadAttempt)
            .select_from(UploadAttempt)
            .outerjoin(UploadTask, UploadTask.id == UploadAttempt.upload_task_id)
            .where(
                UploadAttempt.status.in_(["prepared", "in_progress"]),
            )
        ).all()

        recovered = 0
        active = _active_publications(db) if stale_attempts else set()
        for upload_task, attempt in stale_attempts:
            if attempt.clip_id in active:
                continue
            if upload_task is not None and upload_task.clip_id != attempt.clip_id:
                logger.error("投稿尝试关联冲突，保留超时现场 attempt_id={} task_id={}", attempt.id, upload_task.id)
                continue
            activity = last_activity(db, attempt)
            if (
                activity is None
                or (activity.replace(tzinfo=UTC) if activity.tzinfo is None else activity.astimezone(UTC)) >= threshold
            ):
                continue
            attempt.status = (
                "failed_retryable" if attempt.status == "prepared" else UploadStatus.RECONCILIATION_REQUIRED
            )
            attempt.finished_at = datetime.now(UTC)
            attempt.error_type = "stale_timeout"
            attempt.error_message = f"Attempt stale after {settings.upload_attempt_stale_s}s"
            db.add(attempt)
            if upload_task is not None and upload_task.publish_generation == attempt.publish_generation:
                upload_task.status = attempt.status
                upload_task.claimed_by = None
                upload_task.last_error = attempt.error_message
                upload_task.updated_at = datetime.now(UTC)
                db.add(upload_task)
            recovered += 1
            logger.warning(
                "upload_attempt_stale_recovery: attempt={} clip={} → {}",
                attempt.attempt_token,
                attempt.clip_id,
                attempt.status,
            )

        if recovered:
            db.commit()
            logger.info("upload_attempt_recovery: recovered={}", recovered)

    return recovered


def publication_matches_task(db: Session, task: SegmentTask, clip: FinalClip) -> bool:
    """兼容历史缺失关联，拒绝用明确冲突的回执结算其他候选或场次。"""
    if task.clip_id != clip.id or task.candidate_id not in (None, clip.candidate_id):
        return False
    candidate = db.get(HighlightCandidate, clip.candidate_id)
    if candidate is not None and task.session_id not in (0, candidate.session_id):
        return False
    segment = db.get(RawSegment, task.segment_id)
    if task.event_id is not None:
        event = db.get(HighlightEvent, task.event_id)
        if event is None or event.candidate_id != clip.candidate_id or task.session_id not in (0, event.session_id):
            return False
        if segment is not None and segment.session_id != event.session_id:
            return False
        if event.segment_id is not None and event.segment_id != task.segment_id:
            # 合并高光允许更换代表分段，两个分段都必须能核实属于同一场。
            representative = db.get(RawSegment, event.segment_id)
            if segment is None or representative is None or representative.session_id != event.session_id:
                return False
        if candidate is not None and candidate.session_id != event.session_id:
            return False
    return segment is None or (
        task.session_id in (0, segment.session_id) and (candidate is None or segment.session_id == candidate.session_id)
    )


def complete_confirmed_publication(task: SegmentTask) -> bool:
    """只结算当前成片的发布阶段，保留其他阶段失败和已取消的任务。"""
    from app.pipeline.stage_result import mark_completed

    if not can_transition_publish_segment(
        task.stage,
        TaskStatus.COMPLETED,
        failed_stage=task.failed_stage,
        claimed_by=task.claimed_by,
        lease_token=task.lease_token,
    ):
        return False
    if task.stage in {TaskStatus.FAILED, TaskStatus.TRANSIENT_FAILED} and task.failed_stage is not None:
        # 已有成功证据，在同一事务内恢复发布阶段并完成，不再触发外部请求。
        task.stage = resume_stage(task.failed_stage)
        task.failed_stage = None
    mark_completed(task)
    enqueue_next(task, TaskStatus.COMPLETED)
    return True


@media_reference_scope()
def sync_segment_task_from_attempt() -> int:
    """使用最新尝试或已确认成功的证据，同步上传、成片及全部相关发布任务。"""
    from app.db.entities import ClipStatus
    from app.pipeline.stage_result import mark_failed

    synced = 0
    with get_session() as db:
        # 与手动确认和领取上传使用同一写入边界，防止读取旧状态后覆盖新结果。
        begin_publish_write_transaction(db)
        publishing = SegmentTask.stage.in_(_PUBLISH_STAGES)
        failed_publication = SegmentTask.stage.in_(
            [TaskStatus.FAILED, TaskStatus.TRANSIENT_FAILED]
        ) & SegmentTask.failed_stage.in_(_PUBLISH_STAGES)
        targets = union(
            select(SegmentTask.clip_id.label("clip_id")).where(
                or_(publishing, failed_publication), SegmentTask.clip_id.is_not(None)
            ),
            select(UploadTask.clip_id).where(
                or_(
                    UploadTask.status != UploadStatus.SUCCESS,
                    UploadTask.remote_id.is_(None)
                    & select(UploadAttempt.id)
                    .where(
                        UploadAttempt.upload_task_id == UploadTask.id,
                        UploadAttempt.publish_generation == UploadTask.publish_generation,
                        UploadAttempt.status == UploadStatus.SUCCESS,
                        UploadAttempt.remote_id.is_not(None),
                        UploadAttempt.remote_id != "",
                    )
                    .exists(),
                    UploadTask.claimed_by.is_not(None),
                )
            ),
            select(FinalClip.id).where(FinalClip.status != ClipStatus.PUBLISHED),
        ).subquery()
        # 必须先选最新一次，再筛选终态，避免历史失败覆盖正在进行的重试。
        latest = (
            select(UploadAttempt.id)
            .where(UploadAttempt.clip_id == targets.c.clip_id)
            .order_by(
                (UploadAttempt.status == UploadStatus.SUCCESS).desc(),
                UploadAttempt.created_at.desc(),
                UploadAttempt.id.desc(),
            )
            .limit(1)
            .correlate(targets)
            .scalar_subquery()
        )
        attempts = db.exec(
            select(FinalClip, UploadTask, UploadAttempt)
            .select_from(UploadAttempt)
            .outerjoin(FinalClip, FinalClip.id == UploadAttempt.clip_id)
            .outerjoin(UploadTask, UploadTask.id == UploadAttempt.upload_task_id)
            .where(
                UploadAttempt.id.in_(select(latest).select_from(targets)),
                UploadAttempt.status.in_(
                    [UploadStatus.SUCCESS, UploadStatus.RECONCILIATION_REQUIRED, "failed_permanent"]
                ),
            )
        ).all()
        active = _active_publications(db) if attempts else set()
        for clip, upload, attempt in attempts:
            if attempt.clip_id in active:
                continue
            if clip is None or upload is None or upload.clip_id != attempt.clip_id:
                logger.warning("发布回执关联不一致，跳过恢复 attempt_id={} clip_id={}", attempt.id, attempt.clip_id)
                continue
            if clip is not None and clip.status == ClipStatus.PUBLISHED and attempt.status != UploadStatus.SUCCESS:
                continue
            if upload is not None and upload.publish_generation != attempt.publish_generation:
                if attempt.status != UploadStatus.SUCCESS:
                    continue
            # 重新预约和显式即时投稿在下一次领取时才递增代次，旧失败不能覆盖新排队状态。
            if attempt.status == "failed_permanent" and (
                upload.status in {"scheduled", "cancelled"}
                or (upload.status == UploadStatus.QUEUED and (attempt.created_by_worker or "").startswith("scheduled-"))
            ):
                continue
            if attempt.status == UploadStatus.SUCCESS and clip is not None and clip.status != ClipStatus.PUBLISHED:
                if can_transition_clip(clip.status, ClipStatus.PUBLISHED):
                    transition_clip_published(clip)
                    db.add(clip)
            if (
                upload is not None
                and upload.publish_generation == attempt.publish_generation
                and (
                    upload.status != attempt.status
                    or (attempt.remote_id and upload.remote_id != attempt.remote_id)
                    or upload.claimed_by
                    or (attempt.status == UploadStatus.SUCCESS and upload.last_error)
                )
            ):
                if can_transition_upload_task(upload.status, attempt.status):
                    transition_upload_task(
                        upload,
                        attempt.status,
                        remote_id=attempt.remote_id or upload.remote_id,
                        last_error=attempt.error_message,
                        clear_claim=True,
                    )
                    db.add(upload)
            # 预约失败只属于该平台。保留共用成片的审核决定，其他预约仍按各自的授权执行。
            if upload.scheduled_at is not None and attempt.status == "failed_permanent":
                continue
            tasks = db.exec(
                select(SegmentTask).where(
                    SegmentTask.clip_id == attempt.clip_id,
                    or_(publishing, failed_publication) if attempt.status == UploadStatus.SUCCESS else publishing,
                )
            ).all()
            for task in tasks:
                if not publication_matches_task(db, task, clip):
                    logger.warning("发布回执与分段任务不匹配 task_id={} clip_id={}", task.id, clip.id)
                    continue
                if attempt.status == UploadStatus.SUCCESS:
                    if not complete_confirmed_publication(task):
                        continue
                elif attempt.status == UploadStatus.RECONCILIATION_REQUIRED:
                    if task.stage == TaskStatus.AWAITING_PUBLISH_CONFIRMATION:
                        continue
                    enqueue_next(task, TaskStatus.AWAITING_PUBLISH_CONFIRMATION)
                    task.last_error = "平台结果未知，必须核对后确认，禁止自动重投"
                else:
                    mark_failed(task, attempt.error_message or "publish failed", permanent=True)
                task.claimed_by = None
                task.lease_token = None
                db.add(task)
                synced += 1
    return synced


def full_recovery() -> dict[str, int]:
    """执行全量恢复: stale task + upload attempt + clip + sync。"""
    return {
        "stale_tasks": recover_stale() or 0,
        "upload_attempts": recover_stale_upload_attempts(),
        "pending_clips": recover_pending_clips(),
        "task_sync": sync_segment_task_from_attempt(),
    }
