# ruff: noqa: D100
from __future__ import annotations

import hashlib
import os
import re
import stat
import time
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from itertools import islice
from os import stat_result
from os.path import samestat
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger
from pydantic import ValidationError
from sqlmodel import select

from app.core.cancellation import cancellation_requested
from app.core.config import settings
from app.core.media_usage import media_cleanup_scope, media_in_use
from app.core.paths import clips_dir, storage_path_aliases, storage_root
from app.db.entities import (
    AppSetting,
    ClipVariant,
    ClipVariantType,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    RawSegment,
    RecordingSession,
    SessionStatus,
)
from app.db.session import get_session
from app.recording import intents
from app.recording.session_storage import get_locations
from app.recording.writer_ownership import SessionWriter, WriterIdentity

if TYPE_CHECKING:
    from app.jobs.context import JobContext
    from app.pipeline.render_checkpoint import MediaFacts, RenderCheckpoint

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


def _remove_expired(
    paths: Iterable[Path],
    cutoff: float,
    maintenance: JobContext | None,
    *,
    proofs: dict[Path, MediaFacts] | None = None,
    limit: int = 100,
) -> int:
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
            except FileNotFoundError:
                continue
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("暂缓核查过期文件 name={} error={}", path.name, type(exc).__name__)
        if not candidates:
            continue
        protected = _references({alias for _, aliases in candidates.values() for alias in aliases})
        for path, (info, aliases) in candidates.items():
            if removed >= limit or cancellation_requested():
                return removed
            if not protected.isdisjoint(aliases):
                continue
            try:
                if proofs is not None:
                    proof = proofs[path]
                    if info.st_size != proof.size:
                        continue
                    with path.open("rb") as stream:
                        if hashlib.file_digest(stream, "sha256").hexdigest() != proof.sha256:
                            continue
                # 读取摘要可能刷新访问时间，复核文件身份和修改时间时排除该字段。
                current = _expired_file(path, cutoff)
                if (
                    current is not None
                    and samestat(info, current)
                    and info.st_size == current.st_size
                    and info.st_mtime_ns == current.st_mtime_ns
                    and info.st_ctime_ns == current.st_ctime_ns
                ):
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


def _old_settings(prefix: str, cutoff: float) -> Iterator[list[AppSetting]]:
    after = ""
    while not cancellation_requested():
        with get_session(operation="managed_cleanup_snapshot") as db:
            rows = db.exec(
                select(AppSetting)
                .where(
                    AppSetting.key_prefix(prefix),
                    AppSetting.key > after,
                    AppSetting.updated_at <= datetime.fromtimestamp(cutoff, UTC),
                )
                .order_by(AppSetting.key)
                .limit(64)
            ).all()
        if not rows:
            return
        yield list(rows)
        after = rows[-1].key


def _old_generations(rows: list[AppSetting]) -> list[tuple[int, RenderCheckpoint]]:
    from app.pipeline.render_checkpoint import RenderCheckpoint

    old: list[tuple[int, RenderCheckpoint]] = []
    with get_session(operation="generation_cleanup_snapshot") as db:
        for row in rows:
            try:
                record = RenderCheckpoint.model_validate_json(row.value)
            except ValidationError:
                logger.warning("跳过无法校验的旧渲染断点")
                continue
            if record.key != row.key or not re.fullmatch("[a-f0-9]{64}", record.input_fingerprint):
                continue
            variant = db.get(ClipVariant, record.variant_id)
            if (
                variant is None
                or not 0 < record.generation < variant.generation
                or variant.event_id != record.event_id
                or variant.variant_type != ClipVariantType.SINGLE
                or variant.render_config_hash != record.input_fingerprint
            ):
                continue
            event = db.get(HighlightEvent, record.event_id)
            candidate = db.get(HighlightCandidate, record.candidate_id)
            if (
                event is not None
                and candidate is not None
                and event.candidate_id == candidate.id
                and event.session_id == candidate.session_id
                and candidate.session_id > 0
                and get_locations(db, candidate.session_id).source_session_id is None
            ):
                old.append((candidate.session_id, record))
    return old


def cleanup_generations(maintenance: JobContext | None) -> int:
    """只回收被新代替代且仍与原断点一致的无引用视频或封面。"""
    from app.clipping.paths import build_final_clip_path, build_generation_clip_path

    with media_cleanup_scope() as acquired:
        if not acquired or media_in_use():
            return 0
        cutoff = time.time() - settings.raw_retention_days * 86400
        removed = 0
        for rows in _old_settings("render_checkpoint:v1:", cutoff):
            if maintenance is not None:
                maintenance.check_cancelled()
            proofs: dict[Path, MediaFacts] = {}
            for session_id, record in _old_generations(rows):
                root = clips_dir().resolve() / f"session_{session_id}"
                if not root.is_dir() or root.resolve() != root:
                    continue
                base = build_final_clip_path(
                    record.event_id, ClipVariantType.SINGLE, record.input_fingerprint, session_id=session_id
                )
                path = Path(build_generation_clip_path(base, record.variant_id, record.generation, record.lease_token))
                cover = path.with_suffix(".jpg")
                if path.resolve() == path and record.file_path in storage_path_aliases(path):
                    proofs[path] = record.media
                if record.cover and cover.resolve() == cover and record.cover_path in storage_path_aliases(cover):
                    proofs[cover] = record.cover
            removed += _remove_expired(proofs, cutoff, maintenance, proofs=proofs, limit=100 - removed)
            if removed >= 100:
                break
        return removed


def _settled_writers(rows: list[AppSetting]) -> list[WriterIdentity]:
    writers: list[WriterIdentity] = []
    terminal = {SessionStatus.STOPPED, SessionStatus.INTERRUPTED, SessionStatus.PAUSED, SessionStatus.ERROR}
    with get_session(operation="writer_cleanup_snapshot") as db:
        for row in rows:
            try:
                execution = intents.RecordingExecution.model_validate_json(row.value)
            except ValidationError:
                logger.warning("跳过无法校验的录制执行记录")
                continue
            sid = execution.session_id
            if row.key != f"{intents.SESSION_PREFIX}{sid}" or not execution.finalized or not execution.settled:
                continue
            session = db.get(RecordingSession, sid)
            if (
                session is not None
                and session.room_id == execution.room_id
                and session.ended_at is not None
                and session.status in terminal
                and get_locations(db, sid).source_session_id is None
            ):
                writers.append(execution.writer)
    return writers


def _remove_writer(root: Path, identity: WriterIdentity, cutoff: float) -> bool:
    path = root / Path(identity.path).name
    if not re.fullmatch(r"\.writer-[a-f0-9]{32}\.lock", path.name):
        return False
    try:
        before = _expired_file(path, cutoff)
        if before is None or before.st_size != 0 or identity.path not in storage_path_aliases(path):
            return False
        with SessionWriter.recover(identity) as writer:
            # Windows 的独占句柄不共享删除权限，关闭后再次核对原文件身份。
            if os.name == "nt":
                writer.close()
            current = _expired_file(path, cutoff)
            if current is None or current.st_size != 0 or not samestat(current, before):
                return False
            path.unlink()
            return True
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RuntimeError) as exc:
        logger.debug("录制锁仍被占用或身份无法确认，暂缓清理 error={}", type(exc).__name__)
        return False


def cleanup_writer_locks(maintenance: JobContext | None) -> int:
    """只回收已结算且无实际录制进程持有的过期证明文件，保留执行历史。"""
    with media_cleanup_scope() as acquired:
        if not acquired or media_in_use():
            return 0
        root = storage_root() / ".recording_writers"
        if not root.is_dir() or root.resolve() != root:
            return 0
        cutoff = time.time() - settings.raw_retention_days * 86400
        removed = 0
        for rows in _old_settings(intents.SESSION_PREFIX, cutoff):
            if maintenance is not None:
                maintenance.check_cancelled()
            for writer in _settled_writers(rows):
                if removed >= 100 or cancellation_requested():
                    return removed
                removed += int(_remove_writer(root, writer, cutoff))
        return removed
