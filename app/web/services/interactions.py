# ruff: noqa: D100
from __future__ import annotations

from datetime import timedelta

from pydantic import BaseModel
from sqlmodel import Session, select

from app.analysis.interaction_graph import Edge, connected
from app.analysis.interaction_index import EventHit, copies, current_index
from app.analysis.source_history import journal
from app.db.entities import RawSegment
from app.recording.source_location import SourceLocation, session_maps
from app.web.services.knowledge import verify_location


class Endpoint(BaseModel):
    """可回看的互动及其原片位置，原件不可用时保留历史文字。"""

    hit: EventHit
    location: SourceLocation | None


class Connection(BaseModel):
    """带有两个独立来源的有向关系。"""

    edge: Edge
    source: Endpoint | None
    target: Endpoint | None


class EventDetails(BaseModel):
    """当前所选观察、入边和出边。"""

    selected: Endpoint
    links: list[Connection]


def endpoint(db: Session, hit: EventHit) -> Endpoint:
    """按原始场次、分段、修订确定坐标，归属变化后不沿用旧播放地址。"""
    sid, event = hit.session_id, hit.record.event
    state = current_index(db, sid)
    media = session_maps(db, [sid]).get(sid)
    found = Endpoint(hit=hit, location=None)
    if not state or media is None:
        return found
    if event.kind == "speech":
        if media.identity.origin == "archive":
            segment = db.exec(
                select(RawSegment).where(RawSegment.session_id == sid, RawSegment.seq == event.segment)
            ).first()
        else:
            segment = (
                db.get(RawSegment, event.segment + media.identity.offsets.get("raw_segments", 0))
                if event.segment is not None
                else None
            )
        if segment is None or segment.id is None or segment.session_id != sid:
            return found
        if not any(v.id == event.revision for v in journal(db, sid, segment.id)):
            return found
        location = media.transcript(segment)
        if event.start is not None and event.end is not None and location.spans:
            if segment.duration_s is None or not 0 <= event.start < event.end <= segment.duration_s:
                return found
            for span in location.spans:
                if span.segment_id == segment.id and span.status == "located":
                    span.source_start_s, span.source_end_s = event.start, event.end
                    if span.session_start_s is not None:
                        span.session_start_s, span.session_end_s = (
                            span.session_start_s + event.start,
                            span.session_start_s + event.end,
                        )
                    location.session_start_s, location.session_end_s = span.session_start_s, span.session_end_s
        location.evidence_id = event.id
        verify_location(db, location, segment.id)
    else:
        at = (
            event.media_offset_at
            or event.occurred
            or (event.received - timedelta(seconds=media.lag) if event.received else None)
        )
        basis = (
            "import_media_offset"
            if event.media_offset_at
            else "platform_event"
            if event.occurred
            else "estimated_from_receipt"
        )
        location = media.locate(
            event.id, at, at, time_basis=basis, occurred_at=event.occurred, collected_at=event.received
        )
        verify_location(db, location)
    found.location = location
    return found


def detail(db: Session, hit: EventHit) -> EventDetails:
    """从任一端展开关系，遇到同源副本优先选择实际可以播放的版本。"""
    selected = endpoint(db, hit)

    def rank(option: Endpoint) -> tuple[bool, bool, bool]:
        return (
            option.hit.record.active,
            bool(option.location and option.location.status == "located"),
            option.location is not None,
        )

    resolved: dict[str, Endpoint] = {}

    def other(eid: str) -> Endpoint | None:
        if eid in resolved:
            return resolved[eid]
        best = selected if eid == hit.record.event.id else None
        for candidate in copies(db, eid):
            option = endpoint(db, candidate)
            if best is None or rank(option) > rank(best):
                best = option
            if best.hit.record.active and best.location and best.location.status == "located":
                break
        if best:
            resolved[eid] = best
        return best

    return EventDetails(
        selected=other(hit.record.event.id) or selected,
        links=[
            Connection(edge=edge, source=other(edge.source), target=other(edge.target))
            for edge in connected(db, hit.record.event.id)
        ],
    )
