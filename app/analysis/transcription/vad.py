# ruff: noqa: D100
from __future__ import annotations

import tempfile
import wave
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, BinaryIO

import numpy as np

from app.accelerators import dispatcher
from app.analysis.transcription.onnx_runtime import create_governed_onnx_session, governed_onnx_threads
from app.core.config import settings

if TYPE_CHECKING:
    import onnxruntime as ort
    from numpy.typing import NDArray
    from silero_vad.sequence_vad import SileroVADSequence

_load_lock = Lock()
_BLOCK_FRAMES = 16_000 * 60
_MAX_CACHED_SESSIONS = 4
# 按当前 NumPy 标量提升规则保留 Silero SDK 对阈值临界值的判断。
_SILENCE_THRESHOLD = 0.35 if np.float32(0.35) < 0.35 else float(np.float32(0.35))
_session_cache: dict[tuple[int, str, str], SileroVADSequence | _NativeSequence] = {}


class _DirectMLSession:
    """每个 DirectML 会话只允许一次 Run，帧准备和不同会话互不阻塞。"""

    def __init__(self, session: ort.InferenceSession) -> None:
        self._session = session
        self._run_lock = Lock()

    def run(self, outputs: list[str], inputs: dict[str, NDArray[np.float32]]) -> list[NDArray[np.float32]]:
        with self._run_lock:
            return self._session.run(outputs, inputs)


@dataclass(frozen=True)
class _NativeSequence:
    session: ort.InferenceSession | _DirectMLSession

    def audio_forward(self, audio: NDArray[np.float32]) -> NDArray[np.float32]:
        """保留每条音频独立的循环状态，块间传递前一帧的末尾 64 个样本。"""
        native = dispatcher.require_native_backend()
        hidden = np.zeros((1, 1, 128), dtype=np.float32)
        cell = np.zeros_like(hidden)
        result = np.empty((audio.size + 511) // 512, dtype=np.float32)
        for start in range(0, audio.size, 512 * 512):
            chunk = audio[max(0, start - 64) : start + 512 * 512].astype(np.float32, copy=False)
            block = np.frombuffer(native.silero_block(chunk.tobytes(), start == 0), dtype=np.float32).reshape(-1, 576)
            values, hidden, cell = self.session.run(
                ["speech_probs", "hn", "cn"], {"input": block, "h": hidden, "c": cell}
            )
            if values.size != len(block):
                raise ValueError("Silero 概率数与帧数不符")
            result[start // 512 : start // 512 + len(block)] = values.reshape(-1)
        return result


def _read_block(stream: wave.Wave_read, frames: int) -> NDArray[np.float32]:
    raw = stream.readframes(frames)
    if len(raw) != frames * 2:
        raise ValueError("ASR WAV 实际样本数与声明不一致")
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / np.float32(32768)


def read_pcm(source: str | BinaryIO) -> NDArray[np.float32]:
    """把标准单声道 PCM16 WAV 还原为模型输入，拒绝截断及格式不符。"""
    with wave.open(source, "rb") as stream:
        if (stream.getnchannels(), stream.getsampwidth(), stream.getframerate(), stream.getcomptype()) != (
            1,
            2,
            16000,
            "NONE",
        ):
            raise ValueError("ASR 需要 16kHz 单声道 PCM16 WAV")
        count = stream.getnframes()
        if count <= 0:
            raise ValueError("ASR WAV 实际样本数与声明不一致")
        if count <= _BLOCK_FRAMES:
            return _read_block(stream, count)
        # 只按实际读到的样本增长文件，避免信任 WAV 头预分配大块内存。
        with tempfile.TemporaryFile() as target:
            for start in range(0, count, _BLOCK_FRAMES):
                block = _read_block(stream, min(count - start, _BLOCK_FRAMES))
                target.write(memoryview(block).cast("B"))
            target.flush()
            return np.memmap(target, dtype=np.float32, mode="c", shape=(count,))


def _silero_sequence_onnx_path() -> Path:
    # 查询顶层包的位置，避免为了定位 ONNX 文件执行导入 Torch 的包初始化代码。
    package = find_spec("silero_vad")
    if package is None or not package.origin:
        raise ModuleNotFoundError("找不到 silero-vad 模型包")
    return Path(package.origin).parent / "data" / "silero_vad_16k_sequence.onnx"


def _build_governed_silero_sequence(session: ort.InferenceSession | _DirectMLSession) -> SileroVADSequence:
    from silero_vad.sequence_vad import DEFAULT_MAX_FRAMES, SileroVADSequence

    instance = SileroVADSequence.__new__(SileroVADSequence)
    instance.session = session
    instance.sampling_rate = 16000
    instance.max_frames = DEFAULT_MAX_FRAMES
    return instance


def _effective_vad_device(device: str | None = None) -> str:
    if device is not None:
        return device.strip().lower() or "cpu"
    aux = (settings.asr_auxiliary_device or "cpu").strip().lower()
    return aux if aux in {"dml", "directml"} else "cpu"


def _load_model(*, threads: int | None = None, device: str | None = None) -> SileroVADSequence | _NativeSequence:
    """加载受 ``Performance Governor`` 线程与 DirectML 策略管控的 ONNX VAD 会话。"""
    effective_threads = governed_onnx_threads(max_threads=4) if threads is None else max(1, int(threads))
    effective_device = _effective_vad_device(device)
    backend = dispatcher.get_backend()
    key = (effective_threads, effective_device, backend)
    cached = _session_cache.get(key)
    if cached is not None:
        return cached
    raw_session, provider = create_governed_onnx_session(
        _silero_sequence_onnx_path(),
        preferred_device=effective_device,
        explicit_threads=effective_threads,
    )
    session = _DirectMLSession(raw_session) if provider == "DmlExecutionProvider" else raw_session
    model = _NativeSequence(session) if backend == "Rust" else _build_governed_silero_sequence(session)
    if len(_session_cache) >= _MAX_CACHED_SESSIONS:
        _session_cache.pop(next(iter(_session_cache)))
    _session_cache[key] = model
    return model


def speech_spans(
    samples: NDArray[np.float32],
    *,
    max_seconds: float = float("inf"),
    min_speech_ms: int = 0,
    device: str | None = None,
) -> list[tuple[int, int]]:
    """使用受控 ONNX Runtime Silero 序列模型返回音频内的人声采样区间。"""
    with _load_lock:
        model = _load_model(device=device)
    if isinstance(model, _NativeSequence):
        audio = np.asarray(samples)
        while audio.ndim > 1 and audio.shape[0] == 1:
            audio = audio[0]
        if audio.ndim > 1:
            raise ValueError("Silero 需要单声道音频")
        probs = model.audio_forward(audio.reshape(-1))
        return dispatcher.require_native_backend().silero_spans(
            probs.tobytes(), audio.size, max_seconds, min_speech_ms, _SILENCE_THRESHOLD
        )
    from silero_vad.sequence_vad import get_speech_timestamps_sequence

    spans = get_speech_timestamps_sequence(
        samples,
        model,
        sampling_rate=16000,
        return_seconds=False,
        min_speech_duration_ms=min_speech_ms,
        min_silence_duration_ms=2000,
        speech_pad_ms=400,
        max_speech_duration_s=max_seconds,
    )
    return [(span["start"], span["end"]) for span in spans]
