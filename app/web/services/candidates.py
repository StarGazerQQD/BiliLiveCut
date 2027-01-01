"""Candidates."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import UTC
from typing import TYPE_CHECKING, Any

from loguru import logger
from sqlmodel import col, select

from app.core.media_usage import media_reference_scope
from app.db.candidate_origin import is_chronicle_candidate, is_chronicle_key
from app.db.entities import (
    CandidateStatus,
    HighlightCandidate,
    RecordingSession,
    ReviewStatus,
)
from app.db.session import get_session

if TYPE_CHECKING:
    from app.jobs.context import JobContext
    from app.web.services._flash import FlashApproval


@media_reference_scope()
def set_candidate_status(
    candidate_id: int,
    status: str,
    *,
    reviewed_by: str = "web_admin",
    reason: str | None = None,
    goal: str | None = None,
) -> None:
    """设置候选状态(审核:批准/拒绝),并记录阈值自学习反馈。

    :param candidate_id: 候选 id。
    :param status: 新状态。
    :param reviewed_by: 发起人工决策的审核者。
    :raises ValueError: 候选不存在时。
    """
    from app.db.job_store import active_flash
    from app.web.services.review_workflow import begin_review_write

    with get_session() as db:
        begin_review_write(db)
        cand = db.get(HighlightCandidate, candidate_id)
        if cand is None:
            raise ValueError(f"候选不存在: id={candidate_id}")
        if active_flash(db, candidate_id):
            raise CandidateInUseError("候选仍有闪切作业，请等待作业结束")
        if is_chronicle_key(cand.dedup_hash):
            raise CandidateInUseError("编年史请在成片页审核")
        session_id = cand.session_id
        if status == CandidateStatus.REJECTED:
            from app.pipeline.rejection import RejectionConflict, reject_candidate_and_outputs
            from app.web.services.review_workflow import add_audit

            try:
                reject_candidate_and_outputs(db, candidate_id, rejected_by=reviewed_by, reason=reason)
            except RejectionConflict as exc:
                raise CandidateInUseError(str(exc)) from exc
            add_audit(
                db,
                actor=reviewed_by,
                action="submit_review",
                candidate_id=candidate_id,
                details={"decision": ReviewStatus.REJECTED, "reason": reason, "goal": goal},
            )
        else:
            cand.status = status
            db.add(cand)

    # V0.1.2:记录阈值自学习反馈。
    if status in (CandidateStatus.APPROVED, CandidateStatus.REJECTED):
        try:
            from app.analysis import threshold_learning as tl

            action = "approved" if status == CandidateStatus.APPROVED else "rejected"
            with get_session() as db:
                session = db.get(RecordingSession, session_id)
                if session is not None:
                    if tl.record_feedback(session.room_id, candidate_id, action) is not None:
                        tl.apply_threshold_if_changed(session.room_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("阈值自学习反馈记录失败: {}", exc)
        from app.pipeline.highlight_feedback import record_candidate_review_feedback

        decision = ReviewStatus.APPROVED_SOLO if status == CandidateStatus.APPROVED else ReviewStatus.REJECTED
        record_candidate_review_feedback(
            candidate_id,
            decision=decision,
            reviewed_by=reviewed_by,
        )


@media_reference_scope()
def approve_candidate_sync(
    candidate_id: int,
    *,
    reviewed_by: str = "web_admin",
    reason: str | None = None,
    goal: str | None = None,
    progress_callback: Callable[[int, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    job_context: JobContext | None = None,
    flash: FlashApproval | None = None,
) -> int | None:
    """同步批准候选并出片，供后台作业线程调用。

    审批作为独立输入保存；媒体、文案与执行结果在计算结束后共同提交。
    候选缺少审核事件时拒绝出片。

    :param candidate_id: 候选 id。
    :param reviewed_by: 发起人工批准的审核者。
    :param progress_callback: 可选的作业进度回调。
    :param cancel_check: 可选的取消检查。
    :returns: 生成的 clip_id。
    """
    from app.analysis.editorial_review_sources import media_validation_scope
    from app.analysis.media_validation_windows import task_media_windows
    from app.core.cancellation import (
        OperationCancelledError,
        OperationShutdownError,
        cancellation_scope,
        shutdown_event,
    )
    from app.core.process_control import ProcessCancelledError, ProcessShutdownError
    from app.db import job_store
    from app.db.entities import FinalClip, HighlightEvent, SegmentTask
    from app.db.entities import TaskStatus as _Ts
    from app.jobs.contracts import JobCancelled
    from app.pipeline.approval import approve_event_and_task, automatic_render_current, render_approval_error
    from app.pipeline.claiming import begin_task_write
    from app.pipeline.heartbeat import start_heartbeat_thread
    from app.pipeline.highlight_feedback import record_candidate_review_feedback
    from app.pipeline.lease import LeaseLostError, TaskLease, still_owns_lease
    from app.pipeline.lifecycle import _WORKER_ID, finish_execution, now_utc, register_execution
    from app.pipeline.scheduler import settle_cancellation
    from app.pipeline.stage_result import enqueue_next, mark_completed, mark_failed, request_cancellation
    from app.pipeline.stale_recovery import resume_stage
    from app.web.services.review_workflow import has_flash_review

    claimed_task_id: int | None = None
    claimed_lease_token: str | None = None
    start_ts = end_ts = None
    automatic_events = select(HighlightEvent.id).where(
        HighlightEvent.candidate_id == candidate_id,
        HighlightEvent.review_by == "auto",
        col(HighlightEvent.review_status).in_(ReviewStatus.POSITIVE),
    )
    with (
        media_validation_scope(
            load_windows=lambda source: task_media_windows(source, event_ids=source.exec(automatic_events))
        ),
        get_session() as db,
    ):
        begin_task_write(db)
        if job_context is not None:
            job_store.check_approval_target(db, job_context.token, candidate_id)
        if flash is None and job_store.active_flash(db, candidate_id):
            raise RuntimeError("候选仍有闪切作业，不能同时出片")
        # 查找关联 task 和 event
        task = db.exec(
            select(SegmentTask)
            .where(
                SegmentTask.candidate_id == candidate_id,
            )
            .order_by(SegmentTask.created_at.desc())
        ).first()
        event = db.exec(
            select(HighlightEvent).where(
                HighlightEvent.candidate_id == candidate_id,
            )
        ).first()

        if event is None:
            raise ValueError(f"候选数据不完整：缺少审核事件 candidate_id={candidate_id}")
        if is_chronicle_key(db.get_one(HighlightCandidate, candidate_id).dedup_hash):
            raise ValueError("编年史不能按首段独立出片")
        if task is not None and task.stage in {
            _Ts.TRANSCRIBING,
            _Ts.ANALYZING,
            _Ts.QUEUED_FOR_RENDER,
            _Ts.RENDERING,
            _Ts.PUBLISHING,
            _Ts.CANCELLING,
        }:
            raise RuntimeError("任务正在执行或取消中，不能重复人工出片")
        if flash is not None:
            start_ts, end_ts = flash.prepare(db, event, task, reviewed_by)
        elif job_store.has_confirmed_flash(db, candidate_id) or (
            has_flash_review(event, db.get_one(HighlightCandidate, candidate_id))
            and db.exec(select(FinalClip.id).where(FinalClip.candidate_id == candidate_id)).first() is not None
        ):
            raise RuntimeError("闪切已生成成片，请查看已有成片或明确选择重新剪辑")
        elif event.review_status == ReviewStatus.PENDING and event.review_by == "auto":
            from app.clipping.approved_sources import has_approval_history

            # 旧出片作业可能晚于调度器的退回决定执行，不能代替用户重新审核。
            if has_approval_history(db, db.get_one(HighlightCandidate, candidate_id)):
                raise RuntimeError("自动批准已退回待审，需要人工复核")
        already_approved = flash is None and event.review_status in ReviewStatus.POSITIVE
        reuse_auto = already_approved and event.review_by == "auto"
        if reuse_auto:
            if task is None:
                if not automatic_render_current(db, event, db.get_one(HighlightCandidate, candidate_id)):
                    raise RuntimeError("自动批准已失效，需要人工复核")
            elif task.event_id != event.id:
                raise RuntimeError("任务与自动批准事件不一致，需要人工复核")
            elif error := render_approval_error(db, task):
                raise RuntimeError(error)
        elif not approve_event_and_task(
            task_id=task.id if task is not None else None,
            event_id=event.id,
            approved_by=event.review_by if already_approved else reviewed_by,
            reason=event.review_reason if already_approved and reason is None else reason,
            source="human",
            review_decision=event.review_status if already_approved else ReviewStatus.APPROVED_SOLO,
            db=db,
        ):
            raise RuntimeError(f"候选审批状态提交失败: candidate_id={candidate_id}")
        if not already_approved or reason or goal:
            from app.web.services.review_workflow import add_audit

            add_audit(
                db,
                actor=reviewed_by,
                action="submit_review",
                candidate_id=candidate_id,
                details={"decision": ReviewStatus.APPROVED_SOLO, "reason": reason, "goal": goal},
            )

        if task is not None and task.stage in (_Ts.APPROVED, _Ts.APPROVED_WAITING_RENDER):
            import uuid

            enqueue_next(task, _Ts.QUEUED_FOR_RENDER)
            enqueue_next(task, _Ts.RENDERING)
            claimed_lease_token = uuid.uuid4().hex
            claimed_at = now_utc()
            task.claimed_by = _WORKER_ID
            task.claimed_at = claimed_at
            task.heartbeat_at = claimed_at
            task.lease_token = claimed_lease_token
            task.started_at = claimed_at
            task.attempts += 1
            db.add(task)
            claimed_task_id = task.id
        if flash is not None:
            from app.clipping.drafts import input_fingerprint

            db.flush()
            flash.approved = input_fingerprint(db, candidate_id, after_publication=True)

    if not already_approved:
        record_candidate_review_feedback(
            candidate_id,
            decision=ReviewStatus.APPROVED_SOLO,
            reviewed_by=reviewed_by,
        )

    from app.pipeline.orchestrator import produce_clip

    lease = (
        TaskLease(claimed_task_id, _WORKER_ID, claimed_lease_token, _Ts.RENDERING)
        if claimed_task_id is not None and claimed_lease_token is not None
        else None
    )

    def cancelled() -> bool:
        if cancel_check is not None and cancel_check():
            return True
        if lease is not None:
            with get_session() as db:
                return not still_owns_lease(db, lease)
        return False

    if lease is not None:
        register_execution(lease.task_id, lease.lease_token)

    heartbeat_stop: threading.Event | None = None
    try:
        if lease is not None:
            heartbeat_stop = start_heartbeat_thread(lease.task_id, lease.lease_token, _Ts.RENDERING)
        with cancellation_scope(cancelled, poll_interval_s=0.5):
            clip = produce_clip(
                candidate_id,
                progress_callback=progress_callback,
                cancel_check=cancelled,
                task_lease=lease,
                output_suffix=f"lease_{lease.lease_token}" if lease is not None else None,
                job_context=job_context,
                start_ts=start_ts,
                end_ts=end_ts,
                render_variants=flash is None,
                flash_attempt=flash.context.token if flash else None,
            )
    except Exception as exc:
        if claimed_task_id is not None:
            with get_session() as db:
                if db.get_bind().dialect.name == "sqlite":
                    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                claimed_task = db.get(SegmentTask, claimed_task_id)
                if claimed_task is not None and lease is not None and still_owns_lease(db, lease):
                    cancelled_error = isinstance(exc, (JobCancelled, ProcessCancelledError, OperationCancelledError))
                    if isinstance(exc, (OperationShutdownError, ProcessShutdownError)) or (
                        cancelled_error and shutdown_event.is_set()
                    ):
                        attempts = claimed_task.attempts
                        enqueue_next(claimed_task, resume_stage(_Ts.RENDERING))
                        claimed_task.attempts = attempts
                    elif cancelled_error or isinstance(exc, LeaseLostError):
                        request_cancellation(claimed_task)
                    else:
                        mark_failed(claimed_task, f"人工出片失败: {exc}", permanent=False)
                    db.add(claimed_task)
        raise
    finally:
        if heartbeat_stop is not None:
            heartbeat_stop.set()
        if lease is not None:
            finish_execution(lease.task_id, lease.lease_token)
            settle_cancellation(lease)
    if claimed_task_id is not None:
        with get_session() as db:
            claimed_task = db.get(SegmentTask, claimed_task_id)
            if (
                claimed_task is not None
                and claimed_task.stage == _Ts.RENDERING
                and claimed_task.lease_token == claimed_lease_token
            ):
                if clip is None or clip.id is None:
                    mark_failed(claimed_task, "人工出片未生成成品", permanent=False)
                else:
                    mark_completed(claimed_task)
                    enqueue_next(claimed_task, _Ts.RENDERED, clip_id=clip.id)
                db.add(claimed_task)
    return clip.id if clip else None


class CandidateInUseError(ValueError):
    """候选仍被事件、成品或历史记录引用。"""


def delete_candidate(candidate_id: int) -> None:
    """删除候选。

    :param candidate_id: 候选 id。
    """
    from app.analysis.reanalysis import detach_hotspot_candidate
    from app.db.entities import (
        ClipVariant,
        FinalClip,
        HighlightEvent,
        HighlightTopic,
        SegmentTask,
        TaskStatus,
        ThresholdFeedback,
    )
    from app.db.job_store import iter_active_jobs_in_session
    from app.jobs.contracts import CANDIDATE_JOBS
    from app.web.services.review_workflow import claim_state

    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        cand = db.get(HighlightCandidate, candidate_id)
        if cand is None:
            return
        if any(
            job["type"] in CANDIDATE_JOBS and job["payload"].get("candidate_id") == candidate_id
            for job in iter_active_jobs_in_session(db)
        ):
            raise CandidateInUseError("候选仍关联活动出片作业，无法删除")
        if db.exec(select(FinalClip.id).where(FinalClip.candidate_id == candidate_id)).first() is not None:
            raise CandidateInUseError("候选仍关联成品，无法删除")
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).first()
        related = SegmentTask.candidate_id == candidate_id
        if event is not None:
            if event.session_id != cand.session_id or claim_state(event)["active"]:
                raise CandidateInUseError("高光事件正在审核或场次不一致，无法删除")
            if db.exec(select(ClipVariant.id).where(ClipVariant.event_id == event.id)).first() is not None:
                raise CandidateInUseError("高光事件仍关联渲染版本，无法删除")
            related = related | (SegmentTask.event_id == event.id)
        tasks = db.exec(select(SegmentTask).where(related)).all()
        for task in tasks:
            if (
                task.stage not in {TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.FAILED}
                or task.claimed_by
                or task.lease_token
                or task.clip_id is not None
                or task.session_id != cand.session_id
                or task.candidate_id not in {None, candidate_id}
                or task.event_id not in {None, event.id if event else None}
            ):
                raise CandidateInUseError("分段任务未结束或关联不一致，无法删除")
        # 保留终态任务的分段占位，避免孤立分段恢复逻辑重新创建刚删除的候选。
        for task in tasks:
            task.candidate_id = task.event_id = None
            db.add(task)
        if event is not None:
            for membership in db.exec(select(HighlightTopic).where(HighlightTopic.event_id == event.id)).all():
                db.delete(membership)
            db.flush()
            db.delete(event)
        for feedback in db.exec(select(ThresholdFeedback).where(ThresholdFeedback.candidate_id == candidate_id)).all():
            db.delete(feedback)
        detach_hotspot_candidate(db, candidate_id)
        db.flush()
        db.delete(cand)


def list_candidates(limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
    """列出高光候选(按分数降序)。

    :param limit: 数量上限。
    :param status: 可选状态过滤。
    :returns: 候选字典列表。
    """
    from app.db.entities import HighlightEvent
    from app.web.services.source_identity import source_identities_for_sessions, unknown_source_identity

    with get_session() as db:
        stmt = (
            select(HighlightCandidate, HighlightEvent.review_status)
            .outerjoin(HighlightEvent, col(HighlightEvent.candidate_id) == col(HighlightCandidate.id))
            .where(~is_chronicle_candidate())
            .order_by(col(HighlightCandidate.highlight_score).desc(), col(HighlightCandidate.id).desc())
        )
        if status:
            stmt = stmt.where(HighlightCandidate.status == status)
        rows = db.exec(stmt.limit(limit)).all()
        sources = source_identities_for_sessions(db, (candidate.session_id for candidate, _ in rows))
    return [
        {
            "id": c.id,
            "session_id": c.session_id,
            "start_ts": c.start_ts.replace(tzinfo=UTC).isoformat(),
            "end_ts": c.end_ts.replace(tzinfo=UTC).isoformat(),
            "score": round(c.highlight_score, 3),
            "review_status": review_status,
            "highlight_score": round(c.highlight_score, 3),
            "rule_score": round(c.rule_score, 3),
            "llm_score": round(c.llm_score, 3),
            "status": c.status,
            "reason": c.reason,
            "peak_ts": c.peak_ts.isoformat() if c.peak_ts else None,
            "features": json.loads(c.features_json) if c.features_json else {},
            **sources.get(c.session_id, unknown_source_identity()),
        }
        for c, review_status in rows
    ]
