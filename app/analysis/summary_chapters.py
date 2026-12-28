# ruff: noqa: D100
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.analysis.session_summary import SessionTranscriptBlock


class ChapterSummary(BaseModel):
    """仅由已通过原文核验的章节生成，不覆盖人工编辑的章节。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    title: str = Field(min_length=1, max_length=120)
    start_at: datetime | None
    end_at: datetime | None
    summary: str = Field(min_length=1)


def exceeds_six_hours(blocks: Sequence[SessionTranscriptBlock]) -> bool:
    """只用真实记录的区间判断时长，不从字数推断。"""
    starts = [b.start_at for b in blocks if b.start_at]
    ends = [b.end_at or b.start_at for b in blocks if b.end_at or b.start_at]
    return bool(starts and ends and (max(ends) - min(starts)).total_seconds() > 21600)


def hour_groups(blocks: Sequence[SessionTranscriptBlock]) -> list[list[SessionTranscriptBlock]]:
    """按首个可定位原片的相对小时归组，保留整个跨界原片及原有顺序。"""
    origin = next((b.start_at for b in blocks if b.start_at), None)
    groups: list[list[SessionTranscriptBlock]] = []
    previous: int | None = None
    for block in blocks:
        slot = int((block.start_at - origin).total_seconds() // 3600) if origin and block.start_at else None
        if not groups or slot != previous:
            groups.append([])
        groups[-1].append(block)
        previous = slot
    return groups


def timeline(chapters: Sequence[ChapterSummary]) -> str | None:
    """输出以第一章为零点、保留录制间隔的时间轴，同一原片的多个字符窗口合并一个时间标记。"""
    if not chapters or not (origin := chapters[0].start_at):
        return None
    lines: list[str] = []
    previous = -1
    for chapter in chapters:
        if not chapter.start_at:
            return None
        seconds = int((chapter.start_at - origin).total_seconds())
        if seconds < previous:
            return None
        if seconds == previous:
            continue
        h, rem = divmod(seconds, 3600)
        m, s = divmod(rem, 60)
        lines.append(f"{h:02d}:{m:02d}:{s:02d} {chapter.title}")
        previous = seconds
    return "\n".join(lines)
