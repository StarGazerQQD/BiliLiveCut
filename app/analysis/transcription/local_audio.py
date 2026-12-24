# ruff: noqa: D100
from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

import numpy as np

from app.analysis import asr_metrics
from app.analysis.transcription import vad
from app.analysis.transcription.audio_normalization import NormalizedAudioBuffer, inspect_pcm_audio
from app.analysis.transcription.models import ASRTranscriptResult
from app.analysis.transcription.progress import report_progress
from app.analysis.transcription.speech_evidence import confirmed_no_speech
from app.core import resource_governor
from app.core.asr_failures import ASRRequestError
from app.core.config import settings

if TYPE_CHECKING:
    from numpy.typing import NDArray


class BatchMemoryError(RuntimeError):
    """模型已加载，但批量推理时设备内存不足。"""


@contextmanager
def batch_memory_guard() -> Iterator[None]:
    """只将批量推理的内存错误交给逐窗重试，保留加载失败和单窗错误。"""
    import torch

    try:
        yield
    except torch.cuda.OutOfMemoryError as exc:
        raise BatchMemoryError("ASR 批量推理内存不足") from exc


@dataclass(frozen=True, slots=True)
class SpeechChunkSpec:
    """单个待识别语音窗口在原始时间轴上的采样区间与顺序索引。"""

    index: int
    begin: int
    stop: int
    start_s: float
    end_s: float

    @property
    def sample_len(self) -> int:
        """返回当前语音切片的采样点数。"""
        return self.stop - self.begin


def build_duration_bucketed_batches(
    chunks: Sequence[SpeechChunkSpec],
    batch_size: int,
) -> list[list[SpeechChunkSpec]]:
    """按近似时长分桶切分批次以减少 GPU padding 浪费；``batch_size <= 1`` 时保持原时间顺序。"""
    eff_batch = max(1, int(batch_size))
    if eff_batch <= 1 or len(chunks) <= 1:
        return [[chunk] for chunk in chunks]
    ordered = sorted(chunks, key=lambda item: (item.sample_len, item.index))
    return [ordered[pos : pos + eff_batch] for pos in range(0, len(ordered), eff_batch)]


def sample_windows(begin: int, end: int, limit: int) -> Iterator[tuple[int, int]]:
    """按 16 kHz 采样点切窗，末尾不足 250 ms 时与前一窗重新均分，保持上限和原时间轴。"""
    if limit <= 0:
        raise ValueError("识别窗口长度必须为正数")
    while begin < end:
        stop = min(begin + limit, end)
        if 0 < end - stop < min(4000, limit):
            stop = begin + (end - begin) // 2
        yield begin, stop
        begin = stop


def frame_input(samples: NDArray[np.float32]) -> NDArray[np.float32]:
    """独立短片不足一帧时仅给模型输入补零，时间和采样证据仍以原片为准。"""
    if len(samples) < 400:
        return np.pad(samples, (0, 400 - len(samples)))
    # SDK 可能原地修改输入，失败后重试必须能从内存缓冲区或可写映射重新取得原始采样。
    return samples.copy(order="C")


def _stage_batch_slices(
    samples: NDArray[np.float32],
    batch: Sequence[SpeechChunkSpec],
) -> list[tuple[NDArray[np.float32], float, float]]:
    """在后台生产者线程中预先物化下一批次的连续 ``float32`` 切片。"""
    return [
        (
            frame_input(samples[spec.begin : spec.stop]),
            spec.start_s,
            spec.end_s,
        )
        for spec in batch
    ]


def transcribe_local_audio(
    path: str,
    *,
    backend: str,
    model_id: str,
    revision: str,
    decode: Callable[[NDArray[np.float32], float, float], ASRTranscriptResult],
    decode_batch: Callable[[Sequence[tuple[NDArray[np.float32], float, float]]], list[ASRTranscriptResult]]
    | None = None,
    memory_audio: NormalizedAudioBuffer | None = None,
) -> ASRTranscriptResult:
    """按源文件采样点识别所有人声区间，采用时长分桶动态批处理、双缓冲预取与占空比节流。"""
    if memory_audio is not None:
        evidence = memory_audio.evidence
        samples = memory_audio.samples
    else:
        evidence = inspect_pcm_audio(path)
        samples = vad.read_pcm(path)
    if len(samples) != evidence.sample_count:
        raise ValueError("读取音频期间 PCM 样本数发生变化")
    started = time.monotonic()
    limit = settings.asr_vad_max_segment_s * evidence.sample_rate
    if settings.asr_vad_enabled:
        report_progress("vad", backend=backend, duration_s=evidence.duration_s, samples=len(samples))
        spans = vad.speech_spans(samples, max_seconds=settings.asr_vad_max_segment_s, min_speech_ms=150)
    else:
        spans = [(0, len(samples))]
    if not spans:
        result = confirmed_no_speech(evidence, "silero-vad")
        result.model_id, result.model_revision = "snakers4/silero-vad", "6.3"
        result.model_source, result.loaded_from = "local", "silero_vad.data/silero_vad_16k_sequence.onnx"
        result.primary_status = "not_run"
    else:
        chunk_specs: list[SpeechChunkSpec] = []
        previous_end = 0
        for left, right in spans:
            if not 0 <= previous_end <= left < right <= len(samples):
                raise ValueError("Silero 返回了无效的人声采样范围")
            previous_end = right
            for begin, stop in sample_windows(left, right, limit):
                chunk_specs.append(
                    SpeechChunkSpec(
                        index=len(chunk_specs),
                        begin=begin,
                        stop=stop,
                        start_s=begin / evidence.sample_rate,
                        end_s=stop / evidence.sample_rate,
                    )
                )

        budget = resource_governor.current_budget()
        eff_batch_size = max(1, int(budget.asr_batch_size)) if decode_batch is not None else 1
        batches = build_duration_bucketed_batches(chunk_specs, eff_batch_size)
        ordered_chunks: list[ASRTranscriptResult | None] = [None] * len(chunk_specs)
        calls = 0
        single_only = False

        def _run_batch(
            batch_specs: Sequence[SpeechChunkSpec],
            staged_items: Sequence[tuple[NDArray[np.float32], float, float]],
        ) -> float:
            nonlocal calls
            calls += 1
            call_started = time.monotonic()
            succeeded = False
            try:
                if decode_batch is not None and len(staged_items) > 1:
                    batch_outputs = decode_batch(staged_items)
                else:
                    batch_outputs = [decode(arr, s_t, e_t) for arr, s_t, e_t in staged_items]
                if len(batch_outputs) != len(batch_specs):
                    raise RuntimeError(
                        f"ASRBatchMismatch: {backend} 期望返回 {len(batch_specs)} 条分片结果，实际 {len(batch_outputs)}"
                    )
                for spec, chunk_res in zip(batch_specs, batch_outputs, strict=True):
                    ordered_chunks[spec.index] = chunk_res
                succeeded = True
                return time.monotonic() - call_started
            finally:
                asr_metrics.record_backend_call(backend, time.monotonic() - call_started, success=succeeded)

        def _consume_staged(
            batch_specs: Sequence[SpeechChunkSpec],
            staged_items: Sequence[tuple[NDArray[np.float32], float, float]],
        ) -> float:
            nonlocal single_only
            if len(batch_specs) == 1:
                return _run_batch(batch_specs, staged_items)
            if not single_only:
                try:
                    return _run_batch(batch_specs, staged_items)
                except BatchMemoryError:
                    single_only = True
                    report_progress("batch_oom_retry", backend=backend, batch_size=len(batch_specs))
                # 退出异常作用域释放设备张量后，仅重新准备失败批次，后续批次沿用预取数据。
                staged_items = _stage_batch_slices(samples, batch_specs)
            elapsed = 0.0
            for index, (spec, item) in enumerate(zip(batch_specs, staged_items, strict=True)):
                if index:
                    resource_governor.throttle_gpu_duty_cycle(elapsed)
                elapsed = _run_batch([spec], [item])
            return elapsed

        if len(batches) <= 1:
            if batches:
                first_staged = _stage_batch_slices(samples, batches[0])
                _consume_staged(batches[0], first_staged)
        else:
            # 双缓冲生产者-消费者：GPU 推理当前 batch 时，后台线程并行预切并物化下一 batch 连续内存块
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="blc-asr-stage") as stager:
                next_future: Future[list[tuple[NDArray[np.float32], float, float]]] | None = stager.submit(
                    _stage_batch_slices,
                    samples,
                    batches[0],
                )
                for batch_idx, cur_batch in enumerate(batches):
                    assert next_future is not None
                    cur_staged = next_future.result()
                    next_future = (
                        stager.submit(_stage_batch_slices, samples, batches[batch_idx + 1])
                        if batch_idx + 1 < len(batches)
                        else None
                    )
                    batch_elapsed = _consume_staged(cur_batch, cur_staged)
                    if batch_idx + 1 < len(batches):
                        resource_governor.throttle_gpu_duty_cycle(batch_elapsed)

        result = ASRTranscriptResult(text="", backend=backend, audio_duration=evidence.duration_s)
        texts: list[str] = []
        languages: set[str | None] = set()
        empty_windows: list[dict[str, float]] = []
        for spec, item in zip(chunk_specs, ordered_chunks, strict=True):
            assert item is not None
            if not item.text.strip():
                empty_windows.append({"start_s": spec.start_s, "end_s": spec.end_s})
                continue
            texts.append(item.text.strip())
            languages.add(item.language)
            result.segments.extend(item.segments)
        if not texts:
            raise ASRRequestError(f"ASREmptyOutput: {backend} 全部 {len(chunk_specs)} 个识别窗口均返回空文本")
        if empty_windows:
            result.metadata["asr_empty_windows"] = empty_windows
        result.text = result.base_text = result.final_text = "\n".join(texts)
        result.language = next(iter(languages)) if len(languages) == 1 else None
        result.metadata["audio_evidence"] = asdict(evidence)
        result.metadata["asr_batch_size"] = eff_batch_size
        result.metadata["asr_batches_executed"] = calls
        if single_only:
            result.metadata["asr_batch_oom_fallback"] = True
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
