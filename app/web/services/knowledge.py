# ruff: noqa: D100
from __future__ import annotations

from sqlmodel import Session

from app.analysis.knowledge import Evidence
from app.analysis.knowledge_sources import EvidenceView, candidates
from app.db.entities import RawSegment
from app.web.services.transcripts import TranscriptMediaError, TranscriptMediaIdentityError, _registered_media


def _verify_media(db: Session, view: EvidenceView) -> None:
    if view.state != "located" or not view.local or not view.location:
        return
    ids = {span.segment_id for span in view.location.spans if span.media_url and span.segment_id}
    if view.local.kind == "audio":
        ids.add(view.local.row_id)
    for segment_id in ids:
        row = db.get(RawSegment, segment_id)
        state = "missing"
        if row is not None and row.session_id == view.local.session_id:
            try:
                _registered_media(db, row)
                continue
            except TranscriptMediaIdentityError:
                state = "ambiguous"
            except TranscriptMediaError:
                state = "missing"
        if view.local.kind == "audio":
            view.state = "ambiguous" if state == "ambiguous" else "missing"
        for span in view.location.spans:
            if span.segment_id == segment_id:
                span.status = "ambiguous" if state == "ambiguous" else "gap"
                span.media_url = None
    statuses = {span.status for span in view.location.spans}
    if len(statuses) == 1:
        view.location.status = next(iter(statuses))
    elif statuses:
        view.location.status = "partial"


def resolve(db: Session, evidence: Evidence) -> EvidenceView:
    """在同源快照间优先选能核对固定修订且原件可读的位置。"""
    rank = {"ambiguous": 0, "revision_missing": 1, "missing": 2, "located": 3}
    best: EvidenceView | None = None
    for view in candidates(db, evidence):
        _verify_media(db, view)
        if view.state == "located" and (view.location is None or view.location.status == "located"):
            return view
        if best is None or (rank[view.state], view.excerpt is not None) > (rank[best.state], best.excerpt is not None):
            best = view
    return best or EvidenceView(evidence=evidence, excerpt=evidence.chat_text)
