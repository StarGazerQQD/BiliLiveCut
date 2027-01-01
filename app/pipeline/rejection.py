"""统一同步人工拒绝决策到候选、事件、任务和成片。"""

from __future__ import annotations

from datetime import UTC, datetime

from loguru import logger
from sqlmodel import Session, select

from app.clipping.drafts import is_collection_clip
from app.db.candidate_origin import is_chronicle_key
from app.db.entities import (
    CandidateStatus,
    ClipStatus,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    ReviewStatus,
    SegmentTask,
    TaskStatus,
    UploadAttempt,
    UploadStatus,
    UploadTask,
)
from app.db.job_store import active_flash
from app.jobs.contracts import JobAttempt
from app.pipeline.stage_result import request_cancellation
from app.publishing.state_machine import UNCERTAIN_UPLOAD_STATUSES


class RejectionConflict(ValueError):
    """驳回会破坏已有的投稿决定。"""


def publication_protected(db: Session, clip: FinalClip, *, flash_attempt: JobAttempt | None = None) -> bool:
    """发布中、已有回执或平台结果未核实的成片不能重复投稿或拒绝。"""
    if active_flash(db, clip.candidate_id, own_attempt=flash_attempt):
        return True
    active = db.exec(
        select(SegmentTask.id).where(SegmentTask.clip_id == clip.id, SegmentTask.stage == TaskStatus.PUBLISHING)
    ).first()
    if active is not None:
        return True
    attempt = db.exec(
        select(UploadAttempt.id).where(
            UploadAttempt.clip_id == clip.id,
            UploadAttempt.status.in_(
                ["prepared", "in_progress", "remote_result_unknown", UploadStatus.RECONCILIATION_REQUIRED, "success"]
            ),
        )
    ).first()
    if attempt is not None:
        return True
    upload = db.exec(
        select(UploadTask.id).where(
            UploadTask.clip_id == clip.id,
            UploadTask.uploader != "manual",
            UploadTask.status.in_(["scheduled", "preparing", "uploading", "success", *UNCERTAIN_UPLOAD_STATUSES]),
        )
    ).first()
    return upload is not None


def chronicle_rejection_target(
    db: Session, clip: FinalClip, candidate: HighlightCandidate, event: HighlightEvent | None
) -> bool:
    """仅同步专属编年史的最终驳回，保留人工暂缓或已批准的决定。"""
    eligible = {ReviewStatus.PENDING, ReviewStatus.IN_COLLECTION, ReviewStatus.REJECTED, ReviewStatus.NOT_EXCITING}
    if (
        not is_chronicle_key(candidate.dedup_hash)
        or clip.status != ClipStatus.REJECTED
        or candidate.id != clip.candidate_id
        or candidate.status not in {CandidateStatus.CLIPPED, CandidateStatus.REJECTED}
        or event is None
        or event.candidate_id != candidate.id
        or event.session_id != candidate.session_id
        or event.review_status not in eligible
    ):
        return False
    sibling = db.exec(
        select(FinalClip.id).where(
            FinalClip.candidate_id == candidate.id, FinalClip.id != clip.id, FinalClip.status != ClipStatus.REJECTED
        )
    ).first()
    return sibling is None


def sync_chronicle_rejection(db: Session, clip: FinalClip) -> None:
    """在驳回事务内同步合成来源，也供旧版已驳回成片完成回收时补记。"""
    candidate = db.get(HighlightCandidate, clip.candidate_id)
    if candidate is None or not is_chronicle_key(candidate.dedup_hash):
        return
    event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).first()
    if event is not None and chronicle_rejection_target(db, clip, candidate, event):
        candidate.status = CandidateStatus.REJECTED
        if event.review_status in {ReviewStatus.PENDING, ReviewStatus.IN_COLLECTION}:
            event.review_status = ReviewStatus.REJECTED
            event.review_by = "manual"
            event.updated_at = datetime.now(UTC)


def reject_candidate_and_outputs(
    db: Session,
    candidate_id: int,
    *,
    rejected_by: str,
    reason: str | None = None,
    review_decision: str = ReviewStatus.REJECTED,
) -> None:
    """在同一事务中拒绝候选并停止其未终结工作流。

    已发布或受投稿保护的独立成片会阻止整次驳回。
    允许驳回时，关联单片标记为拒绝，排队任务直接取消，活跃计算等待收尾。

    :param db: 调用方持有的数据库会话。
    :param candidate_id: 被拒绝的候选 ID。
    :param rejected_by: 审核操作者标识。
    :param reason: 审核原因或备注。
    :param review_decision: 明确负向审核决断。
    :raises RejectionConflict: 关联单片已发布或受投稿保护。
    :raises ValueError: 候选不存在或决断不是明确拒绝时。
    """
    if review_decision not in {ReviewStatus.REJECTED, ReviewStatus.NOT_EXCITING}:
        raise ValueError(f"不能用拒绝流程处理审核决断: {review_decision}")

    candidate = db.get(HighlightCandidate, candidate_id)
    if candidate is None:
        raise ValueError(f"候选不存在: id={candidate_id}")
    if is_chronicle_key(candidate.dedup_hash):
        raise ValueError("编年史请在成片页驳回")
    event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).first()
    if event is None:
        raise ValueError(f"候选数据不完整：缺少审核事件 candidate_id={candidate_id}")

    # 预约发送还需要原审核决定，必须在改写事件或取消任何任务前检查所有单片。
    clips = db.exec(select(FinalClip).where(FinalClip.candidate_id == candidate_id, ~is_collection_clip())).all()
    for clip in clips:
        if clip.status == ClipStatus.PUBLISHED:
            raise RejectionConflict("关联成片已投稿发布，无法驳回候选")
        if publication_protected(db, clip):
            raise RejectionConflict("关联成片存在投稿预约、在途上传或回执，请先核对投稿状态")

    candidate.status = CandidateStatus.REJECTED
    db.add(candidate)

    event.review_status = review_decision
    event.review_reason = reason
    event.review_by = rejected_by
    event.updated_at = datetime.now(UTC)
    db.add(event)

    cancelled_tasks = 0
    tasks = db.exec(select(SegmentTask).where(SegmentTask.candidate_id == candidate_id)).all()
    for task in tasks:
        if not request_cancellation(task):
            continue
        db.add(task)
        cancelled_tasks += 1

    rejected_clips = 0
    for clip in clips:
        if clip.status == ClipStatus.REJECTED:
            continue
        clip.status = ClipStatus.REJECTED
        db.add(clip)
        rejected_clips += 1

    logger.info(
        "candidate_rejected: candidate={} decision={} actor={} cancelled_tasks={} rejected_clips={}",
        candidate_id,
        review_decision,
        rejected_by,
        cancelled_tasks,
        rejected_clips,
    )


__all__ = ["RejectionConflict", "publication_protected", "reject_candidate_and_outputs"]
