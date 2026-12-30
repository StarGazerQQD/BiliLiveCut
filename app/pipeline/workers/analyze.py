"""分析阶段 Worker — compute/commit 真正分离。

analyze_compute 只做热点检测与旧分段评分计算, 不创建 ORM 对象, 不写 DB。
commit_highlight 在租约保护下先提交热点事实，再于事务外评分并原子提交 Candidate/Event。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, PositiveInt
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError as _IntegrityError
from sqlmodel import Session, select

from app.analysis import audio as audio_mod
from app.analysis.editorial_review_sources import MediaWindow, media_validation_scope, retains_current_review
from app.analysis.keywords import match_keywords
from app.analysis.media_validation_windows import (
    event_result_windows,
    hotspot_media_windows,
    reanalysis_media_windows,
    segment_result_windows,
    target_media_windows,
)
from app.analysis.model_execution import ModelCallBudget
from app.analysis.reanalysis_targets import ReanalysisTarget, target_fingerprint, target_media_bounds, target_protection
from app.analysis.room_config import room_highlight_keywords
from app.analysis.source_policy import session_danmaku_lag_s
from app.analysis.timeline import datetime_epoch
from app.analysis.transcript_windows import TranscriptWindowCache
from app.analysis.transcription.content import refined_transcript_text
from app.analysis.transcription.timing import stored_sentences
from app.core.cancellation import OperationCancelledError, check_cancellation, check_shutdown
from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.core.paths import resolve_storage_path
from app.core.process_control import ProcessCancelledError
from app.core.runtime_settings import configured_task
from app.core.sanitize import safe_exception_summary, sanitize_diagnostic
from app.db.candidate_origin import is_chronicle_candidate
from app.db.entities import (
    CandidateStatus,
    HighlightCandidate,
    HighlightEvent,
    HotspotEvent,
    HotspotStatus,
    LiveRoom,
    RawSegment,
    RecordingSession,
    ReviewStatus,
    SegmentStatus,
    SegmentTask,
    SessionStatus,
    SystemLog,
    TaskStatus,
    Transcript,
)
from app.db.notifications import log_after_commit
from app.db.session import get_session
from app.models import balance_pause
from app.pipeline.highlight_plugins import build_highlight_scoring_request
from app.pipeline.lease import LeaseLostError, TaskLease, still_owns_lease
from app.pipeline.stage_result import enqueue_next, mark_completed, mark_failed, requeue_interrupted
from app.pipeline.task_context import event_first_context, update_event_first_context
from app.plugins.highlight import HighlightDispatch
from app.plugins.manager import plugin_manager
from app.recording.source_location import recorded_segment_end

_logger = logging.getLogger(__name__)


class HighlightDecision(StrEnum):
    """分析结果决策类型。"""

    CANDIDATE = "candidate"
    BELOW_THRESHOLD = "below_threshold"
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"
    SIGNAL_PASS = "signal_pass"
    EVENT_PASS = "event_pass"


class _EventCandidateCheckpoint(BaseModel):
    """已提交候选的来源和人工状态快照，恢复时仍须重新核验。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    target: ReanalysisTarget
    score: float


class _EventBatchCheckpoint(BaseModel):
    """原任务持有的有限事件重试进度；已提交候选继续由该任务承接。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    version: Literal[1] = 1
    remaining_ids: list[PositiveInt]
    candidates: list[_EventCandidateCheckpoint] = Field(default_factory=list)


def _event_batch_checkpoint(task: SegmentTask) -> _EventBatchCheckpoint | None:
    value = event_first_context(task.context_json).get("event_analysis_v1")
    return _EventBatchCheckpoint.model_validate(value) if value is not None else None


def _canonical_event_ids(db: Session, identities: set[int], session_id: int) -> set[int]:
    from app.analysis.hotspot_lifecycle import resolve_merged_hotspot_event

    result: set[int] = set()
    for event_id in identities:
        event = db.get(HotspotEvent, event_id)
        if event is None or event.session_id != session_id:
            continue
        current = resolve_merged_hotspot_event(db, event)
        if current.id is not None and current.status == HotspotStatus.CONFIRMED:
            result.add(current.id)
    return result


def _candidate_checkpoint(
    db: Session, task: SegmentTask, candidate_id: int, event_id: int, score: float
) -> _EventCandidateCheckpoint:
    candidate = db.get(HighlightCandidate, candidate_id)
    event = db.get(HighlightEvent, event_id)
    hotspot = db.exec(select(HotspotEvent).where(HotspotEvent.candidate_id == candidate_id)).one()
    if candidate is None or event is None or event.segment_id is None or hotspot.id is None:
        raise ValueError("事件候选缺少恢复所需的来源身份")
    # 使用实际持久化后的时间表示，避免 SQLite 时区序列化造成虚假失效。
    for row in (candidate, event, hotspot):
        db.refresh(row)
    target = ReanalysisTarget(
        key=f"hotspot:{hotspot.id}",
        kind="hotspot",
        source_id=hotspot.id,
        session_id=task.session_id,
        segment_id=event.segment_id,
        peak_ts=hotspot.peak_ts,
        candidate_id=candidate_id,
        event_id=event_id,
    )
    return _EventCandidateCheckpoint(
        target=target.model_copy(update={"fingerprint": target_fingerprint(db, target, own_task_id=task.id)}),
        score=score,
    )


def _resume_event_candidates(
    db: Session, task: SegmentTask, progress: _EventBatchCheckpoint | None
) -> list[_EventCandidateCheckpoint]:
    from app.analysis.editorial_review_sources import media_snapshot_is_current

    if progress is None:
        return []
    valid: list[_EventCandidateCheckpoint] = []
    for saved in progress.candidates:
        target = saved.target
        if target.session_id != task.session_id:
            raise ValueError("事件候选恢复快照与任务场次不一致")
        if target_protection(db, target, own_task_id=task.id) is not None:
            continue
        lower, upper = target_media_bounds(db, target)
        if (
            media_snapshot_is_current(db, task.session_id, start=lower, end=upper)
            and target_fingerprint(db, target, own_task_id=task.id) == target.fingerprint
        ):
            valid.append(saved)
            continue
        candidate = db.get(HighlightCandidate, target.candidate_id)
        event = db.get(HighlightEvent, target.event_id)
        if candidate is not None and event is not None:
            candidate.status = CandidateStatus.PENDING
            event.review_status = ReviewStatus.PENDING
            event.review_reason = "分析恢复时来源已变化，需要重新分析或人工复核"
            db.add(candidate)
            db.add(event)
    return valid


def _set_checkpoint_candidate(
    task: SegmentTask, progress: _EventBatchCheckpoint | None, candidates: list[_EventCandidateCheckpoint]
) -> _EventCandidateCheckpoint | None:
    primary = max(candidates, key=lambda item: item.score) if candidates else None
    if primary is not None:
        task.candidate_id, task.event_id = primary.target.candidate_id, primary.target.event_id
    elif progress is not None and any(
        task.candidate_id == item.target.candidate_id and task.event_id == item.target.event_id
        for item in progress.candidates
    ):
        task.candidate_id, task.event_id = None, None
    return primary


@dataclass(frozen=True)
class HighlightDraft:
    """纯计算产物 — 不包含任何 ORM 对象, 不可变。"""

    segment_id: int
    session_id: int
    room_id: int | None
    decision: HighlightDecision
    score: float | None
    rule_score: float
    llm_score: float
    highlight_score: float
    start_ts: str | None
    end_ts: str | None
    peak_ts: str | None
    reason: str | None
    dedup_hash: str | None
    features_json: str
    initial_status: str
    config_hash: str
    highlight_plugin: dict[str, object] | None


def _dispatch_payload(dispatch: HighlightDispatch | None) -> dict[str, object] | None:
    """把插件调度结果转换为稳定 JSON 元数据。"""
    if dispatch is None:
        return None
    payload: dict[str, object] = {"plugin_id": dispatch.plugin_id}
    if dispatch.prediction is not None:
        payload["prediction"] = dispatch.prediction.to_dict()
    if dispatch.error is not None:
        payload["error"] = sanitize_diagnostic(dispatch.error)
    return payload


def _effective_primary_score(rule_score: float, dispatch: HighlightDispatch | None) -> float:
    """仅让成功的 Champion 结果替换规则主评分。"""
    prediction = dispatch.prediction if dispatch is not None else None
    if prediction is not None and prediction.uses_champion:
        assert prediction.champion_probability is not None
        return prediction.champion_probability
    return rule_score


def _merge_plugin_metadata(features_json: str, plugin_payload: dict[str, object] | None) -> str:
    """把插件版本、概率和回退原因写入候选特征。"""
    if plugin_payload is None:
        return features_json
    try:
        payload = json.loads(features_json)
    except (json.JSONDecodeError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload["highlight_plugin"] = plugin_payload
    return json.dumps(payload, ensure_ascii=False, allow_nan=False)


def _record_plugin_dispatch(db: Session, compute_result: dict[str, Any]) -> None:
    """在 commit 事务中记录一次插件预测或规则回退。"""
    raw = compute_result.get("highlight_plugin")
    if not isinstance(raw, dict):
        return
    prediction = raw.get("prediction")
    error = raw.get("error")
    if isinstance(prediction, dict) and prediction.get("requested_mode") == "off" and error is None:
        return
    context = dict(raw)
    if isinstance(error, str):
        context["error"] = sanitize_diagnostic(error)
    context.update(
        {
            "segment_id": compute_result.get("segment_id"),
            "session_id": compute_result.get("session_id"),
            "rule_score": compute_result.get("rule_score"),
            "final_score": compute_result.get("highlight_score"),
        }
    )
    db.add(
        SystemLog(
            level="WARNING" if error else "INFO",
            module="plugins",
            room_id=compute_result.get("room_id"),
            event="highlight_scoring_fallback" if error else "highlight_scoring_prediction",
            message="高光评分插件不可用，已回退规则评分" if error else "高光评分插件预测完成",
            context_json=json.dumps(context, ensure_ascii=False, allow_nan=False),
        )
    )


@configured_task
def analyze_compute(task_id: int, *, lease: TaskLease | None = None) -> dict[str, Any]:
    """仅执行分析计算, 不写 DB, 不创建 Candidate/Event。

    返回结构化决策: HighlightDecision + 必要上下文数据。

    :param task_id: SegmentTask ID。
    :param lease: 调度器授予此次执行的身份。
    :returns: 纯计算产物 dict, decision 字段明确表示决策类型。
    """
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        if task is None:
            return {"error": "task not found", "decision": HighlightDecision.SKIPPED}
        segment_id = task.segment_id
        if lease is not None:
            if lease.task_id != task_id or not still_owns_lease(db, lease):
                raise LeaseLostError(f"任务领取身份已更新: task={task_id}")
        elif task.id is not None and task.claimed_by and task.lease_token:
            lease = TaskLease(task.id, task.claimed_by, task.lease_token, task.stage)
        analysis_pass = event_first_context(task.context_json).get("analysis_pass")
        segment = db.get(RawSegment, segment_id)
        if segment is not None and segment.session_id != task.session_id:
            return {
                "error": (
                    f"任务来源不一致: task={task_id} session={task.session_id},"
                    f" segment={segment_id} session={segment.session_id}"
                ),
                "decision": HighlightDecision.SKIPPED,
                "segment_id": segment_id,
            }
        if segment is None:
            return {"error": "segment not found", "decision": HighlightDecision.SKIPPED, "segment_id": segment_id}
        session_id = segment.session_id
        file_path = segment.file_path
        reanalysis = _json_object(task.context_json).get("reanalysis")
        checkpoint = _event_batch_checkpoint(task)

    if isinstance(reanalysis, dict) and reanalysis.get("preserve_identity") is True:
        from app.analysis.editorial_reanalysis import compute_reanalysis
        from app.analysis.reanalysis_targets import list_reanalysis_targets

        with get_session() as db:
            targets = list_reanalysis_targets(db, session_id, own_task_id=task_id, segment_id=segment_id)
        if targets:
            # 升级前已排队的任务没有操作编号，同一旧任务在重启后仍使用首次分配的额度。
            operation_id = reanalysis.get("operation_id")
            if operation_id is None:
                operation_id = uuid5(
                    NAMESPACE_URL, f"bililivecut:legacy-reanalysis:{session_id}:{segment_id}:{task_id}"
                ).hex

            def is_current(db: Session) -> bool:
                if lease is not None:
                    return still_owns_lease(db, lease)
                current = db.get(SegmentTask, task_id)
                return (
                    current is not None
                    and current.claimed_by is None
                    and current.lease_token is None
                    and current.stage == task.stage
                    and _json_object(current.context_json).get("reanalysis") == reanalysis
                )

            def require_current(db: Session) -> None:
                if not is_current(db):
                    raise LeaseLostError(f"重评任务领取身份已更新: task={task_id}")

            def reanalysis_cancelled() -> bool:
                with get_session() as db:
                    return not is_current(db)

            return {
                "segment_id": segment_id,
                "session_id": session_id,
                "reanalysis_results": compute_reanalysis(
                    targets,
                    cancelled=reanalysis_cancelled,
                    own_task_id=task_id,
                    operation_id=operation_id,
                    guard=require_current,
                ),
            }

    if checkpoint is not None:
        return {"decision": HighlightDecision.EVENT_PASS, "segment_id": segment_id, "session_id": session_id}

    file_path = str(resolve_storage_path(file_path))
    audio_features: audio_mod.AudioFeatures | None = None
    try:
        audio_features = audio_mod.analyze_audio(file_path)
    except (OperationCancelledError, ProcessCancelledError):
        raise
    except (OSError, RuntimeError) as exc:
        _logger.warning("hotspot_audio_unavailable: segment=%s error=%s", segment_id, exc)

    hotspot_payloads: list[dict[str, object]] = []
    try:
        from app.analysis.hotspot_detector import detect_segment_hotspots, log_hotspot_detection

        hotspot_drafts = detect_segment_hotspots(segment_id, audio_features=audio_features)
        log_hotspot_detection(segment_id, hotspot_drafts)
        hotspot_payloads = [draft.to_payload() for draft in hotspot_drafts]
    except (OperationCancelledError, ProcessCancelledError):
        raise
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _logger.exception("hotspot_detection_failed: segment=%s error=%s", segment_id, exc)

    if analysis_pass == "detect":
        return {
            "decision": HighlightDecision.SIGNAL_PASS,
            "segment_id": segment_id,
            "session_id": session_id,
            "hotspot_drafts": hotspot_payloads,
        }

    if analysis_pass == "candidate":
        return {
            "decision": HighlightDecision.EVENT_PASS,
            "segment_id": segment_id,
            "session_id": session_id,
            "hotspot_drafts": hotspot_payloads,
            "event_audio_features": audio_features,
        }

    try:
        draft = _score_segment_drafts(segment_id, audio_features=audio_features, lease=lease)
    except ValueError as exc:
        return {
            "error": safe_exception_summary(exc),
            "decision": HighlightDecision.SKIPPED,
            "segment_id": segment_id,
            "session_id": session_id,
            "hotspot_drafts": hotspot_payloads,
        }

    if draft is None:
        return {
            "decision": HighlightDecision.BELOW_THRESHOLD,
            "segment_id": segment_id,
            "session_id": session_id,
            "hotspot_drafts": hotspot_payloads,
        }

    # draft 包含 decision 字段 (CANDIDATE / DUPLICATE)
    draft["hotspot_drafts"] = hotspot_payloads
    return draft


@media_reference_scope()
def commit_highlight(lease: TaskLease, compute_result: dict[str, Any], ms: int) -> None:
    """在写事务前核对文件，再以租约和来源快照提交分析结果。"""
    check_cancellation()
    started = time.monotonic()
    with media_validation_scope(
        task_id=lease.task_id, load_windows=lambda db: _computed_media_windows(db, compute_result)
    ):
        session_id = _commit_highlight(lease, compute_result, ms)
    if session_id is not None:
        # 来源预检只覆盖对应事务；模型计算必须读取提交后的实时证据。
        budgets: dict[int, ModelCallBudget] = {}
        try:
            results = _score_pending_hotspot_events(
                session_id,
                audio_features=compute_result.get("event_audio_features"),
                audio_segment_id=compute_result.get("segment_id", 0),
                budgets=budgets,
                lease=lease,
            )
            _commit_event_analysis(lease, results, ms + int((time.monotonic() - started) * 1000), budgets)
        except LeaseLostError:
            _logger.warning("stale_result_discarded: highlight task=%s 已失去租约", lease.task_id)


def _computed_media_windows(db: Session, result: Mapping[str, object]) -> list[MediaWindow]:
    from app.analysis.editorial_reanalysis import ReanalysisDraft

    if "reanalysis_results" in result:
        drafts = result["reanalysis_results"]
        if not isinstance(drafts, list) or any(not isinstance(item, ReanalysisDraft) for item in drafts):
            raise ValueError("流水线重分析结果格式无效")
        return reanalysis_media_windows(db, drafts)
    return segment_result_windows(db, result)


def _commit_highlight(lease: TaskLease, compute_result: dict[str, Any], ms: int) -> int | None:
    """租约内提交热点事实，在事务外计算编辑结果，再原子提交候选及任务。

    决策分支:
    - BELOW_THRESHOLD: _mark_scored + 推进 Task 到 COMPLETED
    - DUPLICATE: _mark_scored + 推进 Task 到 COMPLETED
    - CANDIDATE: 幂等创建 Candidate + Event + 推进 Task
    - SKIPPED: 推进 Task 到 COMPLETED (记录原因)

    :param lease: 任务租约。
    :param compute_result: analyze_compute 的输出。
    :param ms: 处理耗时 (毫秒)。
    """
    segment_id = compute_result.get("segment_id", 0)
    decision = compute_result.get("decision", HighlightDecision.SKIPPED)

    try:
        with get_session() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            if not still_owns_lease(db, lease):
                raise LeaseLostError()

            check_shutdown()
            task = db.get(SegmentTask, lease.task_id)
            if task is None:
                return
            result_session_id = compute_result.get("session_id", task.session_id)
            segment = db.get(RawSegment, task.segment_id)
            if (
                segment_id != task.segment_id
                or result_session_id != task.session_id
                or segment is None
                or segment.session_id != task.session_id
            ):
                mark_failed(task, "highlight compute result source mismatch", permanent=True)
                db.add(task)
                db.commit()
                return
            if "reanalysis_results" in compute_result:
                _commit_pipeline_reanalysis(db, task, compute_result["reanalysis_results"], ms)
                return
            retained_peaks: set[float] = set()
            if not _store_segment_editorial(db, segment_id, compute_result, retained_peaks):
                mark_failed(task, "编辑判断输入或配置已变化，等待重新计算", permanent=False)
                db.add(task)
                db.commit()
                return
            raw_hotspots = compute_result.get("hotspot_drafts", [])
            if not isinstance(raw_hotspots, list) or not all(isinstance(item, Mapping) for item in raw_hotspots):
                mark_failed(task, "invalid hotspot compute result", permanent=True)
                db.add(task)
                db.commit()
                return
            from app.analysis.hotspot_detector import persist_provisional_hotspots

            persist_provisional_hotspots(
                db,
                raw_hotspots,
                expected_session_id=task.session_id,
                observed_through=segment.end_ts,
            )

            if decision == HighlightDecision.SIGNAL_PASS:
                attention_windows = _build_hotspot_attention_windows(segment, raw_hotspots)
                has_attention = settings.hotspot_asr_enabled and bool(attention_windows)
                task.context_json = update_event_first_context(
                    task.context_json,
                    analysis_pass="candidate",
                    asr_mode="hotspot" if has_attention else "background",
                    asr_evidence_state="pending",
                    attention_windows=attention_windows if has_attention else [],
                    detector_completed_at=time.time(),
                )
                task.priority = _next_asr_priority(db, task.session_id, hotspot=has_attention)
                task.processing_time_ms = ms
                enqueue_next(task, TaskStatus.QUEUED_FOR_TRANS)
                db.add(task)
                db.commit()
                _logger.info(
                    "signal_pass_committed segment=%s hotspots=%s attention=%s next_priority=%s",
                    segment_id,
                    len(raw_hotspots),
                    len(attention_windows),
                    task.priority,
                )
                return

            if decision == HighlightDecision.EVENT_PASS:
                # 首次模型判断必须读取本轮已提交的事实，避免新增 ASR 使自己的草稿失效。
                db.commit()
                return task.session_id
            _record_plugin_dispatch(db, compute_result)

            # ── BELOW_THRESHOLD ──────────────────────────
            if decision == HighlightDecision.BELOW_THRESHOLD:
                _logger.info("analyze_below_threshold: segment=%s", segment_id)
                _mark_scored_in_db(db, segment_id)
                mark_completed(task, ms)
                enqueue_next(task, TaskStatus.COMPLETED)
                db.add(task)
                db.commit()
                return

            # ── DUPLICATE ────────────────────────────────
            if decision == HighlightDecision.DUPLICATE:
                _logger.info(
                    "analyze_duplicate: segment=%s dedup_hash=%s",
                    segment_id,
                    compute_result.get("dedup_hash"),
                )
                _mark_scored_in_db(db, segment_id)
                mark_completed(task, ms)
                enqueue_next(task, TaskStatus.COMPLETED)
                db.add(task)
                db.commit()
                return

            # ── SKIPPED ──────────────────────────────────
            if decision == HighlightDecision.SKIPPED:
                reason = compute_result.get("error", compute_result.get("reason", "skipped"))
                _logger.info("analyze_skipped: segment=%s reason=%s", segment_id, reason)
                _mark_scored_in_db(db, segment_id)
                mark_completed(task, ms)
                enqueue_next(task, TaskStatus.COMPLETED)
                db.add(task)
                db.commit()
                return

            # ── CANDIDATE: 同一租约内幂等创建一个或多个 Candidate ─────
            drafts = [compute_result]
            additional = compute_result.get("additional_candidates", [])
            if isinstance(additional, list):
                drafts.extend(item for item in additional if isinstance(item, dict))

            created: list[tuple[int, int]] = []
            from app.analysis.scoring_config import get_scoring_config

            scoring_config = get_scoring_config()
            for draft in drafts:
                if (
                    draft.get("decision") != HighlightDecision.CANDIDATE
                    or draft.get("segment_id", segment_id) != segment_id
                    or draft.get("session_id", task.session_id) != task.session_id
                    or (retained_peaks and datetime_epoch(draft["peak_ts"]) in retained_peaks)
                ):
                    continue
                dedup_hash = draft.get("dedup_hash") or _draft_dedup_hash(draft)
                if _draft_clusters_existing(
                    db,
                    draft,
                    dedup_hash=dedup_hash,
                    cooldown_s=scoring_config.cooldown_s,
                    iou_threshold=scoring_config.iou_threshold,
                ):
                    _logger.info(
                        "analyze_candidate_cluster_suppressed: segment=%s dedup_hash=%s",
                        segment_id,
                        dedup_hash[:16],
                    )
                    continue
                candidate = _get_or_create_candidate(
                    db,
                    dedup_hash,
                    draft["session_id"],
                    draft["peak_ts"],
                    draft["start_ts"],
                    draft["end_ts"],
                    draft["rule_score"],
                    draft.get("llm_score", 0.0),
                    draft["highlight_score"],
                    draft.get("features_json", "{}"),
                    draft.get("reason", ""),
                    draft.get("initial_status", CandidateStatus.PENDING),
                    live_task=task,
                )
                cid = candidate.id
                if cid is None:
                    raise RuntimeError("候选创建后缺少主键")
                event_id = _get_or_create_event(
                    db,
                    cid,
                    draft["session_id"],
                    draft["start_ts"],
                    draft["end_ts"],
                    draft["rule_score"],
                    draft.get("llm_score", 0.0),
                    draft["highlight_score"],
                    draft.get("features_json", "{}"),
                    draft.get("reason", ""),
                    segment_id=segment_id,
                    asr_text=draft.get("asr_text"),
                )
                created.append((cid, event_id))

            if not created:
                _mark_scored_in_db(db, segment_id)
                mark_completed(task, ms)
                enqueue_next(task, TaskStatus.COMPLETED)
                db.add(task)
                db.commit()
                return

            cid, event_id = created[0]
            log_after_commit(
                db,
                partial(
                    _logger.info,
                    "analyze_candidates_committed: segment=%s count=%s primary=%s",
                    segment_id,
                    len(created),
                    cid,
                ),
            )

            mark_completed(task, ms)
            enqueue_next(task, TaskStatus.CANDIDATE_CREATED, candidate_id=cid, event_id=event_id)
            db.add(task)
            db.commit()

    except LeaseLostError:
        _logger.warning("stale_result_discarded: highlight task=%s 已失去租约", lease.task_id)


def _commit_pipeline_reanalysis(db: Session, task: SegmentTask, drafts: object, ms: int) -> None:
    """复用当前分析租约提交原位重评，并保留任务的候选、事件身份。"""
    from app.analysis.editorial_reanalysis import ReanalysisDraft, commit_reanalysis

    if not isinstance(drafts, list) or not all(isinstance(item, ReanalysisDraft) for item in drafts):
        raise ValueError("流水线重分析缺少合法计算结果")
    if any(item.target.session_id != task.session_id or item.target.segment_id != task.segment_id for item in drafts):
        raise ValueError("流水线重分析结果来源不一致")
    outcome = commit_reanalysis(db, drafts, own_task_id=task.id)
    context = _json_object(task.context_json)
    context["reanalysis"]["result"] = outcome
    context["reanalysis"]["preserve_identity"] = False
    task.context_json = json.dumps(context, ensure_ascii=False, allow_nan=False)
    choices = db.exec(
        select(HighlightCandidate, HighlightEvent)
        .join(
            HighlightEvent,
            HighlightEvent.candidate_id == HighlightCandidate.id,
        )
        .where(
            HighlightEvent.segment_id == task.segment_id,
            ~is_chronicle_candidate(),
            HighlightCandidate.status.in_([CandidateStatus.PENDING, CandidateStatus.APPROVED]),
        )
        .order_by(HighlightCandidate.highlight_score.desc(), HighlightCandidate.id)
    ).all()
    _mark_scored_in_db(db, task.segment_id)
    mark_completed(task, ms)
    if choices:
        candidate, event = choices[0]
        enqueue_next(task, TaskStatus.CANDIDATE_CREATED, candidate_id=candidate.id, event_id=event.id)
    else:
        enqueue_next(task, TaskStatus.COMPLETED)
    db.add(task)


def _commit_event_analysis(
    lease: TaskLease, raw_results: list[object], ms: int, operation_budgets: object = None
) -> None:
    """同一租约内有限重算，稳定结果与剩余事件的原任务重试进度原子提交。"""
    from app.analysis.clip_scorer import pending_hotspot_event_ids

    started = time.monotonic()
    results = raw_results
    budgets = {
        item["event_id"]: item["model_budget"]
        for item in raw_results
        if isinstance(item, Mapping) and isinstance(item.get("model_budget"), ModelCallBudget)
    }
    if isinstance(operation_budgets, dict):
        budgets.update(
            (event_id, budget)
            for event_id, budget in operation_budgets.items()
            if type(event_id) is int and isinstance(budget, ModelCallBudget)
        )
    with get_session() as db:
        if not still_owns_lease(db, lease):
            raise LeaseLostError()
        task = db.get(SegmentTask, lease.task_id)
        if task is None:
            raise LeaseLostError()
        progress = _event_batch_checkpoint(task)
        admitted = set(progress.remaining_ids) if progress is not None else set(budgets)
        if progress is None and not admitted and operation_budgets is None:
            admitted = set(_unscored_confirmed_event_ids(db, task.session_id, exclude=set()))
    for attempt in range(2):
        check_cancellation()
        with (
            media_validation_scope(
                task_id=lease.task_id,
                load_windows=partial(
                    _event_batch_media_windows,
                    task_id=lease.task_id,
                    results=results,
                    admitted=admitted,
                    progress=progress,
                ),
            ),
            get_session(operation="event_analysis_commit", task_id=lease.task_id) as db,
        ):
            connection = db.connection()
            if connection.dialect.name == "sqlite":
                # legacy SQLite SELECT 不开启事务；必须先 BEGIN，避免首个 SAVEPOINT
                # 释放时独立提交，导致整批 rollback 仍残留候选。
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            if not still_owns_lease(db, lease):
                raise LeaseLostError()
            check_shutdown()
            task = db.get(SegmentTask, lease.task_id)
            if task is None:
                raise LeaseLostError()
            session_id = task.session_id
            carried = _resume_event_candidates(db, task, progress)
            created, processed = _commit_event_clip_results(db, task, results)
            current_admitted = _canonical_event_ids(db, admitted, session_id)
            remaining = _unscored_confirmed_event_ids(db, session_id, exclude=processed, admitted=current_admitted)
            db.flush()
            snapshots = [_candidate_checkpoint(db, task, *item) for item in created]
            combined = list({item.target.candidate_id: item for item in [*carried, *snapshots]}.values())
            if not remaining:
                task.context_json = update_event_first_context(task.context_json, event_analysis_v1=None)
                _mark_scored_in_db(db, task.segment_id)
                mark_completed(task, ms + int((time.monotonic() - started) * 1000))
                primary = _set_checkpoint_candidate(task, progress, combined)
                if primary is not None:
                    enqueue_next(task, TaskStatus.CANDIDATE_CREATED)
                else:
                    enqueue_next(task, TaskStatus.COMPLETED)
                db.add(task)
                return
            if attempt == 1:
                task.context_json = update_event_first_context(
                    task.context_json,
                    event_analysis_v1=_EventBatchCheckpoint(remaining_ids=remaining, candidates=combined).model_dump(
                        mode="json"
                    ),
                )
                _set_checkpoint_candidate(task, progress, combined)
                mark_failed(task, "热点证据在提交期间变化，等待重新分析", permanent=False)
                task.processing_time_ms = ms + int((time.monotonic() - started) * 1000)
                db.add(task)
                return
            # 首次仅重算实际失效的对象；第二次仍变化时持久保留本轮稳定结果。
            db.rollback()
        # 计算必须在事务之外；最多立即重算一次，持续变化交给原有有界重试。
        previous = {
            item["event_id"]: item
            for item in results
            if isinstance(item, Mapping) and type(item.get("event_id")) is int
        }
        with get_session() as db:
            deferred_ids = _canonical_event_ids(
                db, {event_id for event_id, item in previous.items() if item.get("deferred") is True}, session_id
            )
        results = []
        for event_id in pending_hotspot_event_ids(session_id):
            if event_id not in current_admitted:
                continue
            if event_id in deferred_ids:
                results.append(
                    {
                        "event_id": event_id,
                        "model_budget": _event_model_budget(event_id, budgets, lease),
                        "deferred": True,
                    }
                )
                continue
            result = _reusable_event_result(previous.get(event_id), event_id, lease)
            if result is None:
                result = _compute_pending_event(event_id, budget=_event_model_budget(event_id, budgets, lease))
            if result is not None:
                results.append(result)


def _event_batch_media_windows(
    db: Session,
    task_id: int,
    results: list[object],
    admitted: set[int],
    progress: _EventBatchCheckpoint | None,
) -> list[MediaWindow]:
    task = db.get(SegmentTask, task_id)
    if task is None:
        return []
    windows = event_result_windows(db, results, checkpoints=True)
    windows.extend(hotspot_media_windows(db, _canonical_event_ids(db, admitted, task.session_id), checkpoints=True))
    if progress is not None:
        for saved in progress.candidates:
            windows.extend(target_media_windows(db, saved.target))
    return windows


def _reusable_event_result(previous: object, event_id: int, lease: TaskLease) -> dict[str, object] | None:
    """整批回滚后复用未变化草稿，仍核对租约、身份、解释、编辑输入及成片策略。"""
    from app.analysis.clip_scorer import EventClipDraft, validate_event_clip_draft
    from app.analysis.editorial_review import EditorialReviewDraft
    from app.analysis.editorial_review_sources import event_review_is_current
    from app.analysis.event_enricher import EventEnrichmentDraft

    if not isinstance(previous, dict) or previous.get("event_id") != event_id:
        return None
    clip = previous.get("clip_draft")
    review = previous.get("review")
    enrichment = previous.get("enrichment")
    if not isinstance(clip, EventClipDraft) or not isinstance(review, EditorialReviewDraft):
        return None
    if clip.hotspot_event_id != event_id:
        return None
    if enrichment is not None and (
        not isinstance(enrichment, EventEnrichmentDraft)
        or enrichment.event_id != event_id
        or enrichment.bundle_fingerprint != clip.bundle_fingerprint
    ):
        return None
    metadata = _json_object(clip.features_json).get("editorial_review")
    if not review.matches_metadata(metadata):
        return None
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN")
        if not still_owns_lease(db, lease):
            raise LeaseLostError()
        task = db.get(SegmentTask, lease.task_id)
        if task is None or clip.session_id != task.session_id:
            return None
        if validate_event_clip_draft(db, clip, enrichment=enrichment, review=review) is None:
            return None
        if not event_review_is_current(db, event_id, review):
            return None
    return previous


def _compute_event_clip_result(
    event_id: int,
    *,
    audio_features: audio_mod.AudioFeatures | None = None,
    audio_segment_id: int | None = None,
    budget: ModelCallBudget | None = None,
    expected_candidate_id: int | None = None,
    force: bool = False,
) -> dict[str, object] | None:
    """在事务外补全并评分；证据变化最多立即重算一次，持续变化交给任务重试。"""
    from app.analysis import llm
    from app.analysis.clip_scorer import compute_hotspot_clip_draft
    from app.analysis.editorial_review_sources import compute_event_review
    from app.analysis.event_enricher import (
        EventEvidenceChangedError,
        EventTargetUnavailableError,
        build_event_evidence_bundle,
        compute_event_enrichment,
        enrichment_matches_source,
    )

    budget = budget or llm.new_editorial_budget(target=f"hotspot:{event_id}")
    for attempt in range(2):
        try:
            enrichment = compute_event_enrichment(event_id, budget=budget, force=force)
            if budget.interruption(before_request=False) == "cancelled":
                return None
            with get_session() as db:
                current = db.get(HotspotEvent, event_id)
                if (
                    current is None
                    or current.status != HotspotStatus.CONFIRMED
                    or current.candidate_id != expected_candidate_id
                ):
                    return None
                if (
                    enrichment is not None
                    and build_event_evidence_bundle(db, event_id).fingerprint != enrichment.bundle_fingerprint
                ):
                    raise EventEvidenceChangedError("解释期间输入已变化，编辑判断需要同一快照")
            review = compute_event_review(event_id, budget)
            if review.execution.status == "cancelled":
                return None
            with get_session() as db:
                current = db.get(HotspotEvent, event_id)
                if current is None:
                    return None
                same_source = enrichment_matches_source(current, enrichment, review.source)
            if not same_source:
                refreshed_offset = len(budget.attempts)
                enrichment = compute_event_enrichment(
                    event_id,
                    budget=budget,
                    force=force,
                    evidence_source=review.source,
                    expanded_context=review.expanded_context,
                )
                if budget.interruption(before_request=False) == "cancelled":
                    return None
                review = replace(
                    review,
                    provenance=review.provenance.model_copy(
                        update={"subsequent_attempts": list(budget.attempts[refreshed_offset:])}
                    ),
                )
            draft = compute_hotspot_clip_draft(
                event_id,
                enrichment=enrichment,
                review=review,
                audio_features=audio_features,
                audio_segment_id=audio_segment_id,
                expected_candidate_id=expected_candidate_id,
                budget=budget,
            )
            if budget.interruption(before_request=False) == "cancelled":
                return None
            review = review.with_final_review(_json_object(draft.features_json)["editorial_review"])
        except EventTargetUnavailableError as exc:
            _logger.info("event_analysis_target_changed: event_id=%s error=%s", event_id, exc)
            return None
        except EventEvidenceChangedError:
            if attempt == 1:
                raise
            _logger.info("event_analysis_recompute: event_id=%s", event_id)
        else:
            return {
                "event_id": event_id,
                "enrichment": enrichment,
                "review": review,
                "clip_draft": draft,
                "model_budget": budget,
            }
    raise RuntimeError("事件重算循环未返回结果")


def _event_model_budget(event_id: int, budgets: dict[int, ModelCallBudget], lease: TaskLease | None) -> ModelCallBudget:
    from app.analysis import llm
    from app.analysis.hotspot_lifecycle import resolve_merged_hotspot_event

    if event_id in budgets:
        return budgets[event_id]
    with get_session() as db:
        event = db.get(HotspotEvent, event_id)
        canonical_id = resolve_merged_hotspot_event(db, event).id if event is not None else event_id
        for previous_id, budget in tuple(budgets.items()):
            previous = db.get(HotspotEvent, previous_id)
            if previous is not None and resolve_merged_hotspot_event(db, previous).id == canonical_id:
                budgets[event_id] = budget
                db.rollback()
                return budget
        db.rollback()

    def cancelled() -> bool:
        if lease is None:
            return False
        with get_session() as db:
            return not still_owns_lease(db, lease)

    budget = llm.new_editorial_budget(
        cancelled=cancelled, target=f"task:{lease.task_id}:hotspot:{event_id}" if lease else f"hotspot:{event_id}"
    )
    # 即使目标合并或消失导致没有计算结果，仍保留已经消耗的预算。
    budgets[event_id] = budget
    return budget


def _compute_pending_event(
    event_id: int,
    *,
    budget: ModelCallBudget,
    audio_features: audio_mod.AudioFeatures | None = None,
    audio_segment_id: int | None = None,
) -> dict[str, object] | None:
    from app.analysis.event_enricher import EventEvidenceChangedError

    try:
        return _compute_event_clip_result(
            event_id, budget=budget, audio_features=audio_features, audio_segment_id=audio_segment_id
        )
    except EventEvidenceChangedError:
        return {"event_id": event_id, "model_budget": budget, "deferred": True}


def _score_pending_hotspot_events(
    session_id: int,
    *,
    audio_features: audio_mod.AudioFeatures | None,
    audio_segment_id: int,
    budgets: dict[int, ModelCallBudget],
    lease: TaskLease | None,
) -> list[dict[str, object]]:
    """在事务外依次补全并评分当前场次全部待处理的 confirmed 事件。"""
    from app.analysis.clip_scorer import pending_hotspot_event_ids

    results: list[dict[str, object]] = []
    event_ids = pending_hotspot_event_ids(session_id)
    if lease is not None:
        with get_session() as db:
            if not still_owns_lease(db, lease):
                raise LeaseLostError()
            task = db.get(SegmentTask, lease.task_id)
            if task is None:
                raise LeaseLostError()
            progress = _event_batch_checkpoint(task)
            if progress is not None:
                admitted = _canonical_event_ids(db, set(progress.remaining_ids), session_id)
                event_ids = [event_id for event_id in event_ids if event_id in admitted]
    for event_id in event_ids:
        result = _compute_pending_event(
            event_id,
            audio_features=audio_features,
            audio_segment_id=audio_segment_id,
            budget=_event_model_budget(event_id, budgets, lease),
        )
        if result is not None:
            results.append(result)
    return results


def _commit_event_clip_results(
    db: Session,
    task: SegmentTask,
    raw_results: list[object],
) -> tuple[list[tuple[int, int, float]], set[int]]:
    """校验事件快照并复用既有 Candidate/Event 幂等提交链。"""
    from app.analysis.clip_scorer import (
        EventClipDraft,
        mark_event_clip_evaluated,
        validate_event_clip_draft,
    )
    from app.analysis.event_enricher import (
        EventEnrichmentDraft,
        commit_event_enrichment,
    )
    from app.analysis.scoring_config import get_scoring_config

    scoring_config = get_scoring_config()
    created: list[tuple[int, int, float]] = []
    processed_event_ids: set[int] = set()
    for raw in raw_results:
        if not isinstance(raw, Mapping):
            raise ValueError("event_clip_results 只能包含对象")
        if raw.get("deferred") is True:
            continue
        clip_draft = raw.get("clip_draft")
        enrichment = raw.get("enrichment")
        review = raw.get("review")
        from app.analysis.editorial_review import EditorialReviewDraft
        from app.analysis.editorial_review_sources import event_review_is_current

        if review is not None and not isinstance(review, EditorialReviewDraft):
            raise ValueError("事件编辑结果类型无效")
        if not isinstance(clip_draft, EventClipDraft):
            raise ValueError("event_clip_results 缺少 EventClipDraft")
        if enrichment is not None and not isinstance(enrichment, EventEnrichmentDraft):
            raise ValueError("event_clip_results 包含无效 EventEnrichmentDraft")
        if clip_draft.session_id != task.session_id:
            raise ValueError("event_clip_results 与任务场次不一致")
        if enrichment is not None and (
            enrichment.event_id != clip_draft.hotspot_event_id
            or enrichment.bundle_fingerprint != clip_draft.bundle_fingerprint
        ):
            raise ValueError("事件补全与成片评分必须来自同一事件和证据快照")
        current = db.get(HotspotEvent, clip_draft.hotspot_event_id)
        if current is None or current.status != HotspotStatus.CONFIRMED or current.candidate_id is not None:
            continue
        if review is not None:
            if not event_review_is_current(db, clip_draft.hotspot_event_id, review):
                continue
            candidate_features = _json_object(clip_draft.features_json)
            metadata = candidate_features.get("editorial_review")
            if not review.matches_metadata(metadata):
                raise ValueError("候选与编辑判断必须来自同一计算结果")
        event = validate_event_clip_draft(db, clip_draft, enrichment=enrichment, review=review)
        if event is None:
            continue
        if enrichment is not None and not commit_event_enrichment(db, enrichment):
            continue
        processed_event_ids.add(clip_draft.hotspot_event_id)
        if review is not None and retains_current_review(
            db, _json_object(event.features_json).get("editorial_review"), review
        ):
            continue
        committed_draft = clip_draft
        if clip_draft.decision == HighlightDecision.CANDIDATE:
            payload = clip_draft.to_payload()
            if _draft_clusters_existing(
                db,
                payload,
                dedup_hash=clip_draft.dedup_hash,
                cooldown_s=scoring_config.cooldown_s,
                iou_threshold=scoring_config.iou_threshold,
            ):
                committed_draft = replace(
                    clip_draft,
                    decision=HighlightDecision.DUPLICATE,
                    reason=f"{clip_draft.reason}；与既有候选重叠或处于同事件冷却期",
                )
            else:
                candidate = _get_or_create_candidate(
                    db,
                    clip_draft.dedup_hash,
                    clip_draft.session_id,
                    clip_draft.peak_ts,
                    clip_draft.start_ts,
                    clip_draft.end_ts,
                    clip_draft.clip_score,
                    0.0,
                    clip_draft.clip_score,
                    clip_draft.features_json,
                    clip_draft.reason,
                    clip_draft.initial_status,
                    live_task=task,
                )
                if candidate.id is None:
                    raise RuntimeError("事件级候选创建后缺少主键")
                highlight_event_id = _get_or_create_event(
                    db,
                    candidate.id,
                    clip_draft.session_id,
                    clip_draft.start_ts,
                    clip_draft.end_ts,
                    clip_draft.clip_score,
                    0.0,
                    clip_draft.clip_score,
                    clip_draft.features_json,
                    clip_draft.reason,
                    segment_id=clip_draft.segment_id,
                    asr_text=clip_draft.asr_text,
                )
                event.candidate_id = candidate.id
                db.add(event)
                created.append((candidate.id, highlight_event_id, clip_draft.clip_score))
        mark_event_clip_evaluated(db, event, committed_draft)
    return created, processed_event_ids


def _unscored_confirmed_event_ids(
    db: Session,
    session_id: int,
    *,
    exclude: set[int],
    admitted: set[int] | None = None,
) -> list[int]:
    """找出本次持久化后才进入 confirmed 或证据刚变化的事件。"""
    from app.analysis.clip_scorer import event_clip_score_is_current

    rows = db.exec(
        select(HotspotEvent)
        .where(
            HotspotEvent.session_id == session_id,
            HotspotEvent.status == HotspotStatus.CONFIRMED,
            HotspotEvent.candidate_id.is_(None),
        )
        .order_by(HotspotEvent.peak_ts.asc(), HotspotEvent.id.asc())
    ).all()
    return [
        event.id
        for event in rows
        if event.id is not None
        and event.id not in exclude
        and (admitted is None or event.id in admitted)
        and not event_clip_score_is_current(db, event)
    ]


@configured_task
def score_hotspot_event(event_id: int) -> HighlightCandidate | None:
    """同步补全并评分一个 confirmed 热点，达到房间阈值时创建候选。"""
    from app.analysis.clip_scorer import EventClipDraft, event_clip_score_is_current

    with get_session() as db:
        current = db.get(HotspotEvent, event_id)
        if current is None:
            raise ValueError(f"HotspotEvent 不存在: event_id={event_id}")
        if current.candidate_id is not None:
            return db.get(HighlightCandidate, current.candidate_id)
        if event_clip_score_is_current(db, current):
            return None
    result = _compute_event_clip_result(event_id)
    if result is None:
        return None
    clip_draft = result["clip_draft"]
    if not isinstance(clip_draft, EventClipDraft):
        raise TypeError("事件评分结果缺少 EventClipDraft")
    with (
        media_validation_scope(load_windows=lambda db: event_result_windows(db, [result])),
        get_session(operation="event_score_commit") as db,
    ):
        connection = db.connection()
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        event = db.get(HotspotEvent, event_id)
        if event is None:
            raise ValueError(f"HotspotEvent 不存在: event_id={event_id}")
        check_shutdown()
        synthetic_task = SegmentTask(
            segment_id=clip_draft.segment_id,
            session_id=clip_draft.session_id,
            stage=TaskStatus.ANALYZING,
        )
        created, _processed = _commit_event_clip_results(
            db,
            synthetic_task,
            [result],
        )
        if not created:
            return None
        candidate = db.get(HighlightCandidate, created[0][0])
        if candidate is None:
            raise RuntimeError("事件级候选提交后无法读取")
        return candidate


@configured_task
def score_segment_direct(segment_id: int) -> HighlightCandidate | None:
    """供 CLI/同步编排器复用正式多峰评分链，并提交全部去簇候选。

    在旧候选评分前先运行无 LLM HotspotDetector，并独立持久化 provisional
    热点；因此候选路径仍要求 ASR 时，热点事实也不会丢失。

    返回最高分候选以维持既有同步 API；同一分段的其他有效爆点也会创建为
    独立 Candidate/Event，随后统一出现在场次时间线与审核工作台中。
    """
    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        if segment is None:
            raise ValueError(f"片段不存在: id={segment_id}")
        file_path = segment.file_path
        session_id = segment.session_id

    file_path = str(resolve_storage_path(file_path))
    audio_features: audio_mod.AudioFeatures | None = None
    try:
        audio_features = audio_mod.analyze_audio(file_path)
    except (OperationCancelledError, ProcessCancelledError):
        raise
    except (OSError, RuntimeError) as exc:
        _logger.warning("hotspot_audio_unavailable: segment=%s error=%s", segment_id, exc)
    try:
        from app.analysis.hotspot_detector import (
            detect_segment_hotspots,
            log_hotspot_detection,
            persist_provisional_hotspots,
        )

        hotspot_drafts = detect_segment_hotspots(segment_id, audio_features=audio_features)
        log_hotspot_detection(segment_id, hotspot_drafts)
        with get_session() as db:
            segment = db.get(RawSegment, segment_id)
            persist_provisional_hotspots(
                db,
                hotspot_drafts,
                expected_session_id=session_id,
                observed_through=segment.end_ts if segment is not None else None,
            )
    except (OperationCancelledError, ProcessCancelledError):
        raise
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _logger.exception("hotspot_detection_failed: segment=%s error=%s", segment_id, exc)

    compute_result = _score_segment_drafts(segment_id, audio_features=audio_features)
    if compute_result is None:
        _mark_scored_direct(segment_id)
        return None
    drafts = [compute_result]
    additional = compute_result.get("additional_candidates", [])
    if isinstance(additional, list):
        drafts.extend(item for item in additional if isinstance(item, dict))

    primary: HighlightCandidate | None = None
    with (
        media_validation_scope(load_windows=lambda db: segment_result_windows(db, compute_result)),
        get_session(operation="segment_score_commit") as db,
    ):
        from app.analysis.scoring_config import get_scoring_config

        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        check_shutdown()
        retained_peaks: set[float] = set()
        if not _store_segment_editorial(db, segment_id, compute_result, retained_peaks):
            raise ValueError("编辑判断输入已变化，不能提交旧分段结果")
        segment = db.get(RawSegment, segment_id)
        if segment is None:
            raise ValueError(f"片段不存在: id={segment_id}")
        scoring_config = get_scoring_config()
        for draft in drafts:
            if (
                draft.get("decision") != HighlightDecision.CANDIDATE
                or draft.get("segment_id") != segment_id
                or draft.get("session_id") != segment.session_id
                or (retained_peaks and datetime_epoch(draft["peak_ts"]) in retained_peaks)
            ):
                continue
            _record_plugin_dispatch(db, draft)
            dedup_hash = draft.get("dedup_hash") or _draft_dedup_hash(draft)
            if _draft_clusters_existing(
                db,
                draft,
                dedup_hash=dedup_hash,
                cooldown_s=scoring_config.cooldown_s,
                iou_threshold=scoring_config.iou_threshold,
            ):
                continue
            candidate = _get_or_create_candidate(
                db,
                dedup_hash,
                draft["session_id"],
                draft["peak_ts"],
                draft["start_ts"],
                draft["end_ts"],
                draft["rule_score"],
                draft.get("llm_score", 0.0),
                draft["highlight_score"],
                draft.get("features_json", "{}"),
                draft.get("reason", ""),
                draft.get("initial_status", CandidateStatus.PENDING),
            )
            if candidate.id is None:
                raise RuntimeError("候选创建后缺少主键")
            _get_or_create_event(
                db,
                candidate.id,
                draft["session_id"],
                draft["start_ts"],
                draft["end_ts"],
                draft["rule_score"],
                draft.get("llm_score", 0.0),
                draft["highlight_score"],
                draft.get("features_json", "{}"),
                draft.get("reason", ""),
                segment_id=segment_id,
                asr_text=draft.get("asr_text"),
            )
            if primary is None:
                primary = candidate
        _mark_scored_in_db(db, segment_id)
    return primary


def _mark_scored_direct(segment_id: int) -> None:
    """在同步评分入口没有候选时持久化分段完成状态。"""
    with get_session() as db:
        _mark_scored_in_db(db, segment_id)


def _store_segment_editorial(
    db: Session, segment_id: int, result: Mapping[str, object], retained_peaks: set[float]
) -> bool:
    from app.analysis.editorial_review_sources import SegmentReviewSnapshot, store_segment_reviews

    snapshots = result.get("editorial_outcomes")
    if snapshots is None:
        single = result.get("editorial_snapshot")
        snapshots = [] if single is None else [single]
    if not isinstance(snapshots, list) or any(not isinstance(item, SegmentReviewSnapshot) for item in snapshots):
        raise ValueError("分段编辑判断快照格式无效")
    return store_segment_reviews(db, segment_id, snapshots, retained_peaks=retained_peaks)


def _build_hotspot_attention_windows(
    segment: RawSegment,
    hotspots: list[Mapping[str, object]],
) -> list[dict[str, object]]:
    """把本段 provisional 热点转换为可恢复的局部 ASR 窗口。"""
    from datetime import UTC

    if segment.start_ts is None:
        return []
    origin = datetime.fromtimestamp(datetime_epoch(segment.start_ts), UTC)
    if segment.end_ts is not None:
        end = datetime.fromtimestamp(datetime_epoch(segment.end_ts), UTC)
        duration_s = max(0.0, (end - origin).total_seconds())
    else:
        duration_s = float(segment.duration_s or settings.segment_duration_s)
    windows: list[dict[str, object]] = []
    seen: set[tuple[str, float, float]] = set()
    for hotspot in hotspots:
        event_key = hotspot.get("event_key")
        peak_ts = hotspot.get("peak_ts")
        if not isinstance(event_key, str) or not event_key:
            continue
        if not isinstance(peak_ts, datetime):
            continue
        peak_offset_s = datetime_epoch(peak_ts) - datetime_epoch(origin)
        start_offset_s = max(0.0, peak_offset_s - settings.hotspot_asr_pre_roll_s)
        end_offset_s = min(duration_s, peak_offset_s + settings.hotspot_asr_post_roll_s)
        if end_offset_s - start_offset_s < 1.0:
            continue
        start_offset_s = round(start_offset_s, 3)
        end_offset_s = min(duration_s, round(end_offset_s, 3))
        identity = (event_key, start_offset_s, end_offset_s)
        if identity in seen:
            continue
        seen.add(identity)
        windows.append(
            {
                "event_key": event_key,
                "start_offset_s": start_offset_s,
                "end_offset_s": end_offset_s,
                "status": "pending",
            }
        )
    return windows


def _next_asr_priority(db: Session, session_id: int, *, hotspot: bool) -> int:
    """按热点、近直播、历史后台三档返回持久化任务优先级。"""
    if hotspot:
        return settings.hotspot_asr_priority
    session = db.get(RecordingSession, session_id)
    if session is not None and session.status in {
        SessionStatus.STARTING,
        SessionStatus.RECORDING,
        SessionStatus.RECONNECTING,
        SessionStatus.RECONNECTED,
    }:
        return settings.near_live_asr_priority
    return settings.background_asr_priority


def _draft_dedup_hash(draft: dict[str, Any]) -> str:
    """为缺少业务键的异常计算结果生成稳定候选指纹。"""
    start = draft.get("start_ts")
    end = draft.get("end_ts")
    start_value = datetime_epoch(start) if isinstance(start, datetime) else str(start)
    end_value = datetime_epoch(end) if isinstance(end, datetime) else str(end)
    return hashlib.sha256(f"{draft.get('session_id', '')}:{start_value}:{end_value}".encode()).hexdigest()


def _draft_clusters_existing(
    db: Session,
    draft: dict[str, Any],
    *,
    dedup_hash: str,
    cooldown_s: float,
    iou_threshold: float,
) -> bool:
    """在提交事务内复核跨分段冷却与 IoU，封住并发计算竞态。"""
    from app.analysis.timeline import datetime_distance_s, interval_iou

    start = draft.get("start_ts")
    end = draft.get("end_ts")
    peak = draft.get("peak_ts")
    session_id = draft.get("session_id")
    if not all(hasattr(value, "timestamp") for value in (start, end, peak)) or not isinstance(session_id, int):
        return False
    candidate = HighlightCandidate
    stmt = select(candidate.start_ts, candidate.end_ts, candidate.peak_ts, candidate.features_json).where(
        candidate.session_id == session_id, candidate.dedup_hash != dedup_hash, ~is_chronicle_candidate()
    )
    # 数据库时间列为无时区 UTC。粗筛只排除确定无关的行，最终仍按原浮点秒数比较。
    if iou_threshold > 0:
        overlaps = and_(candidate.start_ts <= _candidate_utc(end), candidate.end_ts >= _candidate_utc(start))
        if cooldown_s > 0:
            at = _candidate_utc(peak)
            # 极大的冷却窗口覆盖全部记录，无须在数据库中裁剪。
            if cooldown_s + 1 < min((at - datetime.min).total_seconds(), (datetime.max - at).total_seconds()):
                margin = timedelta(seconds=cooldown_s + 1)
                stmt = stmt.where(
                    or_(overlaps, and_(candidate.peak_ts >= at - margin, candidate.peak_ts <= at + margin))
                )
        else:
            stmt = stmt.where(overlaps)
    for other_start, other_end, other_peak, features_json in db.exec(stmt):
        if interval_iou(start, end, other_start, other_end) >= iou_threshold:
            return True
        if (
            cooldown_s > 0
            and datetime_distance_s(peak, other_peak) < cooldown_s
            and _draft_shares_cooldown_identity(draft, features_json)
        ):
            return True
    return False


def _candidate_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo is not None else value


def _draft_shares_cooldown_identity(
    draft: Mapping[str, Any],
    features_json: str | None,
) -> bool:
    """旧分段候选保持时间冷却；事件候选仅对同一语义事件应用冷却。"""
    hotspot_event_id = draft.get("hotspot_event_id")
    if not isinstance(hotspot_event_id, int):
        return True
    draft_features = _json_object(draft.get("features_json"))
    candidate_features = _json_object(features_json)
    if candidate_features.get("hotspot_event_id") == hotspot_event_id:
        return True
    draft_event = draft_features.get("event")
    candidate_event = candidate_features.get("event")
    if not isinstance(draft_event, Mapping) or not isinstance(candidate_event, Mapping):
        return False
    draft_terms = _cooldown_terms(draft_event)
    candidate_terms = _cooldown_terms(candidate_event)
    if not draft_terms or not candidate_terms:
        return False
    return len(draft_terms & candidate_terms) / len(draft_terms | candidate_terms) >= 0.20


def _cooldown_terms(event_payload: Mapping[str, object]) -> set[str]:
    """提取事件标题、类别与实体的稳定冷却身份词。"""
    values: list[str] = []
    for name in ("title", "category"):
        value = event_payload.get(name)
        if isinstance(value, str):
            values.append(value)
    entities = event_payload.get("entities")
    if isinstance(entities, list):
        values.extend(item for item in entities if isinstance(item, str))
    terms: set[str] = set()
    for value in values:
        normalized = "".join(value.casefold().split())
        if not normalized:
            continue
        if any("\u4e00" <= char <= "\u9fff" for char in normalized):
            terms.update(normalized[index : index + 2] for index in range(max(1, len(normalized) - 1)))
        else:
            terms.update(token for token in normalized.replace("_", " ").split() if token)
    return terms


def _json_object(raw: object) -> dict[str, Any]:
    """安全解析候选特征对象。"""
    if isinstance(raw, Mapping):
        return dict(raw)
    if not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return dict(value) if isinstance(value, Mapping) else {}


def _get_or_create_candidate(
    db: Session,
    dedup_hash: str,
    session_id: int,
    peak_ts: datetime,
    start_ts: datetime,
    end_ts: datetime,
    rule_score: float,
    llm_score: float,
    highlight_score: float,
    features_json: str,
    reason: str,
    initial_status: str,
    *,
    live_task: SegmentTask | None = None,
) -> HighlightCandidate:
    """并发幂等获取或创建 HighlightCandidate。

    按稳定业务键 dedup_hash 查询:
    → 存在则复用
    → 不存在则尝试插入并 flush
    → IntegrityError → rollback savepoint → 重新查询已存在记录

    :param db: SQLModel session。
    :param dedup_hash: 稳定内容指纹 (业务唯一键)。
    :returns: 已有或新创建的 HighlightCandidate。
    """
    # 1) 优先查询已有 Candidate
    existing = db.exec(select(HighlightCandidate).where(HighlightCandidate.dedup_hash == dedup_hash)).first()
    if existing is not None:
        _logger.info(
            "candidate_reused: cid=%s dedup_hash=%s (幂等复用)",
            existing.id,
            dedup_hash[:16],
        )
        return existing

    # 2) 不存在 → 尝试插入 (在 savepoint 中)
    candidate = HighlightCandidate(
        session_id=session_id,
        peak_ts=_candidate_utc(peak_ts),
        start_ts=_candidate_utc(start_ts),
        end_ts=_candidate_utc(end_ts),
        rule_score=rule_score,
        llm_score=llm_score,
        highlight_score=highlight_score,
        features_json=features_json,
        reason=reason,
        status=initial_status,
        dedup_hash=dedup_hash,
    )
    try:
        with db.begin_nested():
            db.add(candidate)
            db.flush()
        db.refresh(candidate)
        if (
            live_task is not None
            and live_task.id is not None
            and live_task.session_id == session_id
            and highlight_score >= 0.90
            and "reanalysis" not in _json_object(live_task.context_json)
        ):
            from app.notify._flash import stage_notice

            stage_notice(db, candidate)
        log_after_commit(
            db,
            partial(
                _logger.info,
                "candidate_created: cid=%s dedup_hash=%s score=%.3f",
                candidate.id,
                dedup_hash[:16],
                highlight_score,
            ),
        )
        return candidate
    except _IntegrityError:
        existing = db.exec(select(HighlightCandidate).where(HighlightCandidate.dedup_hash == dedup_hash)).first()
        if existing is None:
            raise
        _logger.info(
            "candidate_conflict_resolved: dedup_hash=%s (并发创建, 复用已有)",
            dedup_hash[:16],
        )
        return existing


def _get_or_create_event(
    db: Session,
    candidate_id: int,
    session_id: int,
    raw_start_ts: datetime | None,
    raw_end_ts: datetime | None,
    rule_score: float,
    llm_score: float,
    highlight_score: float,
    features_json: str,
    reason: str,
    *,
    segment_id: int | None = None,
    asr_text: str | None = None,
) -> int:
    """并发幂等获取或创建 HighlightEvent。

    按 candidate_id 查询 (表级唯一约束保护):
    → 存在则返回已有 event_id
    → 不存在则尝试插入
    → IntegrityError → rollback savepoint → 重新查询

    :param db: SQLModel session。
    :param candidate_id: 关联的 HighlightCandidate ID。
    :returns: event_id。
    """
    # 1) 优先查询
    existing = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).first()
    if existing is not None:
        if existing.segment_id is None and segment_id is not None:
            existing.segment_id = segment_id
            db.add(existing)
        if existing.asr_text is None and asr_text:
            existing.asr_text = asr_text
            db.add(existing)
        _logger.debug("event_reused: eid=%s cid=%s (幂等复用)", existing.id, candidate_id)
        return existing.id

    # 2) 尝试插入
    event = HighlightEvent(
        candidate_id=candidate_id,
        session_id=session_id,
        segment_id=segment_id,
        raw_start_ts=_candidate_utc(raw_start_ts) if raw_start_ts is not None else None,
        raw_end_ts=_candidate_utc(raw_end_ts) if raw_end_ts is not None else None,
        rule_score=rule_score,
        llm_score=llm_score,
        highlight_score=highlight_score,
        features_json=features_json,
        reason=reason,
        asr_text=asr_text,
        review_status=ReviewStatus.PENDING,
        review_by="auto",
    )
    try:
        with db.begin_nested():
            db.add(event)
            db.flush()
        db.refresh(event)
        log_after_commit(db, partial(_logger.info, "auto_event: eid=%s cid=%s", event.id, candidate_id))
        return event.id
    except _IntegrityError:
        # 并发冲突 — 回滚 savepoint, 查询对方创建的记录
        _logger.info(
            "event_conflict_resolved: cid=%s (并发创建, 复用已有)",
            candidate_id,
        )
        existing = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).first()
        if existing is not None:
            return existing.id
        raise AssertionError(f"IntegrityError on candidate_id={candidate_id} but existing Event not found") from None


def _mark_scored_in_db(db: Session, segment_id: int) -> None:
    """在已有 DB session 中标记片段为已评分 (仅 commit 阶段使用)。

    :param db: SQLModel session。
    :param segment_id: RawSegment ID。
    """
    check_shutdown()
    seg = db.get(RawSegment, segment_id)
    if seg is not None and seg.status != SegmentStatus.SCORED:
        seg.status = SegmentStatus.SCORED
        db.add(seg)


def run_analyze(lease: TaskLease) -> None:
    """执行分析阶段: 计算与提交分离。

    心跳由 scheduler 的 heartbeat thread 管理, 不在 run_* 中重复写入。

    :param lease: 任务租约。
    """
    t0 = time.monotonic()
    try:
        with balance_pause.queued_analysis():
            compute_result = analyze_compute(lease.task_id, lease=lease)
            ms_val = int((time.monotonic() - t0) * 1000)
            commit_highlight(lease, compute_result, ms_val)
    except balance_pause.BalancePaused:
        with get_session() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            if not still_owns_lease(db, lease):
                raise LeaseLostError() from None
            task = db.get(SegmentTask, lease.task_id)
            if task is None:
                raise LeaseLostError() from None
            requeue_interrupted(task, TaskStatus.QUEUED_FOR_ANALYSIS)
            db.add(task)


# ══════════════════════════════════════════
# 纯计算辅助函数: 不写任何业务对象
# ══════════════════════════════════════════


def _score_segment_drafts(
    segment_id: int,
    *,
    audio_features: audio_mod.AudioFeatures | None = None,
    lease: TaskLease | None = None,
) -> dict[str, Any] | None:
    """对一个录制分段的多个局部峰值分别评分并执行防扎堆筛选。

    返回值以最高分候选作为顶层结果供任务状态机推进；其余候选
    放在 ``additional_candidates`` 中，由同一个租约事务幂等提交。
    """
    from app.analysis.timeline import suppress_clustered_drafts  # noqa: PLC0415

    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        if segment is None:
            raise ValueError(f"片段不存在: id={segment_id}")
        file_path = segment.file_path

    file_path = str(resolve_storage_path(file_path))
    features = audio_features or audio_mod.analyze_audio(file_path)
    peak_offsets = features.peak_offsets(
        limit=settings.highlight_max_candidates_per_segment,
        min_distance_s=settings.highlight_peak_min_distance_s,
    )
    offsets = audio_mod.analysis_probe_offsets(
        peak_offsets,
        duration_s=features.duration_s or float(segment.duration_s or settings.segment_duration_s),
        limit=settings.highlight_max_candidates_per_segment,
        min_distance_s=settings.highlight_peak_min_distance_s,
    )

    outcomes: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    word_cache = TranscriptWindowCache() if len(offsets) > 1 else None
    from app.analysis import llm

    def cancelled() -> bool:
        if lease is None:
            return False
        with get_session() as db:
            return not still_owns_lease(db, lease)

    budget = llm.new_editorial_budget(
        cancelled=cancelled, target=f"task:{lease.task_id}:segment:{segment_id}" if lease else f"segment:{segment_id}"
    )
    for peak_offset in offsets:
        draft = _score_segment_draft(
            segment_id,
            peak_offset_s=peak_offset,
            audio_features=features,
            word_cache=word_cache,
            budget=budget,
        )
        if draft is None:
            continue
        outcomes.append(draft)
        if draft.get("decision") == HighlightDecision.CANDIDATE:
            candidates.append(draft)

    if not candidates:
        if not outcomes:
            return None
        primary = max(outcomes, key=lambda item: float(item.get("highlight_score", 0.0)))
        primary["editorial_outcomes"] = [
            item["editorial_snapshot"] for item in outcomes if "editorial_snapshot" in item
        ]
        return primary

    from app.analysis.scoring_config import get_scoring_config  # noqa: PLC0415

    cfg = get_scoring_config()
    selected = suppress_clustered_drafts(
        candidates,
        cooldown_s=cfg.cooldown_s,
        iou_threshold=cfg.iou_threshold,
        limit=settings.highlight_max_candidates_per_segment,
    )
    if not selected:
        return None
    primary = max(selected, key=lambda item: float(item.get("highlight_score", 0.0)))
    primary["additional_candidates"] = [draft for draft in selected if draft is not primary]
    primary["candidate_count"] = len(selected)
    primary["editorial_outcomes"] = [item["editorial_snapshot"] for item in outcomes if "editorial_snapshot" in item]
    return primary


def _score_segment_draft(
    segment_id: int,
    *,
    peak_offset_s: float | None = None,
    audio_features: audio_mod.AudioFeatures | None = None,
    word_cache: TranscriptWindowCache | None = None,
    budget: ModelCallBudget | None = None,
    exclude_candidate_id: int | None = None,
) -> dict[str, Any] | None:
    """纯评分计算, 不写 DB, 不创建 Candidate。

    返回 dict 包含 decision 字段:
    - CANDIDATE: 通过评分, 应创建候选
    - DUPLICATE: 去重命中
    返回 None: 初筛未过或终分不足 (由调用方转为 BELOW_THRESHOLD)

    :param segment_id: RawSegment ID。
    :param peak_offset_s: 指定的局部峰值；省略时使用全局峰值。
    :param audio_features: 已提取的音频特征，供多峰评分复用。
    :returns: draft dict 含 decision 字段, 或 None (分数不足)。
    """
    from app.analysis import llm as llm_mod
    from app.analysis.highlight import (  # noqa: PLC0415
        _audio_events_score,
        _audio_meta,
        _is_duplicate,
        _trend_score,
        candidate_time_bounds,
        contiguous_recording_range,
        danmaku_score_explain,
        danmaku_sentiment_score,
        laughter_score,
        speech_rate_score,
        weighted_rule_score,
    )
    from app.analysis.highlight import (
        _danmaku_score as _dm_score,
    )
    from app.analysis.scoring_config import get_scoring_config  # noqa: PLC0415
    from app.analysis.transcription.quality import assess_transcript_quality  # noqa: PLC0415

    cfg = get_scoring_config()

    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        if segment is None:
            raise ValueError(f"片段不存在: id={segment_id}")
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == segment_id)).first()
        session = db.get(RecordingSession, segment.session_id)
        room = db.get(LiveRoom, session.room_id) if session else None
        seg_start_ts = segment.start_ts
        seg_end_ts = segment.end_ts
        if seg_start_ts is None or seg_end_ts is None:
            return None
        source_end = recorded_segment_end(segment)
        if source_end is None or source_end <= seg_start_ts:
            return None
        segment_seq = segment.seq
        session_id = segment.session_id
        room_id = room.id if room else None
        threshold = room.highlight_threshold if room else settings.highlight_threshold
        has_transcript = transcript is not None
        text = transcript.final_text if transcript else ""
        file_path = segment.file_path
        room_auto_approve = bool(room.auto_approve) if room else False
        room_auto_approve_threshold = room.auto_approve_threshold if room else settings.highlight_auto_approve_threshold
        from app.core.settings_store import get_bool

        use_dm_sentiment = (
            get_bool("danmaku_sentiment_enabled") and room is not None and bool(room.danmaku_sentiment_enabled)
        )
        session_segments = db.exec(
            select(RawSegment).where(RawSegment.session_id == segment.session_id).order_by(RawSegment.seq.asc())
        ).all()
        loaded_transcripts = db.exec(
            select(Transcript).where(Transcript.segment_id.in_([item.id for item in session_segments]))
        ).all()
        session_transcripts = {
            item.segment_id: item for item in loaded_transcripts if assess_transcript_quality(item.final_text).usable
        }
        available_start, available_end = contiguous_recording_range(session_segments, segment)

    file_path = str(resolve_storage_path(file_path))
    transcript_quality = assess_transcript_quality(text) if has_transcript else None
    asr_evidence_state = (
        "unavailable" if transcript_quality is None else ("available" if transcript_quality.usable else "degraded")
    )
    asr_evidence_reason = transcript_quality.reason if transcript_quality is not None else "missing_transcript"

    # 1) 规则特征
    feats = audio_features or audio_mod.analyze_audio(file_path)
    peak_off = feats.peak_offset() if peak_offset_s is None else float(peak_offset_s)
    peak_ts = seg_start_ts + timedelta(seconds=peak_off)
    if not seg_start_ts <= peak_ts < source_end:
        return None
    analysis_start_ts = max(available_start, peak_ts - timedelta(seconds=cfg.pre_roll_s))
    analysis_end_ts = min(available_end, peak_ts + timedelta(seconds=cfg.post_roll_s))
    analysis_start_s = (analysis_start_ts - seg_start_ts).total_seconds()
    analysis_end_s = (analysis_end_ts - seg_start_ts).total_seconds()
    from app.analysis.transcript_windows import (  # noqa: PLC0415
        TimedTranscriptPart,
        extract_session_transcript_window,
    )

    transcript_parts = [
        TimedTranscriptPart(
            start_ts=item.start_ts,
            end_ts=item.end_ts,
            text=session_transcripts[item.id].final_text,
            words_json=session_transcripts[item.id].words_json,
            semantic_text=refined_transcript_text(session_transcripts[item.id]),
            sentences=stored_sentences(session_transcripts[item.id].auxiliary_json),
        )
        for item in session_segments
        if item.id in session_transcripts and item.start_ts is not None and item.end_ts is not None
    ]
    analysis_window = extract_session_transcript_window(
        transcript_parts,
        start_ts=analysis_start_ts,
        end_ts=analysis_end_ts,
        word_cache=word_cache,
    )
    judgement_text = analysis_window.text
    analysis_duration_s = (analysis_end_ts - analysis_start_ts).total_seconds()
    from app.analysis.timeline import (  # noqa: PLC0415
        TIMELINE_ANALYSIS_VERSION,
        align_danmaku_window,
        confidence_score,
        representative_danmaku,
        source_signals,
    )

    lag_s = session_danmaku_lag_s(session_id)
    danmaku_start_ts, danmaku_end_ts = align_danmaku_window(analysis_start_ts, analysis_end_ts, lag_s=lag_s)
    semantic_text_available = bool(judgement_text.strip())
    kw_score, kw_hits = (
        match_keywords(judgement_text, room_highlight_keywords(room)) if semantic_text_available else (0.0, [])
    )
    from app.analysis.source_policy import session_has_danmaku

    has_danmaku = session_has_danmaku(session_id, danmaku_start_ts, danmaku_end_ts)
    features: dict[str, float] = {"volume": feats.volume_score()}
    if has_danmaku:
        features["danmaku"] = _dm_score(session_id, danmaku_start_ts, danmaku_end_ts)
    if semantic_text_available:
        features.update(
            {
                "keywords": kw_score,
                "speech_rate": speech_rate_score(analysis_window.words, analysis_duration_s),
                "laughter": laughter_score(judgement_text),
            }
        )
    if use_dm_sentiment and has_danmaku:
        features["danmaku_sentiment"] = danmaku_sentiment_score(
            session_id,
            danmaku_start_ts,
            danmaku_end_ts,
        )
    audio_event_contribs: list[str] = []
    if settings.asr_sensevoice and settings.asr_sensevoice_enabled:
        aux_json = transcript.auxiliary_json if transcript else None
        audio_evt_score, audio_event_contribs = _audio_events_score(aux_json)
        if audio_evt_score > 0:
            features["audio_events"] = audio_evt_score
    trend_hits: list[str] = []
    if settings.trend_enabled and semantic_text_available:
        trend_score, trend_hits = _trend_score(judgement_text)
        features["trend"] = trend_score
    rule_score = weighted_rule_score(features, cfg.weights)
    plugin_dispatch: HighlightDispatch | None = None
    if plugin_manager.has_capability("highlight_scorer"):
        try:
            request = build_highlight_scoring_request(
                segment_id,
                audio_features=feats,
                rule_score=rule_score,
            )
            plugin_dispatch = plugin_manager.score_highlight(request)
        except (OperationCancelledError, ProcessCancelledError):
            raise
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            plugin_dispatch = HighlightDispatch(
                plugin_id="host",
                error=safe_exception_summary(exc),
            )
            _logger.warning("highlight_plugin_context_fallback segment=%s error=%s", segment_id, exc)
    plugin_payload = _dispatch_payload(plugin_dispatch)
    primary_score = _effective_primary_score(rule_score, plugin_dispatch)

    _logger.info(
        "score_draft segment=%s rule=%.3f primary=%.3f features=%s kw_hits=%s trend_hits=%s",
        segment_id,
        rule_score,
        primary_score,
        {k: round(v, 3) for k, v in features.items()},
        kw_hits,
        trend_hits,
    )

    # 编辑价值单独判断，低热度不再阻止真实内容进入编辑调用。
    from app.analysis.editorial_contracts import TimeRange
    from app.analysis.editorial_review import editorial_auto_approvable, editorial_candidate, review_final_bounds
    from app.analysis.editorial_review_sources import (
        SegmentReviewSnapshot,
        compute_segment_review,
        load_fixed_clip_input,
        media_bounds_accessible,
    )

    top_danmaku = representative_danmaku(session_id, analysis_start_ts, analysis_end_ts)
    budget = budget or llm_mod.new_editorial_budget(target=f"segment:{segment_id}")
    review = compute_segment_review(
        segment_id,
        start_ts=analysis_start_ts,
        end_ts=analysis_end_ts,
        peak_ts=peak_ts,
        metrics=features,
        danmaku=top_danmaku,
        budget=budget,
    )
    result = review.execution.result
    review_metadata = review.metadata()
    snapshot = SegmentReviewSnapshot(
        review,
        segment_id,
        analysis_start_ts,
        analysis_end_ts,
        peak_ts,
        features,
        top_danmaku,
    )
    llm_score = None
    reason = result.reason if result is not None else f"编辑判断未完成（{review.execution.error}），需人工复核"
    highlight_score = primary_score

    selected = editorial_candidate(review.execution, technical_score=highlight_score, threshold=threshold)

    # 4) 边界吸附
    start_ts, end_ts, peak_ts = candidate_time_bounds(
        segment_start=seg_start_ts,
        available_start=available_start,
        available_end=available_end,
        peak_offset_s=peak_off,
        suggested_start_offset_s=None,
        suggested_end_offset_s=None,
        silences=feats.silences,
        minimum_pre_roll_s=min(cfg.pre_roll_s, settings.highlight_min_pre_roll_s),
        minimum_post_roll_s=min(cfg.post_roll_s, settings.highlight_min_post_roll_s),
    )

    suggestion = result.suggested_bounds if result is not None else None
    source = review.source
    applied = False
    with get_session() as db:
        if suggestion is not None and source is not None and source.time_origin_epoch_s is not None:
            origin_offset = source.time_origin_epoch_s - datetime_epoch(seg_start_ts)
            proposed_start = seg_start_ts + timedelta(seconds=origin_offset + suggestion.start_s)
            proposed_end = seg_start_ts + timedelta(seconds=origin_offset + suggestion.end_s)
            if (
                available_start <= proposed_start <= peak_ts < proposed_end <= available_end
                and 5.0 < (proposed_end - proposed_start).total_seconds() <= settings.clip_max_duration_s
                and media_bounds_accessible(db, source, proposed_start, proposed_end)
            ):
                start_ts, end_ts, applied = proposed_start, proposed_end, True
        accessible = media_bounds_accessible(db, source, start_ts, end_ts)
    actual_bounds = (
        TimeRange(
            start_s=datetime_epoch(start_ts) - source.time_origin_epoch_s,
            end_s=datetime_epoch(end_ts) - source.time_origin_epoch_s,
        )
        if source is not None and source.time_origin_epoch_s is not None
        else None
    )
    review_metadata = review_final_bounds(
        review,
        actual_bounds,
        media_accessible=accessible,
        suggestion_applied=applied,
        budget=budget,
        load_clip_input=load_fixed_clip_input,
    )
    review = review.with_final_review(review_metadata)
    snapshot = replace(snapshot, review=review)

    # 去重只改变入选状态，仍保留完整证据和计算字段用于原位重评。
    start_epoch, end_epoch = datetime_epoch(start_ts), datetime_epoch(end_ts)
    duplicate = selected and _is_duplicate(
        session_id,
        (start_epoch, end_epoch),
        cfg.iou_threshold,
        peak_ts=peak_ts,
        cooldown_s=cfg.cooldown_s,
        exclude_candidate_id=exclude_candidate_id,
    )
    if duplicate:
        reason = f"{reason}；与既有候选重叠或处于同事件冷却期"

    # 6) 审核状态
    if not selected or duplicate:
        initial_status = CandidateStatus.REJECTED
    elif (
        room_auto_approve
        and highlight_score >= room_auto_approve_threshold
        and editorial_auto_approvable(review_metadata)
    ):
        initial_status = CandidateStatus.APPROVED
    else:
        initial_status = CandidateStatus.PENDING

    danmaku_explain = (
        danmaku_score_explain(session_id, danmaku_start_ts, danmaku_end_ts)
        if has_danmaku
        else {"available": False, "reason": "missing_capture_coverage"}
    )
    signals = source_signals(features, keyword_hits=kw_hits)
    confidence = confidence_score(rule_score, llm_score, signals)

    features_json = _merge_plugin_metadata(
        json.dumps(
            {
                "editorial_review": review_metadata,
                "semantic_completeness": review_metadata.get("clip_standalone"),
                "features": features,
                "keyword_hits": kw_hits,
                "audio": _audio_meta(feats),
                "danmaku_explain": danmaku_explain,
                "asr_evidence": {
                    "state": asr_evidence_state,
                    "reason": asr_evidence_reason,
                    "semantic_window_available": semantic_text_available,
                    "repetition_ratio": (
                        round(transcript_quality.repetition_ratio, 6) if transcript_quality is not None else None
                    ),
                },
                "timeline": {
                    "analysis_version": TIMELINE_ANALYSIS_VERSION,
                    "confidence": confidence,
                    "source_signals": signals,
                    "representative_danmaku": top_danmaku,
                    "danmaku_lag_s": lag_s,
                    "dynamic_bounds": True,
                    "cross_segment": start_ts < seg_start_ts or end_ts > seg_end_ts,
                },
                "analysis_window": {
                    "segment_id": segment_id,
                    "segment_seq": segment_seq,
                    "start_offset_s": round(analysis_start_s, 3),
                    "end_offset_s": round(analysis_end_s, 3),
                    "precise_transcript": analysis_window.precise,
                },
            },
            ensure_ascii=False,
        ),
        plugin_payload,
    )

    dedup_hash_val = hashlib.sha256(f"{session_id}:{start_epoch:.1f}:{end_epoch:.1f}".encode()).hexdigest()

    return {
        "decision": (
            HighlightDecision.DUPLICATE
            if duplicate
            else (HighlightDecision.CANDIDATE if selected else HighlightDecision.BELOW_THRESHOLD)
        ),
        "segment_id": segment_id,
        "session_id": session_id,
        "room_id": room_id,
        "peak_ts": peak_ts,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "rule_score": rule_score,
        "llm_score": llm_score or 0.0,
        "highlight_score": highlight_score,
        "features_json": features_json,
        "reason": reason,
        "asr_text": judgement_text,
        "initial_status": initial_status,
        "dedup_hash": dedup_hash_val,
        "score": highlight_score,
        "config_hash": cfg.model_dump_json() if hasattr(cfg, "model_dump_json") else "",
        "highlight_plugin": plugin_payload,
        "editorial_snapshot": snapshot,
    }
