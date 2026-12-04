# ruff: noqa: D100

from __future__ import annotations

import json
import os
import threading
from functools import lru_cache
from typing import TYPE_CHECKING

from loguru import logger

from app.analysis.transcription.audio_normalization import (
    normalized_asr_audio,
    normalized_asr_audio_window,
)
from app.analysis.transcription.backends import FunASRBackend
from app.analysis.transcription.models import (  # single source — no duplicates
    ASRTranscriptResult,
    TranscriberBackend,
    prompt_evidence,
    recognition_evidence,
)
from app.analysis.transcription.quality import (
    assess_transcript_quality,
    repair_local_decode_loop,
    transcript_quality_payload,
)
from app.analysis.transcription.qwen import QwenASRBackend
from app.analysis.transcription.speech_evidence import require_final_result
from app.analysis.transcription.timing import full_segment_timing, segment_clock_duration
from app.core.asr_failures import ASRDeviceError, ASRUnavailableError, permanent_device_error
from app.core.config import settings
from app.core.paths import resolve_storage_path
from app.core.runtime_settings import configured_task
from app.db.entities import RawSegment, SegmentStatus, Transcript
from app.db.session import get_session

if TYPE_CHECKING:
    from sqlmodel import Session

    from app.analysis.transcription.refinement import RefinementDraft
    from app.analysis.transcription.remote import RemoteCheckpoint


class ASRPipeline:
    """在标准化音频上执行所选主引擎，保留辅助信号和转写质量事实。"""

    def __init__(self, primary_backend: FunASRBackend | None = None) -> None:
        self._primary = primary_backend if primary_backend is not None else FunASRBackend()

    def transcribe(
        self,
        audio_path: str,
        initial_prompt: str | None = None,
    ) -> ASRTranscriptResult:
        """标准化媒体并通过所选主引擎转写。

        :param audio_path: 音频文件路径。
        :param initial_prompt: 热词引导。
        :returns: :class:`ASRTranscriptResult`。
        """
        with normalized_asr_audio(audio_path) as normalized_path:
            return self._transcribe_normalized(normalized_path, initial_prompt)

    def transcribe_window(
        self,
        audio_path: str,
        start_s: float,
        end_s: float,
        initial_prompt: str | None = None,
    ) -> ASRTranscriptResult:
        """优先识别源媒体中的一个热点局部窗口。

        本方法复用完整 production ASR 管线，只改变输入窗口；调用方负责将
        结果绑定到 HotspotEvent，后台完整转写仍由后续独立任务继续。
        """
        with normalized_asr_audio_window(audio_path, start_s, end_s) as normalized_path:
            return self._transcribe_normalized(normalized_path, initial_prompt)

    def _transcribe_normalized(
        self,
        audio_path: str,
        initial_prompt: str | None = None,
        *,
        checkpoint: RemoteCheckpoint | None = None,
    ) -> ASRTranscriptResult:
        """识别失败时保留当前引擎的异常，明确区分设备与内容问题。"""
        from app.analysis.transcription.remote import OpenAICompatibleBackend

        name = settings.asr_primary
        if name == "openai_compatible":
            result = OpenAICompatibleBackend().transcribe(audio_path, initial_prompt, checkpoint=checkpoint)
        elif name in ("funasr_nano", "qwen3_asr"):
            try:
                if name == "funasr_nano":
                    result = self._primary.transcribe_funasr(audio_path, initial_prompt)
                else:
                    result = QwenASRBackend().transcribe(audio_path, initial_prompt)
                    self._primary.add_auxiliary(result, audio_path)
            except ASRDeviceError as exc:
                if permanent_device_error(exc):
                    raise ASRUnavailableError(str(exc)) from exc
                raise
            if result.result_type == "speech":
                repair = repair_local_decode_loop(result.final_text or result.text)
                if repair.changed:
                    result.text = result.final_text = repair.text
                    result.metadata["repetition_repair"] = {
                        "applied": True,
                        "removed_characters": repair.removed_characters,
                        "original_ratio": round(repair.original_ratio, 4),
                    }
        else:
            raise ValueError(f"原配置的转写引擎 {name} 已退出支持，请在设置中重新选择主引擎")
        require_final_result(result)
        if result.result_type == "speech":
            quality = assess_transcript_quality(result.final_text or result.text)
            if not quality.usable:
                raise RuntimeError(f"ASRQualityError: {name} 输出不可用：{quality.reason}")
        return result


# ═══════════════════════════════════════════════════════════
# 全局 pipeline + transcribe_segment
# ═══════════════════════════════════════════════════════════


def get_default_pipeline() -> ASRPipeline:
    """按当前任务的模型配置指纹复用流水线。"""
    return _cached_pipeline(_pipeline_fingerprint())


def _pipeline_fingerprint() -> tuple[tuple[str, object], ...]:
    from app.core.runtime_settings import effective_settings

    return (("models_dir", os.environ.get("BLC_MODELS_DIR", "")),) + tuple(
        (key, value) for key, value in effective_settings().model_dump().items() if key.startswith("asr_")
    )


@lru_cache(maxsize=1)
def _cached_pipeline(fingerprint: tuple[tuple[str, object], ...]) -> ASRPipeline:
    """返回进程级缓存的默认 ASR 流水线。"""
    return ASRPipeline()


_task_pipeline_local = threading.local()


def get_task_pipeline() -> ASRPipeline:
    """返回任务线程专属的 ASR 流水线，避免 CUDA 并行共享模型竞态。"""
    from app.core.settings_store import asr_task_max_concurrency

    if asr_task_max_concurrency() <= 1:
        return get_default_pipeline()
    pipeline = getattr(_task_pipeline_local, "pipeline", None)
    fingerprint = _pipeline_fingerprint()
    if pipeline is None or getattr(_task_pipeline_local, "fingerprint", None) != fingerprint:
        pipeline = ASRPipeline()
        _task_pipeline_local.pipeline = pipeline
        _task_pipeline_local.fingerprint = fingerprint
    return pipeline


@configured_task
def transcribe_segment(
    segment_id: int,
    backend: TranscriberBackend | None = None,
) -> Transcript:
    """转写指定片段并把结果写入数据库 (V0.1.12.2: 记录完整追踪信息)。

    :param segment_id: raw_segments 主键。
    :param backend: 可选转写后端; 默认使用 ASRPipeline。
    :returns: 已写入的 :class:`Transcript`。
    :raises ValueError: 片段不存在时。
    """
    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        if segment is None:
            raise ValueError(f"片段不存在: id={segment_id}")
        file_path = segment.file_path
        from app.analysis.source_history import prompt_sources

        terms = _segment_hotwords(db, segment)
        initial_prompt = ", ".join(terms) or None
        hint_sources = prompt_sources(db, segment, terms)

    file_path = str(resolve_storage_path(file_path))
    logger.info("开始转写 segment={} -> {}", segment_id, file_path)

    if backend is not None:
        result = backend.transcribe(file_path, initial_prompt=initial_prompt)
    else:
        from app.analysis.transcription.isolated import IsolatedPipeline

        pipeline = IsolatedPipeline(context={"segment_id": segment_id, "entry": "transcribe_segment"})
        result = pipeline.transcribe(file_path, initial_prompt=initial_prompt)
    from app.analysis.transcription.speech_evidence import require_final_result

    require_final_result(result)

    # 应用房间级 aliases 纠错
    from app.analysis.room_config import apply_aliases

    aliases = _segment_aliases(segment_id)
    text = apply_aliases(result.text, aliases)
    final_text = apply_aliases(result.final_text or result.text, aliases)
    result.final_text = final_text
    quality = assess_transcript_quality(final_text or text)
    if not quality.usable:
        logger.warning(
            "ASR 输出已按 degraded 证据落库，非语义热点分析继续: segment={} reason={}",
            segment_id,
            quality.reason,
        )
    refinement_draft = _refine_transcript_for_storage(final_text or text, target=f"segment:{segment_id}")
    refinement = refinement_draft.value
    display_text = refinement.clean_text if refinement is not None else (final_text or text)

    timing, words = full_segment_timing(
        result, segment.duration_s or segment_clock_duration(segment), final_text or text
    )
    words_json = json.dumps(words, ensure_ascii=False)

    # V0.1.12.2: 序列化辅助特征 + reviewed_segments
    auxiliary_payload = recognition_evidence(result)
    auxiliary_payload.update(prompt_evidence(result, terms, hint_sources, aliases))
    auxiliary_payload.update(asr_timing=timing, asr_quality=transcript_quality_payload(quality))
    auxiliary_json = json.dumps(auxiliary_payload, ensure_ascii=False) if auxiliary_payload else None

    # V0.1.12.2: 记录完整 ASR 追踪
    review_reasons_json = (
        json.dumps(
            result.review_reasons,
            ensure_ascii=False,
        )
        if result.review_reasons
        else None
    )

    avg_logprob_val: float | None = None
    if result.segments:
        first_seg = result.segments[0]
        if first_seg.confidence_type == "avg_logprob" and first_seg.raw_confidence is not None:
            avg_logprob_val = float(first_seg.raw_confidence)
        elif first_seg.normalized_confidence is not None:
            avg_logprob_val = first_seg.normalized_confidence

    transcript = Transcript(
        segment_id=segment_id,
        language=result.language,
        words_json=words_json,
        avg_logprob=avg_logprob_val,
        auxiliary_json=auxiliary_json,
        # V0.1.12.2 新增字段
        base_text=result.base_text or result.text,
        final_text=final_text or result.text,
        primary_backend=result.backend,
        primary_model_id=result.model_id,
        primary_model_revision=result.model_revision,
        review_backend=result.review_backend or None,
        fallback_backend=result.fallback_backend or None,
        review_triggered=result.review_triggered,
        review_risk_score=result.review_risk_score,
        review_reasons=review_reasons_json,
        final_text_source=result.final_text_source or "primary",
        inference_duration=result.inference_duration,
    )
    with get_session() as db:
        db.add(transcript)
        db.flush()
        db.refresh(transcript)
        from app.analysis.source_history import append_revision
        from app.analysis.transcription.refinement import store_refinement

        append_revision(db, transcript, "asr")
        store_refinement(db, transcript, refinement_draft)
        seg = db.get(RawSegment, segment_id)
        if seg is not None:
            seg.status = SegmentStatus.TRANSCRIBED
            db.add(seg)
        tid = transcript.id

    logger.info(
        "转写完成 segment={} transcript={} 字数={} 引擎={} review={}",
        segment_id,
        tid,
        len(display_text),
        result.backend,
        result.review_triggered,
    )
    return transcript


def _segment_hotwords(db: Session, segment: RawSegment) -> list[str]:
    """保留房间配置中的完整词条及顺序。"""
    from app.analysis.room_config import effective_hotwords, load_room_config
    from app.db.entities import LiveRoom, RecordingSession

    session = db.get(RecordingSession, segment.session_id) if segment.session_id else None
    if session is None:
        return []
    room = db.get(LiveRoom, session.room_id) if session.room_id else None
    if room is None:
        return []

    cfg = load_room_config(room)
    return effective_hotwords(cfg)


def _segment_aliases(segment_id: int) -> dict[str, str]:
    """按分段读取本次文本纠错采用的别名。"""
    from app.analysis.room_config import load_room_config
    from app.db.entities import LiveRoom, RawSegment, RecordingSession
    from app.db.session import get_session as _gs

    with _gs() as db:
        seg = db.get(RawSegment, segment_id)
        if seg is None:
            return {}
        session = db.get(RecordingSession, seg.session_id) if seg.session_id else None
        if session is None:
            return {}
        room = db.get(LiveRoom, session.room_id) if session.room_id else None
        if room is None:
            return {}
        cfg = load_room_config(room)

    aliases: dict[str, str] = cfg.get("aliases", {})
    return aliases


def _refine_transcript_for_storage(text: str, *, target: str | None = None) -> RefinementDraft:
    """生成可持久化的整理结果，关闭、失败及正文不可用分别记录。"""
    from app.analysis.transcription.refinement import compute_refinement

    return compute_refinement(text, target=target)
