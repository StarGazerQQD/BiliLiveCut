"""发布链路单一显式状态机与跨表加锁契约。

集中定义 ``FinalClip``、``UploadTask``、``UploadAttempt``、``SegmentTask`` 四张表在投稿发布、
崩溃回放（Journal）、超时对账与人工确认路径上的合法状态转移矩阵和标准加锁顺序。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from functools import partial

from loguru import logger
from sqlmodel import Session, select

from app.db.entities import (
    ClipStatus,
    FinalClip,
    SegmentTask,
    TaskStatus,
    UploadAttempt,
    UploadStatus,
    UploadTask,
)

# ── 标准跨表写锁与实体获取顺序 ──────────────────────────────────────────
# SQLite 先获取 BEGIN IMMEDIATE 写锁，同一发布聚合按以下顺序装载实体。
# 标量定位、事务外只读快照和 ORM 刷新语句不代表额外的行锁。
PUBLISH_LOCK_ORDER: tuple[str, ...] = (
    "sqlite_immediate_write",
    "final_clips",
    "upload_tasks",
    "upload_attempts",
    "segment_tasks",
)

# ── SegmentTask 发布域阶段集合 ──────────────────────────────────────────
PUBLISH_TASK_STAGES: tuple[str, ...] = (
    TaskStatus.PUBLISHING,
    TaskStatus.QUEUED_FOR_PUBLISH,
    TaskStatus.RENDERED,
    TaskStatus.AWAITING_PUBLISH_CONFIRMATION,
)

UNCERTAIN_UPLOAD_STATUSES = frozenset({"remote_result_unknown", UploadStatus.RECONCILIATION_REQUIRED})
_ENDED_SCHEDULE_STATUSES = frozenset({"cancelled", "failed_permanent", "failed_retryable", UploadStatus.FAILED})


def released_schedule(db: Session, task: UploadTask) -> bool:
    """只有已结束且所有尝试均无收稿迹象的预约，才能让位给新的显式操作。"""
    return task.scheduled_at is not None and task.status in _ENDED_SCHEDULE_STATUSES and upload_unoccupied(db, task)


def upload_unoccupied(db: Session, task: UploadTask) -> bool:
    """核实终态上传及所有代次没有占用、待核对结果或收稿迹象。"""
    if task.status not in _ENDED_SCHEDULE_STATUSES and task.status != UploadStatus.SKIPPED:
        return False
    if task.remote_id or task.claimed_by:
        return False
    attempts = db.exec(select(UploadAttempt).where(UploadAttempt.upload_task_id == task.id)).all()
    if task.publish_generation and not any(a.publish_generation == task.publish_generation for a in attempts):
        return False
    return all(
        attempt.clip_id == task.clip_id
        and attempt.publish_generation <= task.publish_generation
        and attempt.status in _ENDED_SCHEDULE_STATUSES
        and not attempt.remote_id
        and not attempt.remote_url
        for attempt in attempts
    )


# ── 阻止发起新远程尝试的 UploadAttempt 状态集合 ─────────────────────────
BLOCKING_ATTEMPT_STATUSES: frozenset[str] = frozenset(
    {
        "prepared",
        "in_progress",
        *UNCERTAIN_UPLOAD_STATUSES,
        UploadStatus.SUCCESS,
    }
)

# ── 允许自动/常规领取的 UploadTask 状态集合 ─────────────────────────────
CLAIMABLE_UPLOAD_STATUSES: frozenset[str] = frozenset(
    {
        UploadStatus.QUEUED,
        UploadStatus.FAILED,
        "failed_retryable",
    }
)

# ── 1. FinalClip 状态转移矩阵 ───────────────────────────────────────────
CLIP_PUBLISH_TRANSITIONS: dict[str, frozenset[str]] = {
    ClipStatus.GENERATED: frozenset(
        {ClipStatus.READY, ClipStatus.REVIEWING, ClipStatus.PUBLISHED, ClipStatus.REJECTED}
    ),
    ClipStatus.READY: frozenset({ClipStatus.REVIEWING, ClipStatus.PUBLISHED, ClipStatus.REJECTED}),
    ClipStatus.REVIEWING: frozenset({ClipStatus.READY, ClipStatus.PUBLISHED, ClipStatus.REJECTED}),
    ClipStatus.PUBLISHED: frozenset({ClipStatus.PUBLISHED}),
    ClipStatus.REJECTED: frozenset({ClipStatus.REJECTED}),
}

# ── 2. UploadTask 状态转移矩阵 ──────────────────────────────────────────
UPLOAD_TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    UploadStatus.SKIPPED: frozenset({UploadStatus.QUEUED, UploadStatus.SKIPPED, UploadStatus.SUCCESS}),
    UploadStatus.QUEUED: frozenset(
        {
            "preparing",
            UploadStatus.SKIPPED,
            UploadStatus.FAILED,
            "failed_permanent",
            UploadStatus.SUCCESS,
        }
    ),
    "preparing": frozenset(
        {
            UploadStatus.UPLOADING,
            UploadStatus.MANUAL_EXPORT_READY,
            UploadStatus.FAILED,
            "failed_retryable",
            "failed_permanent",
            UploadStatus.RECONCILIATION_REQUIRED,
            UploadStatus.SUCCESS,
        }
    ),
    UploadStatus.UPLOADING: frozenset(
        {
            UploadStatus.SUCCESS,
            UploadStatus.FAILED,
            "failed_retryable",
            "failed_permanent",
            UploadStatus.RECONCILIATION_REQUIRED,
        }
    ),
    UploadStatus.FAILED: frozenset({"preparing", UploadStatus.SUCCESS, "failed_permanent"}),
    "failed_retryable": frozenset({"preparing", UploadStatus.SUCCESS, "failed_permanent"}),
    "failed_permanent": frozenset({"preparing", UploadStatus.SUCCESS, "failed_permanent"}),
    "remote_result_unknown": frozenset(
        {UploadStatus.RECONCILIATION_REQUIRED, UploadStatus.SUCCESS, "failed_permanent"}
    ),
    UploadStatus.RECONCILIATION_REQUIRED: frozenset(
        {UploadStatus.SUCCESS, "failed_permanent", UploadStatus.RECONCILIATION_REQUIRED}
    ),
    UploadStatus.MANUAL_EXPORT_READY: frozenset({"preparing", UploadStatus.SUCCESS}),
    UploadStatus.SUCCESS: frozenset({UploadStatus.SUCCESS}),
}

# ── 3. UploadAttempt 状态转移矩阵 ───────────────────────────────────────
UPLOAD_ATTEMPT_TRANSITIONS: dict[str, frozenset[str]] = {
    "prepared": frozenset({"in_progress", "cancelled", "failed_retryable", "failed_permanent", UploadStatus.SUCCESS}),
    "in_progress": frozenset(
        {
            UploadStatus.SUCCESS,
            "failed_retryable",
            "failed_permanent",
            "remote_result_unknown",
            UploadStatus.RECONCILIATION_REQUIRED,
        }
    ),
    "remote_result_unknown": frozenset(
        {UploadStatus.RECONCILIATION_REQUIRED, UploadStatus.SUCCESS, "failed_permanent"}
    ),
    UploadStatus.RECONCILIATION_REQUIRED: frozenset({UploadStatus.SUCCESS, "failed_permanent"}),
    "failed_retryable": frozenset({"prepared"}),
}

# ── 4. SegmentTask 发布域转移矩阵 ───────────────────────────────────────
SEGMENT_PUBLISH_TRANSITIONS: dict[str, frozenset[str]] = {
    stage: frozenset(
        {
            TaskStatus.COMPLETED,
            TaskStatus.AWAITING_PUBLISH_CONFIRMATION,
            TaskStatus.FAILED,
            TaskStatus.TRANSIENT_FAILED,
        }
    )
    for stage in PUBLISH_TASK_STAGES
}


class PublishStateTransitionError(ValueError):
    """发布链路状态转移违反集中状态机契约时抛出。"""


def begin_publish_write_transaction(db: Session) -> None:
    """按统一锁序起点在 SQLite 连接上开启 BEGIN IMMEDIATE 写事务。"""
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")


def load_publish_upload(db: Session, task_id: int) -> tuple[FinalClip | None, UploadTask | None]:
    """保留缺失成片时登记任务错误的能力。"""
    row = db.exec(
        select(FinalClip, UploadTask)
        .select_from(UploadTask)
        .outerjoin(FinalClip, FinalClip.id == UploadTask.clip_id)
        .where(UploadTask.id == task_id)
    ).one_or_none()
    return (row[0], row[1]) if row is not None else (None, None)


def load_publish_attempt(
    db: Session,
    token: str,
    generation: int | None = None,
) -> tuple[FinalClip | None, UploadTask | None, UploadAttempt | None]:
    """按尝试归属读取回执，旧代次仍可核对，歧义记录禁止任取一条。"""
    query = (
        select(FinalClip, UploadTask, UploadAttempt)
        .select_from(UploadAttempt)
        .outerjoin(FinalClip, FinalClip.id == UploadAttempt.clip_id)
        .outerjoin(UploadTask, UploadTask.id == UploadAttempt.upload_task_id)
        .where(UploadAttempt.attempt_token == token)
    )
    if generation is not None:
        query = query.where(UploadAttempt.publish_generation == generation)
    row = db.exec(query).one_or_none()
    if row is not None and row[1] is not None and row[1].clip_id != row[2].clip_id:
        logger.error("投稿尝试与上传任务的成片不一致，禁止处理 attempt_id={} task_id={}", row[2].id, row[1].id)
        return None, None, None
    return (row[0], row[1], row[2]) if row is not None else (None, None, None)


def can_transition_clip(current: str, target: str) -> bool:
    """检查 FinalClip 状态转换是否合法。"""
    return target in CLIP_PUBLISH_TRANSITIONS.get(current, frozenset())


def can_transition_upload_task(current: str, target: str) -> bool:
    """检查 UploadTask 状态转换是否合法。"""
    return target in UPLOAD_TASK_TRANSITIONS.get(current, frozenset())


def can_transition_attempt(current: str, target: str, *, allow_journal_recovery: bool = False) -> bool:
    """检查 UploadAttempt 状态转换是否合法。"""
    if allow_journal_recovery and target == UploadStatus.SUCCESS and current != "cancelled":
        return True
    if not allow_journal_recovery and current == "prepared" and target == UploadStatus.SUCCESS:
        return False
    return target in UPLOAD_ATTEMPT_TRANSITIONS.get(current, frozenset())


def can_transition_publish_segment(
    current_stage: str,
    target_stage: str,
    *,
    failed_stage: str | None = None,
    claimed_by: str | None = None,
    lease_token: str | None = None,
) -> bool:
    """检查 SegmentTask 在发布域内的状态转换是否合法。"""
    if current_stage in {TaskStatus.FAILED, TaskStatus.TRANSIENT_FAILED}:
        if target_stage != TaskStatus.COMPLETED:
            return False
        if failed_stage not in PUBLISH_TASK_STAGES or claimed_by or lease_token:
            return False
        return True
    return target_stage in SEGMENT_PUBLISH_TRANSITIONS.get(current_stage, frozenset())


def is_claimable_upload_task(task: UploadTask, *, retry_generation: int | None = None) -> bool:
    """判断 UploadTask 当前是否允许被领取进入 preparing。"""
    if task.status in CLAIMABLE_UPLOAD_STATUSES:
        return True
    return (
        task.status == "failed_permanent"
        and retry_generation is not None
        and task.publish_generation == retry_generation
        and not task.remote_id
    )


def is_publish_chain_busy(
    tasks: Iterable[SegmentTask],
    uploads: Iterable[UploadTask],
    attempts: Iterable[UploadAttempt],
) -> bool:
    """判断指定成片是否存在正在占用或执行中的发布任务/尝试（用于人工确认互斥保护）。"""
    return (
        any(t.stage == TaskStatus.PUBLISHING or t.claimed_by or t.lease_token for t in tasks)
        or any(u.claimed_by or u.status in {"preparing", UploadStatus.UPLOADING} for u in uploads)
        or any(a.status in {"prepared", "in_progress"} for a in attempts)
    )


def normalize_attempt_outcome(outcome: str, *, request_may_have_been_sent: bool = False) -> tuple[str, str]:
    """将远程上传结局归一化为 (语义结局, UploadAttempt/UploadTask 目标持久化状态)。"""
    effective = "remote_result_unknown" if outcome == "failed_retryable" and request_may_have_been_sent else outcome
    persisted = UploadStatus.RECONCILIATION_REQUIRED if effective == "remote_result_unknown" else effective
    return effective, persisted


def transition_clip_published(clip: FinalClip) -> bool:
    """将未拒绝的 FinalClip 显式推进至 PUBLISHED。"""
    if not can_transition_clip(clip.status, ClipStatus.PUBLISHED):
        raise PublishStateTransitionError(f"FinalClip 非法状态转移: {clip.status} -> {ClipStatus.PUBLISHED}")
    if clip.status == ClipStatus.PUBLISHED:
        return False
    clip.status = ClipStatus.PUBLISHED
    return True


def schedule_upload_notification(db: Session, clip: FinalClip | None, task: UploadTask, remote_id: str | None) -> None:
    """在当前代次首次成功的事务内登记提醒，提交后才投递。"""
    from app.db.notifications import log_after_commit
    from app.notify.webhook import notify_upload_complete

    if clip is None or clip.id != task.clip_id or task.uploader == "manual" or task.status == UploadStatus.SUCCESS:
        return
    log_after_commit(db, partial(notify_upload_complete, task.clip_id, clip.title or "", remote_id))


def transition_upload_task(
    upload_task: UploadTask,
    target_status: str,
    *,
    remote_id: str | None = None,
    last_error: str | None = None,
    clear_claim: bool = True,
    updated_at: datetime | None = None,
) -> None:
    """按集中状态机规则推进 UploadTask 状态并同步回执字段。"""
    if not can_transition_upload_task(upload_task.status, target_status):
        raise PublishStateTransitionError(f"UploadTask 非法状态转移: {upload_task.status} -> {target_status}")
    now = updated_at or datetime.now(UTC)
    if (
        target_status != UploadStatus.SUCCESS
        or upload_task.status != UploadStatus.SUCCESS
        or (remote_id is not None and upload_task.remote_id != remote_id)
    ):
        upload_task.updated_at = now
    upload_task.status = target_status
    if remote_id is not None:
        upload_task.remote_id = remote_id
    upload_task.last_error = None if target_status == UploadStatus.SUCCESS else last_error
    if clear_claim:
        upload_task.claimed_by = None
