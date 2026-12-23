"""主机资源预算与动态节流控制面（Performance Governor）。

统一协调原生并行线程池（Rust rayon）、FFmpeg 编解码线程与进程调度优先级、
硬件编码器并发信号量以及本地 GPU/NPU 推理批大小与占空比微休眠，支持主机同时
运行前台游戏、OBS 推流或桌面办公任务，并在直播录制进行中自动切换前台避让。
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Literal

import psutil
from pydantic import BaseModel, ConfigDict

from app.accelerators import dispatcher as _native_dispatcher
from app.core.config import Settings, settings
from app.core.runtime_settings import _task_view, active_configuration_snapshots

PerformanceProfile = Literal["eco", "balanced", "turbo", "custom"]
ConfiguredPriority = Literal["auto", "idle", "below_normal", "normal"]
ProcessPriorityLevel = Literal["idle", "below_normal", "normal"]


@dataclass(frozen=True)
class ResourceBudget:
    """当前时刻解析后的生效主机资源配额快照。"""

    configured_profile: PerformanceProfile
    effective_profile: PerformanceProfile
    recording_active: bool
    recording_backoff_active: bool
    host_cpu_count: int
    cpu_threads: int
    ffmpeg_threads: int
    hw_encode_concurrency: int
    asr_batch_size: int
    gpu_duty_cycle_pct: int
    process_priority: ProcessPriorityLevel
    prefer_single_pass_variants: bool
    idle_model_unload_cap_s: int


class PerformanceGovernorView(BaseModel):
    """对外公开的资源节流状态只读视图。"""

    model_config = ConfigDict(extra="forbid")

    configured_profile: PerformanceProfile
    effective_profile: PerformanceProfile
    recording_active: bool
    recording_backoff_active: bool
    host_cpu_count: int
    cpu_threads: int
    native_max_threads: int
    ffmpeg_threads: int
    hw_encode_concurrency: int
    hw_encode_in_use: int
    asr_batch_size: int
    gpu_duty_cycle_pct: int
    process_priority: ProcessPriorityLevel
    prefer_single_pass_variants: bool
    idle_model_unload_cap_s: int


_STATE_LOCK = threading.Lock()
_MANUAL_RECORDING_COUNT = 0
_LAST_SYNCED_NATIVE_THREADS: int | None = None


def host_cpu_count() -> int:
    """返回宿主可用逻辑核心数（至少为 1）。"""
    return max(1, os.cpu_count() or 1)


@contextmanager
def recording_activity_scope() -> Iterator[None]:
    """显式标记一段直播录制活动周期，供录制器或测试触发自动避让。"""
    global _MANUAL_RECORDING_COUNT
    with _STATE_LOCK:
        _MANUAL_RECORDING_COUNT += 1
    try:
        sync_native_threads()
        yield
    finally:
        with _STATE_LOCK:
            _MANUAL_RECORDING_COUNT = max(0, _MANUAL_RECORDING_COUNT - 1)
        sync_native_threads()


def is_recording_active() -> bool:
    """检查当前进程是否存在进行中的直播录制会话。"""
    with _STATE_LOCK:
        if _MANUAL_RECORDING_COUNT > 0:
            return True
    return any(snapshot.boundary == "recording" for snapshot in active_configuration_snapshots())


def is_current_context_recording() -> bool:
    """判断当前执行上下文自身是否处于直播录制边界（录制流子进程不可降级优先级）。"""
    current_task_settings = _task_view.get()
    if current_task_settings is None:
        return False
    return any(
        snapshot.boundary == "recording" and snapshot.settings is current_task_settings
        for snapshot in active_configuration_snapshots()
    )


def _profile_defaults(
    profile: Literal["eco", "balanced", "turbo"],
    cpus: int,
) -> tuple[int, int, int, int, int, ProcessPriorityLevel, bool, int]:
    """按预设档位与宿主核数返回基础配额元组。"""
    if profile == "eco":
        eco_threads = 1 if cpus <= 4 else 2
        return (eco_threads, eco_threads, 1, 1, 60, "below_normal", False, 180)
    if profile == "turbo":
        return (cpus, cpus, 2, 8, 100, "normal", True, 1800)
    # balanced
    balanced_cpu = max(1, cpus // 2)
    balanced_ffmpeg = max(1, min(8, cpus // 2))
    return (balanced_cpu, balanced_ffmpeg, 1, 4, 85, "below_normal", True, 900)


def resolve_budget(
    source: Settings | None = None,
    *,
    cpus: int | None = None,
    recording_active: bool | None = None,
) -> ResourceBudget:
    """从配置与实时录制状态纯函数解析生效配额。"""
    cfg = settings if source is None else source
    total_cpus = max(1, host_cpu_count() if cpus is None else int(cpus))
    rec_active = is_recording_active() if recording_active is None else bool(recording_active)

    configured_profile: PerformanceProfile = cfg.performance_profile
    backoff_active = bool(rec_active and cfg.performance_auto_eco_on_recording and configured_profile != "custom")
    effective_profile: PerformanceProfile = "eco" if backoff_active else configured_profile

    base_key: Literal["eco", "balanced", "turbo"] = "balanced" if effective_profile == "custom" else effective_profile
    (
        cpu_threads,
        ffmpeg_threads,
        hw_concurrency,
        asr_batch,
        duty_pct,
        priority,
        single_pass_variants,
        unload_cap_s,
    ) = _profile_defaults(base_key, total_cpus)

    # 细粒度非零覆盖项在 custom 档位或显式指定时生效；若处于录制自动避让则受 eco 上限约束。
    if cfg.performance_max_cpu_threads > 0:
        override_cpu = max(1, min(cfg.performance_max_cpu_threads, total_cpus))
        cpu_threads = min(cpu_threads, override_cpu) if backoff_active else override_cpu
    if cfg.performance_ffmpeg_threads > 0:
        override_ff = max(1, min(cfg.performance_ffmpeg_threads, total_cpus))
        ffmpeg_threads = min(ffmpeg_threads, override_ff) if backoff_active else override_ff
    if cfg.performance_hw_encode_concurrency > 0:
        override_hw = max(1, min(cfg.performance_hw_encode_concurrency, 8))
        hw_concurrency = min(hw_concurrency, override_hw) if backoff_active else override_hw
    if cfg.performance_asr_batch_size > 0:
        override_batch = max(1, min(cfg.performance_asr_batch_size, 32))
        asr_batch = min(asr_batch, override_batch) if backoff_active else override_batch
    if cfg.performance_gpu_duty_cycle_pct > 0:
        override_duty = max(10, min(cfg.performance_gpu_duty_cycle_pct, 100))
        duty_pct = min(duty_pct, override_duty) if backoff_active else override_duty
    if cfg.performance_process_priority != "auto":
        explicit_prio: ProcessPriorityLevel = cfg.performance_process_priority
        if backoff_active and explicit_prio == "normal":
            priority = "below_normal"
        else:
            priority = explicit_prio

    return ResourceBudget(
        configured_profile=configured_profile,
        effective_profile=effective_profile,
        recording_active=rec_active,
        recording_backoff_active=backoff_active,
        host_cpu_count=total_cpus,
        cpu_threads=cpu_threads,
        ffmpeg_threads=ffmpeg_threads,
        hw_encode_concurrency=hw_concurrency,
        asr_batch_size=asr_batch,
        gpu_duty_cycle_pct=duty_pct,
        process_priority=priority,
        prefer_single_pass_variants=single_pass_variants,
        idle_model_unload_cap_s=unload_cap_s,
    )


def sync_native_threads(budget: ResourceBudget | None = None) -> int:
    """将当前预算中的 CPU 线程配额同步至统一 Rust 原生线程池（仅在配额变化时更新）。"""
    global _LAST_SYNCED_NATIVE_THREADS
    resolved = resolve_budget() if budget is None else budget
    target = resolved.cpu_threads
    with _STATE_LOCK:
        if _LAST_SYNCED_NATIVE_THREADS == target and _native_dispatcher.get_native_max_threads() == target:
            return target
        actual = _native_dispatcher.set_native_max_threads(target)
        _LAST_SYNCED_NATIVE_THREADS = actual
    _HW_ENCODE_GATE.notify_budget_change()
    return actual


def current_budget(*, sync_native: bool = True) -> ResourceBudget:
    """读取当前时刻生效的资源预算，并默认同步原生并行线程上限。"""
    budget = resolve_budget()
    if sync_native:
        sync_native_threads(budget)
    return budget


def ffmpeg_thread_args(budget: ResourceBudget | None = None, *, streams: int = 1) -> list[str]:
    """同一进程的并行输入或输出分别均分线程预算，每路至少一个线程。"""
    if streams < 1:
        raise ValueError("并行流数必须为正整数")
    resolved = current_budget() if budget is None else budget
    return ["-threads", str(max(1, resolved.ffmpeg_threads // streams))]


def ffmpeg_filter_args(budget: ResourceBudget) -> list[str]:
    """显式限制复杂滤镜的线程池，避免默认按主机全部核心调度。"""
    return ["-filter_complex_threads", str(max(1, budget.ffmpeg_threads))]


def apply_subprocess_priority(
    pid: int, priority: ProcessPriorityLevel | None = None, *, windows_baseline: int | None = None
) -> bool:
    """对后台媒体/推理子进程施加 OS 调度优先级避让；直播录制上下文跳过降级。"""
    if pid <= 0 or is_current_context_recording():
        return False
    target = current_budget(sync_native=False).process_priority if priority is None else priority
    # 新进程默认继承父进程优先级，常驻进程则需要显式恢复先前调低的优先级。
    if target == "normal" and priority is None:
        return True
    try:
        proc = psutil.Process(pid)
        if sys.platform == "win32":
            classes = {
                "normal": windows_baseline if windows_baseline is not None else psutil.NORMAL_PRIORITY_CLASS,
                "below_normal": (
                    psutil.IDLE_PRIORITY_CLASS
                    if windows_baseline == psutil.IDLE_PRIORITY_CLASS
                    else psutil.BELOW_NORMAL_PRIORITY_CLASS
                ),
                "idle": psutil.IDLE_PRIORITY_CLASS,
            }
            proc.nice(classes[target])
        else:
            value = {"normal": 0, "below_normal": 10, "idle": 19}[target]
            if priority is not None:
                inherited = psutil.Process().nice()
                value = inherited if target == "normal" else max(value, inherited)
            proc.nice(value)
            if sys.platform == "linux" and priority is not None:
                # Linux 的 nice 按线程生效，常驻推理进程已有的工作线程也要同步。
                for thread in proc.threads():
                    if thread.id == pid:
                        continue
                    try:
                        os.setpriority(os.PRIO_PROCESS, thread.id, value)
                    except ProcessLookupError:
                        # 取到线程列表后，短命线程可能已经退出。
                        continue
        return True
    except (psutil.Error, OSError, ValueError):
        return False


class EncoderCapacityExceeded(RuntimeError):
    """当前硬件编码上限无法同时容纳请求的全部输出。"""


class _DynamicConcurrencyGate:
    """支持运行时热调整配额上限与协作取消的并发门控器。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._in_use = 0

    @property
    def in_use(self) -> int:
        with self._cond:
            return self._in_use

    def notify_budget_change(self) -> None:
        with self._cond:
            self._cond.notify_all()

    @contextmanager
    def acquire(
        self,
        limit_fn: Callable[[], int],
        *,
        slots: int = 1,
        cancel_check: Callable[[], bool] | None = None,
        poll_interval_s: float = 0.05,
    ) -> Iterator[None]:
        from app.core.process_control import ProcessCancelledError, ProcessShutdownError
        from app.pipeline.lifecycle import shutdown_event

        if slots < 1:
            raise ValueError("申请的硬件编码路数必须为正")
        with self._cond:
            while True:
                if shutdown_event.is_set():
                    raise ProcessShutdownError("服务正在关闭，放弃等待硬件编码配额")
                if cancel_check is not None and cancel_check():
                    raise ProcessCancelledError("任务已取消，停止等待硬件编码配额")
                limit = max(1, limit_fn())
                if slots > limit:
                    raise EncoderCapacityExceeded(f"需要 {slots} 路硬件编码，当前上限 {limit}")
                if self._in_use + slots <= limit:
                    self._in_use += slots
                    break
                self._cond.wait(timeout=max(0.01, poll_interval_s))
        try:
            yield
        finally:
            with self._cond:
                self._in_use -= slots
                self._cond.notify_all()


_HW_ENCODE_GATE = _DynamicConcurrencyGate()


@contextmanager
def acquire_hw_encoder(
    *,
    slots: int = 1,
    cancel_check: Callable[[], bool] | None = None,
    poll_interval_s: float = 0.05,
) -> Iterator[None]:
    """同步申请硬件编码并发槽位；配额可在运行期实时扩缩。"""
    with _HW_ENCODE_GATE.acquire(
        lambda: current_budget(sync_native=False).hw_encode_concurrency,
        slots=slots,
        cancel_check=cancel_check,
        poll_interval_s=poll_interval_s,
    ):
        yield


@asynccontextmanager
async def acquire_hw_encoder_async(*, poll_interval_s: float = 0.05) -> AsyncIterator[None]:
    """异步申请硬件编码并发槽位，不阻塞事件循环。"""
    from app.core.process_control import ProcessShutdownError
    from app.pipeline.lifecycle import shutdown_event

    while True:
        if shutdown_event.is_set():
            raise ProcessShutdownError("服务正在关闭，放弃等待硬件编码配额")
        limit = max(1, current_budget(sync_native=False).hw_encode_concurrency)
        with _HW_ENCODE_GATE._cond:
            if _HW_ENCODE_GATE._in_use < limit:
                _HW_ENCODE_GATE._in_use += 1
                break
        await asyncio.sleep(max(0.01, poll_interval_s))
    try:
        yield
    finally:
        with _HW_ENCODE_GATE._cond:
            _HW_ENCODE_GATE._in_use = max(0, _HW_ENCODE_GATE._in_use - 1)
            _HW_ENCODE_GATE._cond.notify_all()


def compute_gpu_throttle_sleep_s(
    inference_elapsed_s: float,
    budget: ResourceBudget | None = None,
    *,
    max_sleep_s: float = 2.0,
) -> float:
    """根据刚完成的推理耗时与目标 GPU 占空比计算段间避让微休眠秒数。"""
    if inference_elapsed_s <= 0.0 or max_sleep_s <= 0.0:
        return 0.0
    resolved = current_budget(sync_native=False) if budget is None else budget
    duty = max(10, min(100, resolved.gpu_duty_cycle_pct))
    if duty >= 100:
        return 0.0
    raw_sleep = inference_elapsed_s * (100.0 - duty) / float(duty)
    return min(max_sleep_s, max(0.0, raw_sleep))


def throttle_gpu_duty_cycle(
    inference_elapsed_s: float,
    *,
    budget: ResourceBudget | None = None,
    cancel_check: Callable[[], bool] | None = None,
    max_sleep_s: float = 2.0,
) -> float:
    """执行分片可中断的段间微休眠，让出 GPU/CPU 时间片给前台渲染或推流。"""
    from app.pipeline.lifecycle import shutdown_event

    target_s = compute_gpu_throttle_sleep_s(inference_elapsed_s, budget, max_sleep_s=max_sleep_s)
    if target_s <= 0.0:
        return 0.0
    started = time.monotonic()
    deadline = started + target_s
    while True:
        if shutdown_event.is_set() or (cancel_check is not None and cancel_check()):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        time.sleep(min(0.05, remaining))
    return max(0.0, time.monotonic() - started)


async def async_throttle_gpu_duty_cycle(
    inference_elapsed_s: float,
    *,
    budget: ResourceBudget | None = None,
    max_sleep_s: float = 2.0,
) -> float:
    """异步执行段间占空比微休眠。"""
    from app.pipeline.lifecycle import shutdown_event

    target_s = compute_gpu_throttle_sleep_s(inference_elapsed_s, budget, max_sleep_s=max_sleep_s)
    if target_s <= 0.0:
        return 0.0
    started = time.monotonic()
    deadline = started + target_s
    while not shutdown_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        await asyncio.sleep(min(0.05, remaining))
    return max(0.0, time.monotonic() - started)


def governor_status_view() -> PerformanceGovernorView:
    """生成实时资源节流器观测视图。"""
    budget = current_budget(sync_native=True)
    return PerformanceGovernorView(
        configured_profile=budget.configured_profile,
        effective_profile=budget.effective_profile,
        recording_active=budget.recording_active,
        recording_backoff_active=budget.recording_backoff_active,
        host_cpu_count=budget.host_cpu_count,
        cpu_threads=budget.cpu_threads,
        native_max_threads=_native_dispatcher.get_native_max_threads(),
        ffmpeg_threads=budget.ffmpeg_threads,
        hw_encode_concurrency=budget.hw_encode_concurrency,
        hw_encode_in_use=_HW_ENCODE_GATE.in_use,
        asr_batch_size=budget.asr_batch_size,
        gpu_duty_cycle_pct=budget.gpu_duty_cycle_pct,
        process_priority=budget.process_priority,
        prefer_single_pass_variants=budget.prefer_single_pass_variants,
        idle_model_unload_cap_s=budget.idle_model_unload_cap_s,
    )
