# ruff: noqa: D100
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel
from sqlmodel import Session, select

from app.analysis.source_history import SourceRevision, journal, observed_revisions, source_address
from app.analysis.summary_history import ConsumedSource, FrozenSummary, frozen_summaries
from app.db.entities import RawSegment, Transcript
from app.db.session import get_session
from app.recording.source_location import SessionMedia, SourceLocation, session_maps
from app.web.services.transcripts import (
    TranscriptMediaError,
    TranscriptMediaIdentityError,
    TranscriptNotFoundError,
    _registered_media,
)

ReplayMode = Literal["current", "as_of", "corrected"]


class ReplayTimeError(ValueError):
    """所选模式需要明确且无歧义的查询时间。"""


class ReplaySource(BaseModel):
    """同一项来源在冻结摘要和选定视图中的版本。"""

    segment_id: int
    role: str
    consumed: SourceRevision | None
    selected: SourceRevision | None
    state: Literal["available", "transcript_only", "unavailable", "ambiguous"]
    media_url: str | None
    location: SourceLocation | None = None


class SourceReplay(BaseModel):
    """分段修订、实际消费记录和去重后的来源。"""

    mode: ReplayMode
    at: AwareDatetime | None
    revisions: list[SourceRevision]
    selected: SourceRevision | None
    frozen: FrozenSummary | None
    compression: FrozenSummary | None
    sources: list[ReplaySource]
    evidence_roots: list[str]
    consumed_roots: list[str]


def _history(db: Session, segment: RawSegment) -> list[SourceRevision]:
    stored = journal(db, segment.session_id, segment.id)
    if stored:
        return stored
    current = db.exec(select(Transcript).where(Transcript.segment_id == segment.id)).first()
    return observed_revisions(current, source_address(db, segment)) if current else []


def _at(states: list[SourceRevision], at: datetime | None) -> list[SourceRevision]:
    return [v for v in states if v.available_at and v.available_at <= at] if at else states


def _source(
    db: Session,
    session_id: int,
    item: ConsumedSource,
    mode: ReplayMode,
    at: datetime | None,
    media: SessionMedia | None,
    *,
    frozen: bool,
) -> ReplaySource:
    segment = db.get(RawSegment, item.segment_id)
    result = ReplaySource(
        segment_id=item.segment_id, role=item.role, consumed=None, selected=None, state="unavailable", media_url=None
    )
    if segment and segment.session_id != session_id:
        segment = None
        result.state = "ambiguous"
    states = journal(db, session_id, item.segment_id) if segment is None else _history(db, segment)
    consumed = next((value for value in states if value.id == item.revision), None)
    if mode != "current" and not frozen and not _at(states, at):
        return result
    visible = _at(states, at) if mode == "as_of" else states
    selected = consumed if mode == "as_of" and frozen else visible[-1] if visible else None
    if segment:
        current = source_address(db, segment)
        for revision in (consumed, selected):
            if revision and (current.library, current.session_key, current.segment) != (
                revision.address.library,
                revision.address.session_key,
                revision.address.segment,
            ):
                result.state = "ambiguous"
                return result
    result.selected, result.consumed = selected, consumed
    if selected and selected.text is not None and result.state != "ambiguous":
        result.state = "transcript_only"
    if segment is None:
        return result
    try:
        _registered_media(db, segment)
    except TranscriptMediaIdentityError:
        result.state = "ambiguous"
        return result
    except TranscriptMediaError:
        return result
    result.state = "available"
    result.media_url = f"/api/sessions/{session_id}/segments/{segment.id}/source"
    if media is not None:
        result.location = media.transcript(segment)
    return result


def replay(session_id: int, segment_id: int, mode: ReplayMode, at: datetime | None) -> SourceReplay:
    """按可用时间还原原文与摘要；纠正版保留旧摘要并展示后来可用的源版本。"""
    if mode != "current" and at is None or mode == "current" and at is not None:
        raise ReplayTimeError("历史回放和采用后来纠正的复盘需要指定带时区的时点，当前视图无需时点")
    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        local = segment is not None and segment.session_id == session_id
        states = _history(db, segment) if local else journal(db, session_id, segment_id)
        snapshots = frozen_summaries(db, session_id, segment_id)
        if not local and not states and not snapshots:
            raise TranscriptNotFoundError("场次中未找到该分段")
        visible = _at(states, at) if mode == "as_of" else states
        freezes = [f for f in snapshots if f.stage == "summary" and (at is None or f.available_at <= at)]
        frozen = freezes[-1] if freezes else None
        if mode == "corrected" and frozen is None and not _at(states, at):
            visible = []
        compression = next(
            (f for f in snapshots if frozen and f.stage == "compact" and f.operation == frozen.compact_operation), None
        )
        selected = visible[-1] if visible else None
        refs = frozen.sources if frozen else [ConsumedSource(role="target", segment_id=segment_id, revision=None)]
        media = session_maps(db, [session_id]).get(session_id)
        sources = [_source(db, session_id, ref, mode, at, media, frozen=frozen is not None) for ref in refs]
        roots = sorted(
            {
                root
                for source in sources
                if source.selected and source.role != "following"
                for root in source.selected.chains()
            }
        )
        consumed_roots = sorted(
            {
                root
                for source in sources
                if source.consumed and source.role != "following"
                for root in source.consumed.chains()
            }
        )
        return SourceReplay(
            mode=mode,
            at=at,
            selected=selected,
            revisions=visible,
            frozen=frozen,
            compression=compression,
            sources=sources,
            evidence_roots=roots,
            consumed_roots=consumed_roots,
        )
