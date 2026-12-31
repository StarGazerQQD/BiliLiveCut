"""持久化任务队列 Worker (v模块拆分)。

核心职责已按模块拆分:
  - claiming.py      — 原子任务领取
  - heartbeat.py     — 心跳线程管理
  - stale_recovery.py — Stale 任务恢复
  - lifecycle.py     — 全局状态、子进程/资源跟踪
  - scheduler.py     — 阶段推进、重试、任务执行
  - stage_result.py  — 状态转换、幂等键、任务标记
  - lease.py         — TaskLease / LeaseLostError / still_owns_lease
  - workers/         — 各阶段 compute / commit / run 实现

本文件保留 TaskWorker 主类、调度循环与任务生命周期入口。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

from loguru import logger
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import select

from app.core.config import settings
from app.core.execution import run_sync as _thread_io
from app.core.execution import start_thread
from app.core.media_usage import media_reference_scope
from app.core.resource_budget import (
    acquire_resources,
    available_resources,
    background_task_cost,
    release_resources,
    reserved_asr_scope,
)
from app.core.runtime_settings import capture_configuration, use_configuration
from app.core.sanitize import safe_exception_summary
from app.core.supervisor import remaining_shutdown, shutdown_deadline, shutdown_scope
from app.db.entities import (
    ClipStatus,
    FinalClip,
    RawSegment,
    RecordingSession,
    SegmentTask,
    TaskStatus,
)
from app.db.job_store import active_flash
from app.db.session import get_session

# ── 从子模块导入 ────────────────────────────────────────────────
from app.pipeline.claiming import pop_and_claim, release_unstarted_claim
from app.pipeline.lifecycle import (
    _WORKER_ID,
    _task_resources,
    _task_resources_lock,
    cleanup_subprocesses,
    release_task_resources,
    shutdown_event,
)
from app.pipeline.scheduler import (
    advance_approved,
    advance_awaiting_review,
    advance_candidate,
    advance_recorded,
    advance_rendered,
    advance_transcribed,
    execute_task,
    retry_expired,
)
from app.pipeline.stage_result import (
    active_stage,
    make_stage_key,
    record_queue_entry,
    request_cancellation,
)
from app.pipeline.stale_recovery import (
    recover_orphans,
    recover_stale,
    resume_stage,
)
from app.pipeline.storage_lifecycle import RecordingPressure, recording_pressure

# ── 并发配置 ──────────────────────────────────────────────────────


_logger = logger


if TYPE_CHECKING:
    from app.analysis.segment_summary import SegmentSummaryClaim
    from app.analysis.session_summary import SessionSummaryClaim

# ═══════════════════════════════════════════════════
# 任务生命周期 API
# ═══════════════════════════════════════════════════


@media_reference_scope()
def create_task(segment_id: int, session_id: int) -> SegmentTask | None:
    """为已完成录制的片段创建任务 (幂等)。

    :param segment_id: ``raw_segments`` 主键。
    :param session_id: ``recording_sessions`` 主键。
    :returns: 新创建的 SegmentTask; 幂等命中时返回 None。
    """
    from sqlalchemy.exc import IntegrityError

    from app.pipeline.stage_result import make_pipeline_key, make_stage_key

    pipeline_key = make_pipeline_key(segment_id)
    stage_key = make_stage_key(segment_id, "recorded")
    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        if segment is None:
            raise ValueError(f"无法为不存在的片段创建任务: segment={segment_id}")
        if segment.session_id != session_id:
            raise ValueError(
                f"任务来源不一致: segment={segment_id} 属于 session={segment.session_id},"
                f" 不能登记到 session={session_id}"
            )
        existing = db.exec(select(SegmentTask).where(SegmentTask.pipeline_key == pipeline_key)).first()
        if existing is not None:
            _logger.debug("pipeline_key 已存在: segment={} task={} stage={}", segment_id, existing.id, existing.stage)
            return None
        task = SegmentTask(
            segment_id=segment_id,
            session_id=session_id,
            stage=TaskStatus.RECORDED,
            pipeline_key=pipeline_key,
            stage_key=stage_key,
        )
        db.add(task)
        try:
            db.flush()
            db.refresh(task)
            return task
        except IntegrityError:
            db.rollback()
            _logger.info("idempotency_conflict_resolved: segment={} 任务已被并发创建", segment_id)
            return None


class PublicationRetryRequired(ValueError):
    """已有平台投稿记录，重试必须经过上传管理的核对与代次检查。"""


@media_reference_scope()
def retry_task(task_id: int) -> bool:
    """手动重试失败任务。

    :param task_id: SegmentTask ID。
    :returns: 是否成功。
    """
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        task = db.get(SegmentTask, task_id)
        if task is None:
            return False
        if task.stage not in (TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.TRANSIENT_FAILED):
            return False
        if task.candidate_id is not None and active_flash(db, task.candidate_id):
            return False
        from app.pipeline.recovery_budget import reset_recovery
        from app.publishing.state_machine import PUBLISH_TASK_STAGES

        if task.failed_stage in PUBLISH_TASK_STAGES and task.clip_id is not None:
            from app.db.entities import UploadAttempt, UploadTask

            if (
                db.exec(select(UploadTask.id).where(UploadTask.clip_id == task.clip_id)).first() is not None
                or db.exec(select(UploadAttempt.id).where(UploadAttempt.clip_id == task.clip_id)).first() is not None
            ):
                raise PublicationRetryRequired("请在“上传与发布”核对平台收稿状态，确认未收稿后使用“重试上传”")

        reset_recovery(db, task, all_stages=True)
        res = resume_stage(task.failed_stage or task.stage)
        task.stage = res
        record_queue_entry(task)
        task.stage_key = make_stage_key(task.segment_id, res)
        task.attempts = 0
        task.last_error = None
        task.error_is_permanent = False
        task.next_retry_at = None
        task.claimed_by = None
        task.claimed_at = None
        task.heartbeat_at = None
        task.lease_token = None
        task.completed_at = None
        db.add(task)
        from app.analysis.session_summary import request_session_timeline_summary_in_session

        if db.get(RecordingSession, task.session_id) is not None:
            request_session_timeline_summary_in_session(db, task.session_id, reason="task_retry", force=True)
        return True


def cancel_task(task_id: int) -> bool:
    """请求取消任务，活跃执行完成收尾后才进入已取消状态。

    :param task_id: SegmentTask ID。
    :returns: 是否成功。
    """
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        task = db.get(SegmentTask, task_id)
        if task is None:
            return False
        if task.stage == TaskStatus.CANCELLING:
            return True
        if task.candidate_id is not None and active_flash(db, task.candidate_id):
            return False
        if task.clip_id is not None:
            from app.pipeline.rejection import publication_protected

            clip = db.get(FinalClip, task.clip_id)
            if clip is not None and (clip.status == ClipStatus.PUBLISHED or publication_protected(db, clip)):
                return False
        if not request_cancellation(task):
            return False
        db.add(task)
        from app.analysis.session_summary import request_session_timeline_summary_in_session

        if db.get(RecordingSession, task.session_id) is not None:
            request_session_timeline_summary_in_session(db, task.session_id, reason="task_cancelled", force=True)
        return True


def task_counts() -> dict[str, int]:
    """统计各阶段任务数量。

    :returns: stage → count 字典。
    """
    with get_session() as db:
        rows = db.exec(select(SegmentTask.stage, func.count()).group_by(SegmentTask.stage))
        return {stage: count for stage, count in rows}


def list_tasks(limit: int = 50, stage: str | None = None) -> list[dict[str, Any]]:
    """查询任务列表。

    :param limit: 返回最大条数。
    :param stage: 可选按阶段过滤。
    :returns: 任务字典列表。
    """
    with get_session() as db:
        q = select(SegmentTask).order_by(SegmentTask.created_at.desc())
        if stage:
            q = q.where(SegmentTask.stage == stage)
        tasks = db.exec(q.limit(limit)).all()
        return [_task_to_dict(t) for t in tasks]


def _task_to_dict(t: SegmentTask) -> dict[str, Any]:
    """将 SegmentTask 序列化为字典。"""
    return {
        "id": t.id,
        "segment_id": t.segment_id,
        "session_id": t.session_id,
        "stage": t.stage,
        "attempts": t.attempts,
        "max_retries": t.max_retries,
        "last_error": t.last_error,
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "started_at": t.started_at.isoformat() if t.started_at else None,
        "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        "processing_time_ms": t.processing_time_ms,
        "total_elapsed_ms": t.total_elapsed_ms,
        "claimed_by": t.claimed_by,
        "candidate_id": t.candidate_id,
        "event_id": t.event_id,
        "clip_id": t.clip_id,
    }


# ═══════════════════════════════════════════════════
# TaskWorker
# ═══════════════════════════════════════════════════


def _observe_execution(future: asyncio.Future[None], *, name: str | None = None) -> None:
    """读取每个后台 Future 的异常，持久化失败也不能成为未观察的线程错误。"""
    label = future.get_name() if isinstance(future, asyncio.Task) else name
    if future.cancelled():
        _logger.warning("worker_execution_cancelled task={}", label)
    elif (exc := future.exception()) is not None:
        _logger.opt(exception=exc).error("worker_execution_failed task={} error={}", label, safe_exception_summary(exc))


@dataclass(slots=True)
class PeriodicSubtask:
    """独立故障域的周期子任务描述与健康度状态。"""

    name: str
    runner: Callable[[], Awaitable[None]]
    base_interval_s: float = 0.0
    eco_interval_multiplier: float = 1.0
    max_backoff_s: float = 120.0
    next_run_at: float = 0.0
    last_ok_at: float | None = None
    last_error_at: float | None = None
    last_duration_ms: float = 0.0
    consecutive_failures: int = 0
    total_runs: int = 0
    total_failures: int = 0
    last_error: str | None = None

    @property
    def health_status(self) -> str:
        """返回子任务当前健康度分类。"""
        if self.consecutive_failures > 0:
            return "degraded"
        return "healthy" if self.total_runs > 0 else "idle"

    def compute_backoff_s(self) -> float:
        """按连续失败次数计算有界指数退避秒数。"""
        anchor = max(2.0, self.base_interval_s)
        exponent = min(max(self.consecutive_failures - 1, 0), 6)
        return min(self.max_backoff_s, anchor * (2**exponent))

    def compute_next_interval_s(self, *, eco_active: bool) -> float:
        """按 T2.0 性能档位动态调节下一次常规调度间隔。"""
        if not eco_active or self.eco_interval_multiplier <= 1.0:
            return self.base_interval_s
        anchor = self.base_interval_s if self.base_interval_s > 0.0 else 2.0
        return anchor * self.eco_interval_multiplier

    def health_snapshot(self) -> dict[str, Any]:
        """导出可供 stats / 监控接口消费的诊断快照。"""
        return {
            "status": self.health_status,
            "base_interval_s": self.base_interval_s,
            "consecutive_failures": self.consecutive_failures,
            "total_runs": self.total_runs,
            "total_failures": self.total_failures,
            "last_duration_ms": round(self.last_duration_ms, 2),
            "last_ok_at": self.last_ok_at,
            "last_error_at": self.last_error_at,
            "last_error": self.last_error,
        }


class TaskWorker:
    """持久化任务队列 Worker, 支持各阶段真正并发。

    对外入口: start() → 启动调度循环; stop() → 优雅关闭。
    内部调度循环调用 scheduler/claiming/heartbeat/stale_recovery 子模块。
    """

    def __init__(self) -> None:
        self._transcribing: set[asyncio.Future[None]] = set()
        self._analyzing: set[asyncio.Future[None]] = set()
        self._rendering: set[asyncio.Future[None]] = set()
        self._publishing: set[asyncio.Future[None]] = set()
        self._session_summaries: set[asyncio.Task[bool]] = set()
        self._segment_summaries: set[asyncio.Task[bool]] = set()
        self._segment_summary_claims: dict[asyncio.Task[bool], SegmentSummaryClaim] = {}
        self._summary_claims: dict[asyncio.Task[bool], SessionSummaryClaim] = {}
        self._main_task: asyncio.Task[None] | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self._preload_task: asyncio.Task[None] | None = None
        self._running: bool = False
        self._next_summary_scan = 0.0
        self._summary_scan_cursor = 0
        self._segment_summary_scan_cursor = ""
        self._next_maintenance = time.monotonic() + 3600
        self._pressure = RecordingPressure()
        self._disk_state = "unknown"
        self._subtasks: tuple[PeriodicSubtask, ...] = self._build_periodic_subtasks()
        _logger.info("TaskWorker init worker_id={}", _WORKER_ID)

    async def start(self) -> None:
        """启动 Worker 主循环。"""
        if self._running:
            return
        if any(not task.done() for task in self._executions()):
            raise RuntimeError("Worker 上一次执行尚未物理退出，不能重新启动")
        from app.analysis.transcription.process_pool import reset_process_pool

        reset_process_pool()
        shutdown_event.clear()
        self._running = True
        from app.pipeline.publish_recovery import recover_publish_state

        await _thread_io(recover_publish_state)
        await _thread_io(recover_orphans)
        from app.pipeline.stale_recovery import recover_pending_clips

        await _thread_io(recover_pending_clips)
        from app.analysis.session_summary import recover_running_session_summary_requests

        await _thread_io(recover_running_session_summary_requests)
        from app.analysis.segment_summary import recover_segment_summaries

        await _thread_io(recover_segment_summaries)
        self._main_task = asyncio.create_task(self._loop())
        if settings.asr_preload_on_start:
            self._preload_task = asyncio.create_task(self._preload_models())
            self._preload_task.add_done_callback(_observe_execution)
        from app.core.settings_store import asr_task_max_concurrency

        _logger.info(
            "TaskWorker started T{}/A{}/R{}", asr_task_max_concurrency(), settings.max_analyzing, settings.max_rendering
        )

    async def _preload_models(self) -> None:
        """后台预加载失败后允许任务按配置重新加载所选模型。"""
        from app.analysis.transcription.isolated import preload_isolated_models

        pressure = await _thread_io(recording_pressure)
        snapshot = capture_configuration()
        cost = background_task_cost("asr", snapshot.settings)
        if pressure.disk_state != "ok" or not acquire_resources(**cost, recording=pressure.recording):
            _logger.info("预加载延后，模型将在取得转写资源后按需加载")
            return
        try:
            with use_configuration(snapshot), reserved_asr_scope():
                await _thread_io(preload_isolated_models)
        except (RuntimeError, OSError, ValueError, ImportError) as exc:
            _logger.warning("ASR 预加载失败，任务将按配置重新加载所选模型: {}", safe_exception_summary(exc, limit=500))
        finally:
            release_resources(**cost)

    def request_stop(self) -> None:
        """只广播停止意图，不在广播期间访问数据库或等待执行。"""
        shutdown_event.set()
        self._running = False
        if self._main_task is not None:
            self._main_task.cancel()

    async def stop(self) -> None:
        """在共同期限内观察真实收尾，超时保留清理执行和业务占位。"""
        self.request_stop()
        with shutdown_scope(settings.worker_shutdown_timeout_seconds):
            if self._stop_task is None or self._stop_task.done():
                self._stop_task = asyncio.create_task(self._finish_stop(), name="worker-cleanup")
                self._stop_task.add_done_callback(_observe_execution)
            task = self._stop_task
            _, pending = await asyncio.wait(
                {task}, timeout=remaining_shutdown(settings.worker_shutdown_timeout_seconds)
            )
            if pending:
                raise ExceptionGroup(
                    "Worker 关闭期间发现异常", [RuntimeError("Worker 执行尚未物理退出，保留资源占用和清理登记")]
                )
            task.result()

    async def _finish_stop(self) -> None:
        """保留真实执行句柄直至数据库、模型与媒体资源完成清理。"""
        deadline = shutdown_deadline(settings.worker_shutdown_timeout_seconds)
        errors: list[Exception] = []
        unfinished: set[asyncio.Future[None] | asyncio.Future[bool]] = set()

        if self._main_task is not None:
            self._main_task.cancel()
            try:
                await self._main_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # 关闭边界：主循环故障也必须继续释放模型和媒体资源。
                errors.append(exc)
                _logger.opt(exception=exc).error("Worker 主循环异常，继续资源清理")

        grace_period = settings.worker_shutdown_timeout_seconds
        from app.analysis.transcription.process_pool import get_process_pool

        try:
            await _thread_io(partial(get_process_pool().shutdown, grace_period))
        except (RuntimeError, OSError, asyncio.CancelledError):
            # 进程终止异常也必须撤销迟到计算的写入权，但不能声称原生进程已退出。
            from app.analysis.segment_summary import release_segment_summary
            from app.analysis.session_summary import interrupt_summary_execution
            from app.pipeline.stale_recovery import release_stopped_computations

            try:
                await asyncio.to_thread(release_stopped_computations, _WORKER_ID)
                for claim in self._summary_claims.values():
                    await asyncio.to_thread(interrupt_summary_execution, claim)
                for claim in self._segment_summary_claims.values():
                    await asyncio.to_thread(release_segment_summary, claim)
            finally:
                await asyncio.to_thread(cleanup_subprocesses)
            raise
        preload = getattr(self, "_preload_task", None)
        if preload is not None and not preload.done():
            _, pending = await asyncio.wait({preload}, timeout=max(0, deadline - time.monotonic()))
            if pending:
                unfinished.update(pending)
        for coll_name, coll in [
            ("transcribing", self._transcribing),
            ("analyzing", self._analyzing),
            ("rendering", self._rendering),
            ("publishing", self._publishing),
            ("session_summaries", self._session_summaries),
            ("segment_summaries", self._segment_summaries),
        ]:
            pending = {t for t in coll if not t.done()}
            if pending:
                _logger.info("优雅关闭: 等待 {} 个 {} 任务完成 (最多 {}s)", len(pending), coll_name, grace_period)
                try:
                    done, _ = await asyncio.wait(pending, timeout=max(0, deadline - time.monotonic()))
                    _logger.info("优雅关闭: {} 任务正常完成", len(done))
                except TimeoutError:
                    pass
                still_running = {t for t in coll if not t.done()}
                if still_running and coll_name in {"transcribing", "analyzing", "rendering"}:
                    from app.pipeline.stale_recovery import release_stopped_computations

                    await asyncio.to_thread(release_stopped_computations, _WORKER_ID)
                if still_running and coll_name == "session_summaries":
                    from app.analysis.session_summary import interrupt_summary_execution

                    for future in still_running:
                        claim = self._summary_claims.get(future)
                        if claim is not None:
                            await asyncio.to_thread(interrupt_summary_execution, claim)
                if still_running and coll_name == "segment_summaries":
                    from app.analysis.segment_summary import release_segment_summary

                    for future in still_running:
                        claim = self._segment_summary_claims.get(future)
                        if claim is not None:
                            await asyncio.to_thread(release_segment_summary, claim)
                if still_running:
                    unfinished.update(still_running)

        if unfinished:
            # 调用方已在总期限报告未完成；清理句柄继续保留，直到真实执行归还。
            await asyncio.wait(unfinished)
        await asyncio.to_thread(cleanup_subprocesses)
        if errors:
            raise ExceptionGroup("Worker 关闭期间发现异常", errors)
        _logger.info("TaskWorker stopped.")

    def _executions(self) -> tuple[asyncio.Future[None] | asyncio.Future[bool], ...]:
        tasks = (
            *self._transcribing,
            *self._analyzing,
            *self._rendering,
            *self._publishing,
            *self._session_summaries,
            *self._segment_summaries,
        )
        return (*tasks, *(task for task in (self._main_task, self._preload_task, self._stop_task) if task is not None))

    @staticmethod
    async def _maintain(operation: Callable[[], object]) -> None:
        """单个维护步骤失败时记录诊断，下一轮重试，其他阶段仍可推进。"""
        try:
            await _thread_io(operation)
        except (OSError, ValueError, RuntimeError, SQLAlchemyError) as exc:
            name = getattr(operation, "__name__", type(operation).__name__)
            _logger.warning("后台维护失败 step={} error={}", name, safe_exception_summary(exc))

    async def _subtask_reload_configuration(self) -> None:
        from app.core.configuration import reload_configuration

        await _thread_io(reload_configuration)

    async def _subtask_idle_pool_cleanup(self) -> None:
        from app.analysis.transcription.process_pool import get_process_pool

        await _thread_io(get_process_pool().cleanup_idle)

    async def _subtask_disk_maintenance(self) -> None:
        from app.core.settings_store import get_bool
        from app.pipeline.storage_lifecycle import run_disk_maintenance

        cleanup = await _thread_io(partial(get_bool, "storage_cleanup_enabled"))
        await _thread_io(partial(run_disk_maintenance, cleanup=cleanup))

    async def _subtask_publish_recovery(self) -> None:
        from app.pipeline.publish_recovery import recover_publish_state

        await _thread_io(recover_publish_state)

    async def _subtask_flash_notices(self) -> None:
        from app.notify._flash import recover_pending

        if settings.notify_enabled and settings.notify_flash_enabled:
            await _thread_io(recover_pending)

    async def _subtask_scheduled_upload(self) -> None:
        from app.publishing.scheduler import dispatch_due, next_due

        if self._publishing:
            return
        task_id = await _thread_io(next_due)
        if task_id is not None and self._running and not shutdown_event.is_set():
            future = asyncio.create_task(_thread_io(partial(dispatch_due, task_id)), name=f"scheduled-upload:{task_id}")
            future.add_done_callback(_observe_execution)
            self._publishing.add(future)

    async def _subtask_session_reanalyses(self) -> None:
        from app.analysis.reanalysis import process_pending_session_reanalyses

        await _thread_io(process_pending_session_reanalyses)

    async def _subtask_summary_compensation(self) -> None:
        from app.analysis.segment_summary import compensate_segment_summaries
        from app.analysis.session_summary import compensate_session_summaries

        _, self._summary_scan_cursor = await _thread_io(
            partial(compensate_session_summaries, after_id=self._summary_scan_cursor)
        )
        self._segment_summary_scan_cursor = await _thread_io(
            partial(
                compensate_segment_summaries,
                after_key=self._segment_summary_scan_cursor,
            )
        )

    def _build_periodic_subtasks(self) -> tuple[PeriodicSubtask, ...]:
        """构建独立注册的周期子任务表，任一子任务异常不影响同轮其他阶段推进与分发。"""

        def _sync(fn: Callable[[], object]) -> Callable[[], Awaitable[None]]:
            async def _wrapped() -> None:
                await _thread_io(fn)

            return _wrapped

        return (
            PeriodicSubtask("reload_configuration", self._subtask_reload_configuration),
            PeriodicSubtask(
                "idle_pool_cleanup",
                self._subtask_idle_pool_cleanup,
                eco_interval_multiplier=2.0,
            ),
            PeriodicSubtask(
                "disk_maintenance",
                self._subtask_disk_maintenance,
                base_interval_s=3600.0,
                eco_interval_multiplier=1.5,
                max_backoff_s=900.0,
                next_run_at=self._next_maintenance,
            ),
            PeriodicSubtask("publish_recovery", self._subtask_publish_recovery),
            PeriodicSubtask("scheduled_upload", self._subtask_scheduled_upload, base_interval_s=15.0),
            PeriodicSubtask("flash_notices", self._subtask_flash_notices, base_interval_s=10.0),
            PeriodicSubtask(
                "session_reanalyses",
                self._subtask_session_reanalyses,
                eco_interval_multiplier=2.0,
            ),
            PeriodicSubtask("retry_expired", _sync(retry_expired)),
            PeriodicSubtask("recover_stale", _sync(recover_stale)),
            PeriodicSubtask("advance_recorded", _sync(advance_recorded)),
            PeriodicSubtask("advance_transcribed", _sync(advance_transcribed)),
            PeriodicSubtask("advance_candidate", _sync(advance_candidate)),
            PeriodicSubtask("advance_awaiting_review", _sync(advance_awaiting_review)),
            PeriodicSubtask("advance_approved", _sync(advance_approved)),
            PeriodicSubtask("advance_rendered", _sync(advance_rendered)),
            PeriodicSubtask(
                "summary_compensation",
                self._subtask_summary_compensation,
                base_interval_s=60.0,
                eco_interval_multiplier=2.0,
                max_backoff_s=300.0,
                next_run_at=self._next_summary_scan,
            ),
            PeriodicSubtask("dispatch_segment_summaries", self._dispatch_segment_summaries),
            PeriodicSubtask("dispatch_session_summaries", self._dispatch_session_summaries),
        )

    async def _run_periodic_subtasks(self, *, eco_active: bool) -> None:
        """按到期时间与独立故障域依次运行周期子任务表。"""
        for subtask in self._subtasks:
            if not self._running or shutdown_event.is_set():
                break
            if subtask.name == "disk_maintenance" and self._next_maintenance < subtask.next_run_at:
                subtask.next_run_at = self._next_maintenance
            elif subtask.name == "summary_compensation" and self._next_summary_scan < subtask.next_run_at:
                subtask.next_run_at = self._next_summary_scan

            now_mono = time.monotonic()
            if now_mono < subtask.next_run_at:
                continue

            started = now_mono
            subtask.total_runs += 1
            try:
                await subtask.runner()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — 单子任务故障域隔离，指数退避后继续后续阶段
                finished_mono = time.monotonic()
                subtask.last_duration_ms = (finished_mono - started) * 1000.0
                subtask.consecutive_failures += 1
                subtask.total_failures += 1
                subtask.last_error_at = time.time()
                subtask.last_error = safe_exception_summary(exc)
                backoff_s = subtask.compute_backoff_s()
                subtask.next_run_at = finished_mono + backoff_s
                _logger.warning(
                    "后台周期子任务失败 subtask={} failures={} backoff_s={:.1f} error={}",
                    subtask.name,
                    subtask.consecutive_failures,
                    backoff_s,
                    subtask.last_error,
                )
            else:
                finished_mono = time.monotonic()
                subtask.last_duration_ms = (finished_mono - started) * 1000.0
                subtask.consecutive_failures = 0
                subtask.last_error = None
                subtask.last_ok_at = time.time()
                interval_s = subtask.compute_next_interval_s(eco_active=eco_active)
                subtask.next_run_at = finished_mono + interval_s

            if subtask.name == "disk_maintenance":
                self._next_maintenance = subtask.next_run_at
            elif subtask.name == "summary_compensation":
                self._next_summary_scan = subtask.next_run_at

    def _compute_tick_sleep_s(self, profile: str) -> float:
        """结合 T2.0 性能档位与在途负载计算主调度循环休眠步长。"""
        has_active_work = bool(
            self._transcribing
            or self._analyzing
            or self._rendering
            or self._publishing
            or self._session_summaries
            or self._segment_summaries
        )
        if profile == "eco":
            return 2.0 if has_active_work else 3.0
        if profile == "turbo" and has_active_work:
            return 1.5
        return 2.0

    async def _loop(self) -> None:
        """主调度循环 — 独立周期子任务表执行 + 磁盘保护与多阶段任务分发。"""
        from app.core import resource_governor

        while self._running and not shutdown_event.is_set():
            profile = "balanced"
            try:
                budget = resource_governor.resolve_budget(recording_active=self._pressure.recording)
                resource_governor.sync_native_threads(budget)
                profile = budget.effective_profile
                await self._run_periodic_subtasks(eco_active=(profile == "eco"))

                # V0.1.13: Disk protection
                from app.pipeline.storage_lifecycle import is_safe_for_new_tasks

                previous_invalid = self._pressure.invalid_location_session_id
                self._pressure = await _thread_io(recording_pressure)
                invalid = self._pressure.invalid_location_session_id
                if invalid is not None and invalid != previous_invalid:
                    _logger.warning("活动场次存储位置记录无效 session={}，等待位置恢复后继续处理分段", invalid)
                state = self._pressure.disk_state
                if state == "ok" and not await _thread_io(is_safe_for_new_tasks):
                    state = "clips_low"
                if state != self._disk_state:
                    _logger.info("后台任务磁盘状态从 {} 变为 {}", self._disk_state, state)
                    self._disk_state = state
                if state == "ok":
                    from app.core.settings_store import asr_task_max_concurrency

                    media_stages = (
                        (TaskStatus.QUEUED_FOR_TRANS, self._transcribing, await _thread_io(asr_task_max_concurrency)),
                        (TaskStatus.QUEUED_FOR_ANALYSIS, self._analyzing, settings.max_analyzing),
                        (TaskStatus.QUEUED_FOR_RENDER, self._rendering, settings.max_rendering),
                    )
                    # 活动场次的其他阶段也可先领 CPU，避免历史转写排在刚登记的直播分析前面。
                    if self._pressure.sessions:
                        for stage, running, limit in media_stages:
                            await self._dispatch(stage, running, limit, recording_only=True)
                    for stage, running, limit in media_stages:
                        await self._dispatch(stage, running, limit)
                await self._dispatch(TaskStatus.QUEUED_FOR_PUBLISH, self._publishing, settings.max_publishing)
                self._transcribing = {t for t in self._transcribing if not t.done()}
                self._analyzing = {t for t in self._analyzing if not t.done()}
                self._rendering = {t for t in self._rendering if not t.done()}
                self._publishing = {t for t in self._publishing if not t.done()}
            except asyncio.CancelledError:
                break
            except Exception as exc:
                _logger.opt(exception=exc).warning("tick error: {}", safe_exception_summary(exc))
            await asyncio.sleep(self._compute_tick_sleep_s(profile))

    async def _dispatch_segment_summaries(self) -> None:
        """按场次领取单步连续摘要，模型等待不占用调度循环或ASR槽位。"""
        from app.analysis.segment_summary import (
            claim_pending_segment_summary,
            execute_segment_summary_claim,
            release_segment_summary,
        )
        from app.core.cancellation import OperationCancelledError

        for future in list(self._segment_summaries):
            if not future.done():
                continue
            error = future.exception() if not future.cancelled() else OperationCancelledError("摘要执行被取消")
            if error is not None:
                claim = self._segment_summary_claims[future]
                _logger.error(
                    "segment_summary_execution_failed session={} segment={} error={} operation={} stage=execution",
                    claim.step.session_id,
                    claim.step.segment_id,
                    safe_exception_summary(error),
                    claim.step.operation_id,
                )
                await _thread_io(
                    partial(release_segment_summary, claim, failed=not isinstance(error, OperationCancelledError))
                )
            self._segment_summaries.remove(future)
            self._segment_summary_claims.pop(future)
        if self._segment_summaries:
            return

        def return_unstarted(claim: SegmentSummaryClaim | None) -> None:
            if claim is not None:
                release_segment_summary(claim)

        claim = await _thread_io(claim_pending_segment_summary, return_unstarted)
        if claim is None:
            return
        future = asyncio.create_task(
            _thread_io(partial(execute_segment_summary_claim, claim)),
            name=f"segment-summary:{claim.step.session_id}:{claim.step.segment_id}",
        )
        self._segment_summaries.add(future)
        self._segment_summary_claims[future] = claim

    async def _dispatch_session_summaries(self) -> None:
        """串行领取整场总结，避免与分段分析争用 LLM 和数据库写入。"""
        from app.analysis.session_summary import recover_failed_summary_execution

        for future in list(self._session_summaries):
            if not future.done():
                continue
            if future.cancelled():
                error = "整场总结执行被取消"
            else:
                exc = future.exception()
                error = safe_exception_summary(exc) if exc else None
            if error:
                claim = self._summary_claims[future]
                _logger.error(
                    "session_summary_execution_failed session={} request={} error={}",
                    claim.session_id,
                    claim.request_id,
                    error,
                )
                # 数据库仍不可写时让 tick 重试恢复记录，不丢弃 claim 或重复执行 LLM。
                await asyncio.to_thread(recover_failed_summary_execution, claim, error)
            self._session_summaries.remove(future)
            self._summary_claims.pop(future, None)
        if self._session_summaries:
            return
        from app.analysis.session_summary import (
            claim_pending_session_summary,
            execute_session_summary_claim,
        )

        def return_unstarted(claim: SessionSummaryClaim | None) -> None:
            if claim is not None:
                from app.analysis.session_summary import interrupt_summary_execution

                interrupt_summary_execution(claim)

        claim = await _thread_io(claim_pending_session_summary, return_unstarted)
        if claim is None:
            return
        task = asyncio.create_task(
            _thread_io(partial(execute_session_summary_claim, claim)),
            name=f"summary:{claim.session_id}:{claim.request_id}",
        )
        self._session_summaries.add(task)
        self._summary_claims[task] = claim

    async def _dispatch(
        self,
        queued_stage: str,
        running: set[asyncio.Future[None]],
        max_concurrent: int,
        *,
        recording_only: bool = False,
    ) -> None:
        stages = {
            TaskStatus.QUEUED_FOR_TRANS: "asr",
            TaskStatus.QUEUED_FOR_ANALYSIS: "analysis",
            TaskStatus.QUEUED_FOR_RENDER: "render",
            TaskStatus.QUEUED_FOR_PUBLISH: "publish",
        }
        resource_key = stages[queued_stage]
        claim = partial(pop_and_claim, queued_stage)
        if self._pressure.sessions:
            claim = partial(
                pop_and_claim, queued_stage, recording_sessions=self._pressure.sessions, recording_only=recording_only
            )
        while self._running and not shutdown_event.is_set() and len(running) < max_concurrent:
            snapshot = capture_configuration()
            cost = background_task_cost(resource_key, snapshot.settings)
            if not acquire_resources(**cost, recording=self._pressure.recording):
                break
            try:
                task = await _thread_io(
                    claim,
                    partial(release_unstarted_claim, queued_stage=queued_stage),
                )
            except BaseException:
                release_resources(**cost)
                raise
            if task is None:
                release_resources(**cost)
                break

            with _task_resources_lock:
                _task_resources[(task.id, task.lease_token)] = cost

            act_stage = active_stage(queued_stage)
            lease = task.lease_token
            try:
                t = start_thread(partial(execute_task, task.id, act_stage, lease, snapshot=snapshot, claim=task))
            except BaseException:
                release_task_resources(task.id, lease)
                await _thread_io(partial(release_unstarted_claim, task, queued_stage))
                raise
            t.add_done_callback(
                partial(_observe_execution, name=f"task:{task.id}:segment:{task.segment_id}:{act_stage}")
            )
            running.add(t)

    @property
    def stats(self) -> dict[str, Any]:
        """当前 Worker 和任务队列统计。"""
        from app.core import resource_governor
        from app.core.settings_store import asr_task_max_concurrency

        budget = resource_governor.resolve_budget(recording_active=self._pressure.recording)
        counts = task_counts()
        counts["worker"] = {
            "worker_id": _WORKER_ID,
            "performance_profile": budget.effective_profile,
            "transcribing": len(self._transcribing),
            "transcribing_limit": asr_task_max_concurrency(),
            "analyzing": len(self._analyzing),
            "rendering": len(self._rendering),
            "publishing": len(self._publishing),
            "recording_sessions": list(self._pressure.sessions),
            "recording_cpu_reserved": self._pressure.recording,
            "disk_state": self._disk_state,
            "invalid_location_session_id": self._pressure.invalid_location_session_id,
            "available_resources": available_resources(recording=self._pressure.recording),
            "subtasks": {subtask.name: subtask.health_snapshot() for subtask in self._subtasks},
        }
        return counts


# 全局单例
_app: TaskWorker | None = None


def get_worker() -> TaskWorker:
    """获取全局 TaskWorker 单例。

    :returns: TaskWorker 实例。
    """
    global _app
    if _app is None:
        _app = TaskWorker()
    return _app
