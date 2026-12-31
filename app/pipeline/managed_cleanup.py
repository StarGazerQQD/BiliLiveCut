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
from sqlmodel import select, update

from app.core.cancellation import cancellation_requested
from app.core.config import settings
from app.core.media_usage import media_cleanup_scope, media_in_use
from app.core.paths import clips_dir, storage_path_aliases, storage_root
from app.core.recording_storage import RecordingStorage
from app.db.cleanup_index import cleanup_batch, finish_cleanup
from app.db.entities import (
    AppSetting,
    ClipVariant,
    ClipVariantType,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    LiveRoom,
    RawSegment,
    RecordingSession,
    SessionStatus,
    WebJobRecord,
)
from app.db.import_records import IMPORT_PREFIX, ImportRecord
from app.db.session import get_session
from app.jobs._songs import SONG_ARCHIVE, ArchivedSongExport, SongExport
from app.jobs.contracts import EXPORT_WINDOW_PREFIX, ExportWindow, decode_job
from app.recording import intents
from app.recording.session_storage import LOCATION_PREFIX, OWNER_PREFIX, get_locations, session_identity
from app.recording.writer_ownership import SessionWriter, WriterIdentity

if TYPE_CHECKING:
    from sqlmodel import Session

    from app.jobs.context import JobContext
    from app.jobs.contracts import JobData
    from app.pipeline.render_checkpoint import MediaFacts, RenderCheckpoint

_PREVIEW = re.compile(r"(?:[0-9a-f]{16}_[0-9a-f]{16}\.mp4|[0-9a-f]{32}\.partial\.(?:mp4|jpg))")
_EXPORT_TEMP = re.compile(r"\.(singing|chronicle|collection)-(?:([0-9a-f]{32}-[1-9][0-9]*)-)?[a-z0-9_]{8}")
_EXPORT_KINDS = {"singing_stream": "singing", "chronicle_render": "chronicle", "collection_render": "collection"}
_COLLECTION_FILE = re.compile(r"result\.mp4")
_CHAPTER_FILE = re.compile(r"part(?:0|[1-9][0-9]*)\.(?:ass|txt|mkv|mov)|parts\.ffconcat|result\.mp4")
_SONG_FILE = re.compile(r"[1-9][0-9]*\.(?:mp4|flac)|collection\.mp4|playlist\.txt")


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
    identities: dict[Path, stat_result] | None = None,
    limit: int = 100,
) -> int:
    """在媒体独占门内分批复查文件身份、保留期和共享引用。"""
    removed = 0
    for batch in _file_batches(paths):
        if maintenance is not None:
            maintenance.check_cancelled()
        if cancellation_requested():
            break
        candidates: dict[Path, tuple[stat_result, tuple[str, ...]]] = {}
        for path in batch:
            try:
                if (info := _expired_file(path, cutoff)) is not None:
                    if identities is not None and (info.st_nlink != 1 or not samestat(info, identities[path])):
                        continue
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
                    and (identities is None or current.st_nlink == 1)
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


def _plain_directory(path: Path) -> bool:
    info = path.lstat()
    return (
        stat.S_ISDIR(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        and path.resolve() == path
    )


def _clean_export_folder(
    folder: Path,
    kind: str,
    cutoff: float,
    maintenance: JobContext | None,
    limit: int,
    *,
    allowed: set[str] | None = None,
    windows: list[tuple[float, float]] | None = None,
) -> int:
    if not _plain_directory(folder):
        return 0
    contents = folder
    if kind == "singing":
        children = list(islice(folder.iterdir(), 2))
        if children:
            contents = folder / "tracks"
            if children != [contents] or not _plain_directory(contents):
                return 0
    pattern = {"chronicle": _CHAPTER_FILE, "collection": _COLLECTION_FILE}.get(kind, _SONG_FILE)
    files: dict[Path, stat_result] = {}
    for path in contents.iterdir():
        if not pattern.fullmatch(path.name) or (allowed is not None and path.name not in allowed):
            return 0
        info = _expired_file(path, cutoff)
        if info is None or info.st_nlink != 1:
            return 0
        files[path] = info
    # 分批删除会刷新父目录时间。存在文件时按文件判断，空目录才单独核对时间。
    if not files and max(contents.stat().st_mtime, folder.stat().st_mtime) > cutoff:
        return 0
    if allowed is None:
        # 所有文件必须能追溯到同一场次的同一次执行，不能合并多次尝试的时间范围。
        stamps = [info.st_mtime for info in files.values()] or [folder.stat().st_mtime, contents.stat().st_mtime]
        first, last = min(stamps), max(stamps)
        if not windows or not any(start <= first and last <= end for start, end in windows):
            return 0
    for batch in _file_batches(files):
        if maintenance is not None:
            maintenance.check_cancelled()
        if _references({alias for path in batch for alias in storage_path_aliases(path)}):
            return 0
    removed = _remove_expired(files, cutoff, maintenance, identities=files, limit=limit)
    if removed == len(files) and not cancellation_requested():
        if contents != folder and _plain_directory(contents):
            contents.rmdir()
        if _plain_directory(folder):
            folder.rmdir()
    return removed


def _file_batches(files: Iterable[Path]) -> Iterator[list[Path]]:
    items = iter(files)
    while batch := list(islice(items, 64)):
        yield batch


def _export_sessions(db: Session, root: Path) -> set[int]:
    """排除重建来源实际占用的物理目录，包括编号被另一场次复用的情况。"""
    sessions = {sid for sid in db.exec(select(RecordingSession.id)) if sid is not None}
    for prefix in (LOCATION_PREFIX, SONG_ARCHIVE):
        query = select(AppSetting.value).where(AppSetting.key_prefix(prefix))
        for value in db.exec(query.execution_options(yield_per=128)):
            if prefix == LOCATION_PREFIX:
                layout = RecordingStorage.model_validate_json(value)
                if layout.source_session_id is None:
                    continue
                if not layout.source_clips or root.parent / layout.source_clips == root:
                    sessions.discard(layout.source_session_id)
            else:
                archived = ArchivedSongExport.model_validate_json(value)
                if archived.clips == root:
                    sessions.discard(archived.physical_session)
    return sessions


def _song_files(count: int) -> set[str]:
    names = {"collection.mp4", "playlist.txt"}
    names.update(f"{i}.{ext}" for i in range(1, count + 1) for ext in ("mp4", "flac"))
    return names


def _complete_export(session: Path, export: SongExport) -> bool:
    folder = session / f"singing-{export.export_id}"
    if not export.tracks or not folder.is_dir() or not _plain_directory(folder):
        return False
    for name in _song_files(len(export.tracks)):
        path = folder / name
        if not path.is_file() or path.resolve() != path or not path.stat().st_size:
            return False
    playlist = (export.playlist + "\n").encode()
    with (folder / "playlist.txt").open("rb") as stream:
        return stream.read(len(playlist) + 1) == playlist


def _replaced_exports(db: Session, cutoff: float) -> tuple[dict[int, SongExport], dict[int, dict[str, int]]]:
    """按下载接口的顺序锁定最新成功版本，从每次成功替代时起计算旧版保留期。"""
    latest: dict[int, SongExport] = {}
    expired: dict[int, dict[str, int]] = {}
    query = (
        select(WebJobRecord)
        .where(WebJobRecord.job_type == "singing_stream", WebJobRecord.status == "succeeded")
        .order_by(WebJobRecord.dedup_key, WebJobRecord.updated_at.desc(), WebJobRecord.job_id.desc())
    )
    previous: dict[int, float] = {}
    for row in db.exec(query.execution_options(yield_per=128)):
        job = decode_job(row.payload_json)
        export = SongExport.from_job(job, row.job_id, row.attempt, row.dedup_key)
        sid = export.session_id
        latest.setdefault(sid, export)
        if job["updated_at"] != row.updated_at or not job["finished_at"]:
            raise ValueError("歌回成功作业缺少一致的终态时间")
        times = (datetime.fromisoformat(row.updated_at), datetime.fromisoformat(job["finished_at"]))
        if any(t.tzinfo is None for t in times):
            raise ValueError("歌回成功时间缺少时区")
        finished = max(t.timestamp() for t in times)
        if sid in previous and max(finished, previous[sid]) <= cutoff and export.tracks:
            expired.setdefault(sid, {})[f"singing-{export.export_id}"] = len(export.tracks)
        previous[sid] = finished
    return latest, expired


def cleanup_export_files(maintenance: JobContext | None) -> int:
    """仅回收本库场次目录中可识别且已过期的导出残留。"""
    from app.db.job_store import has_blocking_active_jobs

    windows: dict[tuple[int, str, str | None], list[tuple[float, float]]] = {}
    retried: dict[tuple[str, str, str, int], tuple[int, str]] = {}

    def add_window(window: ExportWindow, *, latest: str) -> None:
        kind = _EXPORT_KINDS[window.job_type]
        created = datetime.fromisoformat(window.created_at)
        start = datetime.fromisoformat(window.started_at)
        confirmed = datetime.fromisoformat(window.confirmed_until)
        end = datetime.fromisoformat(window.ended_at)
        updated = datetime.fromisoformat(latest)
        if not all(t.tzinfo is not None for t in (created, start, confirmed, end, updated)):
            return
        if not created <= start <= confirmed <= end <= updated or end.timestamp() > cutoff:
            return
        label = f"{window.job_id}-{window.attempt}"
        windows.setdefault((window.session_id, kind, label), []).append((start.timestamp(), end.timestamp()))
        # 旧版目录无代次编号，只能使用最后一次可确认的执行时间。
        if kind != "collection":
            windows.setdefault((window.session_id, kind, None), []).append((start.timestamp(), confirmed.timestamp()))

    def remember(job: JobData) -> None:
        sid = job["payload"].get("session_id")
        if job["type"] in _EXPORT_KINDS and job["attempt"] > 1 and type(sid) is int:
            retried[job["id"], job["type"], job["created_at"], sid] = job["attempt"], job["updated_at"]
        if window := ExportWindow.from_job(job):
            add_window(window, latest=job["updated_at"])

    with media_cleanup_scope() as acquired:
        root = storage_root() / "clips"
        if not acquired or media_in_use() or not root.is_dir() or not _plain_directory(root):
            return 0
        cutoff = time.time() - settings.raw_retention_days * 86400
        with get_session(operation="export_cleanup_jobs") as db:
            try:
                if has_blocking_active_jobs(db, maintenance.token if maintenance else None, on_terminal=remember):
                    return 0
                if retried:
                    query = select(AppSetting).where(AppSetting.key_prefix(EXPORT_WINDOW_PREFIX))
                    for row in db.exec(query.execution_options(yield_per=128)):
                        window = ExportWindow.model_validate_json(row.value)
                        identity = (window.job_id, window.job_type, window.created_at, window.session_id)
                        current = retried.get(identity)
                        if current and window.key == row.key and window.attempt < current[0]:
                            add_window(window, latest=current[1])
                sessions = _export_sessions(db, root)
                latest, expired = _replaced_exports(db, cutoff)
            except ValueError:
                logger.warning("重建来源或导出作业记录无效，暂缓清理导出文件")
                return 0
        removed = 0
        for sid in sessions:
            if maintenance is not None:
                maintenance.check_cancelled()
            if removed >= 100 or cancellation_requested():
                break
            session = root / f"session_{sid}"
            try:
                if not session.is_dir() or not _plain_directory(session):
                    continue
                obsolete = expired.get(sid, {})
                if obsolete and not _complete_export(session, latest[sid]):
                    obsolete = {}
                for folder in session.iterdir():
                    if removed >= 100 or cancellation_requested():
                        break
                    if match := _EXPORT_TEMP.fullmatch(folder.name):
                        removed += _clean_export_folder(
                            folder,
                            match[1],
                            cutoff,
                            maintenance,
                            100 - removed,
                            windows=windows.get((sid, match[1], match[2])),
                        )
                    elif folder.name in obsolete:
                        removed += _clean_export_folder(
                            folder,
                            "published",
                            cutoff,
                            maintenance,
                            100 - removed,
                            allowed=_song_files(obsolete[folder.name]),
                        )
            except (OSError, ValueError) as exc:
                logger.warning("暂缓回收导出目录 session={} error={}", sid, type(exc).__name__)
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


def _confirmed_absent(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError as exc:
        logger.debug("暂缓确认清理结果 name={} error={}", path.name, type(exc).__name__)
    return False


def cleanup_generations(maintenance: JobContext | None) -> int:
    """只回收被新代替代且仍与原断点一致的无引用视频或封面。"""
    from app.clipping.paths import build_final_clip_path, build_generation_clip_path

    with media_cleanup_scope() as acquired:
        if not acquired or media_in_use():
            return 0
        cutoff = time.time() - settings.raw_retention_days * 86400
        if cancellation_requested():
            return 0
        rows, tokens = cleanup_batch("render_checkpoint:v1:", cutoff)
        if rows:
            if maintenance is not None:
                maintenance.check_cancelled()
            proofs: dict[Path, MediaFacts] = {}
            tracked: dict[str, tuple[Path, ...]] = {}
            for session_id, record in _old_generations(rows):
                root = clips_dir().resolve() / f"session_{session_id}"
                if not root.is_dir() or root.resolve() != root:
                    continue
                base = build_final_clip_path(
                    record.event_id, ClipVariantType.SINGLE, record.input_fingerprint, session_id=session_id
                )
                path = Path(build_generation_clip_path(base, record.variant_id, record.generation, record.lease_token))
                cover = path.with_suffix(".jpg")
                valid_video = path.resolve() == path and record.file_path in storage_path_aliases(path)
                if valid_video:
                    proofs[path] = record.media
                if record.cover and cover.resolve() == cover and record.cover_path in storage_path_aliases(cover):
                    proofs[cover] = record.cover
                if valid_video and (not record.cover or cover in proofs):
                    tracked[record.key] = (path, cover) if record.cover else (path,)
            removed = _remove_expired(proofs, cutoff, maintenance, proofs=proofs)
            finish_cleanup({key: tokens[key] for key, paths in tracked.items() if all(map(_confirmed_absent, paths))})
            return removed
        return 0


def _settled_writers(rows: list[AppSetting]) -> list[tuple[str, WriterIdentity]]:
    writers: list[tuple[str, WriterIdentity]] = []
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
                writers.append((row.key, execution.writer))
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
        if maintenance is not None:
            maintenance.check_cancelled()
        if cancellation_requested():
            return 0
        rows, tokens = cleanup_batch(intents.SESSION_PREFIX, cutoff)
        completed: dict[str, str] = {}
        for key, writer in _settled_writers(rows):
            if removed >= 100 or cancellation_requested():
                break
            removed += int(_remove_writer(root, writer, cutoff))
            if _confirmed_absent(root / Path(writer.path).name):
                completed[key] = tokens[key]
        finish_cleanup(completed)
        return removed


def _import_snapshot(row: AppSetting, import_id: str) -> ImportRecord | None:
    """取得导入锁后复核清单和已发布场次，排除引用原库的素材。"""
    record = ImportRecord.model_validate_json(row.value)
    locations = record.locations
    if (
        record.id != import_id
        or locations.import_id != import_id
        or locations.source_session_id is not None
        or locations.source_clips is not None
        or locations.detached_import
    ):
        return None
    sid = record.session_id
    with get_session(operation="import_cleanup_snapshot") as db:
        current = db.get(AppSetting, row.key)
        if current is None or current.value != row.value or current.updated_at != row.updated_at:
            return None
        if sid is None:
            if db.exec(select(LiveRoom.id).where(LiveRoom.input_url == f"import:{import_id}")).first() is not None:
                return None
            return record
        session = db.get(RecordingSession, sid)
        room = db.get(LiveRoom, session.room_id) if session else None
        owner = db.get(AppSetting, f"{OWNER_PREFIX}{sid}")
        if (
            room is None
            or room.platform != "local"
            or room.input_url != f"import:{import_id}"
            or get_locations(db, sid) != locations
            or owner is None
        ):
            return None
    for base in {locations.raw, locations.danmaku}:
        if session_identity(locations.base(base, storage_root()) / f"session_{sid}") != owner.value:
            return None
    return record


def _import_artifacts(record: ImportRecord, copies: dict[str, Path]) -> Iterator[Path]:
    """只枚举分段器和上传接口约定的文件名，已发布的分段目录完全不参与。"""
    from app.recording.imports import unpublished_parts

    yield from unpublished_parts(copies["video"].parent / "segments", record)
    for copy in copies.values():
        yield copy.with_suffix(copy.suffix + ".part")
        yield copy


def _refresh_uploads(row: AppSetting, record: ImportRecord, copies: dict[str, Path]) -> None:
    """恢复缺失输入的上传入口，包括上轮删除后、写回清单前断电的情况。"""
    changed = False
    for key, path in copies.items():
        uploaded = record.uploaded(key)
        if not path.parent.is_dir():
            continue
        if not uploaded:
            if key not in record.receipts:
                continue
            path = path.with_suffix(path.suffix + ".part")
        try:
            path.lstat()
        except FileNotFoundError:
            record.receipts.pop(key, None)
            if key.startswith("video"):
                record.video_uploaded = False
            else:
                record.comments_uploaded = False
            changed = True
    if changed:
        record.sealed = False
        with get_session(operation="import_cleanup_reopen") as db:
            # 清理不延长其他临时文件的保留期，也不能覆盖新的上传进度。
            db.exec(
                update(AppSetting)
                .where(
                    AppSetting.key == row.key, AppSetting.value == row.value, AppSetting.updated_at == row.updated_at
                )
                .values(value=record.storage_json())
            )


def cleanup_import_files(maintenance: JobContext | None) -> int:
    """按原片保留期回收服务端暂存文件，保留上传记录、作业和正式素材。"""
    from app.db.job_store import has_blocking_active_jobs
    from app.recording.import_comments import COMMENT_SUFFIXES
    from app.recording.imports import VIDEO_SUFFIXES, import_lock, upload_path

    cutoff = time.time() - settings.raw_retention_days * 86400
    protected: set[str] = set()
    jobs: dict[str, tuple[str, str]] = {}

    def remember(job: JobData) -> None:
        # 入队和回写作业编号分属两个事务，清单可能还未绑定作业。
        if job["type"] != "local_import":
            return
        import_id = job["payload"]["import_id"]
        if not isinstance(import_id, str):
            return
        jobs[job["id"]] = (import_id, job["owner"])
        times = [datetime.fromisoformat(value) for value in (job["updated_at"], job["finished_at"]) if value]
        if job["status"] == "succeeded" or any(t.tzinfo is None or t.timestamp() > cutoff for t in times):
            protected.add(import_id)

    with media_cleanup_scope() as acquired:
        if not acquired or media_in_use():
            return 0
        with get_session(operation="import_cleanup_jobs") as db:
            if db.exec(select(AppSetting.key).where(AppSetting.key_prefix(IMPORT_PREFIX)).limit(1)).first() is None:
                return 0
            if has_blocking_active_jobs(db, maintenance.token if maintenance else None, on_terminal=remember):
                return 0
        removed = 0
        for rows in _old_settings(IMPORT_PREFIX, cutoff):
            if maintenance is not None:
                maintenance.check_cancelled()
            for row in rows:
                if removed >= 100 or cancellation_requested():
                    return removed
                import_id = row.key.removeprefix(IMPORT_PREFIX)
                if not re.fullmatch("[0-9a-f]{32}", import_id):
                    continue
                lock = import_lock(import_id)
                if not lock.acquire(blocking=False):
                    continue
                try:
                    record = _import_snapshot(row, import_id)
                    if record is None or (record.session_id is None and import_id in protected):
                        continue
                    if record.job_id and jobs.get(record.job_id) != (import_id, record.owner):
                        continue
                    if any(
                        Path(name).suffix.lower()
                        not in (VIDEO_SUFFIXES if key.startswith("video") else COMMENT_SUFFIXES)
                        for key, name in record.files().items()
                    ):
                        continue
                    copies = {}
                    for i, part in enumerate(record.parts()):
                        suffix = f"_{i}" if i else ""
                        copies["video" + suffix] = upload_path(record, "video", i)
                        if part.comments_name:
                            copies["comments" + suffix] = upload_path(record, "comments", i)
                    removed += _remove_expired(
                        _import_artifacts(record, copies), cutoff, maintenance, limit=100 - removed
                    )
                    if record.session_id is None:
                        _refresh_uploads(row, record, copies)
                except (OSError, ValueError) as exc:
                    logger.warning("暂缓清理导入副本 import_id={} error={}", import_id, type(exc).__name__)
                finally:
                    lock.release()
        return removed
