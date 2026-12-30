# ruff: noqa: D100

from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from app.accelerators.dispatcher import get_backend, levenshtein_distance, nano_word_ends, review_text_statistics
from app.analysis.asr_metrics import measure_time
from app.analysis.model_pool import model_pool
from app.analysis.transcription.models import (  # single source of truth — no duplicates
    ASRSegmentResult,
    ASRTranscriptResult,
    EmotionEvent,
    Word,
)
from app.core import resource_governor
from app.core.asr_devices import confirm_torch_model_device, require_torch_device
from app.core.cancellation import OperationCancelledError
from app.core.config import settings
from app.core.process_control import ProcessCancelledError

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    from app.analysis.transcription.audio_normalization import NormalizedAudioBuffer

# ═══════════════════════════════════════════════════════════
# 工具函数
# ═══════════════════════════════════════════════════════════


def _compute_real_time_factor(inference_s: float, audio_s: float) -> float | None:
    """计算实时因子 RTF。"""
    if audio_s <= 0:
        return None
    return round(inference_s / audio_s, 4)


def _nano_words(timestamps: object, text: str, start: float, end: float) -> list[Word]:
    """只采用与最终正文对应、坐标可映射回原片的 Nano 对齐结果。"""
    if not isinstance(timestamps, list):
        return []
    words: list[Word] = []
    for item in timestamps:
        if not isinstance(item, dict):
            return []
        token, left, right = item.get("token"), item.get("start_time"), item.get("end_time")
        if (
            not isinstance(token, str)
            or not token.strip()
            or type(left) not in (float, int)
            or type(right) not in (float, int)
            or not 0 <= left <= right <= end - start
            or (words and start + left < words[-1].start)
        ):
            return []
        words.append(Word(token, start + left, start + right))
    aligned = "".join(word.word for word in words)
    return words if "".join(aligned.split()) == "".join(text.split()) else []


def _assign_nano_words(segments: list[ASRSegmentResult], words: list[Word]) -> None:
    """按原始词序分配一次，跨句词保留完整的模型时间。"""
    if len(words) >= 128 and get_backend() == "Rust":
        ends = nano_word_ends([s.text for s in segments], [w.word for w in words])
        if ends is not None:
            first = 0
            for segment, end in zip(segments, ends, strict=True):
                segment.words.extend(words[first:end])
                first = end
            return
    phrases = ["".join(segment.text.split()) for segment in segments]
    tokens = ["".join(word.word.split()) for word in words]
    exact = "".join(phrases) == "".join(tokens)
    index = offset = 0
    boundary = len(phrases[0])
    for word, token in zip(words, tokens, strict=True):
        while index + 1 < len(segments):
            if exact:
                if offset < boundary:
                    break
            elif word.start < segments[index + 1].start:
                break
            index += 1
            boundary += len(phrases[index])
        segments[index].words.append(word)
        offset += len(token)


def _reported_confidence(value: object) -> float | None:
    """保留模型提供的有限置信度数值。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _normalize_confidence_sentence(sentence: dict[str, object]) -> float | None:
    """将实际提供的有限数值映射到统一置信度范围。"""
    confidence = _reported_confidence(sentence.get("confidence"))
    return max(0.0, min(1.0, confidence)) if confidence is not None else None


class FunASRBackend:
    """使用 Nano 识别语音，并根据配置收集 SenseVoice 辅助特征。"""

    MODEL_ID_SENSEVOICE = "iic/SenseVoiceSmall"
    MODEL_ID_NANO = "FunAudioLLM/Fun-ASR-Nano-2512"
    _REVISION_SENSEVOICE = "7bf452403abd7353a300cd760f7adae7701c92c1"
    _REVISION_NANO = "05201c46f1c38592b1567f857c0d56eab3d0d8ef"

    def __init__(self, *, sensevoice: bool | None = None) -> None:
        self._models_dir = os.environ.get("BLC_MODELS_DIR", "")
        self._use_local_models = bool(self._models_dir)
        self._use_sensevoice = (
            sensevoice if sensevoice is not None else settings.asr_sensevoice
        ) and settings.asr_sensevoice_enabled

    @property
    def nano_identity(self) -> str:
        """Nano 本地模型来源与固定版本组成模型身份。"""
        return f"{self._models_dir or self.MODEL_ID_NANO}@{self.nano_revision}"

    @property
    def sensevoice_identity(self) -> str:
        """SenseVoice 本地模型来源与固定版本组成模型身份。"""
        return f"{self._models_dir or self.MODEL_ID_SENSEVOICE}@{self.sensevoice_revision}"

    @property
    def sensevoice_revision(self) -> str:
        """SenseVoice 独立 revision。"""
        return self._REVISION_SENSEVOICE or "master"

    @property
    def nano_revision(self) -> str:
        """Fun-ASR-Nano 独立 revision。"""
        return self._REVISION_NANO or "master"

    def _load_sensevoice(self) -> object:
        """加载 SenseVoice-Small (情感/笑声/音乐/事件检测)，支持本地 ONNX / DirectML 与 ModelScope。"""
        raw_device = settings.asr_auxiliary_device
        if self._use_local_models:
            sensevoice_dir = Path(self._models_dir) / "sensevoice"
            if not sensevoice_dir.is_dir():
                raise FileNotFoundError(f"请先安装可选的 SenseVoice-Small 模型：{sensevoice_dir}")
            from app.analysis.transcription.onnx_runtime import try_load_onnx_sensevoice

            onnx_loaded = try_load_onnx_sensevoice(sensevoice_dir, raw_device)
            if onnx_loaded is not None:
                return onnx_loaded

        device = "cpu" if raw_device.strip().lower() in {"dml", "directml"} else raw_device
        require_torch_device(device, role="auxiliary")
        try:
            from funasr import AutoModel
        except ImportError as exc:
            raise RuntimeError("需要安装 funasr。请执行: pip install funasr modelscope") from exc
        if self._use_local_models:
            sensevoice_path = str(Path(self._models_dir) / "sensevoice")
            logger.info("Loading SenseVoice-Small from local path: {}", sensevoice_path)
            model = AutoModel(
                model=sensevoice_path,
                device=device,
                hub="ms",
                disable_update=True,
            )
        else:
            model = AutoModel(
                model=self.MODEL_ID_SENSEVOICE,
                device=device,
                hub="ms",
                model_revision=self._REVISION_SENSEVOICE or None,
                disable_update=True,
            )
        confirm_torch_model_device(model, device, role="auxiliary")
        return model

    def _load_funasr(self) -> object:
        """在选定的主设备加载 Nano。"""
        device = settings.asr_primary_device
        require_torch_device(device, role="primary")
        from funasr import AutoModel

        if self._use_local_models:
            nano_path = str(Path(self._models_dir) / "funasr_nano")
            if not Path(nano_path).is_dir():
                raise FileNotFoundError(f"缺少 Fun-ASR-Nano-2512 模型：{nano_path}")
            model = AutoModel(
                model=nano_path,
                device=device,
                hub="ms",
                disable_update=True,
            )
        else:
            logger.info(
                "Loading Fun-ASR-Nano online revision={} max_segment={}s",
                self._REVISION_NANO or "master",
                settings.asr_vad_max_segment_s,
            )
            model = AutoModel(
                model=self.MODEL_ID_NANO,
                device=device,
                hub="ms",
                model_revision=self._REVISION_NANO or None,
                disable_update=True,
            )
        confirm_torch_model_device(model, device, role="primary")
        return model

    def transcribe(self, audio_path: str, initial_prompt: str | None = None) -> ASRTranscriptResult:
        """识别任意支持的媒体文件；零落盘解码为内存只读 PCM 缓冲区并共享给 VAD、主模型与辅助模型。"""
        from app.analysis.transcription.audio_normalization import decode_asr_audio_in_memory

        memory_audio = decode_asr_audio_in_memory(audio_path)
        return self.transcribe_funasr(audio_path, initial_prompt, memory_audio=memory_audio)

    def add_auxiliary(
        self,
        result: ASRTranscriptResult,
        audio_path: str,
        *,
        memory_audio: NormalizedAudioBuffer | None = None,
    ) -> None:
        """为主转写附加选装信号，并分别记录关闭、失败及可用状态。"""
        if not self._use_sensevoice:
            result.metadata["sensevoice_status"] = "disabled"
            return
        try:
            result.emotions = self._detect_auxiliary(audio_path, memory_audio=memory_audio)
        except (OperationCancelledError, ProcessCancelledError):
            raise
        except (OSError, RuntimeError, ValueError, ImportError) as exc:
            result.metadata["sensevoice_status"] = "unavailable"
            result.metadata["sensevoice_error_type"] = type(exc).__name__
            logger.warning("SenseVoice 辅助检测不可用: {}", type(exc).__name__)
        else:
            result.metadata["sensevoice_status"] = "available"

    def _detect_auxiliary(
        self,
        audio_path: str,
        *,
        memory_audio: NormalizedAudioBuffer | None = None,
    ) -> list[EmotionEvent]:
        """从识别窗口的原生标签提取事件，优先复用零落盘内存音频缓冲区。"""
        from app.analysis.transcription.local_audio import frame_input, sample_windows

        if memory_audio is not None:
            samples = memory_audio.samples
        else:
            from app.analysis.transcription.vad import read_pcm

            samples = read_pcm(audio_path)
        window = settings.asr_vad_max_segment_s * 16000
        events: list[EmotionEvent] = []
        tags = {
            "BGM": "music",
            "Singing": "singing",
            "Laughter": "laughter",
            "Applause": "applause",
            "HAPPY": "emotion:HAPPY",
            "SAD": "emotion:SAD",
            "ANGRY": "emotion:ANGRY",
            "FEARFUL": "emotion:FEARFUL",
            "DISGUSTED": "emotion:DISGUSTED",
            "SURPRISED": "emotion:SURPRISED",
        }
        with model_pool.use("auxiliary", self.sensevoice_identity, self._load_sensevoice) as sv:
            for start, stop in sample_windows(0, len(samples), window):
                win_t0 = time.monotonic()
                with measure_time("sensevoice_generate"):
                    response = sv.generate(input=frame_input(samples[start:stop]), language="auto")
                win_elapsed = time.monotonic() - win_t0
                if (
                    not isinstance(response, list)
                    or len(response) != 1
                    or not isinstance(response[0], dict)
                    or not isinstance(response[0].get("text"), str)
                ):
                    raise ValueError("SenseVoice 未返回可解析的标签结果")
                for label in dict.fromkeys(re.findall(r"<\|([^|<>]+)\|>", response[0]["text"])):
                    if label in tags:
                        events.append(EmotionEvent(tags[label], start / 16000, stop / 16000))
                if stop < len(samples):
                    resource_governor.throttle_gpu_duty_cycle(win_elapsed)
        return events

    def _parse_nano_output(
        self,
        res: object,
        *,
        start: float,
        end: float,
        measured_duration: float,
        elapsed: float,
    ) -> ASRTranscriptResult:
        if not isinstance(res, dict) or not isinstance(res.get("text", ""), str):
            raise ValueError("Nano 返回了无效的转写文本")
        text = res.get("text", "").strip()
        language = res.get("language")
        if language is not None and not isinstance(language, str):
            raise ValueError("Nano 返回了无效的语言字段")
        if language is not None:
            language = language.strip() or None
        char_conf = _reported_confidence(res.get("confidence"))
        norm_conf = _normalize_confidence_sentence(res)

        segments: list[ASRSegmentResult] = []
        sentences = res.get("sentence_info", []) or []
        for sentence in sentences:
            if not isinstance(sentence, dict):
                continue
            if not isinstance(sentence.get("text", ""), str):
                raise ValueError("Nano 返回了无效的句级文本")
            sentence_text = sentence.get("text", "").strip()
            if not sentence_text:
                continue
            left, right = sentence.get("start"), sentence.get("end")
            has_timing = left is not None and right is not None
            if has_timing and (
                type(left) not in (float, int)
                or type(right) not in (float, int)
                or not 0 <= left <= right <= measured_duration * 1000 + 1
            ):
                raise ValueError("Nano 返回了无效的句级时间范围")
            sentence_start = left / 1000 if has_timing else 0.0
            sentence_end = min(measured_duration, right / 1000) if has_timing else measured_duration
            sentence_conf = _reported_confidence(sentence.get("confidence"))
            sentence_norm = _normalize_confidence_sentence(sentence)
            segments.append(
                ASRSegmentResult(
                    start=start + sentence_start,
                    end=start + sentence_end,
                    text=sentence_text,
                    raw_confidence=sentence_conf,
                    confidence_type="nano-sentence-confidence" if sentence_conf is not None else None,
                    normalized_confidence=sentence_norm,
                    confidence_available=sentence_norm is not None,
                    language=language,
                    metadata={"timestamp_source": "provider" if has_timing else "estimated_chunk"},
                )
            )

        if not text and segments:
            text = "".join(segment.text for segment in segments)
        if not text and "text" not in res:
            raise ValueError("Nano 返回了无效的转写文本")
        words = _nano_words(res.get("timestamps"), text, start, end)
        if segments and words:
            _assign_nano_words(segments, words)
        if text and not segments:
            segments.append(
                ASRSegmentResult(
                    start=start,
                    end=end,
                    text=text,
                    raw_confidence=char_conf,
                    confidence_type="nano-char-confidence" if char_conf is not None else None,
                    normalized_confidence=norm_conf,
                    confidence_available=norm_conf is not None,
                    language=language,
                    words=words,
                )
            )

        return ASRTranscriptResult(
            text=text,
            segments=segments,
            backend="funasr-nano",
            model_id=self.MODEL_ID_NANO,
            model_revision=self.nano_revision,
            inference_duration=elapsed,
            audio_duration=measured_duration,
            real_time_factor=_compute_real_time_factor(elapsed, measured_duration),
            language=language,
        )

    def _transcribe_funasr_audio(
        self,
        audio_path: str | NDArray[np.float32],
        start: float,
        end: float,
        *,
        audio_duration: float | None = None,
        hotword: str | None = None,
    ) -> ASRTranscriptResult:
        """执行一次 Fun-ASR-Nano 音频识别。"""
        import torch

        measured_duration = audio_duration if audio_duration is not None else end - start
        t0 = time.time()
        generate_kwargs: dict[str, object] = {
            "input": [audio_path if isinstance(audio_path, str) else torch.from_numpy(audio_path)],
            "cache": {},
            "batch_size": 1,
            "batch_size_s": 0,
            "sentence_timestamp": True,
        }
        if hotword:
            generate_kwargs["hotwords"] = [term.strip() for term in hotword.split(",") if term.strip()]
        with model_pool.use("primary", self.nano_identity, self._load_funasr) as model:
            with measure_time("funasr_nano_generate"):
                result = model.generate(**generate_kwargs)
        elapsed = time.time() - t0
        logger.info("Fun-ASR-Nano 转写完成, 耗时 {:.1f}s", elapsed)

        if not isinstance(result, list) or len(result) > 1:
            raise ValueError("Nano 每个识别区间应返回一条结果")
        if not result:
            return ASRTranscriptResult(
                text="",
                backend="funasr-nano",
                model_id=self.MODEL_ID_NANO,
                model_revision=self.nano_revision,
                inference_duration=elapsed,
                audio_duration=measured_duration,
                real_time_factor=_compute_real_time_factor(elapsed, measured_duration),
            )
        return self._parse_nano_output(
            result[0],
            start=start,
            end=end,
            measured_duration=measured_duration,
            elapsed=elapsed,
        )

    def _transcribe_funasr_batch(
        self,
        items: Sequence[tuple[str | NDArray[np.float32], float, float]],
        *,
        hotword: str | None = None,
    ) -> list[ASRTranscriptResult]:
        """按 ``Performance Governor`` 批大小一次性提交多个近似时长语音切片，减少核启动与 Python 调度开销。"""
        if not items:
            return []
        if len(items) == 1:
            sample_in, s_t, e_t = items[0]
            return [
                self._transcribe_funasr_audio(
                    sample_in,
                    s_t,
                    e_t,
                    audio_duration=e_t - s_t,
                    hotword=hotword,
                )
            ]

        import torch

        from app.analysis.transcription.local_audio import batch_memory_guard

        hotwords_list = [term.strip() for term in hotword.split(",") if term.strip()] if hotword else None
        tensors = [item if isinstance(item, str) else torch.from_numpy(item) for item, _s, _e in items]
        generate_kwargs: dict[str, object] = {
            "input": tensors,
            "cache": {},
            "batch_size_s": 0,
            "batch_size": len(items),
            "sentence_timestamp": True,
        }
        if hotwords_list:
            generate_kwargs["hotwords"] = hotwords_list

        t0 = time.time()
        with model_pool.use("primary", self.nano_identity, self._load_funasr) as model:
            with batch_memory_guard(), measure_time("funasr_nano_generate"):
                raw_result = model.generate(**generate_kwargs)
        elapsed = time.time() - t0

        if not isinstance(raw_result, list) or len(raw_result) != len(items):
            raise ValueError("Nano 批量识别返回条数与输入不一致")

        logger.info("Fun-ASR-Nano 批量转写完成 (batch={}), 耗时 {:.1f}s", len(items), elapsed)
        per_item_elapsed = elapsed / len(items)
        return [
            self._parse_nano_output(
                res_obj,
                start=s_t,
                end=e_t,
                measured_duration=e_t - s_t,
                elapsed=per_item_elapsed,
            )
            for res_obj, (_inp, s_t, e_t) in zip(raw_result, items, strict=True)
        ]

    def transcribe_funasr(
        self,
        audio_path: str,
        initial_prompt: str | None = None,
        *,
        memory_audio: NormalizedAudioBuffer | None = None,
    ) -> ASRTranscriptResult:
        """使用 Fun-ASR-Nano 作为整段音频的主识别引擎。

        :param audio_path: 音频文件路径。
        :param initial_prompt: 逗号分隔的房间级热词，传给 Nano 的 ``hotwords`` 参数。
        :param memory_audio: 可选的零落盘内存音频缓冲区，避免重复磁盘读取与临时 memmap。
        :returns: 带主引擎 provenance 与可选 SenseVoice 特征的统一结果。
        """
        from app.analysis.transcription.local_audio import transcribe_local_audio

        result = transcribe_local_audio(
            audio_path,
            backend="funasr-nano",
            model_id=self.MODEL_ID_NANO,
            revision=self.nano_revision,
            decode=lambda samples, start, end: self._transcribe_funasr_audio(
                samples, start, end, audio_duration=end - start, hotword=initial_prompt
            ),
            decode_batch=lambda batch_items: self._transcribe_funasr_batch(batch_items, hotword=initial_prompt),
            memory_audio=memory_audio,
        )
        if result.metadata["primary_invoked"]:
            result.model_catalog_id = "funasr_nano"
            result.model_source = "local" if self._use_local_models else "online"
            result.loaded_from = (
                str(Path(self._models_dir) / "funasr_nano") if self._use_local_models else self.MODEL_ID_NANO
            )

        self.add_auxiliary(result, audio_path, memory_audio=memory_audio)
        return result

    def transcribe_segment(self, audio_path: str, start: float, end: float) -> ASRTranscriptResult:
        """识别已截取的音频，保留原始时间轴上的起止时间。"""
        return self._transcribe_funasr_audio(audio_path, start, end)


def _compute_review_risk_score(
    segment: ASRSegmentResult,
    hotwords: list[str] | None = None,
) -> tuple[float, list[str]]:
    """计算句子的复核风险评分 (0-1), 越高越需要复核。

    综合信号:
    1. 置信度缺失或极低
    2. 空文本或极短
    3. 文本与音频时长比异常
    4. 重复字符/短语比例过高
    5. 乱码/非预期符号
    6. 热词冲突检测

    :param segment: 句子级 ASR 结果。
    :param hotwords: 房间热词列表。
    :returns: ``(risk_score, reasons)``。
    """
    risk = 0.0
    reasons: list[str] = []

    # 1) 置信度
    if not segment.confidence_available:
        risk += 0.15
        reasons.append("confidence_unavailable")
    elif segment.normalized_confidence is not None:
        conf_risk = max(0.0, 1.0 - segment.normalized_confidence)
        if conf_risk > 0.3:
            risk += conf_risk * 0.5
            reasons.append(f"low_confidence({segment.normalized_confidence:.2f})")

    # 2) 空文本或极短
    text = segment.text.strip()
    if not text:
        risk += 0.5
        reasons.append("empty_text")
    elif len(text) <= 2:
        risk += 0.3
        reasons.append("very_short_text")

    # 3) 文本与音频时长比异常
    duration = segment.end - segment.start
    if duration > 0.5 and len(text) > 0:
        chars_per_sec = len(text) / duration
        if chars_per_sec < 0.5:  # 很长的时间只有很少的字
            risk += 0.3
            reasons.append(f"low_chars_per_sec({chars_per_sec:.1f})")
        elif chars_per_sec > 20:  # 很短时间有大量字
            risk += 0.2
            reasons.append(f"high_chars_per_sec({chars_per_sec:.1f})")

    unique_count, non_cjk, conflicting_hotword = review_text_statistics(text, hotwords)

    # 4) 重复字符/短语
    if len(text) >= 4:
        unique_ratio = unique_count / len(text)
        if unique_ratio < 0.3:
            risk += 0.3
            reasons.append("high_repetition")

    # 5) 乱码/非预期符号
    if non_cjk > len(text) * 0.3:
        risk += 0.2
        reasons.append("possible_garbled")

    # 6) 热词冲突: 文本中包含热词前缀但整体不匹配
    if conflicting_hotword is not None:
        risk += 0.15
        reasons.append(f"hotword_conflict({conflicting_hotword}->{conflicting_hotword[0]})")

    return min(risk, 1.0), reasons


def _merge_review_text(
    base_text: str,
    review_text: str,
    risk_score: float,
    hotwords: list[str] | None = None,
) -> tuple[str, str, list[str]]:
    """合并基础文本和复核文本, 返回 (final_text, decision, reasons)。

    规则:
    1. review 为空 → keep base
    2. 编辑距离 < 20% → keep base
    3. 热词命中差异 → 选含热词的
    4. 语义变化 > 50% (编辑距离比) → 标记人工确认
    5. 其他 → use review

    :param base_text: 原始识别文本。
    :param review_text: Fun-ASR-Nano 复核文本。
    :param risk_score: 复核风险评分。
    :param hotwords: 房间热词列表。
    :returns: ``(final_text, decision, reasons)``。
    """
    base = base_text.strip()
    review = review_text.strip()
    reasons: list[str] = []

    if not review:
        return base, "keep_base", ["review_empty"]

    # 计算编辑距离
    edit_dist = _levenshtein_distance(base, review)
    max_len = max(len(base), len(review), 1)
    edit_ratio = edit_dist / max_len

    if edit_ratio < 0.2:
        return base, "keep_base", [f"low_edit_distance({edit_ratio:.2f})"]

    # 热词命中差异
    if hotwords:
        base_hits = [hw for hw in hotwords if hw in base]
        review_hits = [hw for hw in hotwords if hw in review]
        if review_hits and not base_hits:
            reasons.append("review_has_hotwords")
            return review, "use_review", reasons
        if base_hits and not review_hits:
            reasons.append("base_has_hotwords")
            return base, "keep_base", reasons

    # 语义变化过大 → 人工确认
    if edit_ratio > 0.5:
        reasons.append(f"high_edit_distance({edit_ratio:.2f})")
        return base, "manual_review_needed", reasons

    # 默认: 采用复核文本
    reasons.append(f"accept_review(edit_distance={edit_ratio:.2f})")
    return review, "use_review", reasons


def _levenshtein_distance(a: str, b: str) -> int:
    """计算编辑距离。"""
    return levenshtein_distance(a, b)
