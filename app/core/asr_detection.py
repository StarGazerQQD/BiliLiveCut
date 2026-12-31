"""提供系统内存与指定 GPU 的资源快照。"""

from __future__ import annotations

import csv
import ctypes
import math
import subprocess
import sys
from dataclasses import dataclass
from uuid import UUID

from loguru import logger

from app.core.sanitize import safe_exception_summary


@dataclass
class ResourceInfo:
    """系统资源快照。

    :param gpu_available: 是否有可用 GPU。
    :param vram_free_mb: 可用显存 (MB)。
    :param vram_total_mb: 总显存 (MB)。
    :param ram_free_mb: 可用系统内存 (MB)。
    :param ram_total_mb: 总系统内存 (MB)。
    :param gpu_name: GPU 名称。
    """

    gpu_available: bool = False
    vram_free_mb: float | None = None
    vram_total_mb: float | None = None
    ram_free_mb: float | None = None
    ram_total_mb: float | None = None
    gpu_name: str = ""


def _cuda_device_uuid(index: int) -> str:
    """使用 CUDA 逻辑序号取得 UUID，保留驱动的可见设备及排序规则。"""
    driver = ctypes.WinDLL("nvcuda.dll", winmode=0x00000800) if sys.platform == "win32" else ctypes.CDLL("libcuda.so.1")
    init = driver.cuInit
    init.argtypes = [ctypes.c_uint]
    init.restype = ctypes.c_int
    get_device = driver.cuDeviceGet
    get_device.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
    get_device.restype = ctypes.c_int
    get_uuid = driver.cuDeviceGetUuid_v2
    uuid_type = ctypes.c_ubyte * 16
    get_uuid.argtypes = [ctypes.POINTER(uuid_type), ctypes.c_int]
    get_uuid.restype = ctypes.c_int
    device = ctypes.c_int()
    identifier = uuid_type()
    for name, function, arguments in (
        ("cuInit", init, (0,)),
        ("cuDeviceGet", get_device, (ctypes.byref(device), index)),
    ):
        status = function(*arguments)
        if status != 0:
            raise RuntimeError(f"{name} 查询 cuda:{index} 失败，status={status}")
    status = get_uuid(ctypes.byref(identifier), device.value)
    if status != 0:
        raise RuntimeError(f"cuDeviceGetUuid_v2 查询 cuda:{index} 失败，status={status}")
    return f"GPU-{UUID(bytes=bytes(identifier))}"


def detect_resources(*, cuda_index: int | None = None) -> ResourceInfo:
    """检测当前系统可用资源。

    :param cuda_index: 推理的 CUDA 逻辑序号；省略时仅提供首块物理 GPU 概览。
    :returns: :class:`ResourceInfo` 快照，无法核实的资源保持未知。
    """
    info = ResourceInfo()

    # 系统内存检测
    try:
        import psutil

        mem = psutil.virtual_memory()
        info.ram_total_mb = round(mem.total / (1024**2), 1)
        info.ram_free_mb = round(mem.available / (1024**2), 1)
    except ImportError:
        logger.warning("内存检测不可用: 未安装 psutil，资源量未知")

    # GPU 显存检测
    try:
        selection = [f"--id={_cuda_device_uuid(cuda_index)}"] if cuda_index is not None else []
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
                *selection,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=True,
        )
        if result.returncode == 0 and result.stdout.strip():
            rows = list(csv.reader(result.stdout.splitlines()))
            if cuda_index is not None and len(rows) != 1:
                raise ValueError("所选 CUDA 设备的显存查询结果不唯一")
            parts = rows[0]
            if len(parts) != 3:
                raise ValueError("nvidia-smi 返回字段数量无效")
            total, free = float(parts[1]), float(parts[2])
            if not all(math.isfinite(value) and value >= 0 for value in (total, free)) or free > total:
                raise ValueError("nvidia-smi 返回显存数值无效")
            info.gpu_name, info.vram_total_mb, info.vram_free_mb = parts[0].strip(), total, free
            info.gpu_available = True
    except FileNotFoundError:
        pass  # 无 NVIDIA 工具是正常的 CPU 环境。
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError, RuntimeError) as exc:
        logger.warning("GPU 资源检测失败 cuda_index={}: {}", cuda_index, safe_exception_summary(exc))

    return info
