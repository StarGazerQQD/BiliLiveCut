# ruff: noqa: D100
from __future__ import annotations

import re
import stat
import time
from collections.abc import Iterable
from itertools import islice
from os import stat_result
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger
from sqlmodel import select

from app.core.cancellation import cancellation_requested
from app.core.config import settings
from app.core.media_usage import media_cleanup_scope, media_in_use
from app.core.paths import clips_dir, storage_path_aliases
from app.db.entities import ClipVariant, FinalClip, RawSegment
from app.db.session import get_session

if TYPE_CHECKING:
    from app.jobs.context import JobContext

_PREVIEW = re.compile(r"(?:[0-9a-f]{16}_[0-9a-f]{16}\.mp4|[0-9a-f]{32}\.partial\.(?:mp4|jpg))")


def _references(paths: set[str]) -> set[str]:
    """只查本批次的正式媒体引用，关闭会话后再执行文件操作。"""
    with get_session(operation="managed_cleanup_references") as db:
        return {
            value
            for column in (
                RawSegment.file_path,
                FinalClip.file_path,
                FinalClip.cover_path,
                ClipVariant.file_path,
                ClipVariant.cover_path,
            )
            for value in db.exec(select(column).where(column.in_(paths)))
            if value
        }


def _expired_file(path: Path, cutoff: float) -> stat_result | None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff or path.resolve() != path:
        return None
    return info


def _remove_expired(paths: Iterable[Path], cutoff: float, maintenance: JobContext | None) -> int:
    """在媒体独占门内分批复查文件身份、保留期和共享引用。"""
    files = iter(paths)
    removed = 0
    while batch := list(islice(files, 64)):
        if maintenance is not None:
            maintenance.check_cancelled()
        if cancellation_requested():
            break
        candidates: dict[Path, tuple[stat_result, tuple[str, ...]]] = {}
        for path in batch:
            try:
                if (info := _expired_file(path, cutoff)) is not None:
                    candidates[path] = info, storage_path_aliases(path)
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("暂缓核查过期文件 name={} error={}", path.name, type(exc).__name__)
        if not candidates:
            continue
        protected = _references({alias for _, aliases in candidates.values() for alias in aliases})
        for path, (info, aliases) in candidates.items():
            if removed >= 100 or cancellation_requested():
                return removed
            if not protected.isdisjoint(aliases):
                continue
            try:
                if _expired_file(path, cutoff) == info:
                    path.unlink()
                    removed += 1
            except (OSError, RuntimeError) as exc:
                logger.warning("暂缓清理过期文件 name={} error={}", path.name, type(exc).__name__)
    return removed


def cleanup_previews(maintenance: JobContext | None) -> int:
    """清理已过期的审片缓存及渲染中断留下的临时视频和封面。"""
    with media_cleanup_scope() as acquired:
        if not acquired or media_in_use():
            return 0
        root = clips_dir().resolve() / "review_previews"
        if not root.is_dir() or root.resolve() != root:
            return 0
        paths = (path for path in root.iterdir() if _PREVIEW.fullmatch(path.name))
        return _remove_expired(paths, time.time() - settings.raw_retention_days * 86400, maintenance)
