# ruff: noqa: D100
from __future__ import annotations

from bisect import bisect_left
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlmodel import Session, select

from app.accelerators.dispatcher import group_subtitle_rows
from app.analysis.editorial_samples import split_for
from app.analysis.interaction_index import timeline_markers
from app.analysis.timeline import datetime_epoch
from app.analysis.transcript_windows import TranscriptWindowCache, extract_transcript_window
from app.analysis.transcription.timing import stored_sentences
from app.clipping.approved_sources import for_render, subtitle_rows
from app.clipping.subtitles import break_settings, default_template
from app.db.batches import key_batches
from app.db.candidate_origin import is_chronicle_key
from app.db.entities import AppSetting, HighlightCandidate, HighlightEvent, RawSegment, RecordingSession, Transcript
from app.recording.registered_media import TranscriptMediaError, TranscriptMediaIdentityError, registered_media
from app.recording.source_location import SessionMedia, session_maps

PREFIX = "narrative_cut:v1:"
FPS = 30
US = 1_000_000


class NarrativeError(ValueError):
    """编辑请求无法在登记的原片上执行。"""


class NarrativeConflict(NarrativeError):
    """草稿已经变化，需要核对当前版本。"""


class CutRange(BaseModel):
    """一个左闭右开的场次时钟区间；同一场次可在序列中出现多次。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    session_id: int = Field(gt=0)
    start_us: int = Field(ge=-(10**15), le=10**15)
    end_us: int = Field(ge=-(10**15), le=10**15)
    label: str = Field(min_length=1, max_length=240)
    owner: int | None = Field(default=None, gt=0)
    source_key: str | None = None
    origin_us: int | None = Field(default=None, ge=-62_135_596_800 * US, le=253_402_300_799 * US)

    @model_validator(mode="after")
    def positive(self) -> Self:
        """入点和出点至少能在工程中形成一帧。"""
        if self.end_us <= self.start_us or frame(self.end_us) <= frame(self.start_us):
            raise ValueError("出点须晚于入点，并至少覆盖一个工程帧")
        return self


class NarrativeDraft(BaseModel):
    """保存的多段草稿使用原始场次身份，并保留用户选择的次序。"""

    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    ranges: list[CutRange]

    def remap(self, offsets: dict[str, int]) -> Self:
        """重建时只调整本机编号，原始场次身份和剪辑时钟保持稳定。"""
        return self.model_copy(
            update={
                "ranges": [
                    r.model_copy(
                        update={
                            "session_id": r.session_id + offsets["recording_sessions"],
                            "owner": r.owner + offsets["raw_segments"] if r.owner is not None else None,
                        }
                    )
                    for r in self.ranges
                ]
            }
        )


class TimelinePiece(BaseModel):
    """预览、字幕和编辑工程共享的帧区间，out 表示下一帧。"""

    item: int
    session_id: int
    segment_id: int | None
    source_in: int
    sequence_in: int
    sequence_out: int
    media_url: str | None
    status: str


class TimelineCue(BaseModel):
    """字幕或互动在成片中的位置。"""

    kind: Literal["subtitle", "interaction", "cut"]
    start: int
    end: int
    text: str


class NarrativeView(BaseModel):
    """当前多段草稿和解析后的可播放区间。"""

    draft: NarrativeDraft
    fps: int = FPS
    frames: int = 0
    pieces: list[TimelinePiece] = Field(default_factory=list)
    cues: list[TimelineCue] = Field(default_factory=list)
    unindexed_sessions: list[int] = Field(default_factory=list)


def frame(microseconds: int) -> int:
    """把展示时间四舍五入到固定工程帧，避免使用原片的帧号。"""
    return (microseconds * FPS + US // 2) // US


def narrative_key(sid: int, cid: int | None = None, dedup_hash: str | None = None) -> str:
    """同一场次的独立草稿和候选草稿分别保存。"""
    suffix = f"{cid}:{dedup_hash}" if cid is not None else "session"
    return f"{PREFIX}{sid}:{suffix}"


def context(
    db: Session, sid: int, cid: int | None
) -> tuple[SessionMedia, HighlightCandidate | None, HighlightEvent | None]:
    """确认宿主场次和候选归属。"""
    media = session_maps(db, [sid]).get(sid)
    if media is None:
        raise KeyError(sid)
    if cid is None:
        return media, None, None
    candidate = db.get(HighlightCandidate, cid)
    if candidate is None or candidate.session_id != sid:
        raise KeyError(cid)
    if is_chronicle_key(candidate.dedup_hash):
        raise NarrativeError("编年史合成候选不能作为单场素材，请打开原始草稿或查看成片")
    event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == cid)).first()
    return media, candidate, event


def read_draft(db: Session, sid: int, cid: int | None) -> NarrativeDraft:
    """旧单区间草稿直接使用已调整的审核边界，读取时保留原记录。"""
    media, candidate, event = context(db, sid, cid)
    row = db.get(AppSetting, narrative_key(sid, cid, candidate.dedup_hash if candidate else None))
    if row:
        return NarrativeDraft.model_validate_json(row.value)
    ranges = []
    if candidate:
        start = (event.adjusted_start_ts if event else None) or candidate.start_ts
        end = (event.adjusted_end_ts if event else None) or candidate.end_ts
        ranges.append(
            CutRange(
                session_id=sid,
                start_us=round((datetime_epoch(start) - media.origin) * US),
                end_us=round((datetime_epoch(end) - media.origin) * US),
                owner=event.segment_id if event else None,
                source_key=media.identity.namespace,
                origin_us=round(media.origin * US),
                label=f"候选 {cid}",
            )
        )
    return NarrativeDraft(revision=0, ranges=ranges)


def _source_time(origin_us: int, offset_us: int) -> datetime:
    try:
        return datetime.fromtimestamp((origin_us + offset_us) / US, UTC)
    except (OSError, OverflowError, ValueError) as exc:
        raise NarrativeError("所选区间超出支持的日期范围") from exc


def _captions(
    t: Transcript,
    raw: RawSegment,
    left_s: float,
    right_s: float,
    clock_us: int,
    at: int,
    length: int,
    settings: tuple[int, int, int, int],
    word_cache: TranscriptWindowCache,
    editor: bool,
) -> list[TimelineCue]:
    duration = raw.duration_s
    if not duration and raw.end_ts and raw.start_ts:
        duration = datetime_epoch(raw.end_ts) - datetime_epoch(raw.start_ts)
    if not duration:
        return []
    window = extract_transcript_window(
        t.final_text or "",
        t.words_json,
        start_s=left_s,
        end_s=right_s,
        duration_s=duration,
        word_cache=word_cache,
        sentences=stored_sentences(t.auxiliary_json),
    )
    rows = [(s["start"], s["end"], s["text"]) for s in window.sentences]
    rows.extend((float(w["start"]), float(w["end"]), str(w["w"])) for w in window.words)
    if window.words:
        # 仅在当前剪辑范围内断句，不把相邻或重排的片段拼成同一句。
        local = [
            (max(left, left_s) - left_s, min(right, right_s) - left_s, text)
            for left, right, text in sorted(rows, key=lambda row: row[0])
            if text.strip()
        ]
        rows = local if editor else group_subtitle_rows(local, *settings, duration_s=right_s - left_s)
    elif not rows and window.text and left_s == 0 and right_s >= duration:
        rows.append((0.0, duration, window.text))
    else:
        rows = [(left - left_s, right - left_s, text) for left, right, text in rows]
    cues = []
    for left, right, text in rows:
        begin = max(0, frame(clock_us + round(left * US)) - frame(clock_us))
        finish = min(length, max(begin + 1, frame(clock_us + round(right * US)) - frame(clock_us)))
        if finish > begin and text.strip():
            cues.append(TimelineCue(kind="subtitle", start=at + begin, end=at + finish, text=text))
    return cues


def _check_sources(db: Session, sid: int, draft: NarrativeDraft) -> None:
    """跨场剪辑仅允许同一房间的非留出素材，发起场次也参与检查。"""
    ids = {sid, *(item.session_id for item in draft.ranges)}
    if len(ids) == 1:
        return
    rooms = {
        room
        for batch in key_batches(ids)
        for room in db.exec(select(RecordingSession.room_id).where(RecordingSession.id.in_(batch)))
    }
    if len(rooms) != 1:
        raise NarrativeError("跨场剪辑的所有选段必须与发起场次来自同一房间")
    if any(split_for(db, source) == "holdout" for source in ids):
        raise NarrativeError("留出评测场次不能参与跨场剪辑")


def compile_timeline(
    db: Session, sid: int, cid: int | None, draft: NarrativeDraft, *, editor: bool = False, include_markers: bool = True
) -> tuple[NarrativeView, dict[int, Path]]:
    """按同一展示帧率解析预览与导出，缺失区间仍占据原选时长。"""
    _, candidate, event = context(db, sid, cid)
    _check_sources(db, sid, draft)
    maps = session_maps(db, {r.session_id for r in draft.ranges})
    word_cache = TranscriptWindowCache()
    view = NarrativeView(draft=draft)
    paths: dict[int, Path] = {}
    captions: dict[int, Transcript | None] = {}
    settings = break_settings(default_template(db))
    markers: dict[int, list[tuple[int, str]]] = {}
    for source_sid, media in maps.items():
        if not include_markers:
            markers[source_sid] = []
            continue
        points = timeline_markers(db, source_sid, media.lag, chat_only=editor)
        if points is None:
            view.unindexed_sessions.append(source_sid)
            markers[source_sid] = []
        else:
            markers[source_sid] = sorted((round((stamp - media.origin) * US), text) for stamp, text in points)
    for index, r in enumerate(draft.ranges):
        media = maps.get(r.session_id)
        at = view.frames
        view.cues.append(TimelineCue(kind="cut", start=at, end=at, text=r.label))
        if (
            media is None
            or r.source_key
            and r.source_key != media.identity.namespace
            or (r.owner is not None and r.owner not in media.by_id)
        ):
            view.frames += frame(r.end_us) - frame(r.start_us)
            view.pieces.append(
                TimelinePiece(
                    item=index,
                    session_id=r.session_id,
                    segment_id=None,
                    source_in=0,
                    sequence_in=at,
                    sequence_out=view.frames,
                    media_url=None,
                    status="来源失效",
                )
            )
            continue
        current_origin = round(media.origin * US)
        origin = current_origin if r.origin_us is None else r.origin_us
        start, end = _source_time(origin, r.start_us), _source_time(origin, r.end_us)
        location = media.locate("narrative", start, end, owner=r.owner, time_basis="narrative")
        snapshot = for_render(db, event, start, end) if candidate and r.session_id == sid else None
        approved = subtitle_rows(db, [s.segment for s in media.sections(location)], snapshot) if snapshot else None
        for span in location.spans:
            assert span.session_start_s is not None and span.session_end_s is not None
            left, right = round(span.session_start_s * US), round(span.session_end_s * US)
            source_in = frame(round((span.source_start_s or 0) * US))
            clock_us = left + current_origin - origin
            length = frame(right + current_origin - origin) - frame(clock_us)
            if length <= 0:
                continue
            begin = view.frames
            view.frames += length
            path = None
            status = span.status
            seg = media.by_id.get(span.segment_id)
            if seg is not None:
                try:
                    path = registered_media(db, seg)
                    paths[seg.id] = path
                except TranscriptMediaIdentityError:
                    status = "来源失效"
                except TranscriptMediaError:
                    status = "gap"
                if approved is None and seg.id not in captions:
                    captions[seg.id] = db.exec(select(Transcript).where(Transcript.segment_id == seg.id)).first()
                t = approved.get(seg.id) if approved is not None else captions.get(seg.id)
                if t and span.source_start_s is not None and span.source_end_s is not None:
                    view.cues.extend(
                        _captions(
                            t,
                            seg,
                            span.source_start_s,
                            span.source_end_s,
                            clock_us,
                            begin,
                            length,
                            settings,
                            word_cache,
                            editor,
                        )
                    )
            view.pieces.append(
                TimelinePiece(
                    item=index,
                    session_id=r.session_id,
                    segment_id=span.segment_id,
                    source_in=source_in,
                    sequence_in=begin,
                    sequence_out=view.frames,
                    media_url=span.media_url if path else None,
                    status=status,
                )
            )
            points = markers[r.session_id]
            for instant, text in points[bisect_left(points, (left, "")) : bisect_left(points, (right, ""))]:
                relative = frame(instant + current_origin - origin) - frame(clock_us)
                tframe = begin + min(length - 1, max(0, relative))
                view.cues.append(TimelineCue(kind="interaction", start=tframe, end=tframe, text=text))
        if at == view.frames:
            raise NarrativeError(f"第 {index + 1} 段在实际原片上不足一帧")
    view.cues.sort(key=lambda c: (c.start, c.kind, c.end))
    return view, paths


def save_draft(db: Session, sid: int, cid: int | None, edit: NarrativeDraft) -> NarrativeDraft:
    """调用方先取得写锁；并发保存须提供同一修订。"""
    previous = read_draft(db, sid, cid)
    if previous.revision != edit.revision:
        raise NarrativeConflict("草稿已被其他编辑保存，请核对当前版本")
    media, candidate, _ = context(db, sid, cid)
    _check_sources(db, sid, edit)
    maps = session_maps(db, {r.session_id for r in edit.ranges})
    ranges = []
    for r in edit.ranges:
        source = maps.get(r.session_id)
        if (
            not source
            or r.source_key not in (None, source.identity.namespace)
            or (r.owner is not None and r.owner not in source.by_id)
        ):
            raise NarrativeError("所选场次或原片归属已变化")
        origin = r.origin_us if r.origin_us is not None else round(source.origin * US)
        _source_time(origin, r.start_us)
        _source_time(origin, r.end_us)
        ranges.append(r.model_copy(update={"source_key": source.identity.namespace, "origin_us": origin}))
    saved = NarrativeDraft(revision=previous.revision + 1, ranges=ranges)
    name = narrative_key(media.session_id, cid, candidate.dedup_hash if candidate else None)
    row = db.get(AppSetting, name) or AppSetting(key=name)
    row.value = saved.model_dump_json()
    db.add(row)
    return saved
