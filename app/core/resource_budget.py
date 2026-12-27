"""全局资源预算管理器。

在多任务流水线场景中,通过统一入口协调 CPU / GPU / 内存 / 显存的分配与释放,
避免资源争抢导致 OOM 或性能退化。

模块级单例及便捷函数可直接通过
``from app.core.resource_budget import acquire_resources, release_resources`` 使用。
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from app.core.runtime_settings import process_settings

if TYPE_CHECKING:
    from app.core.config import Settings

_reserved_asr: ContextVar[bool] = ContextVar("reserved_worker_asr", default=False)


@contextmanager
def reserved_asr_scope() -> Iterator[None]:
    """将已领取的资源随同一次转写或预加载传至进程池。"""
    token = _reserved_asr.set(True)
    try:
        yield
    finally:
        _reserved_asr.reset(token)


def asr_has_reservation() -> bool:
    """检查当前执行是否已由分段调度器按设备预留额度。"""
    return _reserved_asr.get()


# ── 任务阶段资源预估 ────────────────────────────────────────────────────────
# 各阶段在 CPU / GPU 模式下的资源消耗估算。
_TASK_COST: dict[str, dict[str, dict[str, int | float]]] = {
    "asr": {
        "cpu": {
            "cpu": 1,
            "gpu": 0,
            "memory_mb": 5632,
            "vram_mb": 0,
        },
        "gpu": {
            "cpu": 1,
            "gpu": 1,
            "memory_mb": 5632,
            "vram_mb": 4096,
        },
        "remote": {"cpu": 1, "gpu": 0, "memory_mb": 200, "vram_mb": 0},
    },
    "analysis": {
        "cpu": {
            "cpu": 1,
            "gpu": 0,
            "memory_mb": 200,
            "vram_mb": 0,
        },
    },
    "render": {
        "gpu": {"cpu": 1, "gpu": 1, "memory_mb": 500, "vram_mb": 256},
        "cpu": {
            "cpu": 1,
            "gpu": 0,
            "memory_mb": 500,
            "vram_mb": 0,
        },
    },
    "publish": {
        "cpu": {
            "cpu": 0,
            "gpu": 0,
            "memory_mb": 100,
            "vram_mb": 0,
        },
    },
}


def asr_budget_device(config: Settings) -> str:
    """按主引擎和实际启用的辅助引擎预留设备，远程转写只占本地解码资源。"""
    if config.asr_primary == "openai_compatible":
        return "remote"
    auxiliary = config.asr_sensevoice_enabled and config.asr_sensevoice
    if config.asr_primary_device.startswith("cuda") or auxiliary and config.asr_auxiliary_device.startswith("cuda"):
        return "gpu"
    return "cpu"


def background_task_cost(stage: str, config: Settings) -> dict[str, int | float]:
    """按任务使用的模型或视频编码设备核算同一份配额。"""
    if stage == "asr":
        cost = get_task_cost(stage, asr_budget_device(config))
    else:
        cost = get_task_cost(stage, "gpu" if stage == "render" and config.clip_video_encoder != "cpu" else "cpu")
    if stage in {"asr", "render"} and config.asr_forced_alignment:
        cost["memory_mb"] += 1024
    if stage == "asr" and config.asr_speaker_labels:
        cost["memory_mb"] += 512
    return cost


def asr_slot_limit(config: Settings, limits: Settings, *, require_slot: bool = False) -> int:
    """按配置计算可容纳的任务数，直接请求可要求至少容纳一个任务。"""
    cost = background_task_cost("asr", config)
    capacity = limits.asr_task_max_concurrency
    for resource, field, limit in (
        ("cpu", "worker_cpu_slots", limits.worker_cpu_slots),
        ("gpu", "worker_gpu_slots", limits.worker_gpu_slots),
        ("memory_mb", "worker_memory_budget_mb", limits.worker_memory_budget_mb),
        ("vram_mb", "worker_vram_budget_mb", limits.worker_vram_budget_mb),
    ):
        if cost[resource]:
            if require_slot and limit < cost[resource]:
                raise ValueError(f"ASR 资源预算不足，{field}={limit}，当前模型每个任务至少需要 {cost[resource]}")
            capacity = min(capacity, int(limit // cost[resource]))
    return capacity


def get_task_cost(stage: str, device: str = "cpu") -> dict[str, int | float]:
    """返回指定阶段在给定设备模式下的资源预估。

    :param stage: 任务阶段,可选值: ``"asr"`` / ``"analysis"`` / ``"render"`` / ``"publish"``。
    :param device: 设备模式,``"cpu"`` 或 ``"gpu"``。
    :returns: 包含 ``cpu`` / ``gpu`` / ``memory_mb`` / ``vram_mb`` 的资源预估字典。
    :raises ValueError: 阶段或设备参数无效时抛出。
    """
    stage_costs = _TASK_COST.get(stage)
    if stage_costs is None:
        raise ValueError(f"未知任务阶段: {stage},有效值: {list(_TASK_COST)}")
    device_costs = stage_costs.get(device)
    if device_costs is None:
        raise ValueError(f"任务阶段 {stage!r} 不支持设备模式 {device!r},有效值: {list(stage_costs)}")
    return dict(device_costs)


class ResourceBudget:
    """全局资源预算追踪器。

    以线程安全的方式管理 CPU / GPU / 内存 / 显存的并发占用,
    已领取的资源持续保留，新请求按当前配置判断。
    """

    def __init__(self) -> None:
        """初始化资源计数器及线程锁。"""
        self._cpu_tasks: int = 0
        self._gpu_tasks: int = 0
        self._memory_mb: float = 0.0
        self._vram_mb: float = 0.0
        self._lock = threading.Lock()

    # ── 属性访问 ────────────────────────────────────────────────────────

    @property
    def cpu_tasks(self) -> int:
        """当前已分配的 CPU 任务数。"""
        return self._cpu_tasks

    @property
    def gpu_tasks(self) -> int:
        """当前已分配的 GPU 任务数。"""
        return self._gpu_tasks

    @property
    def memory_mb(self) -> float:
        """当前已分配的内存估算(MB)。"""
        return self._memory_mb

    @property
    def vram_mb(self) -> float:
        """当前已分配的显存估算(MB)。"""
        return self._vram_mb

    # ── 核心操作 ────────────────────────────────────────────────────────

    def acquire(
        self,
        cpu: int = 0,
        gpu: int = 0,
        memory_mb: float = 0.0,
        vram_mb: float = 0.0,
        *,
        recording: bool = False,
    ) -> bool:
        """尝试预留资源。若资源不足则不做任何修改。

        :param cpu: 需要的 CPU 任务槽位数。
        :param gpu: 需要的 GPU 任务槽位数。
        :param memory_mb: 需要的内存(MB)。
        :param vram_mb: 需要的显存(MB)。
        :returns: 资源充足并预留成功返回 ``True``,否则返回 ``False``。
        """
        limits = process_settings()
        with self._lock:
            new_cpu = self._cpu_tasks + cpu
            new_gpu = self._gpu_tasks + gpu
            new_mem = self._memory_mb + memory_mb
            new_vram = self._vram_mb + vram_mb

            if (
                (cpu and new_cpu > limits.worker_cpu_slots - int(recording))
                or (gpu and new_gpu > limits.worker_gpu_slots)
                or (memory_mb and new_mem > limits.worker_memory_budget_mb)
                or (vram_mb and new_vram > limits.worker_vram_budget_mb)
            ):
                return False

            self._cpu_tasks = new_cpu
            self._gpu_tasks = new_gpu
            self._memory_mb = new_mem
            self._vram_mb = new_vram
            return True

    def release(
        self,
        cpu: int = 0,
        gpu: int = 0,
        memory_mb: float = 0.0,
        vram_mb: float = 0.0,
    ) -> None:
        """释放之前预留的资源。

        :param cpu: 释放的 CPU 任务槽位数。
        :param gpu: 释放的 GPU 任务槽位数。
        :param memory_mb: 释放的内存(MB)。
        :param vram_mb: 释放的显存(MB)。
        """
        with self._lock:
            self._cpu_tasks = max(0, self._cpu_tasks - cpu)
            self._gpu_tasks = max(0, self._gpu_tasks - gpu)
            self._memory_mb = max(0.0, self._memory_mb - memory_mb)
            self._vram_mb = max(0.0, self._vram_mb - vram_mb)

    def available(self, *, recording: bool = False) -> dict[str, int | float]:
        """返回当前可用的各类资源余量。

        :returns: 包含 ``cpu`` / ``gpu`` / ``memory_mb`` / ``vram_mb`` 可用余量的字典。
        """
        limits = process_settings()
        with self._lock:
            return {
                "cpu": max(0, limits.worker_cpu_slots - int(recording) - self._cpu_tasks),
                "gpu": max(0, limits.worker_gpu_slots - self._gpu_tasks),
                "memory_mb": max(0, limits.worker_memory_budget_mb - self._memory_mb),
                "vram_mb": max(0, limits.worker_vram_budget_mb - self._vram_mb),
            }


# ── 模块级单例与便捷函数 ────────────────────────────────────────────────────
_budget = ResourceBudget()


def available_resources(*, recording: bool = False) -> dict[str, int | float]:
    """读取本进程的后台任务预算余量。"""
    return _budget.available(recording=recording)


def acquire_resources(
    cpu: int = 0,
    gpu: int = 0,
    memory_mb: float = 0.0,
    vram_mb: float = 0.0,
    *,
    recording: bool = False,
) -> bool:
    """便捷函数:尝试预留资源。

    :param cpu: 需要的 CPU 任务槽位数。
    :param gpu: 需要的 GPU 任务槽位数。
    :param memory_mb: 需要的内存(MB)。
    :param vram_mb: 需要的显存(MB)。
    :returns: 资源充足并预留成功返回 ``True``,否则返回 ``False``。
    """
    return _budget.acquire(cpu=cpu, gpu=gpu, memory_mb=memory_mb, vram_mb=vram_mb, recording=recording)


def release_resources(
    cpu: int = 0,
    gpu: int = 0,
    memory_mb: float = 0.0,
    vram_mb: float = 0.0,
) -> None:
    """便捷函数:释放之前预留的资源。

    :param cpu: 释放的 CPU 任务槽位数。
    :param gpu: 释放的 GPU 任务槽位数。
    :param memory_mb: 释放的内存(MB)。
    :param vram_mb: 释放的显存(MB)。
    """
    _budget.release(cpu=cpu, gpu=gpu, memory_mb=memory_mb, vram_mb=vram_mb)
