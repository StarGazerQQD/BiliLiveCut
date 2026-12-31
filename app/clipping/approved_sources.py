# ruff: noqa: D100
from __future__ import annotations

import json
from datetime import datetime
from typing import Self

from pydantic import BaseModel, Field, model_validator
from sqlmodel import Session, select

from app.analysis.session_coverage import transcripts_by_segment
from app.analysis.source_history import ensure_history, journal
from app.analysis.timeline import datetime_epoch
from app.analysis.transcription.content import auxiliary_fields
from app.analysis.transcription.timing import stored_sentences
from app.db.entities import AppSetting, HighlightCandidate, HighlightEvent, RawSegment, ReviewStatus, Transcript
from app.recording.source_location import SegmentCoverage

APPROVAL_PREFIX = "approved_subtitles:v1:"


def approval_key(candidate_id: int, dedup_hash: str) -> str:
    """按候选编号及其业务身份区分审批记录。"""
    return f"{APPROVAL_PREFIX}{candidate_id}:{dedup_hash}"


class ApprovedSources(BaseModel):
    """源修订在重建后保有同一身份，与本机分段编号无关。"""

    start: float
    end: float
    revisions: list[str]
    legacy_timing: dict[str, dict[str, object]] = Field(default_factory=dict)
    expired_automatic: bool = False


class ApprovalHistory(BaseModel):
    """按批准顺序保存字幕依据，撤销只切换当前采用的版本。"""

    snapshots: list[ApprovedSources] = Field(default_factory=list)
    current: int | None = None
    returned_without_snapshot: bool = False

    @model_validator(mode="after")
    def valid_current(self) -> Self:
        """读库及重建时确认当前版本确实有对应的历史记录。"""
        if self.current is not None and not 0 <= self.current < len(self.snapshots):
            raise ValueError("审批字幕版本超出已保存的历史范围")
        return self


def _history(db: Session, candidate: HighlightCandidate) -> tuple[AppSetting, ApprovalHistory]:
    assert candidate.id is not None
    key = approval_key(candidate.id, candidate.dedup_hash)
    saved = db.get(AppSetting, key)
    if saved is None:
        return AppSetting(key=key), ApprovalHistory()
    return saved, ApprovalHistory.model_validate_json(saved.value)


def has_approval_history(db: Session, candidate: HighlightCandidate) -> bool:
    """区分从未批准的候选和曾经批准又退回待审的候选。"""
    _, history = _history(db, candidate)
    return bool(history.snapshots) or history.returned_without_snapshot


def active_version(db: Session, candidate: HighlightCandidate) -> int | None:
    """取得人工操作之前的字幕版本，用于撤销同一范围内的多次修订。"""
    return _history(db, candidate)[1].current


def record_automatic_return(db: Session, candidate: HighlightCandidate, *, release_snapshot: bool) -> None:
    """记录自动批准已退回，仅解除不再受保护的字幕依据。"""
    saved, history = _history(db, candidate)
    if not history.snapshots:
        # 旧库没有冻结字幕，仍须区分退回待审和从未批准，不能补造字幕版本。
        history.returned_without_snapshot = True
    elif release_snapshot and history.current is not None:
        history.snapshots[history.current].expired_automatic = True
        history.current = None
    else:
        return
    saved.value = history.model_dump_json()
    db.add(saved)


def restore_version(db: Session, candidate: HighlightCandidate, version: int | None) -> None:
    """恢复确切的审批依据，同时保留操作之后生成的历史记录。"""
    saved, history = _history(db, candidate)
    if version is not None and not 0 <= version < len(history.snapshots):
        raise ValueError("找不到撤销操作对应的审批字幕版本")
    if history.current != version:
        history.current = version
        saved.value = history.model_dump_json()
        db.add(saved)


def freeze(db: Session, candidate: HighlightCandidate, event: HighlightEvent) -> None:
    """首次批准一个范围时连同字幕版本一起保存，保留此前批准过的依据。"""
    start, end = event.adjusted_start_ts or candidate.start_ts, event.adjusted_end_ts or candidate.end_ts
    saved, history = _history(db, candidate)
    segments = db.exec(select(RawSegment).where(RawSegment.session_id == candidate.session_id)).all()
    media = SegmentCoverage(candidate.session_id, segments, start)
    location = media.locate(
        "clip", start, end, time_basis="candidate_window", owner=event.segment_id, allow_media=False
    )
    covered = transcripts_by_segment(db, (part.segment for part in media.sections(location)))
    revisions = []
    timing = {}
    for segment_id in sorted(covered):
        transcript = covered[segment_id]
        revision = ensure_history(db, transcript)[-1]
        revisions.append(revision.id)
        if revision.sentence_timing is None and stored_sentences(transcript.auxiliary_json):
            timing[revision.id] = auxiliary_fields(transcript.auxiliary_json)["asr_timing"]
    snapshot = ApprovedSources(
        start=datetime_epoch(start), end=datetime_epoch(end), revisions=revisions, legacy_timing=timing
    )
    if history.current is not None and history.snapshots[history.current] == snapshot:
        return
    history.snapshots.append(snapshot)
    history.current = len(history.snapshots) - 1
    saved.value = history.model_dump_json()
    db.add(saved)


def for_render(db: Session, event: HighlightEvent | None, start: datetime, end: datetime) -> ApprovedSources | None:
    """仅在已批准的相同剪辑范围重用冻结字幕，预览使用当前转写。"""
    if event is None or event.review_status not in ReviewStatus.POSITIVE:
        return None
    candidate = db.get_one(HighlightCandidate, event.candidate_id)
    _, history = _history(db, candidate)
    if history.current is not None:
        snapshot = history.snapshots[history.current]
        if (snapshot.start, snapshot.end) == (datetime_epoch(start), datetime_epoch(end)):
            return snapshot
    return None


def subtitle_rows(db: Session, segments: list[RawSegment], snapshot: ApprovedSources) -> dict[int, Transcript]:
    """只还原审批时已有的字幕；缺失的历史不允许拿最新原文代替。"""
    ids = set(snapshot.revisions)
    result = {}
    for segment in segments:
        assert segment.id is not None
        for rev in journal(db, segment.session_id, segment.id):
            if rev.id in ids:
                result[segment.id] = Transcript(
                    segment_id=segment.id,
                    final_text=rev.text or "",
                    words_json=rev.words_json,
                    auxiliary_json=json.dumps(
                        {"asr_timing": rev.sentence_timing or snapshot.legacy_timing.get(rev.id)}
                    ),
                )
                ids.remove(rev.id)
                break
    if ids:
        raise ValueError("缺少审批时采用的字幕修订，请核对原片与审批记录")
    return result
