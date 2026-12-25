# ruff: noqa: D100
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlmodel import Session, select

from app.core.paths import storage_path_aliases, to_storage_relative
from app.db.entities import RawSegment, SegmentStatus


def segment_offsets(row: list[str]) -> tuple[timedelta, timedelta] | None:
    """按数据库时间精度分别量化两个端点，避免先减再舍入产生接缝。"""
    try:
        start = timedelta(seconds=float(row[1]))
        end = timedelta(seconds=float(row[2]))
    except (IndexError, ValueError, OverflowError):
        return None
    return (start, end) if start < end else None


class SegmentTimeline:
    """场次内每次 FFmpeg 尝试各用一个时钟原点，重扫时优先沿用已登记的时间。"""

    def __init__(self) -> None:
        self._origins: dict[str, datetime] = {}
        self._latest: datetime | None = None

    @staticmethod
    def _attempt(path: Path) -> str:
        return path.name.rpartition("_")[0] or path.name

    def observe(self, path: Path, end: datetime | None, offsets: tuple[timedelta, timedelta] | None) -> None:
        """仅由已提交的分段建立锚点。无清单的孤立尾片不能反推同线路时间轴。"""
        if end is None:
            return
        end = end.replace(tzinfo=end.tzinfo or UTC)
        if self._latest is None or end > self._latest:
            self._latest = end
        if offsets is not None:
            self._origins.setdefault(self._attempt(path), end - offsets[1])

    def end_time(self, path: Path, offsets: tuple[timedelta, timedelta], written_at: datetime) -> datetime:
        """首片从落盘时间推算，后续完全沿用清单偏移，保留偏移中的缺口。"""
        start, end = offsets
        origin = self._origins.get(self._attempt(path))
        if origin is not None:
            return origin + end
        return self.orphan_end_time((end - start).total_seconds(), written_at)

    def orphan_end_time(self, duration: float, written_at: datetime) -> datetime:
        """没有可靠清单原点时，保留真实间隙并避免覆盖已登记分段。"""
        if self._latest is not None:
            return max(written_at, self._latest + timedelta(seconds=duration))
        return written_at


def register_segment(
    db: Session,
    session_id: int,
    path: Path,
    *,
    duration: float,
    ended_at: datetime,
    size: int,
) -> tuple[RawSegment, bool]:
    """在短写事务内按场次与规范路径幂等登记，序号继续当前场次。"""
    canonical = to_storage_relative(path)
    existing = db.exec(
        select(RawSegment).where(
            RawSegment.session_id == session_id,
            RawSegment.file_path.in_(storage_path_aliases(path)),
        )
    ).first()
    if existing is not None:
        return existing, False
    sequences = db.exec(select(RawSegment.seq).where(RawSegment.session_id == session_id)).all()
    segment = RawSegment(
        session_id=session_id,
        seq=max(sequences, default=-1) + 1,
        file_path=canonical,
        start_ts=ended_at - timedelta(seconds=duration),
        end_ts=ended_at,
        duration_s=duration,
        size_bytes=size,
        status=SegmentStatus.RECORDED,
    )
    db.add(segment)
    db.flush()
    db.refresh(segment)
    return segment, True
