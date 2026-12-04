# ruff: noqa: D100
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from math import isfinite
from pathlib import PureWindowsPath
from typing import Literal

from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.analysis.timeline import datetime_epoch
from app.db.entities import AppSetting, Danmaku, HighlightCandidate, LiveRoom, RawSegment, RecordingSession
from app.recording.danmaku_evidence import DanmakuEvidence
from app.recording.intents import SESSION_PREFIX, RecordingExecution
from app.recording.session_storage import OWNER_PREFIX
from app.recording.source_clocks import CLOCK_PREFIX, IDENTITY_PREFIX, MessageClock, SourceIdentity, session_identity

SpanStatus = Literal["located", "gap", "ambiguous", "unknown"]


class SourceSpan(BaseModel):
    """一个有明确归属的文件范围，或该范围内的缺口和歧义。"""

    status: SpanStatus
    session_start_s: float | None = None
    session_end_s: float | None = None
    segment_id: int | None = None
    file_name: str | None = None
    source_start_s: float | None = None
    source_end_s: float | None = None
    media_url: str | None = None
    reconnect: bool = False


class SourceLocation(BaseModel):
    """证据的稳定身份、原始时钟和对应的场次与文件时间。"""

    evidence_id: str
    session_id: int
    status: Literal["located", "partial", "gap", "ambiguous", "unknown"]
    occurred_at: datetime | None = None
    collected_at: datetime | None = None
    time_basis: str
    session_start_s: float | None = None
    session_end_s: float | None = None
    spans: list[SourceSpan] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class SourceSection:
    """已定位原片内的一段连续素材，偏移量均从文件起点计算。"""

    segment: RawSegment
    start_s: float
    end_s: float

    @property
    def file_duration(self) -> float:
        """返回原片登记时长，用于判断摘录是否涵盖整份转写。"""
        if self.segment.duration_s is not None and isfinite(self.segment.duration_s) and self.segment.duration_s > 0:
            return self.segment.duration_s
        assert self.segment.start_ts is not None and self.segment.end_ts is not None
        return round(datetime_epoch(self.segment.end_ts) - datetime_epoch(self.segment.start_ts), 6)


def can_concat_sections(sections: list[SourceSection]) -> bool:
    """完整原片拼接要求每处切换刚好对应前一文件终点及后一文件起点。"""
    return all(a.end_s == round(a.file_duration, 6) and b.start_s == 0 for a, b in pairwise(sections))


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC) if value else None


def message_clocks(db: Session, ids: Iterable[int]) -> dict[int, MessageClock]:
    """一次读取本页消息的补充时钟。"""
    rows = db.exec(select(AppSetting).where(AppSetting.key.in_([f"{CLOCK_PREFIX}{i}" for i in ids])))
    return {int(row.key.removeprefix(CLOCK_PREFIX)): MessageClock.model_validate_json(row.value) for row in rows}


class SegmentCoverage:
    """按已登记分段定位原片区间，保留缺口和来源重叠。"""

    def __init__(self, session_id: int, segments: Iterable[RawSegment], origin: datetime) -> None:
        self.session_id = session_id
        self.origin = datetime_epoch(origin)
        self.unknown = False
        self.intervals: list[tuple[float, float, RawSegment]] = []
        for seg in segments:
            if not seg.start_ts:
                self.unknown = True
                continue
            start = datetime_epoch(seg.start_ts)
            self.origin = min(self.origin, start)
            ends = [datetime_epoch(seg.end_ts)] if seg.end_ts else []
            if seg.duration_s is not None and isfinite(seg.duration_s) and seg.duration_s > 0:
                ends.append(start + seg.duration_s)
            if ends and min(ends) > start:
                self.intervals.append((start, min(ends), seg))
            else:
                self.unknown = True
        self.intervals.sort(key=lambda entry: (entry[0], entry[1], entry[2].seq))
        self.by_id = {segment.id: segment for _, _, segment in self.intervals}
        self.starts = [start for start, _, _ in self.intervals]
        self.max_ends: list[float] = []
        for _, end, _ in self.intervals:
            self.max_ends.append(max(end, self.max_ends[-1]) if self.max_ends else end)
        self.reconnect_ids: set[int] = set()

    def sections(self, location: SourceLocation) -> list[SourceSection]:
        """合并相邻且来自同一原片的范围，省略无法确定归属的区间。"""
        selected: list[SourceSection] = []
        for span in location.spans:
            if span.status != "located" or span.source_start_s is None or span.source_end_s is None:
                continue
            segment = self.by_id[span.segment_id]
            start = span.source_start_s
            if selected and selected[-1].segment.id == segment.id and selected[-1].end_s == start:
                start = selected.pop().start_s
            selected.append(SourceSection(segment, start, span.source_end_s))
        return selected

    def _span(self, seg: RawSegment, lo: float, hi: float, *, allow_media: bool) -> SourceSpan:
        return SourceSpan(
            status="located",
            segment_id=seg.id,
            file_name=PureWindowsPath(seg.file_path).name,
            source_start_s=round(lo, 6),
            source_end_s=round(hi, 6),
            media_url=f"/api/sessions/{self.session_id}/segments/{seg.id}/source" if allow_media else None,
            reconnect=seg.id in self.reconnect_ids,
        )

    def locate(
        self,
        evidence_id: str,
        start: datetime | None,
        end: datetime | None,
        *,
        time_basis: str,
        occurred_at: datetime | None = None,
        collected_at: datetime | None = None,
        owner: int | None = None,
        allow_media: bool = True,
    ) -> SourceLocation:
        """按左闭右开区间解析，每个子范围保留来源或无法匹配的原因。"""
        result = SourceLocation(
            evidence_id=evidence_id,
            session_id=self.session_id,
            status="unknown",
            occurred_at=_utc(occurred_at),
            collected_at=_utc(collected_at),
            time_basis=time_basis,
        )
        if start is None or end is None:
            return result
        lo, hi = datetime_epoch(start), datetime_epoch(end)
        if hi < lo:
            return result
        result.session_start_s, result.session_end_s = round(lo - self.origin, 6), round(hi - self.origin, 6)
        point = lo == hi
        left = bisect_right(self.max_ends, lo)
        right = bisect_right(self.starts, hi) if point else bisect_left(self.starts, hi)
        candidates = [item for item in self.intervals[left:right] if item[1] > lo]
        boundaries = sorted({lo, hi, *(x for a, b, _ in candidates for x in (a, b) if lo < x < hi)})
        for a, b in [(lo, hi)] if point else pairwise(boundaries):
            covering = [(s, seg) for s, e, seg in candidates if s <= a < e]
            preferred = next((item for item in covering if owner is not None and item[1].id == owner), None)
            if preferred or len(covering) == 1:
                begin, seg = preferred or covering[0]
                span = self._span(seg, a - begin, b - begin, allow_media=allow_media)
            elif covering:
                span = SourceSpan(status="ambiguous")
            else:
                span = SourceSpan(status="unknown" if self.unknown or not self.intervals else "gap")
            span.session_start_s, span.session_end_s = round(a - self.origin, 6), round(b - self.origin, 6)
            result.spans.append(span)
        states = {span.status for span in result.spans}
        if len(states) == 1:
            result.status = result.spans[0].status
        elif "located" in states:
            result.status = "partial"
        elif "ambiguous" in states:
            result.status = "ambiguous"
        return result


class SessionMedia(SegmentCoverage):
    """结合场次的来源身份、采集时钟和重连记录定位证据。"""

    def __init__(
        self, session: RecordingSession, segments: list[RawSegment], identity: SourceIdentity, platform: str, lag: float
    ) -> None:
        assert session.id is not None
        super().__init__(session.id, segments, session.started_at)
        self.identity = identity
        self.platform = platform
        self.lag = lag
        remaining = set(identity.attempts[1:])
        for seg in sorted(segments, key=lambda s: s.seq):
            prefix = PureWindowsPath(seg.file_path).name.rpartition("_")[0] + "_"
            if prefix in remaining and seg.id is not None:
                self.reconnect_ids.add(seg.id)
                remaining.remove(prefix)

    def key(self, kind: str, row_id: int, part: str | None = None) -> str:
        """根据重建前的原始行编号生成证据引用。"""
        number = row_id - self.identity.offsets.get(kind, 0)
        return f"{self.identity.namespace}:{kind}:{number}" + (f":{part}" if part else "")

    def candidate_key(self, candidate: HighlightCandidate) -> str:
        """区分同一场次中先后复用数据库行号的候选。"""
        assert candidate.id is not None
        created = candidate.created_at.replace(tzinfo=candidate.created_at.tzinfo or UTC).astimezone(UTC)
        return self.key("highlight_candidates", candidate.id, created.isoformat(timespec="microseconds"))

    def transcript(self, seg: RawSegment) -> SourceLocation:
        """完整转写直接关联原始分段，不要求历史文件含场次时钟。"""
        assert seg.id is not None
        key = self.key("raw_segments", seg.id, "full_transcript")
        duration = seg.duration_s
        if duration is None and seg.start_ts and seg.end_ts:
            duration = datetime_epoch(seg.end_ts) - datetime_epoch(seg.start_ts)
        if duration is not None and isfinite(duration) and duration > 0:
            span = self._span(seg, 0, duration, allow_media=True)
            if seg.start_ts:
                span.session_start_s = round(datetime_epoch(seg.start_ts) - self.origin, 6)
                span.session_end_s = round(span.session_start_s + duration, 6)
            return SourceLocation(
                evidence_id=key,
                session_id=self.session_id,
                status="located",
                time_basis="segment_local",
                session_start_s=span.session_start_s,
                session_end_s=span.session_end_s,
                spans=[span],
            )
        return self.locate(key, None, None, time_basis="segment_local")

    def comment(self, row: Danmaku, clock: MessageClock | None) -> SourceLocation:
        """依据实际平台协议保留消息的发生、接收或导入时间。"""
        assert row.id is not None
        key = self.key("danmaku", row.id)
        if clock and clock.archive_record:
            key = f"{self.identity.namespace}:danmaku:{clock.archive_record}"
        if self.platform == "bilibili":
            occurred = clock.occurred_at if clock else None
            collected = row.ts
            at = occurred or (row.ts - timedelta(seconds=self.lag))
            basis = "platform_event" if occurred else "estimated_from_receipt"
        elif self.platform == "local":
            occurred = collected = None
            at, basis = row.ts, "import_media_offset"
        elif self.platform and self.platform != "unknown":
            occurred, collected = row.ts, clock.collected_at if clock else None
            at, basis = row.ts, "platform_event"
        else:
            occurred = collected = at = None
            basis = "unknown"
        return self.locate(key, at, at, time_basis=basis, occurred_at=occurred, collected_at=collected)


def session_maps(db: Session, session_ids: Iterable[int]) -> dict[int, SessionMedia]:
    """批量装载一页证据的场次边界、归属和事件时钟参数。"""
    ids = set(session_ids)
    if not ids:
        return {}
    sessions = db.exec(
        select(RecordingSession, LiveRoom)
        .outerjoin(LiveRoom, LiveRoom.id == RecordingSession.room_id)
        .where(RecordingSession.id.in_(ids))
    ).all()
    groups: dict[int, list[RawSegment]] = defaultdict(list)
    for segment in db.exec(select(RawSegment).where(RawSegment.session_id.in_(ids))):
        groups[segment.session_id].append(segment)
    prefixes = [OWNER_PREFIX, IDENTITY_PREFIX, SESSION_PREFIX, "session_danmaku:"]
    settings = {
        row.key: row.value
        for row in db.exec(
            select(AppSetting).where(AppSetting.key.in_([f"{prefix}{sid}" for sid in ids for prefix in prefixes]))
        )
    }
    result = {}
    for session, room in sessions:
        sid = session.id
        platform = room.platform if room else "unknown"
        persisted = settings.get(f"{IDENTITY_PREFIX}{sid}")
        if persisted:
            identity = SourceIdentity.model_validate_json(persisted)
        else:
            identity = session_identity(
                settings.get(f"{OWNER_PREFIX}{sid}"), platform, room.input_url if room else "", session.started_at, sid
            )
            execution = settings.get(f"{SESSION_PREFIX}{sid}")
            if execution:
                identity.attempts = [a.prefix for a in RecordingExecution.model_validate_json(execution).attempts]
        evidence = settings.get(f"session_danmaku:{sid}")
        lag = DanmakuEvidence.model_validate_json(evidence).lag_s if evidence else 0.0
        result[sid] = SessionMedia(session, groups.get(sid, []), identity, platform, lag)
    return result
