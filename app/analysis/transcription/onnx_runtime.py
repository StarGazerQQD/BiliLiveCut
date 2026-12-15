"""ONNX Runtime 受控会话工厂与硬件执行提供程序选择（CPU SIMD / Windows DirectML / CUDA）。"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from app.core import resource_governor
from app.core.asr_devices import cuda_device_index

if TYPE_CHECKING:
    import onnxruntime as ort


def select_onnx_providers(
    preferred_device: str | None = None,
    *,
    available_providers: Sequence[str] | None = None,
    platform_name: str | None = None,
) -> list[str]:
    """按用户请求设备与平台可用性选择 ONNX Runtime ExecutionProvider 链。

    - ``cpu``：固定使用 ``["CPUExecutionProvider"]``（启用 AVX2/AVX-512/VNNI 图融合）。
    - ``dml`` / ``directml``：在 Windows 上优先选择 ``DmlExecutionProvider``（支持 AMD / Intel / NVIDIA 显卡），
      不可用时优雅回退至 ``CPUExecutionProvider``。
    - ``cuda`` / ``cuda:N`` / ``gpu`` / ``auto``：优先尝试 ``CUDAExecutionProvider``，在 Windows 无 CUDA EP 时
      自动尝试 ``DmlExecutionProvider``，并始终保留 ``CPUExecutionProvider`` 兜底。
    """
    if available_providers is None:
        import onnxruntime as ort

        available = set(ort.get_available_providers())
    else:
        available = set(available_providers)

    plat = os.name if platform_name is None else platform_name
    requested = (preferred_device or "cpu").strip().lower()
    if not requested or requested == "cpu":
        return ["CPUExecutionProvider"]

    providers: list[str] = []
    if requested in {"dml", "directml"}:
        if plat == "nt" and "DmlExecutionProvider" in available:
            providers.append("DmlExecutionProvider")
    elif cuda_device_index(requested) is not None or requested in {"gpu", "auto"}:
        if "CUDAExecutionProvider" in available:
            providers.append("CUDAExecutionProvider")
        elif plat == "nt" and "DmlExecutionProvider" in available:
            providers.append("DmlExecutionProvider")

    if "CPUExecutionProvider" not in providers:
        providers.append("CPUExecutionProvider")
    return providers


def build_onnx_session_options(
    *,
    cpu_threads: int,
    providers: Sequence[str],
) -> ort.SessionOptions:
    """构建服从 ``Performance Governor`` 线程配额与 DirectML 内存约束的 ``SessionOptions``。"""
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    options.intra_op_num_threads = max(1, int(cpu_threads))
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    if "DmlExecutionProvider" in providers:
        # DirectML D3D12 资源要求关闭 memory pattern 以避免不同批形状下的显存别名冲突。
        options.enable_mem_pattern = False
    return options


def governed_onnx_threads(*, max_threads: int = 4) -> int:
    """从 ``T2.0 Performance Governor`` 读取当前 VAD / 辅助 ONNX 模型的 CPU 线程上限。"""
    budget = resource_governor.current_budget()
    return max(1, min(int(budget.cpu_threads), max(1, int(max_threads))))


def create_governed_onnx_session(
    model_path: str | Path,
    *,
    preferred_device: str | None = None,
    max_cpu_threads: int = 4,
    explicit_threads: int | None = None,
) -> tuple[ort.InferenceSession, str]:
    """创建受控的 ONNX Runtime 推理会话；硬件 EP 初始化失败时自动回退至 CPU SIMD。"""
    import onnxruntime as ort

    cpu_threads = (
        max(1, int(explicit_threads))
        if explicit_threads is not None
        else governed_onnx_threads(max_threads=max_cpu_threads)
    )
    providers = select_onnx_providers(preferred_device)
    options = build_onnx_session_options(cpu_threads=cpu_threads, providers=providers)
    index = cuda_device_index((preferred_device or "cpu").strip().lower())
    try:
        if index is not None and "CUDAExecutionProvider" in providers:
            provider_options = [{"device_id": str(index)} if p == "CUDAExecutionProvider" else {} for p in providers]
            session = ort.InferenceSession(
                str(model_path), sess_options=options, providers=providers, provider_options=provider_options
            )
        else:
            session = ort.InferenceSession(str(model_path), sess_options=options, providers=providers)
    except Exception as exc:
        if providers == ["CPUExecutionProvider"]:
            raise
        logger.warning(
            "ONNX 硬件执行提供程序 {} 初始化失败 ({}), 自动回退至 CPUExecutionProvider",
            providers[0],
            type(exc).__name__,
        )
        cpu_only = ["CPUExecutionProvider"]
        cpu_options = build_onnx_session_options(cpu_threads=cpu_threads, providers=cpu_only)
        session = ort.InferenceSession(str(model_path), sess_options=cpu_options, providers=cpu_only)

    active_list = session.get_providers()
    active_provider = active_list[0] if active_list else "CPUExecutionProvider"
    if active_provider == "CUDAExecutionProvider" and index is not None:
        actual = session.get_provider_options().get(active_provider, {}).get("device_id")
        if str(actual) != str(index):
            raise RuntimeError(f"ONNX CUDA 会话设备与请求不一致，指定 {index}，实际 {actual}")
    return session, active_provider


class OnnxSenseVoiceWrapper:
    """将 ``funasr_onnx.SenseVoiceSmall`` 适配为与 ``funasr.AutoModel.generate`` 相同的调用契约。"""

    def __init__(self, runner: object, active_provider: str, active_device: str) -> None:
        self._runner = runner
        self.active_provider = active_provider
        self.active_device = active_device

    def generate(self, *, input: object, language: str = "auto", **_kwargs: object) -> list[dict[str, str]]:
        """执行单窗口 ONNX SenseVoice 推理并返回统一 ``[{"text": ...}]`` 结构。"""
        outputs = self._runner([input], language=language, use_itn=False)  # type: ignore[operator]
        if isinstance(outputs, list) and outputs:
            return [{"text": str(outputs[0])}]
        return [{"text": ""}]


def try_load_onnx_sensevoice(sensevoice_dir: Path, preferred_device: str) -> OnnxSenseVoiceWrapper | None:
    """若本地 ``sensevoice`` 目录包含 ONNX 导出权重且已安装 ``funasr_onnx``，加载受控 ONNX/DirectML 会话。"""
    quant_file = sensevoice_dir / "model_quant.onnx"
    fp_file = sensevoice_dir / "model.onnx"
    onnx_file = quant_file if quant_file.is_file() else (fp_file if fp_file.is_file() else None)
    if onnx_file is None:
        return None
    try:
        from funasr_onnx import SenseVoiceSmall  # type: ignore[import-not-found]
    except ImportError:
        return None

    threads = governed_onnx_threads(max_threads=4)
    runner = SenseVoiceSmall(
        str(sensevoice_dir),
        batch_size=1,
        quantize=(onnx_file == quant_file),
        intra_op_num_threads=threads,
    )
    session, active_provider = create_governed_onnx_session(
        onnx_file,
        preferred_device=preferred_device,
        explicit_threads=threads,
    )
    if not hasattr(runner, "ort_infer"):
        raise RuntimeError("SenseVoice ONNX 后端不支持受控会话")
    runner.ort_infer.session = session
    if active_provider == "CUDAExecutionProvider":
        device_id = session.get_provider_options().get(active_provider, {}).get("device_id")
        device = f"cuda:{device_id}" if device_id is not None else "cuda"
    else:
        device = "dml" if active_provider == "DmlExecutionProvider" else "cpu"
    logger.info(
        "SenseVoice ONNX 会话已就绪: dir={} provider={} device={} threads={}",
        sensevoice_dir,
        active_provider,
        device,
        threads,
    )
    return OnnxSenseVoiceWrapper(runner, active_provider, device)
