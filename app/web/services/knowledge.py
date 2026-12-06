# ruff: noqa: D100
from __future__ import annotations

from sqlmodel import Session

from app.analysis.knowledge import Evidence
from app.analysis.knowledge_sources import EvidenceView, candidates
from app.db.entities import RawSegment
from app.recording.source_location import SourceLocation
from app.web.services.transcripts import TranscriptMediaError, TranscriptMediaIdentityError, _registered_media


def verify_location(db: Session, location: SourceLocation, audio_id: int | None = None) -> dict[int, str]:
    """按实际媒体归属及文件状态核对所有播放入口。"""
    ids = {span.segment_id for span in location.spans if span.media_url and span.segment_id}
    if audio_id is not None:
        ids.add(audio_id)
    unavailable: dict[int, str] = {}
    for segment_id in ids:
        row = db.get(RawSegment, segment_id)
        state = "missing"
        if row is not None and row.session_id == location.session_id:
            try:
                _registered_media(db, row)
                continue
            except TranscriptMediaIdentityError:
                state = "ambiguous"
            except TranscriptMediaError:
                state = "missing"
        unavailable[segment_id] = state
        for span in location.spans:
            if span.segment_id == segment_id:
                span.status = "ambiguous" if state == "ambiguous" else "gap"
                span.media_url = None
    statuses = {span.status for span in location.spans}
    if len(statuses) == 1:
        location.status = next(iter(statuses))
    elif statuses:
        location.status = "partial"
    return unavailable


def resolve(db: Session, evidence: Evidence) -> EvidenceView:
    """在同源快照间优先选能核对固定修订且原件可读的位置。"""
    rank = {"ambiguous": 0, "revision_missing": 1, "missing": 2, "located": 3}
    best: EvidenceView | None = None
    for view in candidates(db, evidence):
        if view.state == "located" and view.local and view.location:
            audio_id = view.local.row_id if view.local.kind == "audio" else None
            unavailable = verify_location(db, view.location, audio_id)
            if audio_id is not None and unavailable:
                view.state = "ambiguous" if "ambiguous" in unavailable.values() else "missing"
        if view.state == "located" and (view.location is None or view.location.status == "located"):
            return view
        if best is None or (rank[view.state], view.excerpt is not None) > (rank[best.state], best.excerpt is not None):
            best = view
    return best or EvidenceView(evidence=evidence, excerpt=evidence.chat_text)
