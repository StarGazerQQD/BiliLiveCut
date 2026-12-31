"""P3 磁盘保护与文件生命周期管理。

安全保护措施:
- 最低剩余空间阈值(默认 10GB),低于阈值时暂停高风险任务;
- 原始文件保留天数(默认 7 天);
- 被拒绝候选的自动清理策略;
- 成片成功后的原始分段延迟清理(默认 24 小时);
- 所有清理操作可配置并记录日志。
"""

from __future__ import annotations

import hashlib
import math
import shutil
import stat
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from loguru import logger
from pydantic import ValidationError

from app.core.config import settings
from app.core.media_usage import media_cleanup_scope, media_in_use
from app.core.paths import clips_dir, raw_dir, resolve_storage_path, storage_path_aliases

if TYPE_CHECKING:
    from sqlmodel import Session

    from app.clipping.narrative import CutRange
    from app.db.entities import ClipVariant, FinalClip, HighlightCandidate, HighlightEvent
    from app.jobs.context import JobContext
    from app.recording.source_location import SegmentCoverage


def _safe_unlink(disk_path: str, allowed_root: Path) -> bool:
    """安全删除文件: resolve() 路径必须在 allowed_root 前缀下,防止路径遍历攻击。

    V0.1.12.8: 修复 TOCTOU — resolve() 后使用已解析路径删除,
    而非原始路径, 防止验证-删除窗口内的符号链接替换攻击。

    :param disk_path: 数据库中记录的文件路径。
    :param allowed_root: 允许的根目录 (如 clips_dir)。
    :returns: 是否成功删除。
    """
    try:
        resolved = resolve_storage_path(disk_path)
        resolved_root = allowed_root.resolve()
        # resolved 必须在 allowed_root 子树内
        resolved.relative_to(resolved_root)
    except (ValueError, OSError):
        logger.warning("拒绝删除非托管路径 (不在 {} 下): {}", allowed_root, disk_path)
        return False
    try:
        resolved.unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.debug("删除文件失败 {}: {}", resolved, exc)
        return False


# 可配置的默认值(可通过 settings 覆盖)。
_MIN_FREE_GB = 10
_RAW_RETENTION_DAYS = 7


def get_disk_usage(path: str | Path | None = None) -> dict:
    """获取磁盘使用情况。

    :param path: 检测路径(默认 clips_dir 所在磁盘)。
    :returns: ``{total_gb, used_gb, free_gb, free_percent}``。
    """
    p = Path(path) if path else clips_dir()
    if not p.exists():
        p.mkdir(parents=True, exist_ok=True)
    return _volume_usage(p)


def _volume_usage(p: Path) -> dict[str, float]:
    usage = shutil.disk_usage(p)
    return {
        "total_gb": round(usage.total / (1024**3), 1),
        "used_gb": round(usage.used / (1024**3), 1),
        "free_gb": round(usage.free / (1024**3), 1),
        "free_percent": round(usage.free / usage.total * 100, 1) if usage.total > 0 else 0.0,
    }


def get_directory_size(path: str | Path) -> float:
    """递归计算目录大小(GB)。

    :param path: 目录路径。
    :returns: 大小(GB)。
    """
    p = Path(path)
    if not p.exists():
        return 0.0
    total = 0
    for entry in p.rglob("*"):
        try:
            info = entry.lstat()
        except (FileNotFoundError, NotADirectoryError):
            # 遍历后可能遇到刚被发布或清除的暂存文件。
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
    return round(total / (1024**3), 2)


def check_disk_safe(min_free_gb: float | None = None) -> tuple[bool, str]:
    """检查磁盘剩余空间是否安全。

    :param min_free_gb: 最低剩余空间(GB),默认从 settings 或 10GB。
    :returns: ``(is_safe, message)``。
    """
    threshold = min_free_gb or getattr(settings, "min_free_disk_gb", _MIN_FREE_GB)
    try:
        usage = get_disk_usage()
    except Exception as exc:
        return False, f"无法检测磁盘空间: {exc}"

    safe, message = _disk_safety(usage, threshold)
    if not safe:
        logger.warning(message)
    return safe, message


def _disk_safety(usage: dict[str, float], threshold: float) -> tuple[bool, str]:
    free = usage["free_gb"]
    if free < threshold:
        msg = (
            f"磁盘剩余空间不足: {free:.1f}GB < {threshold:.1f}GB "
            f"(总 {usage['total_gb']:.1f}GB, 已用 {usage['used_gb']:.1f}GB)"
        )
        return False, msg
    return True, f"磁盘剩余 {free:.1f}GB,安全。"


def check_disk_level() -> tuple[str, float]:
    """两级磁盘保护检查,返回当前危险等级及剩余空间。

    等级规则:
    - ``"ok"``: 剩余空间 >= ``settings.low_disk_threshold_gb``
    - ``"low"``: ``settings.critical_disk_threshold_gb`` <= 剩余空间 < ``settings.low_disk_threshold_gb``
    - ``"critical"``: 剩余空间 < ``settings.critical_disk_threshold_gb``

    :returns: ``(level, free_gb)`` 其中 level 为 ``"ok"`` / ``"low"`` / ``"critical"``。
    """
    from app.core.runtime_settings import process_settings

    current = process_settings()
    usage = get_disk_usage()
    free_gb = usage["free_gb"]
    if free_gb < current.critical_disk_threshold_gb:
        return ("critical", free_gb)
    if free_gb < current.low_disk_threshold_gb:
        return ("low", free_gb)
    return ("ok", free_gb)


def is_safe_for_new_tasks() -> bool:
    """检查磁盘是否安全,足以启动新任务(分析/转写/渲染)。

    仅当 ``check_disk_level()`` 返回 ``"ok"`` 时返回 ``True``。

    :returns: 是否可以安全启动新任务。
    """
    level, _ = check_disk_level()
    return level == "ok"


@dataclass(frozen=True)
class RecordingPressure:
    """本轮调度对应的录制场次、预留槽位和录制磁盘状态。"""

    sessions: tuple[int, ...] = ()
    recording: bool = False
    disk_state: str = "ok"
    invalid_location_session_id: int | None = None


def recording_pressure() -> RecordingPressure:
    """读取跨进程的活动场次和固定存储位置，在数据库事务结束后检查磁盘。"""
    from sqlmodel import select

    from app.core.recording_storage import RecordingStorage
    from app.core.runtime_settings import active_configuration_snapshots, process_settings
    from app.db.entities import RecordingSession, SessionStatus
    from app.db.session import get_session
    from app.recording.session_storage import get_locations

    active = (
        SessionStatus.STARTING,
        SessionStatus.RECORDING,
        SessionStatus.RECONNECTING,
        SessionStatus.RECONNECTED,
        SessionStatus.STOPPING,
        SessionStatus.FINALIZING,
    )
    with get_session() as db:
        ids = tuple(
            db.exec(
                select(RecordingSession.id)
                .where(RecordingSession.ended_at.is_(None), RecordingSession.status.in_(active))
                .order_by(RecordingSession.id)
            ).all()
        )
        locations = []
        for session_id in ids:
            try:
                locations.append(get_locations(db, session_id))
            except ValidationError:
                return RecordingPressure(ids, True, "unavailable", session_id)
    views = [view.settings for view in active_configuration_snapshots() if view.boundary == "recording"]
    current = process_settings()
    roots = {
        (current.storage_root, reference) for location in locations for reference in (location.raw, location.danmaku)
    }
    roots.update(
        (view.storage_root, reference or "raw")
        for view in views
        for reference in (view.storage_raw_dir, view.storage_danmaku_dir)
    )
    disk_state = "ok"
    for root, reference in roots:
        try:
            path = RecordingStorage.base(reference, Path(root))
            if not path.is_dir():
                disk_state = "unavailable"
                break
            free = shutil.disk_usage(path).free
        except (OSError, ValueError):
            disk_state = "unavailable"
            break
        if free < current.low_disk_threshold_gb * 1024**3:
            disk_state = "low"
    return RecordingPressure(ids, bool(ids or views), disk_state)


def should_stop_recording() -> bool:
    """检查是否应立即安全停止录制(磁盘进入 critical 状态)。

    当 ``check_disk_level()`` 返回 ``"critical"`` 时返回 ``True``。

    :returns: 是否应立即停止录制并释放资源。
    """
    level, _ = check_disk_level()
    if level == "critical":
        return True
    from app.core.recording_storage import RecordingStorage
    from app.core.runtime_settings import process_settings

    roots = RecordingStorage.configured()
    for reference in {roots.raw, roots.danmaku} - {"raw"}:
        path = roots.base(reference, Path(settings.storage_root))
        if not path.is_dir() or shutil.disk_usage(path).free / 1024**3 < process_settings().critical_disk_threshold_gb:
            return True
    return False


def cleanup_old_raw_files(retention_days: int | None = None, *, maintenance: JobContext | None = None) -> int:
    """取得媒体独占门后读取快照，在数据库事务外清理原始分段。"""
    with media_cleanup_scope() as acquired:
        if not acquired or media_in_use():
            logger.info("原片清理暂停：媒体操作仍在使用源文件。")
            return 0
        return _cleanup_old_raw_files(retention_days, maintenance)


def _usable_render(path: str, digest: str, required_seconds: float) -> bool:
    """只有原始成片仍可读取且时长覆盖实际剪辑区间时才允许提前清理。"""
    from app.clipping.core import probe_media
    from app.pipeline.render_checkpoint import file_stamp, verify_media

    try:
        file = resolve_storage_path(path)
        if not file.is_file() or not file.stat().st_size:
            return False
        if len(digest) == 64:
            facts = verify_media(path).facts
            return facts.sha256 == digest and facts.duration + 0.1 >= required_seconds
        if len(digest) != 40:
            return False
        stamp = file_stamp(path)
        duration, width, height = probe_media(str(file))
        if not math.isfinite(duration) or duration + 0.1 < required_seconds or min(width, height) <= 0:
            return False
        with file.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha1").hexdigest()
        return actual == digest and stamp == file_stamp(path)
    except (OSError, ValueError, OverflowError) as exc:
        logger.warning("成片校验失败，保留原始录像 {}: {}", path, exc)
        return False


def _draft_ranges(db: Session) -> dict[int, list[CutRange]]:
    from sqlmodel import select

    from app.clipping.narrative import PREFIX, NarrativeDraft
    from app.db.entities import AppSetting

    ranges: dict[int, list[CutRange]] = {}
    query = select(AppSetting.value).where(AppSetting.key.startswith(PREFIX, autoescape=True))
    for value in db.exec(query.execution_options(yield_per=128)):
        for item in NarrativeDraft.model_validate_json(value).ranges:
            ranges.setdefault(item.session_id, []).append(item)
    return ranges


def _protected_raw_paths(
    coverage: SegmentCoverage,
    drafts: list[CutRange],
    reviews: list[tuple[HighlightEvent, HighlightCandidate]],
    renders: list[tuple[FinalClip, ClipVariant, int | None]],
) -> set[str] | None:
    """按场次时钟保护所有相交原片；无法可靠定位时保留整场。"""
    from app.analysis.timeline import datetime_epoch
    from app.clipping.narrative import US
    from app.db.entities import ReviewStatus

    keep = ReviewStatus.KEEP_ASSETS | {
        ReviewStatus.START_TOO_LATE,
        ReviewStatus.END_TOO_EARLY,
        ReviewStatus.INSUFFICIENT_CONTEXT,
        ReviewStatus.SUBTITLE_ERROR,
        ReviewStatus.VISUAL_ISSUE,
    }
    windows: list[tuple[int, int]] = []
    owners: set[int] = set()
    for item in drafts:
        origin = item.origin_us if item.origin_us is not None else round(coverage.origin * US)
        windows.append((origin + item.start_us, origin + item.end_us))
        if item.owner is not None:
            owners.add(item.owner)
    covered = {variant.event_id for _, variant, _ in renders}
    for event, candidate in reviews:
        adjusted = event.adjusted_start_ts is not None or event.adjusted_end_ts is not None
        if event.review_status not in keep and (not adjusted or event.id in covered):
            continue
        start = event.adjusted_start_ts or candidate.start_ts
        end = event.adjusted_end_ts or candidate.end_ts
        if not start or not end or start >= end:
            return None
        windows.append((round(datetime_epoch(start) * US), round(datetime_epoch(end) * US)))
        if event.segment_id is not None:
            owners.add(event.segment_id)
    if not windows:
        return set()
    if coverage.unknown or not owners.issubset(coverage.by_id):
        return None
    protected = {coverage.by_id[owner].file_path for owner in owners}
    windows.sort()
    index = 0
    for start_s, end_s, segment in coverage.intervals:
        while index < len(windows) and windows[index][1] <= round(start_s * US):
            index += 1
        if index < len(windows) and windows[index][0] < round(end_s * US):
            protected.add(segment.file_path)
    return protected


def _cleanup_old_raw_files(retention_days: int | None, maintenance: JobContext | None) -> int:
    """按数据库引用清理已结束且无活动任务的原始分段，保留未知文件。"""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func
    from sqlmodel import select

    from app.db.candidate_origin import is_chronicle_candidate
    from app.db.entities import (
        AppSetting,
        CandidateStatus,
        ClipVariant,
        ClipVariantType,
        FinalClip,
        HighlightCandidate,
        HighlightEvent,
        HotspotEvent,
        RawSegment,
        RecordingSession,
        RenderStatus,
        SegmentTask,
        SessionStatus,
        TaskStatus,
    )
    from app.db.session import get_session
    from app.recording.intents import terminal_settlement_pending
    from app.recording.session_storage import get_locations, managed_media_root
    from app.recording.source_location import SegmentCoverage

    now = datetime.now(UTC).replace(tzinfo=None)
    days = retention_days if retention_days is not None else settings.raw_retention_days
    if days < 1:
        raise ValueError("原始录像保留天数必须 >= 1")
    age_cutoff = now - timedelta(days=days)
    clip_cutoff = now - timedelta(hours=settings.clip_cleanup_delay_hours)
    allowed_roots: dict[int, Path] = {}
    cleaned = 0
    targets: list[tuple[str, int, bool, list[tuple[str, str, float]]]] = []
    with get_session(operation="raw_cleanup_snapshot") as db:
        from app.db.job_store import has_blocking_active_jobs

        # Web 作业可跨场次引用媒体，活动期间保守地停止自动原始文件清理。
        if has_blocking_active_jobs(db, maintenance.token if maintenance else None):
            return 0
        try:
            draft_ranges = _draft_ranges(db)
        except ValidationError:
            logger.warning("无法解析叙事剪辑草稿，暂停本次原片清理")
            return 0
        protected_values = {
            value for value in db.exec(select(FinalClip.file_path).execution_options(yield_per=512)) if value
        }
        protected_values.update(
            value for value in db.exec(select(ClipVariant.file_path).execution_options(yield_per=512)) if value
        )
        sources = list(db.exec(select(RawSegment.file_path, RawSegment.session_id).execution_options(yield_per=512)))
        active_task = (
            select(SegmentTask.id)
            .where(
                SegmentTask.session_id == RecordingSession.id,
                SegmentTask.stage.not_in([TaskStatus.COMPLETED, TaskStatus.CANCELLED]),
            )
            .exists()
        )
        review = (
            select(HighlightCandidate.id)
            .where(
                HighlightCandidate.session_id == RecordingSession.id,
                ~is_chronicle_candidate(),
                HighlightCandidate.status.in_([CandidateStatus.PENDING, CandidateStatus.APPROVED]),
            )
            .exists()
        )
        enriching = (
            select(HotspotEvent.id)
            .where(
                HotspotEvent.session_id == RecordingSession.id, HotspotEvent.status.in_(["provisional", "enriching"])
            )
            .exists()
        )
        source = select(RawSegment.id).where(RawSegment.session_id == RecordingSession.id).exists()
        recordings = db.exec(
            select(RecordingSession.id, RecordingSession.started_at, RecordingSession.ended_at)
            .where(
                RecordingSession.ended_at.is_not(None),
                RecordingSession.status.in_([SessionStatus.STOPPED, SessionStatus.PAUSED, SessionStatus.ERROR])
                | ((RecordingSession.status == SessionStatus.INTERRUPTED) & (RecordingSession.ended_at <= age_cutoff)),
                source,
                ~active_task,
                ~review,
                ~enriching,
            )
            .execution_options(yield_per=128)
        )
        for recording in recordings:
            locations = get_locations(db, recording.id)
            if locations.source_session_id is not None or locations.import_id is not None:
                continue
            if db.get(AppSetting, f"local_source:{recording.id}") is not None:
                continue
            if terminal_settlement_pending(db, recording.id):
                continue
            if db.get(AppSetting, f"session_reanalysis:{recording.id}") is not None:
                continue
            tasks = db.exec(
                select(SegmentTask.segment_id, SegmentTask.stage, SegmentTask.completed_at).where(
                    SegmentTask.session_id == recording.id
                )
            ).all()
            task_by_segment = {task.segment_id: task for task in tasks}
            from app.web.services.review_workflow import claim_state, has_review_draft

            review_events = db.exec(
                select(HighlightEvent, HighlightCandidate)
                .join(HighlightCandidate, HighlightEvent.candidate_id == HighlightCandidate.id)
                .where(HighlightCandidate.session_id == recording.id, ~is_chronicle_candidate())
            ).all()
            if any(has_review_draft(event.features_json) or claim_state(event)["active"] for event, _ in review_events):
                continue
            segments = db.exec(select(RawSegment).where(RawSegment.session_id == recording.id)).all()
            coverage = SegmentCoverage(recording.id, segments, recording.started_at)
            try:
                allowed_roots[recording.id] = managed_media_root(db, recording.id)
            except (ValueError, OSError):
                continue
            completed = bool(tasks) and all(task.stage == TaskStatus.COMPLETED for task in tasks)
            expired = recording.ended_at <= age_cutoff
            usable_clips = db.exec(
                select(FinalClip, ClipVariant, HighlightEvent.segment_id)
                .select_from(FinalClip)
                .join(HighlightCandidate, HighlightCandidate.id == FinalClip.candidate_id)
                .join(HighlightEvent, HighlightEvent.candidate_id == HighlightCandidate.id)
                .join(ClipVariant, ClipVariant.event_id == HighlightEvent.id)
                .where(
                    HighlightCandidate.session_id == recording.id,
                    HighlightEvent.session_id == recording.id,
                    ClipVariant.file_path == FinalClip.file_path,
                    ClipVariant.variant_type == ClipVariantType.SINGLE,
                    ClipVariant.render_status == RenderStatus.DONE,
                    ClipVariant.start_ts
                    <= func.coalesce(HighlightEvent.adjusted_start_ts, HighlightCandidate.start_ts),
                    ClipVariant.end_ts >= func.coalesce(HighlightEvent.adjusted_end_ts, HighlightCandidate.end_ts),
                    FinalClip.status.in_(["generated", "ready", "published"]),
                )
            ).all()
            protected = _protected_raw_paths(coverage, draft_ranges.get(recording.id, []), review_events, usable_clips)
            if protected is None:
                continue
            protected_values.update(protected)
            for segment in segments:
                rendered_paths: list[tuple[str, str, float]] = []
                if (
                    completed
                    and segment.start_ts is not None
                    and segment.end_ts is not None
                    and segment.end_ts > segment.start_ts
                ):
                    segment_task = task_by_segment.get(segment.id)
                    if (
                        segment_task is not None
                        and segment_task.completed_at is not None
                        and segment_task.completed_at <= clip_cutoff
                    ):
                        rendered_paths = [
                            (clip.file_path, clip.content_hash, (variant.end_ts - variant.start_ts).total_seconds())
                            for clip, variant, owner in usable_clips
                            if clip.created_at <= clip_cutoff
                            and clip.content_hash
                            and variant.start_ts is not None
                            and variant.start_ts <= segment.start_ts
                            and variant.end_ts is not None
                            and variant.end_ts >= segment.end_ts
                            # 时间相同的重连原片可能来自不同文件，按渲染时的归属规则逐段确认。
                            and (
                                spans := coverage.locate(
                                    "cleanup",
                                    segment.start_ts,
                                    segment.end_ts,
                                    time_basis="candidate_window",
                                    owner=owner,
                                    allow_media=False,
                                ).spans
                            )
                            and all(span.status == "located" and span.segment_id == segment.id for span in spans)
                        ]
                if expired or rendered_paths:
                    targets.append((segment.file_path, recording.id, expired, rendered_paths))
    protected_paths = {str(resolve_storage_path(value)) for value in protected_values}
    shared_sources: dict[str, set[int]] = {}
    references: Counter[str] = Counter()
    for raw_path, session_id in sources:
        source_path = str(resolve_storage_path(raw_path))
        shared_sources.setdefault(source_path, set()).add(session_id)
        references[source_path] += 1
    for raw_path, session_id, expired, rendered_paths in targets:
        file = resolve_storage_path(raw_path)
        resolved = str(file.resolve())
        if not file.is_file() or resolved in protected_paths or shared_sources.get(resolved, set()) - {session_id}:
            continue
        if not expired and (references[resolved] != 1 or not any(_usable_render(*item) for item in rendered_paths)):
            continue
        # 独占门保护引用快照；文件系统访问不再持有业务数据库事务。
        if maintenance is not None:
            from app.db.job_store import require_running

            with get_session() as db:
                require_running(db, maintenance.token)
            maintenance.check_cancelled()
        if _safe_unlink(raw_path, allowed_roots[session_id]):
            cleaned += 1
            if cleaned >= 100:
                logger.info("本轮原片清理达到 100 个文件，余项在下轮继续。")
                return cleaned
    if cleaned:
        logger.info("已按保留策略清理 {} 个无活动引用的原始分段。", cleaned)
    return cleaned


def _clip_is_protected(
    db: Session, clip: FinalClip, *, aliases: tuple[str, ...] | None = None, owned_variant_ids: tuple[int, ...] = ()
) -> bool:
    """保留发布、审核、任务、上传及其它成片正在引用的资源。"""
    from sqlmodel import select

    from app.db.entities import ClipStatus, ClipVariant, FinalClip, SegmentTask, TaskStatus, UploadTask
    from app.pipeline.rejection import publication_protected

    if clip.status in {ClipStatus.PUBLISHED, ClipStatus.READY, ClipStatus.REVIEWING} or publication_protected(db, clip):
        return True
    if (
        db.exec(
            select(UploadTask.id)
            .where(
                UploadTask.clip_id == clip.id,
                UploadTask.status.not_in(["failed", "failed_permanent", "skipped", "cancelled"]),
            )
            .limit(1)
        ).first()
        is not None
    ):
        return True
    if (
        db.exec(
            select(SegmentTask.id)
            .where(
                (SegmentTask.clip_id == clip.id) | (SegmentTask.candidate_id == clip.candidate_id),
                SegmentTask.stage.not_in([TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.COMPLETED]),
            )
            .limit(1)
        ).first()
        is not None
    ):
        return True
    paths = (
        aliases
        if aliases is not None
        else tuple(alias for path in (clip.file_path, clip.cover_path) if path for alias in storage_path_aliases(path))
    )
    if (
        db.exec(
            select(ClipVariant.id)
            .where(
                ClipVariant.id.not_in(owned_variant_ids),
                ClipVariant.file_path.in_(paths) | ClipVariant.cover_path.in_(paths),
            )
            .limit(1)
        ).first()
        is not None
    ):
        return True
    return (
        db.exec(
            select(FinalClip.id)
            .where(
                FinalClip.id != clip.id,
                (FinalClip.file_path.in_(paths)) | (FinalClip.cover_path.in_(paths)),
            )
            .limit(1)
        ).first()
        is not None
    )


def cleanup_rejected_candidates() -> int:
    """以独占媒体门保护快照和删除；状态提交使用独立短事务。"""
    with media_cleanup_scope() as acquired:
        if not acquired or media_in_use():
            return 0
        return _cleanup_rejected_candidates()


def _cleanup_rejected_candidates() -> int:
    """每次只处理一批，释放媒体门后由下一轮维护续做。"""
    from app.pipeline.rejected_cleanup import cleanup_batch

    return cleanup_batch(clips_dir())


_alert_lock = Lock()
_disk_alert: tuple[str, float, bool] | None = None


def monitor_disk_status() -> tuple[dict[str, float], bool, str]:
    """查询当前切片卷的实时容量，页面轮询不创建目录或写入告警。"""
    try:
        root = Path(settings.storage_root).expanduser().resolve()
        target = (root / "clips").resolve(strict=True)
        if not target.is_relative_to(root) or not target.is_dir():
            return {}, False, "切片目录无效"
        disk = _volume_usage(target)
    except (OSError, RuntimeError) as exc:
        return {}, False, f"无法读取切片卷容量（{type(exc).__name__}）"
    return disk, *_disk_safety(disk, settings.min_free_disk_gb)


def queue_disk_alert(free: float, raw: float | None, clips: float | None) -> None:
    """采样和维护共享入队冷却，首次进入紧急状态时立即升级提醒。"""
    from app.core.runtime_settings import process_settings
    from app.notify.webhook import notify_disk_alert

    global _disk_alert
    current = process_settings()
    root = str(current.storage_root)
    critical = free < current.critical_disk_threshold_gb
    threshold = current.critical_disk_threshold_gb if critical else current.disk_alert_threshold_gb
    if free >= threshold:
        return
    with _alert_lock:
        now = time.monotonic()
        if _disk_alert is not None:
            previous_root, queued_at, was_critical = _disk_alert
            if root == previous_root and now - queued_at < 1800 and (was_critical or not critical):
                return
        try:
            accepted = notify_disk_alert(free, threshold, raw, clips)
        except (OSError, RuntimeError) as exc:
            logger.warning("磁盘通知入队失败（{}），下一次采样将重试", type(exc).__name__)
            return
        if accepted:
            _disk_alert = root, now, critical


def run_disk_maintenance(*, cleanup: bool = True, maintenance: JobContext | None = None) -> dict:
    """执行一次磁盘维护(清理 + 检查)。

    建议每 60 分钟调用一次。

    :returns: 维护报告。
    """
    result = {
        "disk": {},
        "cleaned_raw": 0,
        "cleaned_rejected": 0,
        "cleaned_previews": 0,
        "cleaned_generations": 0,
        "cleaned_writer_locks": 0,
        "cleaned_import_files": 0,
        "cleaned_export_files": 0,
        "safe": True,
    }

    # 磁盘使用。
    result["disk"] = get_disk_usage()

    # 目录大小。
    result["raw_size_gb"] = get_directory_size(raw_dir())
    result["clips_size_gb"] = get_directory_size(clips_dir())

    # 清理。
    if cleanup:
        from app.db.runtime_logs import prune_runtime_logs
        from app.pipeline.managed_cleanup import (
            cleanup_export_files,
            cleanup_generations,
            cleanup_import_files,
            cleanup_previews,
            cleanup_writer_locks,
        )

        result["cleaned_logs"] = prune_runtime_logs()
        result["cleaned_raw"] = cleanup_old_raw_files(maintenance=maintenance)
        if maintenance is not None:
            maintenance.check_cancelled()
        result["cleaned_rejected"] = cleanup_rejected_candidates()
        result["cleaned_previews"] = cleanup_previews(maintenance)
        result["cleaned_generations"] = cleanup_generations(maintenance)
        result["cleaned_writer_locks"] = cleanup_writer_locks(maintenance)
        result["cleaned_import_files"] = cleanup_import_files(maintenance)
        result["cleaned_export_files"] = cleanup_export_files(maintenance)

    # 安全检查。
    safe, msg = check_disk_safe()
    result["safe"] = safe
    result["safe_message"] = msg

    # 两级磁盘保护:critical 时触发通知。
    level, free_gb = check_disk_level()
    result["disk_level"] = level
    if level == "critical":
        logger.warning("磁盘进入 critical 状态 (剩余 {:.1f}GB)", free_gb)
    queue_disk_alert(free_gb, result["raw_size_gb"], result["clips_size_gb"])

    logger.info(
        "磁盘维护完成: raw={:.2f}GB clips={:.2f}GB free={:.1f}GB cleaned_raw={} cleaned_rej={} safe={} level={}",
        result["raw_size_gb"],
        result["clips_size_gb"],
        result["disk"].get("free_gb", 0),
        result["cleaned_raw"],
        result["cleaned_rejected"],
        safe,
        level,
    )
    return result
