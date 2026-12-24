# ruff: noqa: D100
from __future__ import annotations

import importlib.resources
import tempfile
import wave
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, BinaryIO

import numpy as np

from app.analysis.transcription.onnx_runtime import create_governed_onnx_session, governed_onnx_threads
from app.core.config import settings

if TYPE_CHECKING:
    import onnxruntime as ort
    from numpy.typing import NDArray
    from silero_vad.sequence_vad import SileroVADSequence

_load_lock = Lock()
_BLOCK_FRAMES = 16_000 * 60
_MAX_CACHED_SESSIONS = 4
_session_cache: dict[tuple[int, str], SileroVADSequence] = {}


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
    resource = importlib.resources.files("silero_vad.data").joinpath("silero_vad_16k_sequence.onnx")
    return Path(str(resource))


def _build_governed_silero_sequence(session: ort.InferenceSession) -> SileroVADSequence:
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


def _load_model(*, threads: int | None = None, device: str | None = None) -> SileroVADSequence:
    """加载免 PyTorch 依赖、受 ``Performance Governor`` 线程与 DirectML 策略管控的 ONNX VAD 会话。"""
    effective_threads = governed_onnx_threads(max_threads=4) if threads is None else max(1, int(threads))
    effective_device = _effective_vad_device(device)
    key = (effective_threads, effective_device)
    cached = _session_cache.get(key)
    if cached is not None:
        return cached
    session, _provider = create_governed_onnx_session(
        _silero_sequence_onnx_path(),
        preferred_device=effective_device,
        explicit_threads=effective_threads,
    )
    model = _build_governed_silero_sequence(session)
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
    """使用免 Torch 的受控 ONNX Runtime Silero 序列模型返回音频内的人声采样区间。"""
    with _load_lock:
        model = _load_model(device=device)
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
