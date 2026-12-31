# ruff: noqa: D100
from __future__ import annotations

import csv
import json
import math
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from loguru import logger
from sqlmodel import Session, select

from app.clipping.core import probe_media
from app.core.config import settings
from app.core.media_usage import media_operation
from app.core.metrics import add_recording_hours
from app.core.paths import resolve_storage_path, to_storage_relative
from app.db.entities import LiveRoom, RawSegment, RecordingSession, SessionStatus, utcnow
from app.db.session import get_session
from app.recording import intents
from app.recording.danmaku_journal import drain_journal
from app.recording.segments import SegmentTimeline, register_segment, segment_offsets
from app.recording.session_storage import OWNER_PREFIX, get_locations, session_identity
from app.recording.writer_ownership import SessionWriter


def _attempt_files(
    attempt: intents.RecordingAttempt, directory: Path
) -> tuple[dict[Path, tuple[timedelta, timedelta] | None], list[str]]:
    if (
        resolve_storage_path(attempt.directory) != directory
        or resolve_storage_path(attempt.segment_list).parent != directory
    ):
        raise ValueError("持久录制线路与当前场次目录不一致")
    pattern = re.compile(rf"{re.escape(attempt.prefix)}[0-9]{{5,}}\.ts")
    files: dict[Path, tuple[timedelta, timedelta] | None] = {}
    errors = []
    listing = resolve_storage_path(attempt.segment_list)
    if listing.exists():
        with listing.open(encoding="utf-8", newline="") as handle:
            try:
                for row in csv.reader(handle, strict=True):
                    if len(row) != 3:
                        errors.append(f"清单行不完整：{listing.name}")
                        continue
                    candidate = directory / row[0]
                    if candidate.resolve().parent != directory or not pattern.fullmatch(candidate.name):
                        errors.append(f"清单含不属于已接纳线路的路径：{listing.name}")
                        continue
                    files[candidate] = segment_offsets(row)
            except (csv.Error, UnicodeError):
                errors.append(f"清单解析失败，保留原文件：{listing.name}")
    for path in directory.glob(f"{attempt.prefix}*.ts"):
        if pattern.fullmatch(path.name):
            files.setdefault(path, None)
    return files, errors


@media_operation()
def recover_pending_recordings(finalize: Callable[[Session, int], object]) -> list[int]:
    """在工作线程及调度启动前证明旧 writer 退出、清算尾片并提交旧场终态。"""
    with get_session() as db:
        records = intents.pending_executions(db)
    settled = []
    for record in sorted(records, key=lambda item: item.session_id):
        # 原证明不存在、被替换或仍由实际 writer 占用时，启动必须失败，不能报告就绪。
        with SessionWriter.recover(record.writer) as writer:
            while not recover_owned_recording(record, finalize, writer=writer, startup=True):
                with get_session() as db:
                    record = intents.load_execution(db, record.session_id)
            settled.append(record.session_id)
    return settled


def recover_owned_recording(
    record: intents.RecordingExecution,
    finalize: Callable[[Session, int], object],
    *,
    writer: SessionWriter,
    startup: bool = False,
) -> bool:
    """调用者持续持有原 writer 独占证明，一轮补一批弹幕并核验至多二十个尾片。"""
    if writer.identity != record.writer:
        raise ValueError("清算持有的 writer 与原录制执行不一致")
    if not drain_journal(record.session_id, close=True):
        return False
    with get_session() as db:
        from app.db.entities import AppSetting

        directory = get_locations(db, record.session_id).session_dir(record.session_id, Path(settings.storage_root))
        owner = db.get(AppSetting, f"{OWNER_PREFIX}{record.session_id}")
        if owner and session_identity(directory) != owner.value:
            raise ValueError("原片目录不可用或场次身份不符，已保留待恢复记录")
        rows = db.exec(
            select(RawSegment.file_path, RawSegment.end_ts).where(RawSegment.session_id == record.session_id)
        )
        registered = {resolve_storage_path(path): end for path, end in rows}
    attempts = record.attempts.copy()
    prefix = writer.pending_winner()
    if prefix is not None:
        # 进程可能在写入接纳事务前退出。仅接受原 writer 中的前缀，目录仍取自场次。
        location = to_storage_relative(directory)
        staged = intents.RecordingAttempt(
            prefix=prefix,
            directory=location,
            segment_list=(Path(location) / f"{prefix}segments.csv").as_posix(),
        )
        if not any(item.prefix == prefix for item in attempts):
            attempts.append(staged)
    timeline = SegmentTimeline()
    errors = list(record.recovery_errors)
    after = record.recovery_after
    processed = 0
    pending = False
    for index, attempt in enumerate(attempts):
        paths, failures = _attempt_files(attempt, directory)
        errors.extend(failure for failure in failures if failure not in errors)
        for path, offsets in sorted(paths.items()):
            if path in registered:
                timeline.observe(path, registered[path], offsets)
            key = f"{index:06d}:{path.name}"
            if key <= record.recovery_after:
                continue
            if processed >= 20:
                pending = True
                break
            processed += 1
            after = key
            if path.is_symlink() or not path.is_file() or path.resolve().parent != directory:
                errors.append(f"尾片缺失或路径已改变：{path.name}")
                continue
            canonical = path.resolve()
            if canonical in registered:
                continue
            before = path.stat()
            if before.st_size == 0:
                errors.append(f"空尾片已保留：{path.name}")
                continue
            duration, width, height = probe_media(str(path))
            if _identity(before) != _identity(path.stat()):
                raise ValueError(f"清算期间媒体被修改：{path.name}")
            if not math.isfinite(duration) or duration <= 0 or width <= 0 or height <= 0:
                errors.append(f"尾片不可播放，原文件已保留：{path.name}")
                continue
            ended_at = datetime.fromtimestamp(before.st_mtime, UTC)
            if offsets is not None:
                duration = (offsets[1] - offsets[0]).total_seconds()
                ended_at = timeline.end_time(path, offsets, ended_at)
            else:
                ended_at = timeline.orphan_end_time(duration, ended_at)
            with get_session() as db:
                if db.get_bind().dialect.name == "sqlite":
                    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                if _identity(path.stat()) != _identity(before):
                    raise ValueError(f"尾片登记前文件被修改：{path.name}")
                segment, created = register_segment(
                    db,
                    record.session_id,
                    path,
                    duration=duration,
                    ended_at=ended_at,
                    size=before.st_size,
                )
            if created:
                add_recording_hours(duration / 3600)
            registered[canonical] = segment.end_ts
            timeline.observe(canonical, segment.end_ts, offsets)
        if pending:
            break
    with get_session(operation="recording_settlement") as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        current = intents.load_execution(db, record.session_id)
        if current is None or current.writer != record.writer or current.attempts != record.attempts:
            raise ValueError("清算期间录制执行身份已改变")
        if current.settled:
            return True
        current.attempts = attempts
        current.recovery_errors = errors
        current.recovery_after = after if pending else ""
        if pending:
            intents.save(db, current)
            return False
        session = db.get(RecordingSession, record.session_id)
        if session is None or session.room_id != current.room_id:
            raise ValueError("录制执行缺少一致的所属场次")
        intent = intents.load_intent(db, record.room_id)
        same_intent = (
            intent is not None and intent.generation == record.generation and intent.session_id == record.session_id
        )
        if not current.finalized:
            from app.analysis.room_config import load_room_config

            stopped = same_intent and intent.state == "stopped"
            paused = load_room_config(db.get(LiveRoom, record.room_id)).get("recording_paused", False)
            session.status = (
                (SessionStatus.PAUSED if paused else SessionStatus.STOPPED) if stopped else SessionStatus.INTERRUPTED
            )
            session.ended_at = utcnow()
            session.error_message = (session.error_message or "") + "；录制执行中断，旧 writer 已退出，已清算可用尾片"
        if errors:
            session.error_message = (session.error_message or "") + "；部分尾片需人工检查"
        db.add(session)
        if startup:
            room = db.get(LiveRoom, record.room_id)
            if room is not None and same_intent:
                room.enabled = False
                db.add(room)
        elif same_intent and intent.state in {"accepted", "running"}:
            from app.analysis.room_config import merge_room_config

            intent.state = "blocked"
            intent.resume_requested = False
            intent.reason = "录制终态登记失败后已补做收尾，请检查原错误后显式启动"
            intents.save(db, intent)
            room = db.get(LiveRoom, record.room_id)
            if room is not None:
                room.room_config_json = json.dumps(
                    merge_room_config(room, {"recording_auto_restart_suppressed": True}),
                    ensure_ascii=False,
                )
                db.add(room)
        current.finalized = True
        intents.save(db, current)
        finalize(db, record.session_id)
    if prefix is not None:
        writer.clear_winner()
    for error in errors:
        logger.warning("录制清算 session={} detail={}", record.session_id, error)
    return True


def _identity(stat: os.stat_result) -> tuple[int, int, int, int, int]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
