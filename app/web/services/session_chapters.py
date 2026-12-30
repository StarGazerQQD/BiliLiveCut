# ruff: noqa: D100
from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session, select

from app.analysis.chapter_contracts import CHAPTERS, Chapter, ChapterEdition
from app.analysis.knowledge import KnowledgeConflict, stable_id
from app.db.entities import AppSetting
from app.recording.source_location import SessionMedia, SourceLocation, session_maps
from app.web.services.knowledge import verify_location
from app.web.services.timeline import get_session_timeline


class ChapterView(BaseModel):
    """当前章节及其实际可播放区间。"""

    edition: ChapterEdition
    locations: list[SourceLocation]
    basis: str
    origin: float


class ChapterEdit(BaseModel):
    """每次更新须提交打开编辑器时看到的版本及素材依据。"""

    model_config = ConfigDict(extra="forbid")
    expected: str
    chapters: list[Chapter] = Field(max_length=4096)


def _intervals(media: SessionMedia) -> list[tuple[float, float]]:
    intervals: list[tuple[float, float]] = []
    for start, end, _ in media.intervals:
        if intervals and start <= intervals[-1][1]:
            intervals[-1] = intervals[-1][0], max(end, intervals[-1][1])
        else:
            intervals.append((start, end))
    return intervals


def _generated(db: Session, sid: int, media: SessionMedia) -> list[Chapter]:
    timeline = get_session_timeline(sid, include_summary=False, connection=db)
    marks = {}
    for p in timeline["points"]:
        title, location = p.get("title"), p.get("source_location")
        if title and location and p.get("start_at_gmt8"):
            start = datetime.fromisoformat(p["start_at_gmt8"]).timestamp()
            marks.setdefault(start, (title[:240], location["evidence_id"]))
    chapters = []
    for start, end in _intervals(media):
        boundaries = sorted({start, *(point for point in marks if start <= point < end)})
        for left, right in zip(boundaries, [*boundaries[1:], end], strict=True):
            title, evidence = marks.get(left, (f"录制片段 {len(chapters) + 1}", None))
            chapters.append(
                Chapter(
                    title=title,
                    start=datetime.fromtimestamp(left, UTC),
                    end=datetime.fromtimestamp(right, UTC),
                    evidence=evidence,
                )
            )
    return chapters


def read_chapters(db: Session, sid: int) -> ChapterView:
    """尚未编辑的场次从已登记的原片及时间线生成预览，人工版本优先。"""
    media = session_maps(db, [sid]).get(sid)
    if media is None:
        raise KeyError(sid)
    prefix = f"{CHAPTERS}{sid}:"
    row = db.exec(
        select(AppSetting).where(AppSetting.key.between(prefix, prefix + "~")).order_by(AppSetting.key.desc()).limit(1)
    ).first()
    edition = (
        ChapterEdition.model_validate_json(row.value)
        if row
        else ChapterEdition(revision=0, chapters=_generated(db, sid, media))
    )
    locations = []
    for c in edition.chapters:
        loc = media.locate(
            c.evidence or stable_id(c.start.isoformat(), c.end.isoformat()), c.start, c.end, time_basis="chapter"
        )
        verify_location(db, loc)
        locations.append(loc)
    return ChapterView(
        edition=edition,
        locations=locations,
        origin=media.origin,
        basis=stable_id(edition.model_dump_json(), str(_intervals(media))),
    )


def save_chapters(db: Session, sid: int, edit: ChapterEdit, actor: str) -> ChapterView:
    """在调用者持有的写事务中比较版本，保存后仍保留先前的章节。"""
    view = read_chapters(db, sid)
    if view.basis != edit.expected:
        raise KnowledgeConflict("章节或原片范围已更新，请重新核对")
    saved = ChapterEdition(chapters=edit.chapters, revision=view.edition.revision + 1, actor=actor)
    media = session_maps(db, [sid])[sid]
    ranges = _intervals(media)
    evidence = {c.evidence for c in view.edition.chapters}
    for c in saved.chapters:
        if c.evidence is not None and c.evidence not in evidence:
            raise ValueError("章节引用必须来自本场原有的时间线")
        if not any(a <= c.start.timestamp() < c.end.timestamp() <= b for a, b in ranges):
            raise ValueError("章节超出登记的原片范围或跨越录制缺口")
    db.add(AppSetting(key=f"{CHAPTERS}{sid}:{saved.revision:016d}", value=saved.model_dump_json()))
    db.flush()
    return read_chapters(db, sid)
