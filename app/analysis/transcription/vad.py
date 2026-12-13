# ruff: noqa: D100
from __future__ import annotations

import tempfile
import wave
from functools import cache
from threading import Lock
from typing import TYPE_CHECKING, BinaryIO

import numpy as np

if TYPE_CHECKING:
    from numpy.typing import NDArray
    from silero_vad.sequence_vad import SileroVADSequence

_load_lock = Lock()
_BLOCK_FRAMES = 16_000 * 60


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


@cache
def _load_model() -> SileroVADSequence:
    import torch

    # Silero 在首次导入时改动 Torch 的全局线程数；主转写沿用用户的设置。
    thread_count = torch.get_num_threads()
    try:
        from silero_vad import load_silero_vad
    finally:
        if torch.get_num_threads() != thread_count:
            torch.set_num_threads(thread_count)
    return load_silero_vad(sequence=True, sampling_rate=16000)


def speech_spans(samples: NDArray[np.float32], *, max_seconds: float = float("inf")) -> list[tuple[int, int]]:
    """用随包的 CPU Silero 模型返回本次音频内的人声采样范围。"""
    with _load_lock:
        model = _load_model()
    from silero_vad.sequence_vad import get_speech_timestamps_sequence

    spans = get_speech_timestamps_sequence(
        samples,
        model,
        sampling_rate=16000,
        return_seconds=False,
        min_speech_duration_ms=0,
        min_silence_duration_ms=2000,
        speech_pad_ms=400,
        max_speech_duration_s=max_seconds,
    )
    return [(span["start"], span["end"]) for span in spans]
