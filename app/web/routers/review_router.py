"""审片 API：候选上下文、领取、边界、审核决策、预览与波形。"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import select as _sql_select

from app.analysis._review_preferences import remember, undo_feedback
from app.analysis.editorial_samples import SampleSplit, split_for
from app.analysis.model_outputs import ModelOutput, read_outputs
from app.analysis.speaker_turns import LABELS, clip_turns, stored_turns
from app.analysis.timeline import datetime_epoch
from app.analysis.transcript_windows import extract_transcript_window
from app.analysis.transcription.timing import stored_sentences
from app.clipping._preview import ensure_preview as _ensure_review_preview
from app.clipping._preview import peak_window
from app.clipping._preview import preview_lock as _preview_lock
from app.clipping._preview import preview_path as _review_preview_path  # noqa: F401
from app.clipping.drafts import is_collection_clip
from app.core.execution import run_sync
from app.core.media_usage import media_reference_scope
from app.db.candidate_origin import is_chronicle_candidate, is_chronicle_key
from app.db.job_store import active_flash, has_confirmed_flash, require_candidate_identity
from app.web.contracts import (
    ReviewAuditResponse,
    ReviewDetailResponse,
    ReviewMutationResponse,
    ReviewQueueResponse,
    WaveformResponse,
)
from app.web.media_response import MediaFileResponse
from app.web.services._review_triage import queue_rows, signals, suggestions, triage_revision

if TYPE_CHECKING:
    from sqlmodel import Session

    from app.clipping.approved_sources import ApprovedSources
    from app.db.entities import HighlightCandidate, HighlightEvent, HotspotEvent, SegmentTask
    from app.recording.source_location import SourceSection

review_router = APIRouter(prefix="/review", tags=["review"])


class BoundaryAdjustRequest(BaseModel):
    """人工调整剪辑边界的请求。"""

    model_config = ConfigDict(extra="forbid")

    adjust_s: float = Field(ge=-900.0, le=900.0, allow_inf_nan=False)
    side: Literal["start", "end", "both"]
    reason: str | None = Field(default=None, max_length=2000)
    goal: str | None = Field(default=None, max_length=200)


class ReviewSubmitRequest(BaseModel):
    """人工审核决策请求。"""

    model_config = ConfigDict(extra="forbid")

    decision: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=2000)
    goal: str | None = Field(default=None, max_length=200)


class ClaimRequest(BaseModel):
    """领取审核项请求。"""

    model_config = ConfigDict(extra="forbid")

    force: bool = False


class FlashRequest(BaseModel):
    """管理员确认已预览的单个峰值版本。"""

    model_config = ConfigDict(extra="forbid")
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReviewDraftRequest(BaseModel):
    """审核草稿请求。"""

    model_config = ConfigDict(extra="forbid")

    decision: str | None = Field(default=None, max_length=64)
    reason: str | None = Field(default=None, max_length=2000)
    goal: str | None = Field(default=None, max_length=200)


def _require_event(db: Session, candidate: HighlightCandidate) -> HighlightEvent:
    """读取候选对应的唯一审核事件；关联缺失时拒绝继续处理。"""
    from app.db.entities import HighlightEvent

    if candidate.id is None:
        raise HTTPException(status_code=409, detail="候选数据不完整：缺少主键")
    if is_chronicle_key(candidate.dedup_hash):
        raise HTTPException(status_code=409, detail="编年史请在成片页审核")
    event = db.exec(_sql_select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).first()
    if event is None:
        raise HTTPException(status_code=409, detail="候选数据不完整：缺少审核事件，请重新分析本场直播")
    if event.session_id != candidate.session_id:
        raise HTTPException(status_code=409, detail="候选与审核事件不属于同一录制场次")
    return event


def _editable_event(db: Session, candidate: HighlightCandidate) -> HighlightEvent:
    if candidate.id is not None and active_flash(db, candidate.id):
        raise HTTPException(409, "候选仍有闪切作业，请等待作业结束")
    return _require_event(db, candidate)


def _review_hotspot(db: Session, candidate: HighlightCandidate) -> HotspotEvent | None:
    from app.db.entities import HotspotEvent, HotspotStatus

    return db.exec(
        _sql_select(HotspotEvent)
        .where(
            HotspotEvent.session_id == candidate.session_id,
            HotspotEvent.candidate_id == candidate.id,
            HotspotEvent.status.in_([HotspotStatus.PROVISIONAL, HotspotStatus.ENRICHING, HotspotStatus.CONFIRMED]),
        )
        .order_by(HotspotEvent.id)
    ).first()


def _model_is_blinded(role: str, split: SampleSplit | None, event: HighlightEvent) -> bool:
    from app.core.config import settings
    from app.db.entities import ReviewStatus

    return role == "reviewer" and (
        split == "holdout"
        or (settings.review_blind_mode and (event.review_status == ReviewStatus.PENDING or event.review_by == "auto"))
    )


def _latest_task(db: Session, candidate_id: int) -> SegmentTask | None:
    """返回候选最近的流水线任务。"""
    from app.db.entities import SegmentTask

    return db.exec(
        _sql_select(SegmentTask).where(SegmentTask.candidate_id == candidate_id).order_by(SegmentTask.created_at.desc())
    ).first()


def _as_utc_naive(value: datetime) -> datetime:
    """把数据库与请求中的时间统一为 UTC-naive 后再比较。"""
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _candidate_transcript(
    db: Session,
    sections: list[SourceSection],
    start_ts: datetime,
    end_ts: datetime,
    snapshot: ApprovedSources | None = None,
) -> dict | None:
    """合并候选覆盖片段的转写，并换算为候选播放器相对时间。"""
    from app.db.entities import Transcript

    segment_ids = {section.segment.id for section in sections}
    if not segment_ids:
        return None
    if snapshot is None:
        transcripts = db.exec(_sql_select(Transcript).where(Transcript.segment_id.in_(segment_ids))).all()
        transcript_by_segment = {transcript.segment_id: transcript for transcript in transcripts}
    else:
        from app.clipping.approved_sources import subtitle_rows

        transcript_by_segment = subtitle_rows(db, [s.segment for s in sections], snapshot)
    candidate_start = _as_utc_naive(start_ts)
    candidate_duration = (_as_utc_naive(end_ts) - candidate_start).total_seconds()
    texts: list[str] = []
    words: list[dict] = []
    language: str | None = None
    used_segment_ids: list[int] = []
    speaker_turns = []

    for section in sections:
        segment = section.segment
        if segment.id is None or segment.start_ts is None:
            continue
        transcript = transcript_by_segment.get(segment.id)
        if transcript is None:
            continue
        if segment.id not in used_segment_ids:
            used_segment_ids.append(segment.id)
        language = language or transcript.language
        offset = (_as_utc_naive(segment.start_ts) - candidate_start).total_seconds()
        window = extract_transcript_window(
            transcript.final_text,
            transcript.words_json,
            start_s=section.start_s,
            end_s=section.end_s,
            duration_s=section.file_duration,
            whole_words_only=True,
            sentences=stored_sentences(transcript.auxiliary_json),
        )
        if window.text:
            texts.append(window.text)
        turns = clip_turns(stored_turns(transcript.auxiliary_json), section.start_s, section.end_s)
        for turn in clip_turns(turns, 0, candidate_duration, offset):
            speaker_turns.append({**turn, "segment_id": segment.id, "label": LABELS[turn["speaker"]]})
        for raw_word in window.words:
            try:
                word_start = float(raw_word.get("start", 0.0)) + offset
                word_end = float(raw_word.get("end", word_start)) + offset
            except (TypeError, ValueError):
                continue
            if word_end < 0 or word_start > candidate_duration:
                continue
            word = dict(raw_word)
            word["start"] = round(max(0.0, word_start), 3)
            word["end"] = round(min(candidate_duration, max(0.0, word_end)), 3)
            words.append(word)

    if not texts and not words:
        return None
    return {
        "text": "\n".join(text for text in texts if text),
        "words": words,
        "language": language,
        "segment_ids": used_segment_ids,
        **({"speaker_turns": speaker_turns} if speaker_turns else {}),
    }


@review_router.get("/api/queue", response_model=ReviewQueueResponse)
def get_review_queue(
    request: Request,
    status: Literal["pending", "claimed", "reviewed", "all"] = "pending",
    mine: bool = False,
    limit: int = 100,
    offset: int = 0,
    triage: Literal["none", "advice", "topic", "confidence", "low"] = "none",
) -> dict:
    """返回可领取、审核中或已完成的候选队列。"""
    from datetime import UTC, datetime

    from app.core.config import settings
    from app.db.entities import HighlightCandidate, HighlightEvent, ReviewStatus
    from app.db.session import get_session
    from app.web.services.review_workflow import claim_state, review_actor
    from app.web.services.source_identity import source_identities_for_sessions, unknown_source_identity

    actor, role = review_actor(request)
    safe_limit = max(1, min(limit, 500))
    safe_offset = max(0, offset)
    now = datetime.now(UTC)
    items = []
    counts = {"pending": 0, "claimed": 0, "reviewed": 0}
    total = 0
    with get_session() as db:
        # 仅对审核关联有效的候选分类和分页，单项操作仍须严格核验事件。
        rows = db.exec(
            _sql_select(HighlightCandidate, HighlightEvent)
            .join(
                HighlightEvent,
                (HighlightEvent.candidate_id == HighlightCandidate.id)
                & (HighlightEvent.session_id == HighlightCandidate.session_id),
            )
            .where(~is_chronicle_candidate())
            .order_by(HighlightCandidate.created_at.asc(), HighlightCandidate.id.asc())
            .execution_options(yield_per=500)
        )
        splits: dict[int, SampleSplit | None] = {}
        grouped = triage != "none"
        for candidate, event, hotspot, topic in queue_rows(db, rows, grouped=grouped):
            claim = claim_state(event, now=now)
            reviewed = event.review_status != ReviewStatus.PENDING
            category = "reviewed" if reviewed else ("claimed" if claim["active"] else "pending")
            counts[category] += 1
            if status != "all" and category != status:
                continue
            if mine and claim["claimed_by"] != actor:
                continue
            if not grouped:
                total += 1
            if not grouped and (total <= safe_offset or len(items) >= safe_limit):
                continue
            if candidate.session_id not in splits:
                splits[candidate.session_id] = split_for(db, candidate.session_id)
            split = splits[candidate.session_id]
            blinded = _model_is_blinded(role, split, event)
            indicators = {}
            if grouped and not blinded:
                indicators = signals(candidate, event, hotspot)
                if topic:
                    indicators.update(topic_id=topic[0], topic_title=topic[1])
                if split == "holdout" or role != "admin":
                    indicators["eligible"] = False
                if triage == "low" and indicators["eligible"]:
                    revision = triage_revision(db, candidate, event, hotspot)
                    indicators["eligible"] = revision is not None
                    indicators["triage_revision"] = revision
            if triage == "low" and not indicators.get("eligible"):
                continue
            items.append(
                {
                    **indicators,
                    "preview_start": (event.adjusted_start_ts or candidate.start_ts).isoformat(),
                    "preview_end": (event.adjusted_end_ts or candidate.end_ts).isoformat(),
                    "id": candidate.id,
                    "session_id": candidate.session_id,
                    "start_ts": candidate.start_ts.isoformat(),
                    "end_ts": candidate.end_ts.isoformat(),
                    "status": category,
                    "review_status": event.review_status,
                    "score": None if blinded else candidate.highlight_score,
                    "reason": None if blinded else candidate.reason,
                    "claim": claim,
                    "blinded": blinded,
                    "sample_split": split,
                }
            )
        if grouped:
            total = len(items)
            key = {"advice": "advice", "topic": "topic_id", "confidence": "bucket", "low": "bucket"}[triage]
            items.sort(
                key=lambda row: (row.get(key) is None, row.get(key), row["session_id"], row["preview_start"], row["id"])
            )
            items = items[safe_offset : safe_offset + safe_limit]
        sources = source_identities_for_sessions(db, (item["session_id"] for item in items))
        room_notes: dict[int, list[str]] = {}
        for item in items:
            item.update(sources.get(item["session_id"], unknown_source_identity()))
            room = item.get("room_db_id")
            if grouped and role == "admin" and room is not None and room not in room_notes:
                room_notes[room] = suggestions(db, room)
                item["suggestions"] = room_notes[room]
    return {
        "items": items,
        "counts": counts,
        "actor": actor,
        "role": role,
        "blind_mode": settings.review_blind_mode,
        "total": total,
        "offset": safe_offset,
        "limit": safe_limit,
        "has_more": safe_offset + len(items) < total,
    }


@review_router.get("/api/audit", response_model=ReviewAuditResponse)
def get_review_audit(request: Request, limit: int = 100) -> dict:
    """管理员查询人工审核审计日志。"""
    import json

    from app.db.entities import SystemLog
    from app.db.session import get_session
    from app.web.services.review_workflow import review_actor

    _, role = review_actor(request)
    if role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可查看审核审计")
    with get_session() as db:
        rows = db.exec(
            _sql_select(SystemLog)
            .where(SystemLog.module == "review")
            .order_by(SystemLog.created_at.desc())
            .limit(max(1, min(limit, 500)))
        ).all()
    return {
        "items": [
            {
                "id": row.id,
                "event": row.event,
                "message": row.message,
                "context": json.loads(row.context_json) if row.context_json else {},
                "created_at": row.created_at.isoformat(),
            }
            for row in rows
        ]
    }


@review_router.get("/api/{candidate_id}", response_model=ReviewDetailResponse)
def get_review_data(request: Request, candidate_id: int) -> dict:
    """获取审片所需的完整数据:候选详情+转写+弹幕解释+评分曲线+前后上下文。"""
    from app.db.entities import (
        FinalClip,
        HighlightCandidate,
        RawSegment,
        RecordingSession,
    )
    from app.db.session import get_session
    from app.web.services.danmaku_statistics import review_danmaku_counts
    from app.web.services.source_identity import source_identities_for_sessions, unknown_source_identity

    with get_session() as db:
        c = db.get(HighlightCandidate, candidate_id)
        if c is None:
            raise HTTPException(status_code=404, detail="候选不存在")
        source = source_identities_for_sessions(db, [c.session_id]).get(c.session_id, unknown_source_identity())

        event = _require_event(db, c)
        hotspot = _review_hotspot(db, c)

        # 候选可能跨越多个原始分段；转写必须按时间覆盖关系合并。
        transcript_start = event.adjusted_start_ts or c.start_ts
        transcript_end = event.adjusted_end_ts or c.end_ts
        session = db.get(RecordingSession, c.session_id)
        from app.recording.source_location import SegmentCoverage, session_maps
        from app.web.services.review_workflow import public_workflow, review_actor

        actor, role = review_actor(request)
        media = session_maps(db, [c.session_id]).get(c.session_id)
        coverage = media or SegmentCoverage(
            c.session_id,
            db.exec(_sql_select(RawSegment).where(RawSegment.session_id == c.session_id)),
            transcript_start,
        )
        location = coverage.locate(
            media.candidate_key(c) if media else "clip",
            transcript_start,
            transcript_end,
            time_basis="candidate_window",
            occurred_at=c.peak_ts,
            owner=event.segment_id,
            allow_media=media is not None and role == "admin",
        )
        from app.clipping.approved_sources import for_render

        transcript_data = _candidate_transcript(
            db,
            coverage.sections(location),
            transcript_start,
            transcript_end,
            for_render(db, event, transcript_start, transcript_end),
        )

        # 弹幕密度数据:按 5 秒分桶。
        start = c.start_ts
        end = c.end_ts
        margin = 30  # 前后各 30 秒的上下文。

        if start is None or end is None:
            danmaku_buckets = []
            danmaku_window = {"start": None, "end": None, "margin": margin}
        else:
            danmaku_window_start = start.replace(tzinfo=None) if hasattr(start, "replace") and start.tzinfo else start
            # Only import timedelta once.
            from datetime import timedelta

            ctx_start = danmaku_window_start - timedelta(seconds=margin)
            ctx_end = danmaku_window_start + (end - start) + timedelta(seconds=margin)
            danmaku_buckets: list[dict] = []
            if session:
                query_start = ctx_start.replace(tzinfo=None) if ctx_start.tzinfo else ctx_start
                query_end = ctx_end.replace(tzinfo=None) if ctx_end.tzinfo else ctx_end
                bucket_s = 5
                num_buckets = max(1, int((ctx_end - ctx_start).total_seconds() / bucket_s))
                t0_ts = int(datetime_epoch(ctx_start))
                counts = review_danmaku_counts(db, c.session_id, query_start, query_end, t0_ts, num_buckets, bucket_s)
                for i, cnt in enumerate(counts):
                    danmaku_buckets.append(
                        {
                            "t": round(t0_ts + i * bucket_s, 1),
                            "count": cnt,
                        }
                    )

            danmaku_window = {
                "start": ctx_start.isoformat() if hasattr(ctx_start, "isoformat") else str(ctx_start),
                "end": ctx_end.isoformat() if hasattr(ctx_end, "isoformat") else str(ctx_end),
                "margin": margin,
            }

        # 评分解释。
        from app.web.services.review_workflow import model_features

        split = split_for(db, c.session_id)
        features = model_features(c.features_json)
        danmaku_explain = {}
        # 尝试提取 danmaku 解释。
        if "danmaku_explain" in features:
            danmaku_explain = features.pop("danmaku_explain", {})

        # 前后候选上下文。
        prev_candidates = []
        next_candidates = []
        all_cands = db.exec(
            _sql_select(HighlightCandidate)
            .where(
                HighlightCandidate.session_id == c.session_id,
                ~is_chronicle_candidate(),
            )
            .order_by(HighlightCandidate.start_ts.asc())
        ).all()
        for i, cand in enumerate(all_cands):
            if cand.id == candidate_id:
                for pc in all_cands[max(0, i - 2) : i]:
                    prev_candidates.append({"id": pc.id, "score": pc.highlight_score, "reason": pc.reason})
                for nc in all_cands[i + 1 : i + 3]:
                    next_candidates.append({"id": nc.id, "score": nc.highlight_score, "reason": nc.reason})
                break

        # 已有的成品(若有)。
        clips = db.exec(
            _sql_select(FinalClip)
            .where(
                FinalClip.candidate_id == candidate_id,
                ~is_collection_clip(),
            )
            .order_by(FinalClip.created_at.desc())
        ).all()
        from app.web.services._flash import offer

        flash_revision = offer(db, c, event) if role == "admin" and not clips else None
        existing_clips = [
            {
                "id": cl.id,
                **({"file_path": cl.file_path} if role == "admin" else {}),
                "video_url": f"/api/clips/{cl.id}/video",
                "title": cl.title,
            }
            for cl in clips
        ]

    from app.core.config import settings
    from app.web.services.editorial_view import editorial_presentation, legacy_model_score

    blinded = _model_is_blinded(role, split, event)
    if (settings.review_blind_mode or split == "holdout") and role == "reviewer":
        for adjacent in (*prev_candidates, *next_candidates):
            adjacent["score"] = None
            adjacent["reason"] = None

    # 评分维度贡献。
    score_breakdown = []
    dim_labels = {
        "volume": "音量变化",
        "keywords": "关键词命中",
        "speech_rate": "语速变化",
        "laughter": "笑声检测",
        "danmaku": "弹幕突增",
        "danmaku_sentiment": "弹幕情绪",
        "trend": "网感关联",
        "audio_events": "音频事件",
    }
    # 读取权重计算贡献。
    from app.analysis.scoring_config import get_scoring_config

    cfg = get_scoring_config()
    weights = cfg.weights

    for dim, label in dim_labels.items():
        val = features.get(dim, 0.0) if isinstance(features, dict) else 0.0
        w = weights.get(dim, 0.0) if isinstance(weights, dict) else 0.0
        contrib = val * w if isinstance(val, (int, float)) else 0.0
        score_breakdown.append(
            {
                "dim": dim,
                "label": label,
                "value": val,
                "weight": w,
                "contribution": round(contrib, 4),
            }
        )

    return {
        "candidate": {
            "id": c.id,
            "session_id": c.session_id,
            "start_ts": c.start_ts.isoformat() if c.start_ts else None,
            "end_ts": c.end_ts.isoformat() if c.end_ts else None,
            "peak_ts": c.peak_ts.isoformat() if c.peak_ts else None,
            "rule_score": None if blinded else c.rule_score,
            "llm_score": None if blinded else legacy_model_score(c),
            "highlight_score": None if blinded else c.highlight_score,
            "reason": None if blinded else c.reason,
            "status": c.status,
            **({"flash_revision": flash_revision} if flash_revision else {}),
            **source,
        },
        "source": source,
        "source_location": location.model_dump(mode="json") if media is not None else None,
        "editorial": None
        if blinded
        else editorial_presentation(hotspot=hotspot, candidate=c, event=event).model_dump(mode="json"),
        "transcript": transcript_data,
        "danmaku_buckets": danmaku_buckets,
        "danmaku_window": danmaku_window,
        "features": {} if blinded else features,
        "score_breakdown": [] if blinded else score_breakdown,
        "danmaku_explain": {} if blinded else danmaku_explain,
        "prev_candidates": prev_candidates,
        "next_candidates": next_candidates,
        "existing_clips": existing_clips,
        "preview_url": f"/review/api/{candidate_id}/preview",
        "media_url": existing_clips[0]["video_url"] if existing_clips else f"/review/api/{candidate_id}/preview",
        "boundary": {
            "event_id": event.id,
            "adjusted_start_ts": (event.adjusted_start_ts or c.start_ts).isoformat(),
            "adjusted_end_ts": (event.adjusted_end_ts or c.end_ts).isoformat(),
        },
        "workflow": public_workflow(event, actor, role),
        "viewer": {"actor": actor, "role": role, "blinded": blinded, "sample_split": split},
    }


@review_router.get("/api/{candidate_id}/model-outputs")
def review_model_outputs(
    request: Request, candidate_id: int, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100)
) -> list[ModelOutput]:
    """读取候选对应的模型正文，审核员仅可查看非盲审候选明确关联的热点。"""
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.web.services.review_workflow import review_actor

    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        if candidate is None:
            raise HTTPException(404, "候选不存在")
        event = _require_event(db, candidate)
        _, role = review_actor(request)
        if _model_is_blinded(role, split_for(db, candidate.session_id), event):
            raise HTTPException(403, "盲审期间不可查看模型输出")
        hotspot = _review_hotspot(db, candidate)
        if hotspot is not None and hotspot.id is not None:
            return read_outputs(db, candidate.session_id, "hotspot", hotspot.id, offset, limit)
        if role == "admin" and event.segment_id is not None:
            return read_outputs(db, candidate.session_id, "segment", event.segment_id, offset, limit)
        return []


@review_router.post(
    "/api/{candidate_id}/claim", response_model=ReviewMutationResponse, response_model_exclude_unset=True
)
@media_reference_scope()
def claim_review(candidate_id: int, request: Request, payload: ClaimRequest) -> dict:
    """领取候选，防止多位审核员同时修改。"""
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.web.services.review_workflow import (
        add_audit,
        begin_review_write,
        claim_event,
        review_actor,
    )

    actor, role = review_actor(request)
    with get_session() as db:
        begin_review_write(db)
        candidate = db.get(HighlightCandidate, candidate_id)
        if candidate is None:
            raise HTTPException(status_code=404, detail="候选不存在")
        event = _editable_event(db, candidate)
        claim = claim_event(event, actor, role, force=payload.force)
        db.add(event)
        add_audit(db, actor=actor, action="claim", candidate_id=candidate_id, details={"force": payload.force})
    return {"claim": claim}


@review_router.post(
    "/api/{candidate_id}/release", response_model=ReviewMutationResponse, response_model_exclude_unset=True
)
@media_reference_scope()
def release_review(candidate_id: int, request: Request) -> dict:
    """释放候选领取。"""
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.web.services.review_workflow import (
        add_audit,
        begin_review_write,
        release_event,
        review_actor,
    )

    actor, role = review_actor(request)
    with get_session() as db:
        begin_review_write(db)
        candidate = db.get(HighlightCandidate, candidate_id)
        if candidate is None:
            raise HTTPException(status_code=404, detail="候选不存在")
        event = _editable_event(db, candidate)
        release_event(event, actor, role)
        db.add(event)
        add_audit(db, actor=actor, action="release", candidate_id=candidate_id)
    return {"released": True}


@review_router.put(
    "/api/{candidate_id}/draft", response_model=ReviewMutationResponse, response_model_exclude_unset=True
)
@media_reference_scope()
def update_review_draft(candidate_id: int, request: Request, payload: ReviewDraftRequest) -> dict:
    """持久化当前审核草稿。"""
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.web.services.review_workflow import (
        add_audit,
        begin_review_write,
        refresh_claim,
        require_edit_claim,
        review_actor,
        save_draft,
    )

    actor, role = review_actor(request)
    with get_session() as db:
        begin_review_write(db)
        candidate = db.get(HighlightCandidate, candidate_id)
        if candidate is None:
            raise HTTPException(status_code=404, detail="候选不存在")
        event = _editable_event(db, candidate)
        require_edit_claim(event, actor, role)
        draft = save_draft(event, actor, payload.model_dump())
        refresh_claim(event, actor)
        db.add(event)
        add_audit(db, actor=actor, action="save_draft", candidate_id=candidate_id)
    return {"draft": draft}


@review_router.post(
    "/api/{candidate_id}/undo", response_model=ReviewMutationResponse, response_model_exclude_unset=True
)
@media_reference_scope()
def undo_review_action(candidate_id: int, request: Request) -> dict:
    """撤销最近一次边界或审核决策修改。"""
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.web.services.review_workflow import (
        add_audit,
        begin_review_write,
        pop_history,
        refresh_claim,
        require_edit_claim,
        restore_related_state,
        review_actor,
    )

    actor, role = review_actor(request)
    with get_session() as db:
        begin_review_write(db)
        candidate = db.get(HighlightCandidate, candidate_id)
        if candidate is None:
            raise HTTPException(status_code=404, detail="候选不存在")
        event = _require_event(db, candidate)
        require_edit_claim(event, actor, role)
        snapshot = pop_history(db, event)
        if "feedback_entry" in snapshot:
            undo_feedback(db, snapshot["feedback_entry"], actor, snapshot["actor"])
        event.adjusted_start_ts = _parse_saved_datetime(snapshot["adjusted_start_ts"])
        event.adjusted_end_ts = _parse_saved_datetime(snapshot["adjusted_end_ts"])
        event.review_status = str(snapshot["review_status"])
        event.review_reason = snapshot["review_reason"]
        event.review_by = str(snapshot["review_by"])
        candidate.status = str(snapshot["candidate_status"])
        if "subtitle_version" in snapshot:
            from app.clipping.approved_sources import restore_version

            try:
                restore_version(db, candidate, snapshot["subtitle_version"])
            except ValueError as exc:
                raise HTTPException(status_code=409, detail="审核字幕版本已变化，无法撤销") from exc
        restore_related_state(db, candidate_id, snapshot)
        refresh_claim(event, actor)
        db.add(event)
        db.add(candidate)
        add_audit(
            db,
            actor=actor,
            action="undo",
            candidate_id=candidate_id,
            details={"undone_action": snapshot["action"]},
        )
        restored_review_status = event.review_status
        adjusted_start_ts = event.adjusted_start_ts
        adjusted_end_ts = event.adjusted_end_ts
    from app.analysis.threshold_learning import sync_candidate_feedback
    from app.pipeline.highlight_feedback import record_candidate_review_feedback

    record_candidate_review_feedback(
        candidate_id,
        decision=restored_review_status,
        reviewed_by=actor,
    )
    if snapshot["action"] == "submit_review":
        sync_candidate_feedback(candidate_id, decision=restored_review_status)
    return {
        "undone": snapshot["action"],
        "review_status": restored_review_status,
        "adjusted_start_ts": adjusted_start_ts.isoformat() if adjusted_start_ts else None,
        "adjusted_end_ts": adjusted_end_ts.isoformat() if adjusted_end_ts else None,
    }


# ---- 边界调整与重新渲染 ---- #


@review_router.post(
    "/api/{candidate_id}/adjust", response_model=ReviewMutationResponse, response_model_exclude_unset=True
)
@media_reference_scope()
def adjust_boundary(
    candidate_id: int,
    request: Request,
    payload: BoundaryAdjustRequest,
) -> dict:
    """调整入点/出点偏移量,保存调整后的边界到 HighlightEvent。

    :param candidate_id: 候选 id。
    :param payload: 调整量与目标边界。
    :returns: 新的边界。
    """
    from datetime import UTC, timedelta
    from datetime import datetime as _dt

    from app.clipping.core import ClipOptions, validate_clip_boundary
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.web.services.review_workflow import (
        add_audit,
        begin_review_write,
        push_history,
        refresh_claim,
        require_edit_claim,
        review_actor,
    )

    actor, role = review_actor(request)
    with get_session() as db:
        begin_review_write(db)
        c = db.get(HighlightCandidate, candidate_id)
        if c is None:
            raise HTTPException(status_code=404, detail="候选不存在")

        event = _require_event(db, c)
        require_edit_claim(event, actor, role)
        if active_flash(db, candidate_id):
            raise HTTPException(409, "候选仍有闪切作业，请等待作业结束")

        # 应用调整。
        delta = timedelta(seconds=payload.adjust_s)
        current_start = event.adjusted_start_ts or c.start_ts
        current_end = event.adjusted_end_ts or c.end_ts
        proposed_start = current_start + delta if payload.side in ("start", "both") else current_start
        proposed_end = current_end + delta if payload.side in ("end", "both") else current_end

        try:
            validate_clip_boundary(
                c.session_id,
                proposed_start,
                proposed_end,
                max_duration_s=float(ClipOptions.from_settings().max_duration_s),
                candidate_id=candidate_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        push_history(
            db,
            event,
            c,
            action="adjust_boundary",
            actor=actor,
            feedback_entry=remember(db, c, event, actor, adjust=(payload.side, payload.adjust_s)),
        )
        event.adjusted_start_ts = proposed_start
        event.adjusted_end_ts = proposed_end
        from app.db.entities import ReviewStatus

        if event.review_status in ReviewStatus.POSITIVE:
            from app.clipping.approved_sources import freeze

            freeze(db, c, event)
        event.updated_at = _dt.now(UTC)
        event.review_by = actor
        refresh_claim(event, actor)
        db.add(event)
        add_audit(
            db,
            actor=actor,
            action="adjust_boundary",
            candidate_id=candidate_id,
            details={
                "side": payload.side,
                "adjust_s": payload.adjust_s,
                "reason": payload.reason,
                "goal": payload.goal,
            },
        )

        return {
            "event_id": event.id,
            "adjusted_start_ts": event.adjusted_start_ts.isoformat() if event.adjusted_start_ts else None,
            "adjusted_end_ts": event.adjusted_end_ts.isoformat() if event.adjusted_end_ts else None,
            "duration_s": (event.adjusted_end_ts - event.adjusted_start_ts).total_seconds(),
        }


@review_router.post(
    "/api/{candidate_id}/flash", response_model=ReviewMutationResponse, response_model_exclude_unset=True
)
async def confirm_flash(candidate_id: int, request: Request, payload: FlashRequest) -> dict:
    """只接受管理员的显式提交，打开通知链接不触发写操作。"""
    from app.web.services._flash import check_request
    from app.web.services.background_jobs import web_job_manager
    from app.web.services.review_workflow import review_actor

    actor, role = review_actor(request)
    if role != "admin":
        raise HTTPException(403, "仅管理员可以确认闪切投稿")
    identity = await run_sync(partial(check_request, candidate_id, payload.revision, actor))
    job = await web_job_manager.enqueue(
        "flash_publish",
        {"candidate_id": candidate_id, "candidate_identity": identity, "revision": payload.revision},
        label=f"候选 #{candidate_id} 闪切投稿",
        owner=actor,
        dedup_key=f"flash:{identity}",
        cancellable_while_running=False,
    )
    return {"status": "accepted", "job": job}


@review_router.post(
    "/api/{candidate_id}/review", response_model=ReviewMutationResponse, response_model_exclude_unset=True
)
async def submit_review(
    candidate_id: int,
    request: Request,
    payload: ReviewSubmitRequest,
) -> dict:
    """提交审核决断(细粒度), V0.1.12.8: 消除双写, 统一走 approve_event_and_task。

    正向决断时调用 approve_event_and_task 传入外层 db session,
    在同一事务中更新 Task.stage + Event.review_status + Candidate.status。
    明确拒绝时同步更新 Event、Candidate、关联 Task 和未发布 FinalClip。

    :param candidate_id: 候选 id。
    :param decision: 审核决断(approved_solo/rejected/insufficient_context 等)。
    :param reason: 审核原因/备注。
    :returns: 操作结果。
    """
    from app.web.services.background_jobs import job_for_viewer, web_job_manager

    decision, reason, render_identity, actor = await run_sync(
        partial(_submit_review_sync, candidate_id, request, payload)
    )
    job = None
    if render_identity is not None:
        job = await web_job_manager.enqueue(
            "candidate_render",
            {"candidate_id": candidate_id, "candidate_identity": render_identity, "reviewed_by": actor},
            label=f"候选 #{candidate_id} 审核通过出片",
            owner=actor,
            dedup_key=f"candidate-render:{candidate_id}",
        )
        job = job_for_viewer(job, request)
    return {"status": decision, "reason": reason, "job": job}


@media_reference_scope()
def _submit_review_sync(
    candidate_id: int, request: Request, payload: ReviewSubmitRequest, *, expected_triage: str | None = None
) -> tuple[str, str | None, str | None, str]:
    """提交审核决断(细粒度), V0.1.12.8: 消除双写, 统一走 approve_event_and_task。

    正向决断时调用 approve_event_and_task 传入外层 db session,
    在同一事务中更新 Task.stage + Event.review_status + Candidate.status。
    明确拒绝时同步更新 Event、Candidate、关联 Task 和未发布 FinalClip。

    :param candidate_id: 候选 id。
    :param decision: 审核决断(approved_solo/rejected/insufficient_context 等)。
    :param reason: 审核原因/备注。
    :returns: 操作结果。
    """
    from datetime import UTC
    from datetime import datetime as _dt

    from app.db.entities import HighlightCandidate, ReviewStatus, TaskStatus
    from app.db.session import get_session
    from app.web.services.review_workflow import (
        add_audit,
        begin_review_write,
        clear_draft,
        push_history,
        release_event,
        require_edit_claim,
        review_actor,
    )

    decision = payload.decision
    reason = payload.reason
    valid = {
        ReviewStatus.APPROVED_SOLO,
        ReviewStatus.APPROVED_COLLECTION,
        ReviewStatus.IN_COLLECTION,
        ReviewStatus.MAYBE_TOPIC,
        ReviewStatus.HOLD,
        ReviewStatus.NOT_EXCITING,
        ReviewStatus.INSUFFICIENT_CONTEXT,
        ReviewStatus.START_TOO_LATE,
        ReviewStatus.END_TOO_EARLY,
        ReviewStatus.DUPLICATE_CONTENT,
        ReviewStatus.SUBTITLE_ERROR,
        ReviewStatus.VISUAL_ISSUE,
        ReviewStatus.SENSITIVE,
        ReviewStatus.REJECTED,
    }
    if decision not in valid:
        raise HTTPException(status_code=400, detail=f"无效的审核决断: {decision}")

    is_positive = decision in ReviewStatus.POSITIVE

    actor, role = review_actor(request)
    render_identity = None
    with get_session() as db:
        begin_review_write(db)
        c = db.get(HighlightCandidate, candidate_id)
        if c is None:
            raise HTTPException(status_code=404, detail="候选不存在")

        event = _require_event(db, c)
        require_edit_claim(event, actor, role)
        if active_flash(db, candidate_id):
            raise HTTPException(409, "候选仍有闪切作业，请等待作业结束")
        if decision == ReviewStatus.APPROVED_SOLO and has_confirmed_flash(db, candidate_id):
            raise HTTPException(409, "闪切已生成成片，请查看已有成片或明确选择重新剪辑")
        task = _latest_task(db, candidate_id)
        if expected_triage is not None:
            if role != "admin" or decision != ReviewStatus.REJECTED:
                raise HTTPException(403, "仅管理员可以批量驳回低置信候选")
            hotspot = _review_hotspot(db, c)
            if (
                split_for(db, c.session_id) == "holdout"
                or not signals(c, event, hotspot)["eligible"]
                or expected_triage != triage_revision(db, c, event, hotspot)
            ):
                raise HTTPException(409, "候选状态或模型证据已变化，请刷新分流列表")
        push_history(
            db,
            event,
            c,
            action="submit_review",
            actor=actor,
            feedback_entry=remember(db, c, event, actor, decision=decision, reason=reason),
        )

        if is_positive:
            # V0.1.12.8: 正向决断统一走 approve_event_and_task, 传入外层 db
            from app.pipeline.approval import approve_event_and_task

            approved = approve_event_and_task(
                task_id=task.id if task is not None else None,
                event_id=event.id,
                approved_by=actor,
                reason=reason,
                source="human",
                review_decision=decision,
                db=db,
            )
            if not approved:
                raise HTTPException(409, "审核来源关联无效，未提交本次批准")
            if task is not None:
                if decision == ReviewStatus.APPROVED_SOLO:
                    from app.pipeline.stage_result import enqueue_next

                    if task.stage == TaskStatus.APPROVED:
                        enqueue_next(task, TaskStatus.QUEUED_FOR_RENDER)
                        db.add(task)
                    elif task.stage == TaskStatus.APPROVED_WAITING_RENDER:
                        enqueue_next(task, TaskStatus.QUEUED_FOR_RENDER)
                        db.add(task)
            elif decision == ReviewStatus.APPROVED_SOLO:
                render_identity = require_candidate_identity(db, candidate_id)
        elif decision in (ReviewStatus.REJECTED, ReviewStatus.NOT_EXCITING):
            from app.pipeline.rejection import reject_candidate_and_outputs

            reject_candidate_and_outputs(
                db,
                candidate_id,
                rejected_by=actor,
                reason=reason,
                review_decision=decision,
            )
        else:
            # 保留待定、边界或质量问题已被人工处理，不再伪装成“等待审核”。
            event.review_status = decision
            event.review_reason = reason
            event.review_by = actor
            event.updated_at = _dt.now(UTC)
            db.add(event)
            db.add(c)
            if task is not None and task.stage in (
                TaskStatus.AWAITING_REVIEW,
                TaskStatus.CANDIDATE_CREATED,
            ):
                from app.pipeline.stage_result import enqueue_next

                enqueue_next(task, TaskStatus.REVIEWED_WAITING_ACTION)
                db.add(task)

        clear_draft(event)
        release_event(event, actor, role)
        db.add(event)
        add_audit(
            db,
            actor=actor,
            action="submit_review",
            candidate_id=candidate_id,
            details={"decision": decision, "reason": reason, "goal": payload.goal},
        )
        candidate_session_id = c.session_id

    from app.pipeline.highlight_feedback import record_candidate_review_feedback

    record_candidate_review_feedback(
        candidate_id,
        decision=decision,
        reviewed_by=actor,
    )
    from app.analysis.threshold_learning import sync_candidate_feedback

    try:
        threshold_feedback = sync_candidate_feedback(candidate_id, decision=decision)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        # 审核事务已经成功提交；学习链异常只能降级，不能把已生效的审核误报为失败。
        logger.opt(exception=exc).error(
            "审核反馈同步失败 candidate={} session={} decision={} actor={}",
            candidate_id,
            candidate_session_id,
            decision,
            actor,
        )
        threshold_feedback = {"room_id": None, "action": None, "threshold": None}
    logger.info(
        "审核提交 candidate={} session={} room={} decision={} actor={} threshold_action={} threshold_changed={}",
        candidate_id,
        candidate_session_id,
        threshold_feedback.get("room_id"),
        decision,
        actor,
        threshold_feedback.get("action"),
        threshold_feedback.get("threshold"),
    )
    return decision, reason, render_identity, actor


@review_router.post(
    "/api/{candidate_id}/rerender", response_model=ReviewMutationResponse, response_model_exclude_unset=True
)
async def rerender_clip(candidate_id: int, request: Request) -> dict:
    """把调整边界后的切片提交到后台作业。

    :param candidate_id: 候选 id。
    :returns: 新的 clip 信息或状态。
    """
    from app.web.services.background_jobs import job_for_viewer, web_job_manager

    event_id, start_ts, end_ts, source_label, actor, identity = await run_sync(
        partial(_prepare_rerender, candidate_id, request)
    )
    version = f"review-{event_id}-{uuid4().hex[:8]}"
    job = await web_job_manager.enqueue(
        "review_rerender",
        {
            "candidate_id": candidate_id,
            "candidate_identity": identity,
            "start_ts": start_ts.isoformat(),
            "end_ts": end_ts.isoformat(),
            "version": version,
        },
        label=f"{source_label} · 候选 #{candidate_id} 审核版本渲染",
        owner=actor,
        dedup_key=f"review-rerender:{candidate_id}:{start_ts.isoformat()}:{end_ts.isoformat()}",
    )
    return {
        "status": "accepted",
        "job": job_for_viewer(job, request),
        "version": job["payload"]["version"],
        "start_ts": job["payload"]["start_ts"],
        "end_ts": job["payload"]["end_ts"],
    }


@media_reference_scope()
def _prepare_rerender(candidate_id: int, request: Request) -> tuple[int, datetime, datetime, str, str, str]:
    """把调整边界后的切片提交到后台作业。

    :param candidate_id: 候选 id。
    :returns: 新的 clip 信息或状态。
    """
    from app.clipping.core import ClipOptions, validate_clip_boundary
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.web.services.review_workflow import (
        add_audit,
        begin_review_write,
        refresh_claim,
        require_edit_claim,
        review_actor,
    )
    from app.web.services.source_identity import source_identities_for_sessions, unknown_source_identity

    actor, role = review_actor(request)
    with get_session() as db:
        begin_review_write(db)
        c = db.get(HighlightCandidate, candidate_id)
        if c is None:
            raise HTTPException(status_code=404, detail="候选不存在")
        event = _require_event(db, c)
        require_edit_claim(event, actor, role)
        if active_flash(db, candidate_id):
            raise HTTPException(409, "候选仍有闪切作业，请等待作业结束")
        refresh_claim(event, actor)
        start_ts = event.adjusted_start_ts or c.start_ts
        end_ts = event.adjusted_end_ts or c.end_ts
        event_id = event.id
        source_label = source_identities_for_sessions(db, [c.session_id]).get(c.session_id, unknown_source_identity())[
            "source_label"
        ]

        try:
            validate_clip_boundary(
                c.session_id,
                start_ts,
                end_ts,
                max_duration_s=float(ClipOptions.from_settings().max_duration_s),
                candidate_id=candidate_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        db.add(event)
        add_audit(db, actor=actor, action="rerender", candidate_id=candidate_id)
        identity = require_candidate_identity(db, candidate_id)

    return event_id, start_ts, end_ts, source_label, actor, identity


@review_router.get("/api/{candidate_id}/preview")
def get_review_preview(candidate_id: int, peak: bool = False) -> MediaFileResponse:
    """返回候选的按需渲染预览，不要求候选已批准或已出片。"""
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session

    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        if candidate is None:
            raise HTTPException(status_code=404, detail="候选不存在")
        event = _require_event(db, candidate)
        start_ts = event.adjusted_start_ts or candidate.start_ts
        end_ts = event.adjusted_end_ts or candidate.end_ts
        if peak:
            try:
                start_ts, end_ts = peak_window(candidate, event)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

    from loguru import logger

    try:
        preview_path = _ensure_review_preview(candidate_id, start_ts, end_ts)
    except ValueError as exc:
        logger.warning("候选预览边界无效 candidate_id={} error={}", candidate_id, exc)
        raise HTTPException(status_code=422, detail="候选预览边界无效") from exc
    except (OSError, RuntimeError) as exc:
        logger.exception("候选预览渲染失败 candidate_id={}", candidate_id)
        raise HTTPException(status_code=500, detail="候选预览渲染失败") from exc
    return MediaFileResponse(preview_path, media_type="video/mp4")


@review_router.get("/api/{candidate_id}/waveform", response_model=WaveformResponse)
@media_reference_scope()
def get_waveform(
    candidate_id: int,
    resolution: Annotated[int, Query(ge=16, le=4000)] = 400,
    clip_id: Annotated[int | None, Query(gt=0)] = None,
) -> dict:
    """生成音频波形采样数据(FFmpeg→PCM→RMS峰值数组)。

    :param candidate_id: 候选 id。
    :param resolution: 采样点数(默认 400,前端 Canvas 宽度)。
    :param clip_id: 当前播放的成品 ID，缺省时读取候选预览。
    :returns: ``{peaks, duration_s, sample_rate}``。
    """
    with _preview_lock(candidate_id):
        return _read_waveform(candidate_id, resolution, clip_id)


def _read_waveform(candidate_id: int, resolution: int, clip_id: int | None) -> dict:
    """在候选锁内读取预览，通过无临时文件管道 + 原生 SIMD 内核提取波形包络。"""
    import json as _json
    import subprocess as _sp

    from loguru import logger

    from app.accelerators.dispatcher import pcm16_waveform_peaks
    from app.core.resource_governor import ffmpeg_thread_args
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session

    with get_session() as db:
        c = db.get(HighlightCandidate, candidate_id)
        if c is None:
            raise HTTPException(status_code=404, detail="候选不存在")
        event = _require_event(db, c)
        start_ts = event.adjusted_start_ts or c.start_ts
        end_ts = event.adjusted_end_ts or c.end_ts

    try:
        if clip_id is None:
            file_path = str(_ensure_review_preview(candidate_id, start_ts, end_ts))
            duration_s = (end_ts - start_ts).total_seconds()
        else:
            from app.web.routers.media import clip_video_path

            file_path = str(clip_video_path(clip_id, candidate_id=candidate_id))
            duration_s = 0.0
    except (OSError, RuntimeError, ValueError):
        logger.exception("候选波形预览渲染失败 candidate_id={}", candidate_id)
        return {
            "peaks": [],
            "duration_s": 0,
            "sample_rate": 0,
            "error": "候选预览渲染失败",
        }

    from app.core.config import settings

    if duration_s <= 0:
        # 用 ffprobe 获取时长。
        try:
            result = _sp.run(
                [settings.ffprobe_path, "-v", "error", "-print_format", "json", "-show_format", file_path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=True,
            )
            info = _json.loads(result.stdout)
            duration_s = float(info.get("format", {}).get("duration", 0))
        except (OSError, _sp.SubprocessError, ValueError) as exc:
            logger.opt(exception=exc).error("波形时长探测失败 candidate_id={}", candidate_id)
            return {"peaks": [], "duration_s": None, "sample_rate": 0, "error": "波形时长探测失败"}

    if duration_s <= 0:
        return {"peaks": [0.0] * resolution, "duration_s": 0, "sample_rate": 0}

    # 使用实际播放文件的完整单声道 PCM，直接经内存管道对接原生峰值分桶核，零临时文件落盘。
    sample_rate = 8000  # 低频足以表示波形包络
    try:
        proc = _sp.run(
            [
                settings.ffmpeg_path,
                "-hide_banner",
                "-v",
                "error",
                *ffmpeg_thread_args(),
                "-i",
                file_path,
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(sample_rate),
                "-f",
                "s16le",
                "pipe:1",
            ],
            check=True,
            timeout=30,
            capture_output=True,
        )
        raw = proc.stdout
    except (OSError, _sp.SubprocessError) as exc:
        logger.opt(exception=exc).error("波形生成失败 candidate_id={}", candidate_id)
        return {
            "peaks": [],
            "duration_s": duration_s,
            "sample_rate": sample_rate,
            "error": "FFmpeg 波形生成失败",
        }

    # 解析 16-bit signed PCM 并通过原生面向过程内核单遍分桶。
    sample_count = len(raw) // 2
    if sample_count and clip_id is None:
        duration_s = sample_count / sample_rate
    if sample_count < resolution:
        return {"peaks": [0.0] * resolution, "duration_s": duration_s, "sample_rate": sample_rate}

    peaks = pcm16_waveform_peaks(raw, resolution)
    return {"peaks": peaks, "duration_s": round(duration_s, 2), "sample_rate": sample_rate}


def _parse_saved_datetime(value: object) -> datetime | None:
    """解析撤销历史中的 ISO 时间并统一为 UTC。"""
    from datetime import UTC

    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
