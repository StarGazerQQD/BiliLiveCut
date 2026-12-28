"""录制场次重分析队列管理。"""

from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import uuid4

from loguru import logger
from sqlalchemy import delete
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from app.analysis.reanalysis_policy import segment_protection_reason, task_is_active
from app.analysis.source_policy import is_local_session
from app.analysis.timeline import TIMELINE_ANALYSIS_VERSION
from app.analysis.transcription.refinement import refinement_needs_retry
from app.core.media_usage import media_reference_scope
from app.core.sanitize import safe_exception_summary
from app.db.entities import (
    AppSetting,
    HotspotEvent,
    RawSegment,
    SegmentStatus,
    SegmentTask,
    TaskStatus,
    Transcript,
)
from app.db.session import get_session
from app.pipeline.stage_result import make_pipeline_key, make_stage_key, record_queue_entry
from app.pipeline.task_context import event_first_context, update_event_first_context
from app.recording.intents import pipeline_disabled, terminal_settlement_pending

_PENDING_KEY_PREFIX = "session_reanalysis:"
_REQUEST_VERSION = 1
_REQUEST_FIELDS = {"version", "session_id", "reason", "retranscribe", "requested_at"}
_REFINEMENT_REQUEST_FIELDS = _REQUEST_FIELDS | {"retry_refinement"}
_UNSETTLED_ANALYSIS_STAGES = {
    TaskStatus.RECORDED,
    TaskStatus.QUEUED_FOR_TRANS,
    TaskStatus.TRANSCRIBING,
    TaskStatus.TRANSCRIBED,
    TaskStatus.QUEUED_FOR_ANALYSIS,
    TaskStatus.ANALYZING,
}
_RESULT_WRITING_STAGES = {TaskStatus.TRANSCRIBING, TaskStatus.TRANSCRIBED, TaskStatus.ANALYZING}


@dataclass(slots=True)
class ReanalysisResult:
    """场次重分析入队结果。"""

    session_id: int
    queued: int = 0
    preserved: int = 0
    skipped_active: int = 0
    retranscribe: int = 0

    def as_dict(self) -> dict[str, int]:
        """返回 API 可序列化结果。"""
        return asdict(self)


@media_reference_scope()
def queue_session_reanalysis(
    session_id: int,
    *,
    reason: str,
    retranscribe: bool = False,
    retry_refinement: bool = False,
    explicit: bool = False,
) -> ReanalysisResult:
    """重新排队一场直播的安全分段，同时保留所有人工成果。

    人工认领、审核、边界、草稿、阈值反馈、主题或成片存在时，整段
    保持不动。其余自动候选保留身份和关联重新评分；词典或模型变更可选择先
    重跑 ASR，但人工纠正过的转写永不被覆盖。
    """
    result = ReanalysisResult(session_id=session_id)
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if terminal_settlement_pending(db, session_id):
            result.skipped_active = 1
            return result
        segments = db.exec(
            select(RawSegment).where(RawSegment.session_id == session_id).order_by(RawSegment.seq.asc())
        ).all()
        if not segments:
            raise ValueError(f"录制会话不存在或没有分段: session_id={session_id}")

        tasks_by_segment = {
            task.segment_id: task
            for task in db.exec(select(SegmentTask).where(SegmentTask.session_id == session_id)).all()
        }
        active_tasks = [task for task in tasks_by_segment.values() if task_is_active(task)]
        if active_tasks:
            # 严禁部分重置：否则一部分任务被重排、另一部分仍在提交旧结果，会形成混合版本时间线。
            result.skipped_active = len(active_tasks)
            return result
        from app.analysis.segment_summary import request_segment_summary

        request_segment_summary(db, session_id, force=reason == "manual")

        for segment in segments:
            task = tasks_by_segment.get(segment.id)
            if segment_protection_reason(db, segment.id):
                result.preserved += 1
                continue

            transcript = db.exec(select(Transcript).where(Transcript.segment_id == segment.id)).first()
            rerun_asr = bool(retranscribe and transcript is not None and transcript.final_text_source != "manual")
            needs_asr = rerun_asr or transcript is None
            refinement_only = bool(retry_refinement and not needs_asr and refinement_needs_retry(db, transcript))
            if task is None:
                task = SegmentTask(
                    segment_id=segment.id,
                    session_id=session_id,
                    pipeline_key=make_pipeline_key(segment.id),
                )
            _reset_task(
                db, task, reason=reason, rerun_asr=needs_asr, refinement_only=refinement_only, explicit=explicit
            )
            if needs_asr:
                if rerun_asr and transcript is not None:
                    from app.analysis.source_history import withdraw_transcript

                    withdraw_transcript(db, transcript)
                    result.retranscribe += 1
                segment.status = SegmentStatus.RECORDED
            else:
                segment.status = SegmentStatus.TRANSCRIBED
            db.add(segment)
            db.add(task)
            result.queued += 1
    return result


@media_reference_scope()
def request_session_reanalysis(
    session_id: int,
    *,
    reason: str,
    retranscribe: bool = False,
    explicit: bool = False,
    db: Session | None = None,
) -> bool:
    """持久化场次重分析请求，等待当前尾段流水线稳定后执行。

    同一场次的重复请求会合并；只要任一请求要求重新转写，最终请求就保留该要求。
    纯录制场次仅接受明确的人工请求，其他场次可按房间配置或已有任务自动触发。
    """
    from app.db.entities import LiveRoom, RecordingSession

    reason = reason.strip()
    if not reason:
        raise ValueError("重分析原因不能为空")
    key = f"{_PENDING_KEY_PREFIX}{session_id}"
    with nullcontext(db) if db is not None else get_session() as db:
        recording = db.get(RecordingSession, session_id)
        if recording is None:
            raise ValueError(f"录制会话不存在: session_id={session_id}")
        if db.exec(select(RawSegment.id).where(RawSegment.session_id == session_id).limit(1)).first() is None:
            return False
        has_tasks = db.exec(select(SegmentTask.id).where(SegmentTask.session_id == session_id).limit(1)).first()
        room = db.get(LiveRoom, recording.room_id)
        if not explicit and has_tasks is not None and pipeline_disabled(db, session_id):
            return False
        if not explicit and has_tasks is None:
            from app.recording.intents import session_automation

            if room is None or not session_automation(db, session_id, room)[0]:
                return False

        existing = db.get(AppSetting, key)
        previous = _decode_pending_payload(existing.value if existing is not None else None)
        payload = {
            "version": _REQUEST_VERSION,
            "session_id": session_id,
            "reason": reason[:200],
            "retranscribe": bool(retranscribe or previous.get("retranscribe", False)),
            "retry_refinement": bool(explicit or previous.get("retry_refinement", False)),
            "requested_at": datetime.now(UTC).isoformat(),
        }
        if existing is None:
            existing = AppSetting(key=key, value=json.dumps(payload, ensure_ascii=False))
        else:
            existing.value = json.dumps(payload, ensure_ascii=False)
            existing.updated_at = datetime.now(UTC)
        db.add(existing)
        from app.analysis.session_summary import request_session_timeline_summary_in_session

        request_session_timeline_summary_in_session(
            db,
            session_id,
            reason=f"reanalysis:{reason}",
            force=True,
            renew_budget=explicit,
        )
    logger.info("场次重分析已登记 session={} reason={} retranscribe={}", session_id, reason, payload["retranscribe"])
    return True


def process_pending_session_reanalyses(*, limit: int = 4) -> list[ReanalysisResult]:
    """处理已经稳定的持久化场次重分析请求。

    转写或分析仍在排队、执行或等待重试时保持请求不动。执行成功后才删除标记，
    因此应用重启不会丢失下播后的最终跨分片分析。
    """
    with get_session() as db:
        rows = db.exec(
            select(AppSetting)
            .where(AppSetting.key_prefix(_PENDING_KEY_PREFIX))
            .order_by(AppSetting.updated_at.asc())
            .limit(max(1, limit))
        ).all()
        pending = [(row.key, row.value) for row in rows]

    completed: list[ReanalysisResult] = []
    for key, raw_payload in pending:
        payload = _decode_pending_payload(raw_payload)
        session_id = _session_id_from_pending(key, payload)
        if session_id is None:
            _delete_pending_request(key, raw_payload)
            logger.warning("已清理无效的场次重分析请求 key={}", key)
            continue
        # 现有请求只有显式操作会授予整理补做权限，合并请求时也保留该授权。
        explicit = payload.get("retry_refinement") is True
        if _session_analysis_unsettled(session_id, explicit=explicit):
            continue
        try:
            result = queue_session_reanalysis(
                session_id,
                reason=str(payload.get("reason") or "session_finalized"),
                retranscribe=bool(payload.get("retranscribe", False)),
                retry_refinement=explicit,
                explicit=explicit,
            )
        except ValueError as exc:
            _delete_pending_request(key, raw_payload)
            logger.warning("场次重分析请求不可执行并已清理 session={}: {}", session_id, exc)
            continue
        except SQLAlchemyError as exc:
            # 保留请求并排到队尾，让其它场次与流水线阶段继续执行。
            with get_session() as db:
                request = db.get(AppSetting, key)
                if request is not None:
                    request.updated_at = datetime.now(UTC)
                    db.add(request)
                error_key = f"session_reanalysis_error:{session_id}"
                failure = db.get(AppSetting, error_key) or AppSetting(key=error_key, value="")
                failure.value = json.dumps(
                    {"error": safe_exception_summary(exc, limit=500), "observed_at": datetime.now(UTC).isoformat()}
                )
                db.add(failure)
            logger.exception("场次重分析失败，保留请求并继续其它场次 session={}", session_id)
            continue
        if result.skipped_active:
            continue
        _delete_pending_request(key, raw_payload)
        completed.append(result)
        logger.info(
            "场次最终重分析已入队 session={} queued={} preserved={}",
            session_id,
            result.queued,
            result.preserved,
        )
    return completed


def detach_hotspot_candidate(db: Session, candidate_id: int | None) -> None:
    """显式清理业务对象时解除引用；重新分析流程不调用本函数。"""
    if candidate_id is None:
        return
    for hotspot in db.exec(select(HotspotEvent).where(HotspotEvent.candidate_id == candidate_id)).all():
        hotspot.candidate_id = None
        hotspot.updated_at = datetime.now(UTC)
        db.add(hotspot)
    db.flush()


def _reset_task(
    db: Session,
    task: SegmentTask,
    *,
    reason: str,
    rerun_asr: bool,
    refinement_only: bool = False,
    explicit: bool = False,
) -> None:
    """把非活跃任务重置到转写或分析队列。"""
    target = TaskStatus.QUEUED_FOR_TRANS if rerun_asr or refinement_only else TaskStatus.QUEUED_FOR_ANALYSIS
    task.stage = target
    task.pipeline_key = make_pipeline_key(task.segment_id)
    task.stage_key = make_stage_key(task.segment_id, target)
    task.failed_stage = None
    task.attempts = 0
    task.next_retry_at = None
    task.last_error = None
    task.error_is_permanent = False
    task.claimed_by = None
    task.claimed_at = None
    task.heartbeat_at = None
    task.lease_token = None
    task.started_at = None
    task.completed_at = None
    task.processing_time_ms = None
    task.total_elapsed_ms = None
    previous_context = event_first_context(task.context_json)
    task.context_json = json.dumps(
        {
            "reanalysis": {
                "reason": reason[:200],
                "analysis_version": TIMELINE_ANALYSIS_VERSION,
                "explicit": explicit,
                "retranscribe": rerun_asr,
                "refinement_only": refinement_only,
                "preserve_identity": True,
                "operation_id": uuid4().hex,
            }
        },
        ensure_ascii=False,
    )
    # 导入录播及已有事件流水线继续补全热点；历史分段任务保持自己的评分入口。
    if previous_context or is_local_session(task.session_id, db):
        task.context_json = update_event_first_context(
            task.context_json,
            analysis_pass="candidate",
            asr_mode="background" if rerun_asr else "completed",
            asr_evidence_state="pending" if rerun_asr else previous_context.get("asr_evidence_state"),
        )
    record_queue_entry(task)


def session_pipeline_pending(session_id: int) -> bool:
    """一次查询本场仍可自动推进的分析、渲染和投稿，不等待人工操作。"""
    stages = _UNSETTLED_ANALYSIS_STAGES | {
        TaskStatus.CANDIDATE_CREATED,
        TaskStatus.APPROVED,
        TaskStatus.QUEUED_FOR_RENDER,
        TaskStatus.RENDERING,
        TaskStatus.RENDERED,
        TaskStatus.QUEUED_FOR_PUBLISH,
        TaskStatus.PUBLISHING,
    }
    request = select(AppSetting.key).where(AppSetting.key == f"{_PENDING_KEY_PREFIX}{session_id}").exists()
    tasks = (
        select(SegmentTask.id)
        .where(
            SegmentTask.session_id == session_id,
            SegmentTask.stage.in_(stages)
            | (
                SegmentTask.stage.in_([TaskStatus.TRANSIENT_FAILED, TaskStatus.STALE])
                & SegmentTask.failed_stage.in_(stages)
            ),
        )
        .exists()
    )
    with get_session() as db:
        return bool(db.exec(select(request | tasks)).one())


def _session_analysis_unsettled(session_id: int, *, explicit: bool = False) -> bool:
    """检查场次是否仍有正在提交转写或分析结果的任务。"""
    with get_session() as db:
        if terminal_settlement_pending(db, session_id):
            return True
        # 自动分析关闭时，未被领取的登记和已提交的转写无法自行推进，允许明确的新请求接管。
        take_over = False
        if explicit:
            from app.db.entities import LiveRoom, RecordingSession
            from app.recording.intents import session_automation

            recording = db.get(RecordingSession, session_id)
            room = db.get(LiveRoom, recording.room_id) if recording and recording.room_id else None
            take_over = pipeline_disabled(db, session_id) or (
                room is not None and not session_automation(db, session_id, room)[0]
            )
        tasks = db.exec(select(SegmentTask).where(SegmentTask.session_id == session_id)).all()
    for task in tasks:
        if task.claimed_by is not None or task.lease_token is not None:
            return True
        if take_over and task.stage in {TaskStatus.RECORDED, TaskStatus.TRANSCRIBED}:
            continue
        if task.stage in _UNSETTLED_ANALYSIS_STAGES:
            return True
        if task.stage == TaskStatus.TRANSIENT_FAILED and task.failed_stage in _RESULT_WRITING_STAGES:
            return True
        if task.stage == TaskStatus.STALE and (
            task.failed_stage is None or task.failed_stage in _RESULT_WRITING_STAGES
        ):
            return True
    return False


def _decode_pending_payload(raw: str | None) -> dict[str, object]:
    """校验重分析请求；未携带人工补做授权的已登记请求保持原语义。"""
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(payload, dict) or set(payload) not in (_REQUEST_FIELDS, _REFINEMENT_REQUEST_FIELDS):
        return {}
    if payload["version"] != _REQUEST_VERSION:
        return {}
    if not isinstance(payload["session_id"], int) or isinstance(payload["session_id"], bool):
        return {}
    if not isinstance(payload["reason"], str) or not payload["reason"]:
        return {}
    if not isinstance(payload["retranscribe"], bool):
        return {}
    if "retry_refinement" in payload and not isinstance(payload["retry_refinement"], bool):
        return {}
    if not isinstance(payload["requested_at"], str) or not payload["requested_at"]:
        return {}
    return payload


def _session_id_from_pending(key: str, payload: dict[str, object]) -> int | None:
    value = payload.get("session_id")
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    if key != f"{_PENDING_KEY_PREFIX}{value}":
        return None
    return value


def _delete_pending_request(key: str, expected_payload: str) -> None:
    with get_session() as db:
        db.exec(delete(AppSetting).where(AppSetting.key == key, AppSetting.value == expected_payload))
