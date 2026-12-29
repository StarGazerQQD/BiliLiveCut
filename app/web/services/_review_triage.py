from __future__ import annotations

from collections.abc import Iterable, Iterator
from itertools import islice
from statistics import median
from typing import TYPE_CHECKING

from sqlmodel import select

from app.analysis.editorial_evidence import hotspot_source_segment
from app.analysis.editorial_samples import split_for
from app.analysis.reanalysis_targets import ReanalysisTarget, target_fingerprint, target_protection
from app.analysis.scoring_config import get_scoring_config
from app.db.candidate_origin import is_chronicle_candidate
from app.db.entities import (
    CandidateStatus,
    HighlightCandidate,
    HighlightEvent,
    HighlightTopic,
    HotspotEvent,
    HotspotStatus,
    RecordingSession,
    ReviewStatus,
    Topic,
    TopicStatus,
)
from app.web.services.editorial_view import editorial_presentation
from app.web.services.review_workflow import claim_state, decode_features, has_flash_review, has_review_draft

if TYPE_CHECKING:
    from sqlmodel import Session


def signals(candidate: HighlightCandidate, event: HighlightEvent, hotspot: HotspotEvent | None) -> dict[str, object]:
    """沿用审片详情的证据校验，区分语义置信度与编辑建议。"""
    view = editorial_presentation(hotspot=hotspot, candidate=candidate, event=event)
    result = view.execution.result if view.execution else None
    confidence = None
    if hotspot is not None:
        info = decode_features(hotspot.features_json).get("event_enrichment")
        if (
            isinstance(info, dict)
            and info.get("source") == "llm"
            and info.get("status") == "succeeded"
            and info.get("error") is None
            and 0 <= hotspot.semantic_confidence <= 1
        ):
            confidence = hotspot.semantic_confidence
    bucket = "unknown" if confidence is None else "low" if confidence < 0.4 else "mid" if confidence < 0.75 else "high"
    advice = result.verdict if result else "unknown"
    expand = bool(result and result.boundary_status == "needs_expansion")
    eligible = (
        bucket == "low"
        and advice in {"reject", "needs_review"}
        and not expand
        and candidate.status == CandidateStatus.PENDING
        and event.review_status == ReviewStatus.PENDING
        and event.review_by == "auto"
        and not claim_state(event)["active"]
        and event.adjusted_start_ts is None
        and event.adjusted_end_ts is None
        and not has_review_draft(event.features_json)
    )
    return {"advice": advice, "expand": expand, "confidence": confidence, "bucket": bucket, "eligible": eligible}


def triage_revision(
    db: Session, candidate: HighlightCandidate, event: HighlightEvent, hotspot: HotspotEvent | None
) -> str | None:
    """使用重分析的来源指纹和任务保护，提交时在写事务中重新核验。"""
    if hotspot is None or hotspot.id is None or candidate.id is None or event.id is None:
        return None
    segment = hotspot_source_segment(db, hotspot)
    if segment is None:
        return None
    target = ReanalysisTarget(
        key=f"hotspot:{hotspot.id}",
        kind="hotspot",
        source_id=hotspot.id,
        session_id=candidate.session_id,
        segment_id=segment,
        peak_ts=hotspot.peak_ts,
        candidate_id=candidate.id,
        event_id=event.id,
    )
    if target_protection(db, target):
        return None
    return target_fingerprint(db, target)


def queue_rows(
    db: Session, rows: Iterable[tuple[HighlightCandidate, HighlightEvent]], *, grouped: bool
) -> Iterator[tuple[HighlightCandidate, HighlightEvent, HotspotEvent | None, tuple[int, str] | None]]:
    """按块读取关联热点和优先主题，避免每个候选分别查询。"""
    iterator = iter(rows)
    while batch := list(islice(iterator, 250)):
        hotspots: dict[int, HotspotEvent] = {}
        topics: dict[int, tuple[int, str]] = {}
        if grouped:
            for hotspot in db.exec(
                select(HotspotEvent)
                .where(
                    HotspotEvent.candidate_id.in_([c.id for c, _ in batch]),
                    HotspotEvent.status.in_(
                        [HotspotStatus.PROVISIONAL, HotspotStatus.ENRICHING, HotspotStatus.CONFIRMED]
                    ),
                )
                .order_by(HotspotEvent.id)
            ):
                if hotspot.candidate_id is not None:
                    hotspots.setdefault(hotspot.candidate_id, hotspot)
            for event_id, topic_id, title in db.exec(
                select(HighlightTopic.event_id, Topic.id, Topic.title)
                .join(Topic, Topic.id == HighlightTopic.topic_id)
                .join(HighlightEvent, HighlightEvent.id == HighlightTopic.event_id)
                .where(
                    HighlightTopic.event_id.in_([e.id for _, e in batch]),
                    Topic.session_id == HighlightEvent.session_id,
                    Topic.status.in_([TopicStatus.AUTO, TopicStatus.CONFIRMED]),
                )
                .order_by(
                    HighlightTopic.confirmed_by_user.desc(),
                    HighlightTopic.is_manual.desc(),
                    HighlightTopic.confidence.desc(),
                    Topic.id,
                )
            ):
                topics.setdefault(event_id, (topic_id, title or f"话题 {topic_id}"))
        for candidate, event in batch:
            hotspot = hotspots.get(candidate.id)
            if hotspot and hotspot.session_id != candidate.session_id:
                hotspot = None
            yield candidate, event, hotspot, topics.get(event.id)


def suggestions(db: Session, room_id: int) -> list[str]:
    """只统计最近的有效人工编辑，每个候选最多一票，不修改评分设置。"""
    pre: list[float] = []
    post: list[float] = []
    music = 0
    tuning: dict[int, bool] = {}
    for candidate, event in db.exec(
        select(HighlightCandidate, HighlightEvent)
        .join(HighlightEvent, HighlightEvent.candidate_id == HighlightCandidate.id)
        .join(RecordingSession, RecordingSession.id == HighlightCandidate.session_id)
        .where(
            RecordingSession.room_id == room_id,
            HighlightEvent.session_id == RecordingSession.id,
            ~is_chronicle_candidate(),
            HighlightEvent.review_by != "auto",
        )
        .order_by(HighlightEvent.updated_at.desc(), HighlightEvent.id.desc())
        .limit(100)
    ):
        sid = candidate.session_id
        if sid not in tuning:
            tuning[sid] = split_for(db, sid) == "tuning"
        if not tuning[sid] or has_flash_review(event, candidate):
            continue
        if event.review_status in {ReviewStatus.REJECTED, ReviewStatus.NOT_EXCITING}:
            music += int(event.review_reason == "挂机背景音乐")
            continue
        if event.adjusted_start_ts and event.adjusted_start_ts != candidate.start_ts:
            pre.append((candidate.start_ts - event.adjusted_start_ts).total_seconds())
        if event.adjusted_end_ts and event.adjusted_end_ts != candidate.end_ts:
            post.append((event.adjusted_end_ts - candidate.end_ts).total_seconds())
    cfg = get_scoring_config()
    notes = []
    for values, base, label in ((pre, cfg.pre_roll_s, "前置留白"), (post, cfg.post_roll_s, "后置留白")):
        if len(values) >= 3:
            change = median(values)
            target = max(0, min(600, base + change))
            if target != base:
                notes.append(
                    f"{len(values)} 条调界的中位偏差为 {change:+g} 秒，建议{label}从 {base:g} 秒调到 {target:g} 秒"
                )
    if music >= 3 and cfg.weights.get("volume", 0) > 0:
        notes.append(f"{music} 条因挂机背景音乐驳回，建议降低音量权重（当前 {cfg.weights['volume']:g}）")
    return notes
