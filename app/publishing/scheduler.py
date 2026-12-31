# ruff: noqa: D100
from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Self
from uuid import uuid4

from loguru import logger
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlmodel import Session, select

from app.analysis.editorial_provenance import canonical_hash
from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.core.runtime_settings import configured_task
from app.core.settings_store import biliup_enabled, current_bool
from app.db.entities import (
    AppSetting,
    ClipStatus,
    FinalClip,
    HighlightEvent,
    LiveRoom,
    RecordingSession,
    SegmentTask,
    TaskStatus,
    UploadAttempt,
    UploadTask,
    utcnow,
)
from app.db.job_store import iter_active_jobs_in_session
from app.db.session import get_session
from app.pipeline.lease import approved_task_candidate
from app.pipeline.rejection import publication_protected
from app.pipeline.task_context import load_task_context
from app.plugins import manager
from app.publishing.execution import UploadFile, active_upload
from app.publishing.journal import read_pending_entries
from app.publishing.state_machine import (
    BLOCKING_ATTEMPT_STATUSES,
    begin_publish_write_transaction,
    released_schedule,
    upload_unoccupied,
)
from app.publishing.uploader import BiliupUploader, precheck_clip

_SCHEDULE_WINDOW = timedelta(minutes=15)
_SCHEDULABLE = frozenset({ClipStatus.GENERATED, ClipStatus.READY, ClipStatus.REVIEWING, ClipStatus.PUBLISHED})


class ScheduleConflict(ValueError):
    """当前成片不能接受预约或旧授权失效。"""


class PublishPlan(BaseModel):
    """每条成片对应一个含时区的时刻，多个平台共用同一时刻。"""

    model_config = ConfigDict(extra="forbid")
    clips: list[Annotated[int, Field(gt=0)]] = Field(min_length=1, max_length=50)
    targets: list[str] = Field(min_length=1, max_length=8)
    times: list[AwareDatetime] = Field(min_length=1, max_length=50)
    confirm: Literal[True]

    @model_validator(mode="after")
    def validate_slots(self) -> Self:
        """批次内不重复，错峰时间严格递增。"""
        if len(set(self.clips)) != len(self.clips) or len(set(self.targets)) != len(self.targets):
            raise ValueError("成片和平台不能重复")
        try:
            times = [slot.astimezone(UTC) for slot in self.times]
        except OverflowError as exc:
            raise ValueError("预约时间超出 UTC 日期范围") from exc
        if any(slot > datetime.max.replace(tzinfo=UTC) - _SCHEDULE_WINDOW for slot in times):
            raise ValueError("预约时间须能容纳完整的十五分钟执行窗口")
        if len(self.times) != len(self.clips) or any(
            b - a < timedelta(minutes=1) for a, b in zip(times, times[1:], strict=False)
        ):
            raise ValueError("每个成片需要独立时间，按时间升序至少相隔一分钟")
        self.times = times
        return self


class Authorization(BaseModel):
    """预约时绑定审核决定、成片指纹及实际平台。"""

    actor: str
    target: str
    version: str
    at: AwareDatetime
    decision: str
    fingerprint: str


def targets() -> dict[str, str]:
    """只允许当前已启用的上传器。"""
    return {**({"biliup": "builtin"} if biliup_enabled() else {}), **manager.plugin_manager.uploaders()}


def _eligible_stage(db: Session, task: SegmentTask) -> bool:
    if task.stage in {TaskStatus.AWAITING_PUBLISH_CONFIRMATION, TaskStatus.COMPLETED}:
        return True
    # 旧版恢复会把单个平台的拒收写成整片失败。只接受有对应预约失败记录的待确认阶段。
    if task.stage != TaskStatus.FAILED or task.failed_stage != TaskStatus.AWAITING_PUBLISH_CONFIRMATION:
        return False
    failures = db.exec(
        select(UploadAttempt.platform, UploadTask.uploader)
        .join(UploadTask, UploadTask.id == UploadAttempt.upload_task_id)
        .where(
            UploadTask.clip_id == task.clip_id,
            UploadTask.scheduled_at.is_not(None),
            UploadAttempt.clip_id == task.clip_id,
            UploadAttempt.created_by_worker.startswith("scheduled-"),
            UploadAttempt.status == "failed_permanent",
            UploadAttempt.remote_id.is_(None),
            UploadAttempt.remote_url.is_(None),
            UploadAttempt.publish_generation <= UploadTask.publish_generation,
        )
    )
    return any(platform == ("bilibili" if uploader == "biliup" else uploader) for platform, uploader in failures)


def _decision(db: Session, clip: FinalClip) -> str:
    task = db.exec(select(SegmentTask).where(SegmentTask.clip_id == clip.id)).one_or_none()
    if (
        not task
        or not _eligible_stage(db, task)
        or task.claimed_by
        or task.lease_token
        or task.candidate_id != clip.candidate_id
        or load_task_context(task.context_json).get("flash_manual_candidate") == clip.candidate_id
    ):
        raise ScheduleConflict("成片缺少已结束剪辑的独立审核来源，或仍有活动任务")
    candidate = approved_task_candidate(db, task)
    recording = db.get(RecordingSession, task.session_id)
    room = db.get(LiveRoom, recording.room_id) if recording else None
    if not current_bool(db, "auto_upload") or not room or not room.authorized or not room.auto_upload:
        raise ScheduleConflict("全局或房间未授权自动上传")
    event = db.get(HighlightEvent, task.event_id)
    if event is None:
        raise ScheduleConflict("找不到审核决定")
    return canonical_hash(
        [
            room.id,
            task.id,
            candidate.id,
            candidate.start_ts.isoformat(),
            candidate.end_ts.isoformat(),
            event.id,
            event.review_status,
            event.review_by,
            event.updated_at.isoformat(),
            str(event.adjusted_start_ts),
            str(event.adjusted_end_ts),
        ]
    )


def _auth_key(task: UploadTask) -> str:
    return f"publish_schedule:v1:{task.id}"


@media_reference_scope()
def schedule(plan: PublishPlan, actor: str) -> list[int]:
    """在事务外校验媒体，再原子预约整个批次。"""
    versions = targets()
    if set(plan.targets) - versions.keys():
        raise ScheduleConflict("投稿平台已停用")
    files: dict[int, UploadFile] = {}
    with get_session() as db:
        for cid in plan.clips:
            clip = db.get(FinalClip, cid)
            if not clip or clip.status not in _SCHEDULABLE:
                raise ScheduleConflict("请选择可发布的成片")
            _decision(db, clip)
            check = precheck_clip(cid)
            if not check.ok and check.retry_at is None:
                raise ScheduleConflict(f"成片 #{cid} 未通过上传预检")
            files[cid] = UploadFile.inspect(clip.file_path)
    ids: list[int] = []
    with get_session() as db:
        begin_publish_write_transaction(db)
        if plan.times[0] <= utcnow():
            raise ScheduleConflict("预约时间必须在未来")
        if any(row.get("clip_id") in plan.clips for row in read_pending_entries()):
            raise ScheduleConflict("成片有待恢复的成功回执")
        flash_candidates = set()
        retry_ids = set()
        for job in iter_active_jobs_in_session(db):
            if job["type"] == "clip_upload" and job["payload"].get("clip_id") in plan.clips:
                raise ScheduleConflict("成片已有上传作业")
            if job["type"] == "flash_publish":
                flash_candidates.add(job["payload"]["candidate_id"])
            if job["type"] == "upload_retry":
                retry_ids.add(job["payload"]["upload_task_id"])
        for cid, slot in zip(plan.clips, plan.times, strict=True):
            clip = db.get(FinalClip, cid)
            if not clip or clip.status == ClipStatus.REJECTED:
                raise ScheduleConflict("成片已被拒绝或删除")
            if clip.status not in _SCHEDULABLE:
                raise ScheduleConflict("请选择可发布的成片")
            if clip.candidate_id in flash_candidates:
                raise ScheduleConflict("成片仍有闪切投稿作业，请等待作业结束")
            decision = _decision(db, clip)
            previous = {t.uploader: t for t in db.exec(select(UploadTask).where(UploadTask.clip_id == cid))}
            if any(t.id in retry_ids for t in previous.values()):
                raise ScheduleConflict("成片仍有上传重试作业，请等待作业结束")
            # 非目标平台的历史任务仅在明确结束且没有收稿迹象时让位。
            for name, old in previous.items():
                if name != "manual" and name not in plan.targets and old.scheduled_at is None:
                    if not upload_unoccupied(db, old):
                        raise ScheduleConflict("其他平台有在途上传或待核对结果")
            published = clip.status == ClipStatus.PUBLISHED
            # 首次成功前只允许重排原预约，任何成功、在途或待核对的尝试都必须拦截。
            blocking = BLOCKING_ATTEMPT_STATUSES - {"success"} if published else BLOCKING_ATTEMPT_STATUSES
            if published:
                eligible = any(t.status == "success" and t.scheduled_at for t in previous.values())
            else:
                eligible = not any(
                    t.status == "success" or t.remote_id or t.claimed_by
                    for t in previous.values()
                    if t.uploader != "manual"
                )
            retry_other_platform = (
                eligible
                and all(
                    t.status == "success"
                    or released_schedule(db, t)
                    or (
                        t.status == "scheduled"
                        and t.uploader not in plan.targets
                        and not t.claimed_by
                        and not t.remote_id
                    )
                    for t in previous.values()
                    if t.uploader != "manual" and t.scheduled_at is not None
                )
                and all(name in previous and previous[name].scheduled_at for name in plan.targets)
                and not db.exec(
                    select(UploadAttempt.id).where(
                        UploadAttempt.clip_id == cid,
                        UploadAttempt.status.in_(sorted(blocking)),
                    )
                ).first()
            )
            if not retry_other_platform and (publication_protected(db, clip) or clip.status == ClipStatus.PUBLISHED):
                raise ScheduleConflict("成片已有预约、待核对结果或成功回执")
            for target in plan.targets:
                if db.exec(
                    select(UploadTask.id).where(
                        UploadTask.uploader == target,
                        UploadTask.status == "scheduled",
                        UploadTask.scheduled_at == slot.astimezone(UTC),
                    )
                ).first():
                    raise ScheduleConflict("预约时间已被同平台其他成片占用")
                task = previous.get(target)
                if task and not (released_schedule(db, task) if task.scheduled_at else upload_unoccupied(db, task)):
                    raise ScheduleConflict("该平台已有投稿任务")
                if task is None:
                    task = UploadTask(clip_id=cid, uploader=target)
                task.scheduled_at = slot.astimezone(UTC)
                task.status = "scheduled"
                task.precheck_json = None
                task.last_error = None
                task.updated_at = utcnow()
                db.add(task)
                db.flush()
                assert task.id is not None
                auth = Authorization(
                    actor=actor,
                    target=target,
                    version=versions[target],
                    at=slot,
                    decision=decision,
                    fingerprint=files[cid].fingerprint(clip),
                )
                db.merge(AppSetting(key=_auth_key(task), value=auth.model_dump_json()))
                ids.append(task.id)
    return ids


def cancel(task_id: int) -> None:
    """取消与领取争用同一写事务。"""
    with get_session() as db:
        begin_publish_write_transaction(db)
        task = db.get(UploadTask, task_id)
        if not task or task.status != "scheduled" or task.claimed_by:
            raise ScheduleConflict("预约已取消或已领取")
        task.status = "cancelled"
        task.updated_at = utcnow()


def defer_unsent_upload(task: UploadTask) -> None:
    """只重排明确未发出的尝试，保留原授权期限与独立的失败记录。"""
    if task.status != "failed_retryable" or not task.scheduled_at or task.remote_id or task.claimed_by:
        return
    now = utcnow()
    start = task.scheduled_at.replace(tzinfo=UTC)
    retry_at = now + timedelta(seconds=30)
    if not start <= now < retry_at < start + _SCHEDULE_WINDOW:
        return
    task.status = "scheduled"
    task.precheck_json = json.dumps({"network_retry_at": retry_at.isoformat()})
    task.updated_at = now


def waiting_for_retry(precheck: str | None, scheduled_at: datetime, now: datetime) -> bool:
    """限流等待和网络退避均不延长原授权，过期项仍需领取并登记超时。"""
    if not precheck or now >= scheduled_at.replace(tzinfo=UTC) + _SCHEDULE_WINDOW:
        return False
    try:
        data = json.loads(precheck)
        if isinstance(data, dict) and data.get("network_retry_at"):
            return now < datetime.fromisoformat(data["network_retry_at"])
        # 旧记录缺少计算依据或等待期间上限已改变时，重新预检，不能沿用旧等待时间。
        if not isinstance(data, dict) or data.get("quota_limit") != settings.upload_max_per_hour:
            return False
        retry_at = data.get("retry_at")
        if retry_at is None:
            return False
        return now < datetime.fromisoformat(retry_at)
    except (ValueError, TypeError):
        logger.warning("预约等待时间无效，将重新执行上传预检")
        return False


def next_due() -> int | None:
    """先跳过同片仍有在途或待核对尝试的预约，过期后仍领取以登记超时。"""
    now = utcnow()
    blocked = (
        select(UploadAttempt.id)
        .where(
            UploadAttempt.clip_id == UploadTask.clip_id,
            UploadAttempt.status.in_(sorted(BLOCKING_ATTEMPT_STATUSES - {"success"})),
        )
        .exists()
    )
    with get_session() as db:
        due = db.exec(
            select(UploadTask.id, UploadTask.scheduled_at, UploadTask.precheck_json)
            .where(
                UploadTask.status == "scheduled",
                UploadTask.scheduled_at <= now,
                (~blocked) | (UploadTask.scheduled_at <= now - _SCHEDULE_WINDOW),
            )
            .order_by(UploadTask.scheduled_at, UploadTask.id)
            .execution_options(yield_per=64)
        )
        for task_id, scheduled_at, precheck in due:
            if not waiting_for_retry(precheck, scheduled_at, now):
                return task_id
    return None


def check_schedule(db: Session, task: UploadTask, clip: FinalClip, fingerprint: str) -> None:
    """领取和发送前均校验当前授权。过期或断线恢复时不集中补发。"""
    row = db.get(AppSetting, _auth_key(task))
    if (
        not row
        or not task.scheduled_at
        or not task.scheduled_at.replace(tzinfo=UTC)
        <= utcnow()
        < task.scheduled_at.replace(tzinfo=UTC) + _SCHEDULE_WINDOW
    ):
        raise ScheduleConflict("预约未到期或已错过十五分钟执行窗口")
    auth = Authorization.model_validate_json(row.value)
    version = (
        ("builtin" if current_bool(db, "biliup_enabled") else None)
        if task.uploader == "biliup"
        else manager.plugin_manager.uploaders().get(task.uploader)
    )
    if (
        auth.at != task.scheduled_at.replace(tzinfo=UTC)
        or auth.target != task.uploader
        or auth.version != version
        or auth.fingerprint != fingerprint
        or auth.decision != _decision(db, clip)
        or clip.status == ClipStatus.REJECTED
    ):
        raise ScheduleConflict("预约的成片、审核、平台或授权已改变")


@configured_task
@media_reference_scope()
def dispatch_due(task_id: int) -> None:
    """沿用发布心跳、发送前复核、未知结果保护与回执恢复。"""
    from app.pipeline.workers.publish import commit_publish_result, execute_remote_upload, prepare_upload_attempt

    with get_session() as db:
        task = db.get(UploadTask, task_id)
        now = utcnow()
        if (
            task is None
            or task.status != "scheduled"
            or not task.scheduled_at
            or task.scheduled_at.replace(tzinfo=UTC) > now
            or waiting_for_retry(task.precheck_json, task.scheduled_at, now)
        ):
            return
        row = db.get(AppSetting, _auth_key(task))
    worker = "scheduled-" + uuid4().hex
    with active_upload(worker):
        try:
            if not row:
                raise ScheduleConflict("未找到预约授权")
            auth = Authorization.model_validate_json(row.value)
            provider = (
                nullcontext(BiliupUploader())
                if task.uploader == "biliup"
                else manager.plugin_manager.use_uploader(task.uploader, auth.version)
            )
            with provider as uploader:
                prepared = prepare_upload_attempt(task_id, worker, scheduled=True)
                if prepared.get("ready"):
                    token = prepared["attempt_token"]
                    result = execute_remote_upload(token, scheduled_uploader=uploader)
                    commit_publish_result(token, prepared["publish_generation"], result)
                    return
                if not prepared.get("permanent") and utcnow() < auth.at.astimezone(UTC) + _SCHEDULE_WINDOW:
                    return
                reason = (
                    "达到投稿频率上限，已错过十五分钟预约窗口，请重新安排"
                    if prepared.get("retry_at")
                    else prepared.get("error", "预约未通过投稿检查")
                )
        except (manager.PluginStateError, ValueError, OSError):
            with get_session() as db:
                pending = db.get(UploadTask, task_id)
                if not pending or pending.status != "scheduled":
                    raise
            reason = "预约授权、平台或文件已变化，请核对后重新安排"
        with get_session() as db:
            begin_publish_write_transaction(db)
            current = db.get(UploadTask, task_id)
            if current and current.status == "scheduled" and current.updated_at == task.updated_at:
                current.status = "failed_permanent"
                current.last_error = reason
                current.updated_at = utcnow()
