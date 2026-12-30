"""本地录播暂存、媒体预处理及原子发布分析任务。"""

from __future__ import annotations

import csv
import json
import math
import re
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

from sqlalchemy import case, func
from sqlmodel import Session, select

from app.core.config import settings
from app.core.http_limits import MAX_VIDEO_BYTES as MAX_VIDEO_BYTES
from app.core.paths import to_storage_relative
from app.core.process_control import run_cancellable
from app.core.recording_storage import RecordingStorage
from app.db.entities import AppSetting, LiveRoom, RawSegment, RecordingSession, SegmentTask, SessionStatus
from app.db.import_records import IMPORT_PREFIX, ImportRecord, ImportRequest, get_import, save_import
from app.db.session import get_session
from app.jobs.context import JobContext
from app.pipeline.stage_result import make_pipeline_key, make_stage_key
from app.recording.import_comments import COMMENT_SUFFIXES, MAX_EVENTS, CommentReport, preprocess_comment_part
from app.recording.import_staging import ImportStage, discard_comments, release_stage, stage_comments
from app.recording.import_uploads import require_import_space, verify_video
from app.recording.session_storage import bind_new_storage

VIDEO_SUFFIXES = {".mp4", ".mkv", ".flv", ".ts", ".mov", ".webm", ".m4v"}
_INPUT_FORMATS = "mov,matroska,webm,flv,mpegts"
_LOCKS: dict[str, threading.Lock] = {}
_LOCK_GUARD = threading.Lock()


def import_lock(import_id: str) -> threading.Lock:
    """同一导入的上传、启动、预处理互斥；其他导入可独立执行。"""
    with _LOCK_GUARD:
        return _LOCKS.setdefault(import_id, threading.Lock())


def import_directory(import_id: str, locations: RecordingStorage | None = None, *, danmaku: bool = False) -> Path:
    """只允许服务端 UUID，且拒绝通过符号链接逃逸媒体根目录。"""
    if len(import_id) != 32 or any(char not in "0123456789abcdef" for char in import_id):
        raise ValueError("导入编号无效")
    return (locations or RecordingStorage()).import_dir(import_id, Path(settings.storage_root), danmaku=danmaku)


def list_imports(db: Session | None = None, *, owner: str | None = None) -> list[ImportRecord]:
    """按创建时间倒序列出可见来源，只解析当前账号有权查看的清单。"""
    if db is None:
        with get_session() as reader:
            return list_imports(reader, owner=owner)
    query = select(AppSetting.value).where(AppSetting.key_prefix(IMPORT_PREFIX))
    if owner is not None:
        valid = case((func.json_valid(AppSetting.value), AppSetting.value))
        query = query.where(func.json_extract(valid, "$.owner") == owner)
    records = [ImportRecord.model_validate_json(raw) for raw in db.exec(query)]
    if owner is not None:
        records = [record for record in records if record.owner == owner]
    return sorted(records, key=lambda item: item.created_at, reverse=True)


def create_import(request: ImportRequest, owner: str) -> ImportRecord:
    """校验文件声明并创建可恢复的上传清单。"""
    names = request.files()
    if len({name.casefold() for name in names.values()}) != len(names):
        raise ValueError("同一场次不能重复声明同名文件")
    for key, name in names.items():
        suffixes = VIDEO_SUFFIXES if key.startswith("video") else COMMENT_SUFFIXES
        if re.search(r"[/\\:\x00-\x1f]", name) or Path(name).suffix.lower() not in suffixes:
            raise ValueError("文件名或格式不支持")
    if not request.title.strip():
        raise ValueError("标题不能为空白")
    import_id = request.request_id or uuid4().hex
    with import_lock(import_id), get_session() as db:
        try:
            existing = get_import(import_id, db)
        except LookupError:
            existing = None
        if existing is not None:
            original = ImportRequest.model_validate(existing.model_dump(include=set(ImportRequest.model_fields)))
            if existing.owner != owner or original != request:
                raise ValueError("导入请求编号已使用，请新建导入")
            return existing
        locations = RecordingStorage.configured(import_id=import_id)
        record = ImportRecord(
            **request.model_dump(), id=import_id, owner=owner, created_at=datetime.now(UTC), locations=locations
        )
        directories = {import_directory(record.id, locations)}
        if record.has_comments():
            directories.add(import_directory(record.id, locations, danmaku=True))
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=False)
        save_import(db, record)
        return record


def upload_path(record: ImportRecord, kind: Literal["video", "comments"], index: int = 0) -> Path:
    """生成与用户文件名无关的受控目标路径。"""
    key = f"{kind}_{index}" if index else kind
    name = record.files().get(key)
    if name is None:
        raise ValueError("本次导入未声明弹幕文件或视频分段")
    return import_directory(record.id, record.locations, danmaku=kind == "comments") / (key + Path(name).suffix.lower())


def _probe_video(path: Path, context: JobContext) -> float:
    result = run_cancellable(
        [
            settings.ffprobe_path,
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            _INPUT_FORMATS,
            "-show_entries",
            "format=duration:stream=codec_type",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=True,
        cancel_check=context.cancelled,
    )
    try:
        data = json.loads(result.stdout)
        duration = float(data["format"]["duration"])
        types = {stream["codec_type"] for stream in data["streams"]}
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("无法读取录播时长或媒体流") from exc
    if not math.isfinite(duration) or duration <= 0 or duration > 604800:
        raise ValueError("视频时长必须大于 0 且不超过 7 天")
    if not {"video", "audio"} <= types:
        raise ValueError("录播必须同时包含视频流和音频流，才能进行本地语音分析")
    return duration


def _split_video(path: Path, directory: Path, context: JobContext, first: int = 0) -> list[tuple[Path, float, float]]:
    def check_split() -> bool:
        if context.cancelled():
            return True
        require_import_space(directory.parent, 0)
        return False

    directory.mkdir(exist_ok=True)
    context.report(15, "正在按关键帧分段，长视频可能需要数分钟")
    run_cancellable(
        [
            settings.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            _INPUT_FORMATS,
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c",
            "copy",
            "-avoid_negative_ts",
            "disabled",
            "-f",
            "segment",
            # 内层 MKV 若独立平移负音频时间戳，视频起点和跨段切换点会一起后移。
            "-segment_format_options",
            "avoid_negative_ts=disabled",
            "-segment_start_number",
            str(first),
            "-segment_time",
            str(settings.segment_duration_s),
            "-reset_timestamps",
            "1",
            "-segment_list",
            str(directory / "segments.csv"),
            "-segment_list_type",
            "csv",
            str(directory / "part_%06d.mkv"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=6 * 3600,
        check=True,
        cancel_check=check_split,
    )
    require_import_space(directory.parent, 0)
    segments: list[tuple[Path, float, float]] = []
    with (directory / "segments.csv").open(encoding="utf-8", newline="") as stream:
        for index, row in enumerate(csv.reader(stream), first):
            context.check_cancelled()
            expected = directory / f"part_{index:06d}.mkv"
            if len(row) != 3 or Path(row[0]).name != expected.name or not expected.is_file():
                raise ValueError("媒体分段清单无效或文件缺失")
            start, end = float(row[1]), float(row[2])
            if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
                raise ValueError("媒体分段时间无效")
            if segments and abs(start - segments[-1][2]) > 0.5:
                raise ValueError("媒体分段时间不连续")
            segments.append((expected, start, end))
    if not segments:
        raise ValueError("没有生成可分析的媒体分段")
    if segments[0][1] > 0.5:
        raise ValueError("媒体分段起点未对齐视频零点")
    return segments


def _inputs(record: ImportRecord, context: JobContext) -> tuple[list[tuple[Path, float]], CommentReport, float]:
    inputs = []
    duration = 0.0
    events = []
    empty = outside = 0
    for index, part in enumerate(record.parts()):
        context.check_cancelled()
        path = upload_path(record, "video", index)
        verify_video(record, index, path, context.check_cancelled)
        seconds = _probe_video(path, context)
        if duration + seconds > 604800:
            raise ValueError("合场总时长不能超过 7 天")
        inputs.append((path, seconds))
        if part.comments_name:
            report = preprocess_comment_part(upload_path(record, "comments", index), seconds, offset_s=record.offset_s)
            empty += report.empty_count
            outside += report.outside_count
            if len(events) + len(report.events) + empty + outside > MAX_EVENTS:
                raise ValueError(f"合场弹幕最多允许 {MAX_EVENTS} 条事件")
            events.extend(replace(event, offset_s=duration + event.offset_s) for event in report.events)
        duration += seconds
    merged = CommentReport(events, empty, outside)
    merged.validate_range()
    return inputs, merged, duration


def _prepare_media(
    inputs: list[tuple[Path, float]], directory: Path, context: JobContext, *, hardlink: bool
) -> list[tuple[str, float, float, int]]:
    if not hardlink:
        require_import_space(directory.parent, sum(path.stat().st_size for path, _ in inputs), margin=256 * 1024**2)
    directory.mkdir(exist_ok=True)
    prepared = []
    origin = 0.0
    for index, (video, seconds) in enumerate(inputs):
        context.check_cancelled()
        if hardlink:
            path = directory / f"linked_{index:06d}{video.suffix}"
            path.hardlink_to(video)
            parts = [(path, 0.0, seconds)]
        else:
            parts = _split_video(video, directory, context, len(prepared))
        if abs(parts[-1][2] - seconds) > max(2.0, seconds * 0.001) or parts[-1][1] >= seconds:
            raise ValueError("分段总时长与原视频不一致，可能存在损坏或不连续时间戳")
        if index + 1 < len(inputs):
            from app.clipping.core import probe_concat_media

            probe_concat_media(
                str(parts[-1][0]), context.cancelled, transition_s=seconds - (parts[-1][1] if len(parts) > 1 else 0)
            )
        for pos, (path, start, end) in enumerate(parts):
            # 以每个文件的媒体时长为边界，避免复用封装时间戳带来的累计漂移。
            prepared.append(
                (
                    to_storage_relative(path),
                    origin + (start if pos else 0),
                    origin + (seconds if pos == len(parts) - 1 else end),
                    path.stat().st_size,
                )
            )
        origin += seconds
    return prepared


def _remove_uploads(record: ImportRecord) -> None:
    for index in range(len(record.extra_parts) + 1):
        upload_path(record, "video", index).unlink(missing_ok=True)


def prepare_import(context: JobContext, import_id: str) -> dict[str, object]:
    """可恢复地预处理文件；所有媒体就绪后一次性发布场次、弹幕和任务。"""
    with import_lock(import_id):
        record = get_import(import_id)
        if record.session_id is not None:
            _remove_uploads(record)
            return {"import_id": import_id, "session_id": record.session_id}
        if not record.sealed or not record.uploads_complete():
            raise ValueError("文件尚未上传完整")
        context.check_cancelled()
        discard_comments(import_id, context.token)
        context.report(5, "正在检查视频媒体流与时长")
        inputs, report, duration = _inputs(record, context)
        context.report(10, f"弹幕预处理完成：{len(report.events)} 条有效事件")
        directory = inputs[0][0].parent / "segments"
        _remove_unpublished_parts(directory, record)
        published = False
        try:
            prepared = _prepare_media(inputs, directory, context, hardlink=record.hardlink)
            context.report(85, "正在登记分析输入与持久任务")
            context.check_cancelled()
            stage = stage_comments(context, record, report)
            if record.hardlink:
                for index, (video, _) in enumerate(inputs):
                    verify_video(
                        record, index, directory / f"linked_{index:06d}{video.suffix}", context.check_cancelled
                    )
            with context.result_transaction() as db:
                record = get_import(import_id, db)
                release_stage(db, stage)
                _publish_import(
                    db, record, prepared, report, duration, context, stage, [seconds for _, seconds in inputs]
                )
                context.complete(db, {"import_id": import_id, "session_id": record.session_id})
            published = True
        finally:
            if not published:
                discard_comments(import_id, context.token)
                # 事务回滚不会撤销内存清单上的场次编号，必须按数据库的实际发布状态判断。
                _remove_unpublished_parts(directory, get_import(import_id))
        _remove_uploads(record)
        return {"import_id": import_id, "session_id": record.session_id}


def unpublished_parts(directory: Path, record: ImportRecord) -> Iterator[Path]:
    """只列出未发布且与分段器命名规则一致的本次临时文件。"""
    if record.session_id is not None:
        return
    if directory.resolve() != directory or directory != import_directory(record.id, record.locations) / "segments":
        raise ValueError("分段目录无效")
    if directory.exists():
        for path in directory.iterdir():
            if (
                path.name == "segments.csv"
                or re.fullmatch(r"part_[0-9]{6}\.mkv", path.name)
                or (record.hardlink and path.suffix in VIDEO_SUFFIXES and re.fullmatch(r"linked_[0-9]{6}", path.stem))
            ):
                yield path


def _remove_unpublished_parts(directory: Path, record: ImportRecord) -> None:
    for path in unpublished_parts(directory, record):
        path.unlink()


def _publish_import(
    db: Session,
    record: ImportRecord,
    parts: list[tuple[str, float, float, int]],
    report: CommentReport,
    duration: float,
    context: JobContext,
    stage: ImportStage,
    durations: list[float],
) -> None:
    origin = record.created_at
    coverage: list[tuple[str, str]] = []
    elapsed = 0.0
    for part, seconds in zip(record.parts(), durations, strict=True):
        begin = (origin + timedelta(seconds=elapsed)).isoformat()
        elapsed += seconds
        if part.comments_name:
            if coverage and coverage[-1][1] == begin:
                begin = coverage.pop()[0]
            coverage.append((begin, (origin + timedelta(seconds=elapsed)).isoformat()))
    room = LiveRoom(
        id=stage.room_id,
        platform="local",
        input_url=f"import:{record.id}",
        title=record.title,
        authorized=True,
        auto_analyze=True,
        highlight_threshold=settings.highlight_threshold,
        review_threshold=settings.highlight_review_threshold,
    )
    db.add(room)
    db.flush()
    assert room.id is not None
    session = RecordingSession(
        id=stage.session_id,
        room_id=room.id,
        status=SessionStatus.STOPPED,
        started_at=origin,
        ended_at=origin + timedelta(seconds=duration),
    )
    bind_new_storage(db, session, record.locations.model_copy(update={"import_id": record.id}), exact_id=True)
    for seq, (path, start, end, size) in enumerate(parts):
        context.check_cancelled()
        segment = RawSegment(
            session_id=session.id,
            seq=seq,
            file_path=path,
            start_ts=origin + timedelta(seconds=start),
            end_ts=origin + timedelta(seconds=end),
            duration_s=end - start,
            size_bytes=size,
        )
        db.add(segment)
        db.flush()
        assert segment.id is not None
        db.add(
            SegmentTask(
                segment_id=segment.id,
                session_id=session.id,
                pipeline_key=make_pipeline_key(segment.id),
                stage_key=make_stage_key(segment.id, "recorded"),
            )
        )
    record.session_id = session.id
    record.segment_count = len(parts)
    record.comment_count = len(report.events)
    record.duration_s = duration
    record.warnings = []
    if report.outside_count:
        record.warnings.append(f"已忽略 {report.outside_count} 条视频时间范围外的事件")
    if report.empty_count:
        record.warnings.append(f"已忽略 {report.empty_count} 条空文本或绘图事件")
    save_import(db, record)
    db.add(
        AppSetting(
            key=f"local_source:{session.id}",
            value=json.dumps(
                {
                    "version": 1,
                    "import_id": record.id,
                    "has_comments": record.has_comments(),
                    "comment_intervals": coverage,
                }
            ),
        )
    )
    context.check_cancelled()
