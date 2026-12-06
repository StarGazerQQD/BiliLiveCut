# ruff: noqa: D100
from __future__ import annotations

from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

CHAPTERS = "session_chapters:v1:"


class Chapter(BaseModel):
    """章节使用原片时钟，标题及起止时间可以由编辑调整。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=240)
    start: AwareDatetime
    end: AwareDatetime
    evidence: str | None = Field(default=None, max_length=512)

    @model_validator(mode="after")
    def valid_range(self) -> Self:
        """保证章节具有正时长。"""
        if self.end <= self.start:
            raise ValueError("章节结束必须晚于开始")
        return self


class ChapterEdition(BaseModel):
    """一个场次的一版章节，相邻章节可以在同一时刻交接。"""

    chapters: list[Chapter]
    revision: int = Field(ge=0)
    actor: str | None = None

    @model_validator(mode="after")
    def chronological(self) -> Self:
        """拒绝范围交叉或误排的章节。"""
        if any(a.end > b.start for a, b in zip(self.chapters, self.chapters[1:], strict=False)):
            raise ValueError("章节须按起点排列，且不能重叠")
        return self
