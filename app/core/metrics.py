"""核心运行指标收集。

轻量级指标收集, 供监控页面和告警使用。
不依赖 Prometheus, 全部内存聚合 + 定期清理。

追踪指标:
- 任务计数: queued/processing/completed/failed 各阶段任务数
- Worker 状态: 活跃 worker 数, 心跳时间
- 录制状态: 活跃录制数, 录制时长
- 磁盘使用: 原始/切片/上传目录大小
- 性能: ASR 平均耗时, 渲染平均耗时, 上传平均耗时
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field

from loguru import logger

from app.core.sanitize import safe_exception_summary
from app.core.supervisor import remaining_shutdown

_collector_lock = threading.Lock()
_data_lock = threading.Lock()
_collector_thread: threading.Thread | None = None
_collector_stop = threading.Event()
_disk_sample_key: tuple[str, str] | None = None


@dataclass
class MetricsSnapshot:
    """指标快照。

    :param timestamp: Unix 时间戳。
    :param tasks_queued: 排队任务数。
    :param tasks_processing: 处理中任务数。
    :param tasks_completed: 已完成任务数。
    :param tasks_failed: 失败任务数。
    :param active_workers: 活跃 Worker 数。
    :param active_recordings: 活跃录制数。
    :param total_recording_hours: 累计录制时长 (小时)。
    :param asr_avg_ms: ASR 平均耗时 (毫秒)。
    :param render_avg_ms: 渲染平均耗时 (毫秒)。
    :param upload_avg_ms: 上传平均耗时 (毫秒)。
    :param disk_raw_gb: 原始文件大小 (GB)。
    :param disk_clips_gb: 切片文件大小 (GB)。
    :param disk_free_gb: 剩余磁盘空间 (GB)。
    :param db_lock_wait_avg_ms: 数据库锁平均等待时间 (毫秒)。
    """

    timestamp: float = field(default_factory=time.time)
    tasks_queued: int = 0
    tasks_processing: int = 0
    tasks_completed: int = 0
    tasks_failed: int = 0
    active_workers: int = 0
    active_recordings: int = 0
    total_recording_hours: float = 0.0
    asr_avg_ms: float = 0.0
    render_avg_ms: float = 0.0
    upload_avg_ms: float = 0.0
    disk_raw_gb: float | None = None
    disk_clips_gb: float | None = None
    disk_free_gb: float | None = None
    disk_error: str | None = None
    db_lock_wait_avg_ms: float = 0.0
    sample_counts: dict[str, int] = field(default_factory=dict)


# 全局指标
_latest_snapshot = MetricsSnapshot()
_history: deque[MetricsSnapshot] = deque(maxlen=1440)  # 保留最近 24h (每分钟一条)

# 性能 trackers
_asr_times: deque[float] = deque(maxlen=100)
_render_times: deque[float] = deque(maxlen=100)
_upload_times: deque[float] = deque(maxlen=100)
_lock_waits: deque[float] = deque(maxlen=100)
_active_workers: int = 0
_active_recordings: int = 0
_recording_hours: float = 0.0
_disk_error: str | None = None


def set_task_counts(
    queued: int = 0,
    processing: int = 0,
    completed: int = 0,
    failed: int = 0,
) -> None:
    """更新任务计数。

    :param queued: 排队数。
    :param processing: 处理中数。
    :param completed: 已完成数。
    :param failed: 失败数。
    """
    with _data_lock:
        _latest_snapshot.tasks_queued = queued
        _latest_snapshot.tasks_processing = processing
        _latest_snapshot.tasks_completed = completed
        _latest_snapshot.tasks_failed = failed


def record_asr_time(ms: float) -> None:
    """记录 ASR 耗时。

    :param ms: 耗时 (毫秒)。
    """
    with _data_lock:
        _asr_times.append(ms)


def record_render_time(ms: float) -> None:
    """记录渲染耗时。

    :param ms: 耗时 (毫秒)。
    """
    with _data_lock:
        _render_times.append(ms)


def record_upload_time(ms: float) -> None:
    """记录上传耗时。

    :param ms: 耗时 (毫秒)。
    """
    with _data_lock:
        _upload_times.append(ms)


def record_lock_wait(ms: float) -> None:
    """记录数据库锁等待时间。

    :param ms: 等待时间 (毫秒)。
    """
    with _data_lock:
        _lock_waits.append(ms)


def set_worker_count(count: int) -> None:
    """设置活跃 Worker 数。

    :param count: Worker 数量。
    """
    global _active_workers
    with _data_lock:
        _active_workers = count


def set_recording_count(count: int) -> None:
    """设置活跃录制数。

    :param count: 录制数量。
    """
    global _active_recordings
    with _data_lock:
        _active_recordings = count


def add_recording_hours(hours: float) -> None:
    """累加录制时长。

    :param hours: 时长 (小时)。
    """
    global _recording_hours
    with _data_lock:
        _recording_hours += hours


def _avg(values: deque[float]) -> float:
    """计算 deque 平均值。

    :param values: 数值队列。
    :returns: 平均值。
    """
    if not values:
        return 0.0
    return sum(values) / len(values)


def snapshot(*, record_history: bool = True) -> MetricsSnapshot:
    """生成当前指标快照。页面读取不额外写入定时采样历史。

    :returns: :class:`MetricsSnapshot`。
    """
    from app.core.runtime_settings import settings_scope

    if not record_history:
        return _snapshot(record_history=False)
    with settings_scope(refresh=False):
        return _snapshot(record_history=True)


def _snapshot(*, record_history: bool) -> MetricsSnapshot:
    from app.core.config import settings

    global _disk_error, _disk_sample_key
    key = str(settings.storage_root), str(settings.storage_raw_dir)
    snap = MetricsSnapshot(timestamp=time.time())
    with _data_lock:
        snap.tasks_queued = _latest_snapshot.tasks_queued
        snap.tasks_processing = _latest_snapshot.tasks_processing
        snap.tasks_completed = _latest_snapshot.tasks_completed
        snap.tasks_failed = _latest_snapshot.tasks_failed
        snap.active_workers = _active_workers
        snap.active_recordings = _active_recordings
        snap.total_recording_hours = round(_recording_hours, 4)
        snap.asr_avg_ms = round(_avg(_asr_times), 1)
        snap.render_avg_ms = round(_avg(_render_times), 1)
        snap.upload_avg_ms = round(_avg(_upload_times), 1)
        snap.db_lock_wait_avg_ms = round(_avg(_lock_waits), 1)
        snap.sample_counts = {
            "asr_ms": len(_asr_times),
            "render_ms": len(_render_times),
            "upload_ms": len(_upload_times),
            "db_lock_wait_avg_ms": len(_lock_waits),
        }
        if not record_history:
            if not _history or key != _disk_sample_key:
                return snap
            # 媒体目录扫描由采集器执行，读取面板时复用最近一次磁盘采样。
            latest = _history[-1]
            snap.disk_free_gb = latest.disk_free_gb
            snap.disk_raw_gb = latest.disk_raw_gb
            snap.disk_clips_gb = latest.disk_clips_gb
            snap.disk_error = latest.disk_error
            return snap

    from app.core.paths import clips_dir, raw_dir
    from app.pipeline.storage_lifecycle import get_directory_size, get_disk_usage

    errors: list[str] = []
    try:
        snap.disk_free_gb = get_disk_usage().get("free_gb")
    except (OSError, RuntimeError, ValueError) as exc:
        errors.append(safe_exception_summary(exc))
    try:
        snap.disk_clips_gb = get_directory_size(clips_dir())
    except (OSError, RuntimeError, ValueError) as exc:
        errors.append(safe_exception_summary(exc))
    try:
        snap.disk_raw_gb = get_directory_size(raw_dir())
    except (OSError, RuntimeError, ValueError) as exc:
        errors.append(safe_exception_summary(exc))
    snap.disk_error = "，".join(errors) or None
    with _data_lock:
        previous_error = _disk_error
        _disk_error = snap.disk_error
        _disk_sample_key = key
        _history.append(snap)
    if snap.disk_error is not None and snap.disk_error != previous_error:
        logger.warning("磁盘指标采集失败: {}", snap.disk_error)
    if previous_error is not None and snap.disk_error is None:
        logger.info("磁盘指标采集已恢复")

    return snap


def start_metrics_collector(interval_s: float = 60.0) -> None:
    """启动后台指标采集线程,周期性调用 ``snapshot()`` 填充历史记录。

    重复启动复用同一线程，应用关闭时通过 stop_metrics_collector 确认收尾。

    :param interval_s: 采集间隔 (秒),默认 60 秒。
    """
    global _collector_thread, _collector_stop
    if interval_s <= 0:
        raise ValueError("指标采集间隔必须大于 0")
    with _collector_lock:
        if _collector_thread is not None and _collector_thread.is_alive():
            return
        _collector_stop = threading.Event()
        stop = _collector_stop

        def _collect_loop() -> None:
            while not stop.is_set():
                try:
                    from app.pipeline.storage_lifecycle import queue_disk_alert

                    sample = snapshot()
                    if sample.disk_free_gb is not None:
                        queue_disk_alert(sample.disk_free_gb, sample.disk_raw_gb, sample.disk_clips_gb)
                except Exception as exc:  # noqa: BLE001 — 采集线程隔离边界
                    logger.opt(exception=exc).error("运行指标采集失败")
                stop.wait(interval_s)

        _collector_thread = threading.Thread(target=_collect_loop, daemon=True, name="metrics-collector")
        _collector_thread.start()
        logger.info("metrics collector started, interval={}s", interval_s)


def stop_metrics_collector(timeout_s: float = 5.0) -> None:
    """停止指标采样并确认线程退出；超时保留线程身份并明确报错。"""
    global _collector_thread
    with _collector_lock:
        if _collector_thread is None:
            return
        _collector_stop.set()
        _collector_thread.join(timeout=remaining_shutdown(timeout_s))
        if _collector_thread.is_alive():
            raise RuntimeError("指标采集线程未在关闭期限内退出")
        _collector_thread = None


def get_history(limit: int = 60) -> list[dict]:
    """获取历史指标列表。

    :param limit: 最多返回条数。
    :returns: 指标字典列表。
    """
    if limit <= 0:
        return []
    with _data_lock:
        items = list(_history)[-limit:]
    return [
        {
            "timestamp": s.timestamp,
            "tasks": {
                "queued": s.tasks_queued,
                "processing": s.tasks_processing,
                "completed": s.tasks_completed,
                "failed": s.tasks_failed,
            },
            "workers": s.active_workers,
            "recordings": s.active_recordings,
            "recording_hours": s.total_recording_hours,
            "db_lock_wait_avg_ms": s.db_lock_wait_avg_ms,
            "sample_counts": dict(s.sample_counts),
            "avg_times": {
                "asr_ms": s.asr_avg_ms,
                "render_ms": s.render_avg_ms,
                "upload_ms": s.upload_avg_ms,
            },
            "disk": {
                "error": s.disk_error,
                "free_gb": s.disk_free_gb,
                "raw_gb": s.disk_raw_gb,
                "clips_gb": s.disk_clips_gb,
            },
        }
        for s in items
    ]
