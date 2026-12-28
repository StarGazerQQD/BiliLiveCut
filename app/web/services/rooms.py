"""Rooms."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Literal
from uuid import uuid4

from loguru import logger
from sqlmodel import Session, select

from app.core import settings_store
from app.core.config import settings
from app.core.execution import run_sync
from app.core.media_usage import media_operation
from app.core.osutil import open_path
from app.core.paths import clips_dir, ready_to_upload_dir
from app.core.sanitize import safe_exception_summary
from app.db.entities import (
    AppSetting,
    HighlightCandidate,
    HighlightEvent,
    LiveRoom,
    RawSegment,
    RecordingSchedule,
    RecordingSession,
    ReviewStatus,
    SegmentTask,
    SessionStatus,
    TaskStatus,
    utcnow,
)
from app.db.session import get_session
from app.plugins.live_source import LiveStatus, SourceRoom, SourceUnavailable
from app.recording import intents
from app.recording.danmaku_journal import drain_journal, journal_closed
from app.recording.metadata import refresh_room_metadata
from app.recording.recorder import Recorder
from app.sources.registry import source_registry
from app.sources.rooms import REMOVED_ROOM_PREFIX, room_is_removed, room_source
from app.web.services.notifications import push_notification


async def _on_session_end(session_id: int) -> None:
    """登记后续分析并报告录制结果；桌面环境可请求打开成品目录。

    :param session_id: 结束的会话 id。
    """
    reanalysis_requested, summary_requested = await run_sync(partial(queue_recording_end, session_id))
    with get_session() as db:
        session = db.get(RecordingSession, session_id)
        session_status = session.status if session is not None else None
    clips_path = str(clips_dir())
    data = {
        "clips_dir": clips_path,
        "ready_dir": str(ready_to_upload_dir()),
        "session_id": session_id,
        "session_status": session_status,
        "final_reanalysis": reanalysis_requested,
        "timeline_summary": summary_requested,
        "directory_open_requested": False,
    }
    if session_status == SessionStatus.ERROR:
        push_notification(
            f"会话 #{session_id} 录制异常结束，请查看录制状态与错误日志。"
            "已有媒体的分析和成品状态请查看任务队列与成品列表。",
            kind="error",
            data=data,
        )
        logger.info("会话 {} 录制异常结束，后续处理已登记", session_id)
        return
    if settings_store.upload_active():
        push_notification(
            f"会话 #{session_id} 录制已结束，上传模块已开启。分析、成品和上传状态请查看任务队列与成品列表。",
            kind="info",
            data=data,
        )
        return
    # 录制收尾不代表尾段分析或渲染已经完成，不宣称目录中已有成品。
    data["directory_open_requested"] = await asyncio.to_thread(open_path, clips_path)
    push_notification(
        f"会话 #{session_id} 录制已结束，上传模块未开启。"
        f"分析和成品状态请查看任务队列与成品列表。切片目录: {clips_path}",
        kind="info",
        data=data,
    )
    if data["directory_open_requested"]:
        logger.info("会话 {} 录制结束，已请求打开切片目录: {}", session_id, clips_path)
    else:
        logger.info("会话 {} 录制结束，切片目录: {}", session_id, clips_path)


@dataclass(slots=True)
class RecordingRuntime:
    """Web 可查询的单房间录制运行状态。"""

    state: str = "idle"
    session_id: int | None = None
    updated_at: float = 0.0
    message: str | None = None
    pipeline_enabled: bool | None = None

    def as_dict(self, *, running: bool) -> dict[str, Any]:
        """返回可序列化状态。"""
        return {
            "state": self.state,
            "session_id": self.session_id,
            "updated_at": self.updated_at,
            "message": self.message,
            "running": running,
            "pipeline_enabled": self.pipeline_enabled,
        }


@dataclass(slots=True)
class RecordingRecovery:
    """一次已结束录制的冷却身份，后续复核不能替代新的人工操作。"""

    source: SourceRoom
    session_id: int | None
    reason: str
    ready_at: float
    generation: str | None = None
    resume_requested: bool = False

    def remaining(self) -> float:
        """使用单调时钟返回冷却剩余秒数。"""
        return max(0.0, self.ready_at - time.monotonic())


def _begin_room_write(db: Session) -> None:
    """读取房间配置前取得写锁，避免其他事务刚保存的词典或录制状态被覆盖。"""
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")


class RecorderManager:
    """管理多个直播间的并发录制任务(asyncio)。

    每个直播间对应一个 :class:`~app.recording.recorder.Recorder` 与一个 asyncio 任务。
    必须在事件循环内使用(由 FastAPI/uvicorn 提供)。
    """

    def __init__(self) -> None:
        self._recorders: dict[int, Recorder] = {}
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._runtime: dict[int, RecordingRuntime] = {}
        self._controls: dict[int, asyncio.Lock] = {}
        self._recoveries: dict[int, RecordingRecovery] = {}

    def _set_state(
        self,
        db_id: int,
        state: str,
        session_id: int | None = None,
        message: str | None = None,
        pipeline_enabled: bool | None = None,
    ) -> None:
        """更新内存中的运行状态快照。"""
        current = self._runtime.setdefault(db_id, RecordingRuntime())
        current.state = state
        if session_id is not None:
            current.session_id = session_id
        current.updated_at = time.time()
        current.message = message
        if pipeline_enabled is not None:
            current.pipeline_enabled = pipeline_enabled

    def status(self, db_id: int) -> dict[str, Any]:
        """返回指定房间的录制运行状态。"""
        runtime = self._runtime.get(db_id, RecordingRuntime(updated_at=time.time()))
        return runtime.as_dict(running=self.is_running(db_id))

    def is_paused(self, db_id: int) -> bool:
        """返回房间是否被人工暂停自动录制。"""
        from app.analysis.room_config import load_room_config

        with get_session() as db:
            room = db.get(LiveRoom, db_id)
            return bool(load_room_config(room).get("recording_paused", False))

    def recovery(self, db_id: int) -> RecordingRecovery | None:
        """返回当前冷却代次，调用方在异步复核后必须比较同一对象。"""
        return self._recoveries.get(db_id)

    def defer_recovery(self, db_id: int, recovery: RecordingRecovery) -> None:
        """状态未知或查询失败时限速复核，不延续已被人工操作撤销的代次。"""
        if self._recoveries.get(db_id) is recovery:
            self._persist_recovery(db_id, recovery, "cooldown", recovery.reason, settings.live_poll_interval_s)
            recovery.ready_at = time.monotonic() + settings.live_poll_interval_s

    def clear_recovery(self, db_id: int, recovery: RecordingRecovery) -> None:
        """只清除已经核实离线或失效的同一恢复代次。"""
        if self._recoveries.get(db_id) is recovery:
            self._persist_recovery(db_id, recovery, "stopped", "直播已结束或来源已变更")
            self._recoveries.pop(db_id)

    def block_recovery(self, db_id: int, recovery: RecordingRecovery, reason: str) -> None:
        """永久复核错误要求显式恢复，不改写已结束会话的原故障。"""
        if self._recoveries.get(db_id) is recovery:
            self._persist_recovery(db_id, recovery, "blocked", reason)
            self._recoveries.pop(db_id)
            self._set_recording_flags(db_id, suppress_auto_restart=True)
            self._set_state(db_id, SessionStatus.ERROR, recovery.session_id, reason)

    def _persist_recovery(
        self,
        db_id: int,
        recovery: RecordingRecovery,
        state: Literal["cooldown", "stopped", "blocked"],
        reason: str,
        delay: float = 0,
    ) -> None:
        with get_session() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            intent = intents.load_intent(db, db_id)
            if intent is not None and intent.generation == recovery.generation and intent.state == "cooldown":
                intent.state = state
                intent.reason = reason
                intent.ready_at = datetime.now(UTC) + timedelta(seconds=delay)
                intents.save(db, intent)

    def recovery_requested(self, db_id: int) -> bool:
        """仅正式中断恢复可继续原已接受的手动或预约运行请求。"""
        recovery = self._recoveries.get(db_id)
        return recovery is not None and recovery.resume_requested

    def _set_recording_flags(
        self,
        db_id: int,
        *,
        paused: bool | None = None,
        suppress_auto_restart: bool | None = None,
        wait_for_next_live: bool | None = None,
        stop_reason: str | None = None,
    ) -> None:
        """原子更新录制控制标记，避免停止、暂停和断流恢复互相混淆。"""
        from app.analysis.room_config import merge_room_config

        with get_session() as db:
            _begin_room_write(db)
            room = db.get(LiveRoom, db_id)
            if room is None:
                return
            updates: dict[str, object] = {}
            if paused is not None:
                updates["recording_paused"] = paused
            if suppress_auto_restart is not None:
                updates["recording_auto_restart_suppressed"] = suppress_auto_restart
            if wait_for_next_live is not None:
                updates["recording_wait_for_next_live"] = wait_for_next_live
            room.room_config_json = json.dumps(
                merge_room_config(room, updates),
                ensure_ascii=False,
            )
            db.add(room)
            if stop_reason is not None:
                intents.stop_intent(db, db_id, stop_reason)

    def is_running(self, db_id: int) -> bool:
        """指定直播间是否正在录制。

        :param db_id: ``live_rooms`` 主键。
        :returns: 正在录制返回 ``True``。
        """
        task = self._tasks.get(db_id)
        return task is not None and not task.done()

    def release_retry_hold(self, db_id: int) -> None:
        """确认房间已经真实离线，允许下一次开播再次自动录制。"""
        self._set_recording_flags(db_id, wait_for_next_live=False)

    async def arm_auto_recording(self, db_id: int) -> None:
        """显式开启自动录制和分析并解除人工暂停，等待监控检测开播。"""
        from app.analysis.room_config import merge_room_config

        def arm(running: bool) -> None:
            with get_session() as db:
                _begin_room_write(db)
                room = db.get(LiveRoom, db_id)
                if room is None or room_is_removed(db, db_id):
                    raise ValueError("房间不存在")
                identity = room_source(room, db)
                if not source_registry.available(identity.platform):
                    raise SourceUnavailable("来源不可用，请安装并启用对应直播源插件")
                if settings.require_authorization and not room.authorized:
                    raise ValueError("该直播间尚未确认授权")
                if running:
                    raise ValueError("正在录制，请先完成当前场次再修改自动化模式")
                room.auto_record = True
                room.auto_analyze = True
                room.room_config_json = json.dumps(
                    merge_room_config(
                        room,
                        {
                            "recording_paused": False,
                            "recording_auto_restart_suppressed": False,
                            "recording_wait_for_next_live": False,
                        },
                    ),
                    ensure_ascii=False,
                )
                db.add(room)
                intents.stop_intent(db, db_id, "用户重新开启自动录制，等待新的开播")

        async with self._controls.setdefault(db_id, asyncio.Lock()):
            await run_sync(partial(arm, self.is_running(db_id)))
            self._set_state(db_id, "waiting_live")
            self._recoveries.pop(db_id, None)

    def running_ids(self) -> list[int]:
        """返回当前正在录制的直播间 db_id 列表。"""
        return [rid for rid in self._tasks if self.is_running(rid)]

    async def remove_room(self, db_id: int) -> None:
        """移除闲置直播间及预约，保留身份、历史会话和媒体。"""
        async with self._controls.setdefault(db_id, asyncio.Lock()):
            with get_session() as db:
                if db.get_bind().dialect.name == "sqlite":
                    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                room = db.get(LiveRoom, db_id)
                if room is None or room_is_removed(db, db_id):
                    raise RoomNotFoundError(f"房间不存在: db_id={db_id}")
                if room.platform == "local":
                    raise ValueError("本地录播来源请在录播分析中管理")
                if self.is_running(db_id) or room.enabled:
                    raise RoomUpdateConflictError("直播间正在录制或收尾，请先停止录制再删除。")
                room.auto_record = False
                room.schedule_enabled = False
                db.add(room)
                intents.stop_intent(db, db_id, "直播间已移除")
                for schedule in db.exec(select(RecordingSchedule).where(RecordingSchedule.room_id == db_id)).all():
                    db.delete(schedule)
                db.add(AppSetting(key=f"{REMOVED_ROOM_PREFIX}{db_id}", value=str(db_id)))
            self._runtime.pop(db_id, None)
            self._recoveries.pop(db_id, None)

    def _automatic_allowed(self, room: LiveRoom, db_id: int, schedule_id: int | None) -> bool:
        from app.analysis.room_config import load_room_config

        config = load_room_config(room)
        if config.get("recording_paused") or config.get("recording_auto_restart_suppressed"):
            return False
        # 仅启用预约的房间也需要查询下播状态，才能解除等待下次开播的限制。
        if schedule_id is not None:
            return True
        return (room.auto_record or self.recovery_requested(db_id)) and not config.get("recording_wait_for_next_live")

    async def start(
        self,
        db_id: int,
        pipeline: bool | None = None,
        produce: bool = False,
        *,
        automatic: bool = False,
        recovery: RecordingRecovery | None = None,
        still_current: Callable[[], bool] | None = None,
        schedule_id: int | None = None,
    ) -> bool:
        """同房间启动、停录串行执行，等待期间也不能重复创建录制器。"""
        async with self._controls.setdefault(db_id, asyncio.Lock()):
            # 预约有独立的启用开关，仍需遵守人工暂停、重连冷却和错误保护。
            automatic = automatic or schedule_id is not None
            if automatic:
                if self._recoveries.get(db_id) is not recovery or (recovery is not None and recovery.remaining() > 0):
                    return False
                with get_session() as db:
                    room = db.get(LiveRoom, db_id)
                    if (
                        room is None
                        or room_is_removed(db, db_id)
                        or not self._automatic_allowed(room, db_id, schedule_id)
                    ):
                        return False
            return await self._start_locked(
                db_id,
                pipeline,
                produce,
                automatic=automatic,
                recovery=recovery,
                still_current=still_current,
                schedule_id=schedule_id,
            )

    async def _start_locked(
        self,
        db_id: int,
        pipeline: bool | None,
        produce: bool,
        *,
        automatic: bool = False,
        recovery: RecordingRecovery | None = None,
        still_current: Callable[[], bool] | None = None,
        schedule_id: int | None = None,
    ) -> bool:
        """启动某直播间的录制(幂等:已在录制则忽略)。

        :param db_id: ``live_rooms`` 主键。
        :param pipeline: 是否启用实时转写+高光分析；``None`` 使用全局默认开关。
        :param produce: 是否在产生候选后自动切片+文案。
        :raises ValueError: 房间不存在或未授权时。
        :raises SourceUnavailable: 对应来源未注册或正在停用时。
        """
        from app.pipeline.lifecycle import shutdown_event

        if shutdown_event.is_set():
            raise RuntimeError("服务正在关闭，不能启动录制")
        pipeline_enabled = settings_store.recording_pipeline_enabled() if pipeline is None else pipeline
        if self.is_running(db_id):
            logger.info("房间 {} 已在录制,忽略重复启动。", db_id)
            return False

        with get_session() as db:
            room = db.get(LiveRoom, db_id)
            if room is None or room_is_removed(db, db_id):
                raise ValueError(f"房间不存在: db_id={db_id}")
            if room.platform == "local":
                raise ValueError("本地录播来源不能启动直播录制")
            if settings.require_authorization and not room.authorized:
                raise ValueError("该直播间未确认授权,拒绝录制。")
            identity = room_source(room, db)
            if recovery is not None and recovery.source != identity:
                return False
            if not source_registry.available(identity.platform):
                raise SourceUnavailable("来源不可用，请安装并启用对应直播源插件")

        status = await refresh_room_metadata(db_id, check_live=schedule_id is not None)

        if shutdown_event.is_set():
            raise RuntimeError("服务正在关闭，不能启动录制")

        if automatic and (
            self._recoveries.get(db_id) is not recovery
            or (recovery is not None and recovery.remaining() > 0)
            or (still_current is not None and not still_current())
        ):
            return False
        with get_session() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            room = db.get(LiveRoom, db_id)
            if room is None or room_is_removed(db, db_id):
                raise ValueError(f"房间不存在: db_id={db_id}")
            if automatic:
                if not self._automatic_allowed(room, db_id, schedule_id):
                    return False
                pipeline_enabled = room.auto_analyze
                produce = room.auto_render
            if settings.require_authorization and not room.authorized:
                raise ValueError("该直播间未确认授权,拒绝录制。")
            if room_source(room, db) != identity:
                if schedule_id is not None:
                    return False
                raise ValueError("启动期间来源身份已发生变化，请重新启动")
            if not source_registry.available(identity.platform):
                raise SourceUnavailable("来源已停用，请重新启用对应直播源插件")
            from app.analysis.room_config import load_room_config, merge_room_config

            if schedule_id is not None:
                from app.recording.schedules import schedule_expired

                scheduled = db.get(RecordingSchedule, schedule_id)
                checked_at = datetime.now(UTC)
                if (
                    scheduled is None
                    or scheduled.room_id != db_id
                    or not scheduled.enabled
                    or scheduled.triggered
                    or not room.schedule_enabled
                    or scheduled.scheduled_at.replace(tzinfo=UTC) > checked_at
                    or schedule_expired(scheduled, checked_at)
                ):
                    return False
                if load_room_config(room).get("recording_wait_for_next_live"):
                    if status == LiveStatus.OFFLINE:
                        room.room_config_json = json.dumps(
                            merge_room_config(room, {"recording_wait_for_next_live": False}), ensure_ascii=False
                        )
                        db.add(room)
                    return False
                if status != LiveStatus.LIVE:
                    return False
            previous = intents.load_intent(db, db_id) if recovery is not None else None
            if recovery is not None and recovery.generation is not None:
                if previous is None or previous.generation != recovery.generation or previous.state != "cooldown":
                    return False
            room.enabled = True
            # Pipeline 回调及后续调度器都会读取房间级 auto_analyze。
            # 与 CLI 保持一致：有效开关为真时同步开启，否则回调即使已安装也会跳过任务登记。
            if pipeline_enabled:
                room.auto_analyze = True
            if produce:
                room.auto_render = True
            room.room_config_json = json.dumps(
                merge_room_config(
                    room,
                    {
                        "recording_paused": False,
                        "recording_auto_restart_suppressed": False,
                        "recording_wait_for_next_live": False,
                    },
                ),
                ensure_ascii=False,
            )
            db.add(room)
            intent = intents.accept(
                db,
                db_id,
                identity,
                pipeline=pipeline_enabled,
                produce=produce,
                origin=previous.origin
                if previous is not None
                else "schedule"
                if schedule_id is not None
                else "auto"
                if automatic
                else "manual",
                schedule_id=previous.schedule_id if previous is not None else schedule_id,
                previous_generation=recovery.generation if recovery is not None else None,
            )
            if schedule_id is not None:
                from app.recording.schedules import complete_schedule_occurrence

                complete_schedule_occurrence(schedule_id, db=db)
        self._recoveries.pop(db_id, None)
        self._set_state(db_id, SessionStatus.STARTING, pipeline_enabled=pipeline_enabled)

        on_segment = None
        if pipeline_enabled:
            from app.pipeline.orchestrator import make_pipeline_callback

            on_segment = make_pipeline_callback(produce=produce, room_id=db_id)

        recorder = Recorder(
            source_room=identity,
            db_room_id=db_id,
            on_segment=on_segment,
            on_end=_on_session_end,
            final_analysis=pipeline_enabled,
            on_state=lambda state, session_id: self._set_state(db_id, state, session_id),
            metadata_prepared=True,
            intent_generation=intent.generation,
        )
        self._recorders[db_id] = recorder
        self._tasks[db_id] = asyncio.create_task(self._run_recorder(db_id, recorder))
        # 录制/分析开始 -> 立即暂停网感定时采集。
        from app.trends.scheduler import trend_scheduler

        trend_scheduler.pause_for_recording()
        logger.info("已启动录制任务 db_id={} pipeline={} produce={}", db_id, pipeline_enabled, produce)
        return True

    async def _run_recorder(self, db_id: int, recorder: Recorder) -> None:
        """运行 Recorder 并保证未捕获异常被记录为可见状态。"""
        try:
            await recorder.run()
        except asyncio.CancelledError:
            recorder.fail("录制任务被强制取消")
            self._set_state(db_id, "force_stopped", recorder.session_id, "录制任务被强制取消")
            raise
        except Exception as exc:  # noqa: BLE001
            message = getattr(recorder, "recording_error", None) or f"录制失败：{safe_exception_summary(exc)}"
            recorder.fail(message)
            self._set_state(db_id, SessionStatus.ERROR, recorder.session_id, message)
            logger.opt(exception=exc).error("录制任务异常 db_id={} error={}", db_id, safe_exception_summary(exc))
        finally:
            self._finish_recorder(db_id, recorder)

    def _finish_recorder(self, db_id: int, recorder: Recorder) -> None:
        """旧执行只能更新自己的终态与冷却，不覆盖后续实例。"""
        if self._recorders.get(db_id) is not recorder:
            return
        if bool(getattr(recorder, "recording_action_required", False)):
            self._set_recording_flags(db_id, suppress_auto_restart=True)
            self._set_state(db_id, SessionStatus.ERROR, recorder.session_id, recorder.recording_error)
        elif bool(getattr(recorder, "source_action_required", False)):
            self._set_recording_flags(db_id, suppress_auto_restart=True)
            self._set_state(
                db_id,
                SessionStatus.ERROR,
                recorder.session_id,
                "直播源需要处理，请检查平台设置后手动启动或重新开启自动录制",
            )
        elif bool(getattr(recorder, "retry_budget_exhausted", False)) and not recorder.stop_requested:
            reason = recorder.recording_error or "连续取流失败，等待冷却后复核"
            self._recoveries[db_id] = RecordingRecovery(
                source=recorder.source_room,
                session_id=recorder.session_id,
                reason=reason,
                ready_at=time.monotonic() + max(settings.reconnect_max_backoff_s, settings.live_poll_interval_s),
                generation=recorder.intent_generation,
            )
            self._set_state(db_id, SessionStatus.ERROR, recorder.session_id, reason)
        self._cleanup_finished_recorder(db_id, recorder)

    def _cleanup_finished_recorder(self, db_id: int, recorder: Recorder) -> None:
        """清理自然结束或异常退出的录制任务及房间运行标记。"""
        if self._recorders.get(db_id) is not recorder:
            return
        self._recorders.pop(db_id, None)
        if self._tasks.get(db_id) is asyncio.current_task():
            self._tasks.pop(db_id, None)

        with get_session() as db:
            room = db.get(LiveRoom, db_id)
            if room is not None:
                room.enabled = False
                db.add(room)

        if not self.running_ids():
            from app.trends.scheduler import trend_scheduler

            trend_scheduler.resume_after_recording()
        logger.info("录制任务已收尾并清理 db_id={} session={}", db_id, recorder.session_id)

    async def stop(
        self,
        db_id: int,
        *,
        mode: str = "graceful",
        pause_auto_restart: bool = False,
        mark_paused: bool = False,
        cancel_pending: bool = False,
        preserve_intent: bool = False,
    ) -> dict[str, Any]:
        """停录与开录使用同一把锁，收尾完成后才允许再次启动。"""
        async with self._controls.setdefault(db_id, asyncio.Lock()):
            return await self._stop_locked(
                db_id,
                mode=mode,
                pause_auto_restart=pause_auto_restart,
                mark_paused=mark_paused,
                cancel_pending=cancel_pending,
                preserve_intent=preserve_intent,
            )

    def recording_token(self, db_id: int) -> object | None:
        """返回当前任务的进程内身份，供下播确认避免停止后续新场次。"""
        return self._tasks.get(db_id)

    async def stop_if_current(self, db_id: int, token: object, *, wait_for_next_live: bool = False) -> bool:
        """在同一控制锁内核对实例后停止，关闭先比较再等待锁的竞态窗口。"""
        async with self._controls.setdefault(db_id, asyncio.Lock()):
            if self._tasks.get(db_id) is not token:
                return False
            await self._stop_locked(db_id)
            if wait_for_next_live:
                self._set_recording_flags(db_id, wait_for_next_live=True)
            return True

    @staticmethod
    async def _wait_recorder(task: asyncio.Task[None], timeout: float | None) -> None:
        """只吸收录制任务自身的取消，停止调用方被取消时立即向上传播。"""
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if not task.cancelled() or (caller is not None and caller.cancelling()):
                raise

    async def _stop_locked(
        self,
        db_id: int,
        *,
        mode: str = "graceful",
        pause_auto_restart: bool = False,
        mark_paused: bool = False,
        cancel_pending: bool = False,
        preserve_intent: bool = False,
    ) -> dict[str, Any]:
        """停止某直播间的录制并等待任务收尾。

        :param db_id: ``live_rooms`` 主键。
        :param mode: ``graceful`` 优雅收尾或 ``force`` 立即结束 FFmpeg。
        :param pause_auto_restart: 是否阻止自动录制监控再次拉起。
        :param mark_paused: 是否把当前会话与界面状态标记为人工暂停。
        :param cancel_pending: 是否取消该会话尚未完成的下游任务。
        :returns: 最终状态和取消任务数。
        """
        if mode not in {"graceful", "force"}:
            raise ValueError("停止模式必须是 graceful 或 force")
        self._recoveries.pop(db_id, None)
        self._set_recording_flags(
            db_id,
            paused=mark_paused,
            suppress_auto_restart=pause_auto_restart,
            wait_for_next_live=False,
            stop_reason=None if preserve_intent else "用户暂停录制" if mark_paused else "本次录制已停止",
        )
        recorder = self._recorders.get(db_id)
        task = self._tasks.get(db_id)
        session_id = recorder.session_id if recorder is not None else self.status(db_id).get("session_id")
        self._set_state(db_id, SessionStatus.STOPPING, session_id)
        if recorder is not None:
            if mode == "force":
                recorder.force_stop()
            else:
                recorder.stop()
        forced = mode == "force"
        if task is not None:
            try:
                await self._wait_recorder(task, 5 if forced else 30)
            except TimeoutError:
                if recorder is not None and not forced:
                    forced = True
                    recorder.force_stop()
                    try:
                        await self._wait_recorder(task, 5)
                    except TimeoutError:
                        task.cancel()
                        await self._wait_recorder(task, None)
                else:
                    task.cancel()
                    await self._wait_recorder(task, None)
        self._recorders.pop(db_id, None)
        self._tasks.pop(db_id, None)

        preserved_error: str | None = None
        with get_session() as db:
            room = db.get(LiveRoom, db_id)
            if room is not None:
                room.enabled = False
                db.add(room)
            if preserve_intent and session_id is not None:
                completed = db.get(RecordingSession, int(session_id))
                if completed is not None and completed.status == SessionStatus.ERROR:
                    preserved_error = completed.error_message or "录制异常结束"
        cancelled_tasks = _cancel_pending_tasks(int(session_id)) if cancel_pending and session_id is not None else 0
        if preserved_error is not None:
            final_state = SessionStatus.ERROR
        elif forced:
            final_state = "force_stopped"
        else:
            final_state = SessionStatus.PAUSED if mark_paused else SessionStatus.STOPPED
        if (
            preserved_error is None
            and not forced
            and session_id is not None
            and (recorder is not None or task is not None)
        ):
            _set_session_status(int(session_id), final_state)
        self._set_state(db_id, final_state, session_id, preserved_error)
        # 若已无任何录制在跑,恢复网感定时采集。
        if not self.running_ids():
            from app.trends.scheduler import trend_scheduler

            trend_scheduler.resume_after_recording()
        logger.info("已停止录制任务 db_id={}", db_id)
        return {
            "state": final_state,
            "session_id": session_id,
            "forced": forced,
            "cancelled_tasks": cancelled_tasks,
        }

    def request_stop_all(self) -> None:
        """先通知所有房间停止，再等待任何一个房间收尾。"""
        self._recoveries.clear()
        for db_id, recorder in list(self._recorders.items()):
            try:
                recorder.shutdown_requested = True
                recorder.stop()
            except Exception as exc:  # 单房间失败不能阻止其他房间收到停止请求。
                logger.opt(exception=exc).error("请求停止录制失败 db_id={}", db_id)

    async def stop_all(self) -> None:
        """停止所有录制任务(应用关闭时调用)。"""
        self.request_stop_all()
        results = await asyncio.gather(
            *(self.stop(db_id, preserve_intent=True) for db_id in list(self._tasks)),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, Exception)]
        if errors:
            raise ExceptionGroup("录制关闭期间发现异常", errors)

    def mark_highlight(
        self,
        db_id: int,
        *,
        pre_roll_s: float,
        post_roll_s: float,
        note: str | None = None,
    ) -> dict[str, Any]:
        """在正在录制的会话中创建人工高光候选。"""
        recorder = self._recorders.get(db_id)
        if recorder is None or not self.is_running(db_id):
            raise ValueError("该房间当前未在录制")
        session_id = recorder.session_id
        if session_id is None:
            raise ValueError("录制会话仍在初始化,请稍后再打点")
        candidate, event = _create_manual_marker(
            session_id,
            pre_roll_s=pre_roll_s,
            post_roll_s=post_roll_s,
            note=note,
        )
        push_notification(
            f"已记录人工高光点 #{candidate.id},将保留前 {pre_roll_s:g} 秒和后 {post_roll_s:g} 秒。",
            kind="success",
            data={"candidate_id": candidate.id, "event_id": event.id, "session_id": session_id},
        )
        return {
            "candidate_id": candidate.id,
            "event_id": event.id,
            "session_id": session_id,
            "start_ts": candidate.start_ts.isoformat(),
            "peak_ts": candidate.peak_ts.isoformat(),
            "end_ts": candidate.end_ts.isoformat(),
        }


def _set_session_status(session_id: int, status: str) -> None:
    """更新已结束会话的最终用户可见状态。"""
    with get_session() as db:
        session = db.get(RecordingSession, session_id)
        if session is not None:
            session.status = status
            if session.ended_at is None:
                session.ended_at = datetime.now(UTC)
            db.add(session)


def _cancel_pending_tasks(session_id: int) -> int:
    """取消指定会话所有非终态下游任务。"""
    terminal = {TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.FAILED}
    with get_session() as db:
        task_ids = [
            task.id
            for task in db.exec(select(SegmentTask).where(SegmentTask.session_id == session_id)).all()
            if task.id is not None and task.stage not in terminal
        ]
    from app.pipeline.task_worker import cancel_task

    return sum(1 for task_id in task_ids if cancel_task(task_id))


def _create_manual_marker(
    session_id: int,
    *,
    pre_roll_s: float,
    post_roll_s: float,
    note: str | None,
) -> tuple[HighlightCandidate, HighlightEvent]:
    """持久化人工打点及其预期剪辑窗口。"""
    now = datetime.now(UTC).replace(tzinfo=None)
    with get_session() as db:
        session = db.get(RecordingSession, session_id)
        if session is None:
            raise ValueError("录制会话不存在")
        session_start = session.started_at
        if session_start.tzinfo is not None:
            session_start = session_start.astimezone(UTC).replace(tzinfo=None)
        start_ts = max(session_start, now - timedelta(seconds=pre_roll_s))
        end_ts = now + timedelta(seconds=post_roll_s)
        marker_meta = {
            "source": "manual_marker",
            "pre_roll_s": pre_roll_s,
            "post_roll_s": post_roll_s,
            "note": note,
            "state": "waiting_for_media",
        }
        candidate = HighlightCandidate(
            session_id=session_id,
            peak_ts=now,
            start_ts=start_ts,
            end_ts=end_ts,
            highlight_score=1.0,
            reason=f"人工打点{f': {note}' if note else ''}",
            features_json=json.dumps(marker_meta, ensure_ascii=False),
            dedup_hash=f"manual:{session_id}:{uuid4().hex}",
        )
        db.add(candidate)
        db.flush()
        event = HighlightEvent(
            candidate_id=candidate.id,
            session_id=session_id,
            raw_start_ts=start_ts,
            raw_end_ts=end_ts,
            adjusted_start_ts=start_ts,
            adjusted_end_ts=end_ts,
            highlight_score=1.0,
            features_json=candidate.features_json,
            reason=candidate.reason,
            review_status=ReviewStatus.PENDING,
            review_by="manual_marker",
        )
        db.add(event)
        db.flush()
        db.refresh(candidate)
        db.refresh(event)
        return candidate, event


def _finalize_manual_markers(session_id: int, db: Session | None = None) -> None:
    """会话结束时把人工打点窗口收敛到真实录像边界。"""
    with nullcontext(db) if db is not None else get_session() as db:
        segments = db.exec(select(RawSegment).where(RawSegment.session_id == session_id)).all()
        starts = [segment.start_ts for segment in segments if segment.start_ts is not None]
        ends = [segment.end_ts for segment in segments if segment.end_ts is not None]
        candidates = db.exec(select(HighlightCandidate).where(HighlightCandidate.session_id == session_id)).all()
        for candidate in candidates:
            try:
                metadata = json.loads(candidate.features_json or "{}")
            except json.JSONDecodeError:
                continue
            if metadata.get("source") != "manual_marker":
                continue
            event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).first()
            if not starts or not ends:
                metadata["state"] = "missing_media"
                candidate.features_json = json.dumps(metadata, ensure_ascii=False)
                if event is not None:
                    event.review_status = ReviewStatus.INSUFFICIENT_CONTEXT
                    event.review_reason = "人工打点没有对应的可用录像"
                    event.features_json = candidate.features_json
                    db.add(event)
                db.add(candidate)
                continue
            media_start = min(starts)
            media_end = max(ends)
            candidate.start_ts = max(candidate.start_ts, media_start)
            candidate.end_ts = min(candidate.end_ts, media_end)
            metadata["state"] = "ready" if (candidate.end_ts - candidate.start_ts).total_seconds() >= 2 else "too_short"
            candidate.features_json = json.dumps(metadata, ensure_ascii=False)
            db.add(candidate)
            if event is not None:
                event.raw_start_ts = candidate.start_ts
                event.raw_end_ts = candidate.end_ts
                event.adjusted_start_ts = candidate.start_ts
                event.adjusted_end_ts = candidate.end_ts
                event.features_json = candidate.features_json
                if metadata["state"] == "too_short":
                    event.review_status = ReviewStatus.INSUFFICIENT_CONTEXT
                    event.review_reason = "人工打点对应录像不足 2 秒"
                db.add(event)


def finalize_recording_requests(db: Session, session_id: int) -> tuple[bool, bool]:
    """分段补建、人工打点、分析及总结请求与清算标记原子提交。"""
    from app.analysis.reanalysis import request_session_reanalysis
    from app.analysis.session_summary import request_session_timeline_summary_in_session
    from app.pipeline.stale_recovery import restore_recorded_tasks

    execution = intents.load_execution(db, session_id)
    if execution is not None and execution.settled:
        return False, False
    if not journal_closed(db, session_id):
        raise RuntimeError("弹幕补做尚未完成，保留录制收尾请求")
    _finalize_manual_markers(session_id, db)
    analyze = execution is None or execution.final_analysis
    allow_tasks = intents.allow_task_recovery(db, session_id)
    if execution is not None and allow_tasks:
        # 尾片恢复不经过实时回调，实时回调也可能在分段提交后被取消。
        restore_recorded_tasks(db, session_id=session_id)
    reanalysis = allow_tasks and request_session_reanalysis(session_id, reason="session_finalized", db=db)
    summary = analyze and (
        reanalysis
        or request_session_timeline_summary_in_session(
            db,
            session_id,
            reason="session_finalized_without_reanalysis",
            force=True,
        )
    )
    if execution is not None:
        execution.settled = True
        intents.save(db, execution)
    return reanalysis, summary


@media_operation()
def queue_recording_end(session_id: int) -> tuple[bool, bool]:
    """正常结束只补一批弹幕，剩余积压交由周期清算，不无限延迟录制退出。"""
    if not drain_journal(session_id):
        raise RuntimeError("弹幕补做尚未完成，保留录制收尾请求")
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        return finalize_recording_requests(db, session_id)


async def settle_interrupted_recordings() -> None:
    """先完成全部旧 writer 的退出证明与尾片清算，再允许工作队列启动。"""
    from app.recording.recovery import recover_pending_recordings

    await run_sync(partial(recover_pending_recordings, finalize_recording_requests))


# 模块级单例:整个 Web 进程共享一个录制管理器。

recorder_manager = RecorderManager()


async def add_room(url: str, authorized: bool, platform: str | None = None) -> LiveRoom:
    """通过宿主统一来源规则解析并幂等登记直播间。"""
    from app.sources.rooms import register_room

    return await register_room(url, authorized, platform)


class RoomNotFoundError(ValueError):
    """请求操作的直播间不存在。"""


class RoomUpdateConflictError(ValueError):
    """直播间当前状态与请求的配置更新冲突。"""


def update_room(db_id: int, fields: dict[str, Any]) -> LiveRoom:
    """更新直播间的可调参数(阈值、开关、授权等)。

    仅允许更新白名单字段,避免越权写入。

    :param db_id: ``live_rooms`` 主键。
    :param fields: 待更新字段。
    :returns: 更新后的 :class:`LiveRoom`。
    :raises RoomNotFoundError: 房间不存在时。
    :raises RoomUpdateConflictError: 录制中尝试修改锁定字段时。
    """
    allowed = {
        "highlight_threshold",
        "auto_publish_threshold",
        "authorized",
        "title",
        "uploader_name",
        "schedule_enabled",
        "auto_threshold_enabled",
        "danmaku_sentiment_enabled",
        # V0.1.6: 独立自动化开关。
        "auto_record",
        "auto_analyze",
        "auto_render",
        "auto_approve",
        "auto_upload",
        "auto_approve_threshold",
        "review_threshold",
        # V0.1.6 P2: 房间配置。
        "room_config",
    }
    with get_session() as db:
        _begin_room_write(db)
        room = db.get(LiveRoom, db_id)
        if room is None or room_is_removed(db, db_id):
            raise RoomNotFoundError(f"房间不存在: db_id={db_id}")
        # 录制中不允许修改功能开关(锁定保护)。
        if recorder_manager.is_running(db_id):
            for key in ("schedule_enabled", "auto_threshold_enabled", "danmaku_sentiment_enabled"):
                if key in fields:
                    raise RoomUpdateConflictError(f"直播间正在录制,无法修改「{key}」开关。请先停止录制。")
        for key, value in fields.items():
            if key in allowed and value is not None:
                if key == "room_config" and isinstance(value, dict):
                    from app.analysis.room_config import merge_room_config

                    value = json.dumps(merge_room_config(room, value), ensure_ascii=False)
                    room.room_config_json = value
                    continue
                setattr(room, key, value)
        db.add(room)
        return room


async def auto_recover_interrupted_sessions() -> list[int]:
    """恢复正式运行意图；新鲜直播状态通过统一监控闸门复核。"""
    from app.analysis.room_config import load_room_config
    from app.pipeline.live_monitor import live_monitor

    cutoff = utcnow() - timedelta(hours=settings.auto_recover_max_age_hours)
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        saved = intents.prepare_restarts(db)
    recovered: list[int] = []
    for intent in saved:
        room_id = intent.room_id
        if recorder_manager.is_running(room_id):
            continue
        with get_session() as db:
            room = db.get(LiveRoom, room_id)
            session = db.get(RecordingSession, intent.session_id) if intent.session_id is not None else None
            config = load_room_config(room)
            expired = (session.started_at.replace(tzinfo=UTC) if session is not None else intent.accepted_at) < cutoff
            if (
                room is None
                or room_is_removed(db, room_id)
                or expired
                or (settings.require_authorization and not room.authorized)
                or room_source(room, db) != intent.source
                or (intent.origin == "auto" and not room.auto_record)
                or any(
                    config.get(key)
                    for key in (
                        "recording_paused",
                        "recording_auto_restart_suppressed",
                        "recording_wait_for_next_live",
                    )
                )
            ):
                intents.stop_intent(db, room_id, "恢复请求已失效或被当前房间策略阻止")
                continue
        if intent.state == "blocked":
            recorder_manager._set_recording_flags(room_id, suppress_auto_restart=True)
            recorder_manager._set_state(room_id, SessionStatus.ERROR, intent.session_id, intent.reason)
            continue
        delay = max(0.0, (intent.ready_at - datetime.now(UTC)).total_seconds()) if intent.ready_at else 0.0
        recorder_manager._recoveries[room_id] = RecordingRecovery(
            source=intent.source,
            session_id=intent.session_id,
            reason=intent.reason,
            ready_at=time.monotonic() + delay,
            generation=intent.generation,
            resume_requested=intent.resume_requested,
        )
        recorder_manager._set_state(room_id, SessionStatus.RECONNECTING, intent.session_id, intent.reason)
        await live_monitor._check_room(room)
        if recorder_manager.is_running(room_id):
            recovered.append(room_id)
    return recovered


def recording_status() -> list[dict[str, Any]]:
    """返回最近 20 个录制会话的状态及片段计数。

    :returns: 会话状态字典列表。
    """
    with get_session() as db:
        sessions = db.exec(
            select(RecordingSession)
            .order_by(
                RecordingSession.started_at.desc()  # type: ignore[attr-defined]
            )
            .limit(20)
        ).all()
        from app.web.services.source_identity import source_identities_for_sessions, unknown_source_identity

        sources = source_identities_for_sessions(db, (session.id for session in sessions if session.id is not None))
        result = []
        for s in sessions:
            n_seg = len(db.exec(select(RawSegment).where(RawSegment.session_id == s.id)).all())
            runtime = recorder_manager.status(s.room_id)
            pipeline_enabled = runtime["pipeline_enabled"] if runtime["session_id"] == s.id else None
            result.append(
                {
                    "id": s.id,
                    "room_id": s.room_id,
                    "status": s.status,
                    "stream_format": s.stream_format,
                    "reconnect_count": s.reconnect_count,
                    "last_reconnected_at": s.last_reconnected_at.isoformat() if s.last_reconnected_at else None,
                    "segments": n_seg,
                    "started_at": s.started_at.isoformat() if s.started_at else None,
                    "ended_at": s.ended_at.replace(tzinfo=UTC).isoformat() if s.ended_at else None,
                    "error_message": s.error_message,
                    "pipeline_enabled": pipeline_enabled,
                    **sources.get(s.id, unknown_source_identity()),
                }
            )
    return result
