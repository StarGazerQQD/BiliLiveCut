# ruff: noqa: D100
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict
from typing import TYPE_CHECKING

from app.analysis import asr_metrics
from app.analysis.transcription.audio_normalization import NormalizedAudioBuffer, inspect_pcm_audio
from app.analysis.transcription.models import ASRTranscriptResult
from app.analysis.transcription.progress import report_progress
from app.analysis.transcription.speech_evidence import confirmed_no_speech
from app.analysis.transcription.vad import read_pcm, speech_spans
from app.core.config import settings

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray


def transcribe_local_audio(
    path: str,
    *,
    backend: str,
    model_id: str,
    revision: str,
    decode: Callable[[NDArray[np.float32], float, float], ASRTranscriptResult],
    memory_audio: NormalizedAudioBuffer | None = None,
) -> ASRTranscriptResult:
    """按源文件采样点识别所有人声区间，优先零拷贝共享内存音频缓冲区以避免临时文件与二次 memmap。"""
    if memory_audio is not None:
        evidence = memory_audio.evidence
        samples = memory_audio.samples
    else:
        evidence = inspect_pcm_audio(path)
        samples = read_pcm(path)
    if len(samples) != evidence.sample_count:
        raise ValueError("读取音频期间 PCM 样本数发生变化")
    started = time.monotonic()
    limit = settings.asr_vad_max_segment_s * evidence.sample_rate
    if settings.asr_vad_enabled:
        report_progress("vad", backend=backend, duration_s=evidence.duration_s, samples=len(samples))
        spans = speech_spans(samples, max_seconds=settings.asr_vad_max_segment_s)
    else:
        spans = [(0, len(samples))]
    if not spans:
        result = confirmed_no_speech(evidence, "silero-vad")
        result.model_id, result.model_revision = "snakers4/silero-vad", "6.3"
        result.model_source, result.loaded_from = "local", "silero_vad.data/silero_vad_16k_sequence.onnx"
        result.primary_status = "not_run"
    else:
        result = ASRTranscriptResult(text="", backend=backend, audio_duration=evidence.duration_s)
        texts: list[str] = []
        languages: set[str | None] = set()
        previous_end = 0
        for left, right in spans:
            if not 0 <= previous_end <= left < right <= len(samples):
                raise ValueError("Silero 返回了无效的人声采样范围")
            previous_end = right
            for begin in range(left, right, limit):
                stop = min(begin + limit, right)
                start_s, end_s = begin / evidence.sample_rate, stop / evidence.sample_rate
                call_started = time.monotonic()
                succeeded = False
                try:
                    chunk = decode(samples[begin:stop], start_s, end_s)
                    if not chunk.text.strip():
                        raise RuntimeError(f"ASREmptyOutput: {backend} 在 {start_s:.3f} 至 {end_s:.3f} 秒返回空文本")
                    succeeded = True
                finally:
                    asr_metrics.record_backend_call(backend, time.monotonic() - call_started, success=succeeded)
                texts.append(chunk.text.strip())
                languages.add(chunk.language)
                result.segments.extend(chunk.segments)
        result.text = result.base_text = result.final_text = "\n".join(texts)
        result.language = next(iter(languages)) if len(languages) == 1 else None
        result.metadata["audio_evidence"] = asdict(evidence)
        if settings.asr_vad_enabled:
            result.metadata.update(vad_backend="silero", vad_speech_segments=len(spans))
        result.model_id, result.model_revision = model_id, revision
        result.primary_status = "success"
    result.primary_backend = backend
    result.metadata["primary_invoked"] = bool(spans)
    result.inference_duration = time.monotonic() - started
    result.real_time_factor = result.inference_duration / evidence.duration_s
    asr_metrics.record_rtf(result.real_time_factor)
    return result
