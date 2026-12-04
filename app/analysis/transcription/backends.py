"""多引擎 ASR 流水线重构)。

架构:
    音频
    ├─ Fun-ASR-Nano : 中文语音识别 (默认主引擎)
    ├─ Paraformer-zh : 中文文本、时间戳、标点 (次级回退或可选主引擎)
    ├─ SenseVoice-Small : 情感、笑声、音乐、事件 (辅助特征, 与主引擎并行)
    └─ Whisper large-v3 / turbo : 保留切换开关, 最终兜底

使用方式:
    backend = FunASRBackend()          # Paraformer + SenseVoice + FunASR-Nano
    pipeline = ASRPipeline(backend)    # 含 Whisper 兜底
    result = pipeline.transcribe(audio_path)  # 返回 ASRTranscriptResult

V0.1.12.2 变更:
    - 新增 ASRSegmentResult / ASRTranscriptResult 统一结果结构, 消除各后端置信度歧义。
    - 不再给无置信度字段伪造 0.0, 改为 None。
"""

from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, Self, cast

from loguru import logger

from app.accelerators.dispatcher import levenshtein_distance, review_text_statistics
from app.analysis import asr_metrics
from app.analysis.model_pool import model_pool
from app.analysis.transcription.models import (  # single source of truth — no duplicates
    ASRSegmentResult,
    ASRTranscriptResult,
    EmotionEvent,
    Word,
)
from app.core.asr_devices import confirm_torch_model_device, require_torch_device, require_whisper_device
from app.core.config import settings
from app.core.cuda_libraries import prepare_cublas
from app.core.sanitize import safe_exception_summary

if TYPE_CHECKING:
    from faster_whisper import WhisperModel

# ═══════════════════════════════════════════════════════════
# 工具函数
# ═══════════════════════════════════════════════════════════


def _compute_real_time_factor(inference_s: float, audio_s: float) -> float | None:
    """计算实时因子 RTF。"""
    if audio_s <= 0:
        return None
    return round(inference_s / audio_s, 4)


def _normalize_confidence_sentence(sent: dict) -> float | None:
    """从 Paraformer sentence_info 提取并归一化置信度 (0-1)。"""
    conf = sent.get("confidence")
    if conf is None:
        return None
    try:
        c = float(conf)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, c))


def _normalize_whisper_logprob(avg_logprob: float) -> float:
    """将 Whisper avg_logprob (通常 -2 到 0) 映射到 0-1。"""
    # avg_logprob 典型范围: -2.0(很不可信) ~ 0.0(可信)
    # 映射: clamp((-logprob + 2)/2, 0, 1) — 不可行因为 logprob 是负数
    # 使用: clamp(logprob + 2, 0, 2) / 2
    return max(0.0, min(1.0, (avg_logprob + 2.0) / 2.0))


def _probe_audio_duration(audio_path: str) -> float:
    """用 ffprobe 探测音频时长。"""
    import subprocess as _sp

    try:
        result = _sp.run(
            [
                settings.ffprobe_path,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                audio_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        return float(result.stdout.strip())
    except (OSError, _sp.SubprocessError, ValueError) as exc:
        logger.warning("音频时长探测失败 file={}: {}", audio_path, safe_exception_summary(exc))
        return 0.0


# ═══════════════════════════════════════════════════════════
# FunASR 多引擎后端 (Paraformer + SenseVoice + FunASR-Nano)
# ═══════════════════════════════════════════════════════════


class _FloatingModule(Protocol):
    """FunASR 的 Torch 子模型精度边界，不依赖开发环境安装 Torch。"""

    def float(self) -> Self:
        """将浮点参数及缓冲区转换为 FP32，保持设备不变。"""
        ...


class FunASRBackend:
    """Fun-ASR-Nano / Paraformer 识别 + SenseVoice 辅助的本地后端。

    首次调用时懒加载模型, 进程内单例缓存。

    每个引擎使用 model catalog 锁定的独立 revision。

    :param primary: Paraformer 模型名, 默认 paraformer-zh。
    :param sensevoice: 是否加载 SenseVoice-Small。
    :param funasr_nano: 是否加载 Fun-ASR-Nano。
    """

    MODEL_ID_PRIMARY = "iic/speech_paraformer-large-vad-punc_asr_nat-zh-cn-16k-common-vocab8404-pytorch"
    MODEL_ID_SENSEVOICE = "iic/SenseVoiceSmall"
    MODEL_ID_NANO = "FunAudioLLM/Fun-ASR-Nano-2512"

    # Per-engine revisions are locked by the model catalog.
    _REVISION_PRIMARY = "v2.0.4"
    _REVISION_SENSEVOICE = "7bf452403abd7353a300cd760f7adae7701c92c1"
    _REVISION_NANO = "05201c46f1c38592b1567f857c0d56eab3d0d8ef"

    def __init__(
        self,
        primary: str | None = None,
        sensevoice: bool | None = None,
        funasr_nano: bool | None = None,
    ) -> None:
        import os as _os

        models_dir = _os.environ.get("BLC_MODELS_DIR", "")
        self._models_dir = models_dir
        self._use_local_models = bool(models_dir) and __import__("pathlib").Path(models_dir).is_dir()

        # When Portable provides local models, use absolute paths
        if self._use_local_models:
            self._primary_model_name = str(__import__("pathlib").Path(models_dir) / "paraformer")
        else:
            self._primary_model_name = primary or self.MODEL_ID_PRIMARY
        self._use_sensevoice = (
            sensevoice if sensevoice is not None else settings.asr_sensevoice
        ) and settings.asr_sensevoice_enabled
        self._use_funasr = funasr_nano if funasr_nano is not None else settings.asr_funasr_review

    @property
    def primary_identity(self) -> str:
        """实际 Paraformer 路径与固定版本组成模型身份。"""
        return f"{self._primary_model_name}@{self.primary_revision}"

    @property
    def nano_identity(self) -> str:
        """Nano 本地模型来源与固定版本组成模型身份。"""
        return f"{self._models_dir or self.MODEL_ID_NANO}@{self.nano_revision}"

    @property
    def sensevoice_identity(self) -> str:
        """SenseVoice 本地模型来源与固定版本组成模型身份。"""
        return f"{self._models_dir or self.MODEL_ID_SENSEVOICE}@{self.sensevoice_revision}"

    @property
    def model_revision(self) -> str:
        """返回当前主模型的 revision/hash。"""
        return self._REVISION_PRIMARY or "master"

    @property
    def primary_revision(self) -> str:
        """Paraformer 独立 revision。"""
        return self._REVISION_PRIMARY or "master"

    @property
    def sensevoice_revision(self) -> str:
        """SenseVoice 独立 revision。"""
        return self._REVISION_SENSEVOICE or "master"

    @property
    def nano_revision(self) -> str:
        """Fun-ASR-Nano 独立 revision。"""
        return self._REVISION_NANO or "master"

    # ---- 懒加载 ----

    @staticmethod
    def _prepare_vad_precision(model: object) -> None:
        """FSMN-VAD 接收 FP32 特征，仅转换 VAD，保留 Nano 的 LLM 精度。"""
        vad = getattr(model, "vad_model", None)
        if vad is None:
            raise RuntimeError("FunASR 未加载所配置的 FSMN-VAD，不能执行转写")
        cast(_FloatingModule, vad).float()

    def _load_primary(self) -> object:
        """Load Paraformer-zh main engine (Chinese ASR + punctuation + timestamps).

        Uses the per-engine self._REVISION_PRIMARY.
        """
        device = settings.asr_primary_device or settings.whisper_device
        require_torch_device(device, role="primary")
        try:
            from funasr import AutoModel
        except ImportError as exc:
            raise RuntimeError("Need funasr installed. Run: pip install funasr modelscope") from exc
        revision = self._REVISION_PRIMARY or None

        if self._use_local_models:
            # Portable mode: use Engine Pack local directories
            vad_path = str(Path(self._models_dir) / "paraformer" / "fsmn-vad")
            punc_path = str(Path(self._models_dir) / "paraformer" / "ct-punc")
            logger.info("Loading Paraformer from local paths: model={} vad={}", self._primary_model_name, vad_path)
            model = AutoModel(
                model=self._primary_model_name,
                vad_model=vad_path,
                vad_kwargs={"fp16": False, "bf16": False},
                punc_model=punc_path,
                device=device,
                hub="ms",
                disable_update=True,
            )
        else:
            logger.info(
                "Loading Paraformer-zh online: model={} device={} revision={}",
                self._primary_model_name,
                device,
                revision,
            )
            model = AutoModel(
                model=self._primary_model_name,
                vad_model="fsmn-vad",
                vad_kwargs={"fp16": False, "bf16": False},
                punc_model="ct-punc",
                device=device,
                hub="ms",
                model_revision=revision,
                disable_update=True,
            )
        self._prepare_vad_precision(model)
        confirm_torch_model_device(model, device, role="primary")
        asr_metrics.record_backend_call("paraformer", 0, success=True)
        logger.info("Paraformer loaded: device={} local={}", device, self._use_local_models)
        return model

    def _load_sensevoice(self) -> object:
        """加载 SenseVoice-Small (情感/笑声/音乐/事件检测)。 Uses per-engine revision."""
        device = settings.asr_auxiliary_device or settings.whisper_device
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

    def _load_funasr(self, *, for_primary: bool = False) -> object:
        """加载 Fun-ASR-Nano，并按用途选择首选或复核设备。

        :param for_primary: 作为整段主引擎加载时使用 ``ASR_PRIMARY_DEVICE``；
            局部复核时使用 ``ASR_REVIEW_DEVICE``。
        :returns: 缓存的 FunASR ``AutoModel`` 实例。
        """
        device = (settings.asr_primary_device if for_primary else settings.asr_review_device) or settings.whisper_device
        role = "primary" if for_primary else "review"
        require_torch_device(device, role=role)
        try:
            from funasr import AutoModel
        except ImportError as exc:
            raise RuntimeError("Need funasr. Run: pip install funasr modelscope") from exc
        vad_kwargs = {
            "max_single_segment_time": settings.asr_vad_max_segment_s * 1000,
            "fp16": False,
            "bf16": False,
        }
        if self._use_local_models:
            nano_path = str(Path(self._models_dir) / "funasr_nano")
            vad_path = str(Path(self._models_dir) / "paraformer" / "fsmn-vad")
            logger.info(
                "Loading Fun-ASR-Nano from local paths: model={} vad={} max_segment={}s",
                nano_path,
                vad_path,
                settings.asr_vad_max_segment_s,
            )
            model = AutoModel(
                model=nano_path,
                vad_model=vad_path,
                vad_kwargs=vad_kwargs,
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
                vad_model="fsmn-vad",
                vad_kwargs=vad_kwargs,
                device=device,
                hub="ms",
                model_revision=self._REVISION_NANO or None,
                disable_update=True,
            )
        self._prepare_vad_precision(model)
        confirm_torch_model_device(model, device, role=role)
        return model

    # ---- 转写 (V0.1.12.2: 返回 ASRTranscriptResult) ----

    def transcribe(
        self,
        audio_path: str,
        initial_prompt: str | None = None,
    ) -> ASRTranscriptResult:
        """Paraformer 主引擎转写 (V0.1.12.2: 返回统一结果)。

        :param audio_path: 音频文件路径。
        :param initial_prompt: 热词引导 (用于 Paraformer hotword 参数, V0.1.12.2 起生效)。
        :returns: :class:`ASRTranscriptResult`。
        """
        audio_duration = _probe_audio_duration(audio_path)
        t0 = time.time()

        # V0.1.12.2: 将热词传入 Paraformer (如果后端支持)
        generate_kwargs: dict = {"input": audio_path}
        if initial_prompt:
            generate_kwargs["hotword"] = initial_prompt

        with model_pool.use("primary", self.primary_identity, self._load_primary) as model:
            try:
                result = model.generate(**generate_kwargs)
            except TypeError:
                # hotword 参数不被此版本支持 → 降级
                logger.info("Paraformer 不支持 hotword 参数, 降级为无热词调用")
                generate_kwargs.pop("hotword", None)
                result = model.generate(**generate_kwargs)

        elapsed = time.time() - t0
        logger.info("Paraformer 主引擎转写完成, 耗时 {:.1f}s", elapsed)

        if not result or len(result) == 0:
            asr_metrics.record_backend_call("paraformer", elapsed, success=False)
            return ASRTranscriptResult(
                text="",
                language="zh",
                backend="paraformer",
                model_id=self._primary_model_name,
                model_revision=self.model_revision,
                inference_duration=elapsed,
                audio_duration=audio_duration,
                real_time_factor=_compute_real_time_factor(elapsed, audio_duration),
            )

        asr_metrics.record_backend_call("paraformer", elapsed, success=True)
        if audio_duration > 0:
            asr_metrics.record_rtf(elapsed / audio_duration)

        res = result[0]
        text = res.get("text", "")

        # 构建 Segments
        segments: list[ASRSegmentResult] = []
        sentences = res.get("sentence_info", []) or []
        timestamps = res.get("timestamp", []) or []

        for sent in sentences:
            if not isinstance(sent, dict):
                continue
            sent_text = sent.get("text", "")
            sent_start = sent.get("start", 0.0)  # ms
            sent_end = sent.get("end", 0.0)  # ms
            raw_conf = sent.get("confidence")
            norm_conf = _normalize_confidence_sentence(sent) if raw_conf is not None else None

            segments.append(
                ASRSegmentResult(
                    start=float(sent_start) / 1000.0 if sent_start else 0.0,
                    end=float(sent_end) / 1000.0 if sent_end else 0.0,
                    text=sent_text,
                    raw_confidence=raw_conf,
                    confidence_type="paraformer-sentence-confidence" if raw_conf is not None else None,
                    normalized_confidence=norm_conf,
                    confidence_available=norm_conf is not None,
                    language="zh",
                    metadata={"timestamp_source": "provider"}
                    if sent.get("start") is not None and sent.get("end") is not None
                    else {},
                )
            )

        # 如果 sentence_info 为空, 从 timestamp 和 text 构建单段
        if not segments and text:
            raw_conf = None
            norm_conf = None
            # 尝试从 timestamp 构建 words
            words_out: list[Word] = []
            for ts_item in timestamps:
                if len(ts_item) >= 3:
                    words_out.append(
                        Word(
                            word=str(ts_item[0]),
                            start=float(ts_item[1]) / 1000.0,
                            end=float(ts_item[2]) / 1000.0,
                        )
                    )
            segments.append(
                ASRSegmentResult(
                    start=0.0,
                    end=audio_duration,
                    text=text,
                    raw_confidence=raw_conf,
                    confidence_type=None,
                    normalized_confidence=norm_conf,
                    confidence_available=False,
                    language="zh",
                    words=words_out,
                )
            )

        # 构建词级时间戳 (从原始 timestamp)
        all_words: list[Word] = []
        for ts_item in timestamps:
            if len(ts_item) >= 3:
                all_words.append(
                    Word(
                        word=str(ts_item[0]),
                        start=float(ts_item[1]) / 1000.0,
                        end=float(ts_item[2]) / 1000.0,
                    )
                )
        if all_words and segments:
            segments[0].words = all_words

        # 检测辅助特征
        emotions: list[EmotionEvent] = []
        if self._use_sensevoice:
            try:
                emotions = self._detect_auxiliary(audio_path)
            except Exception as exc:
                logger.warning("SenseVoice 辅助特征检测失败: {}", exc)

        return ASRTranscriptResult(
            text=text.strip(),
            segments=segments,
            backend="paraformer",
            model_id=self._primary_model_name,
            model_revision=self.model_revision,
            inference_duration=elapsed,
            audio_duration=audio_duration,
            real_time_factor=_compute_real_time_factor(elapsed, audio_duration),
            language="zh",
            emotions=emotions,
        )

    def _detect_auxiliary(self, audio_path: str) -> list[EmotionEvent]:
        """SenseVoice-Small: 检测情感、笑声、音乐、事件 (V0.1.12.2: 解析时间戳)。"""
        t0 = time.time()
        with model_pool.use("auxiliary", self.sensevoice_identity, self._load_sensevoice) as sv:
            result = sv.generate(input=audio_path)
        elapsed = time.time() - t0
        logger.info("SenseVoice 辅助特征检测完成, 耗时 {:.1f}s", elapsed)

        events: list[EmotionEvent] = []
        if not result or len(result) == 0:
            return events

        res = result[0]
        audio_dur = _probe_audio_duration(audio_path)

        # V0.1.12.2: SenseVoice 时间戳解析 — 若返回 timestamps 则使用,
        # 否则按文本分段估算时间 (比 start=0.0/end=0.0 更合理)。
        _sv_timestamps = res.get("timestamp", []) or []
        sv_text = res.get("text", "")

        # 尝试按文本分段估算事件时间
        parts = re.split(r"[,;，。！？\n]+", sv_text) if sv_text else []
        part_count = max(len(parts), 1)
        part_dur = audio_dur / part_count if audio_dur > 0 else 60.0

        # 提取情感标签
        emo_label = res.get("emo_label", "")
        if emo_label:
            for part_idx, _part_text in enumerate(parts):
                event_start = part_idx * part_dur
                event_end = min(event_start + part_dur, audio_dur) if audio_dur > 0 else 60.0
                for token in emo_label.split("|"):
                    token = token.strip()
                    if not token:
                        continue
                    tag_val = token.split(">", 1)
                    if len(tag_val) == 2:
                        emo_name = tag_val[0].lstrip("<")
                        try:
                            conf = float(tag_val[1])
                        except ValueError:
                            conf = 1.0
                        events.append(
                            EmotionEvent(
                                event_type=f"emotion:{emo_name}",
                                start=event_start,
                                end=event_end,
                                confidence=conf,
                            )
                        )

        # 提取事件标签 (笑声/音乐/鼓掌等)
        event_label = res.get("event_label", "")
        if event_label:
            for part_idx, part_text in enumerate(parts):
                if event_label.lower() in part_text.lower() or any(
                    t.lower() in part_text.lower() for t in event_label.split("|") if t.strip()
                ):
                    event_start = part_idx * part_dur
                    event_end = min(event_start + part_dur, audio_dur) if audio_dur > 0 else 60.0
                    for token in event_label.split("|"):
                        token = token.strip()
                        if not token:
                            continue
                        tag_val = token.split(">", 1)
                        if len(tag_val) == 2:
                            evt_name = tag_val[0].lstrip("<")
                            try:
                                conf = float(tag_val[1])
                            except ValueError:
                                conf = 1.0
                            events.append(
                                EmotionEvent(
                                    event_type=evt_name.lower(),
                                    start=event_start,
                                    end=event_end,
                                    confidence=conf,
                                )
                            )

        # 回退: 如果按分段后仍为空, 给事件分配合理时间范围
        if not events and (emo_label or event_label):
            for token in (emo_label + "|" + event_label).split("|"):
                token = token.strip()
                if not token:
                    continue
                tag_val = token.split(">", 1)
                if len(tag_val) == 2:
                    evt_name = tag_val[0].lstrip("<").lower()
                    try:
                        conf = float(tag_val[1])
                    except ValueError:
                        conf = 1.0
                    events.append(
                        EmotionEvent(
                            event_type=evt_name if not evt_name.startswith("emotion:") else evt_name,
                            start=0.0,
                            end=audio_dur if audio_dur > 0 else 60.0,
                            confidence=conf,
                        )
                    )

        return events

    def _transcribe_funasr_audio(
        self,
        audio_path: str,
        start: float,
        end: float,
        *,
        for_primary: bool = False,
        audio_duration: float | None = None,
        hotword: str | None = None,
    ) -> ASRTranscriptResult:
        """执行一次 Fun-ASR-Nano 音频识别。

        :param audio_path: 待识别的音频文件路径。
        :param start: 原音频中的起始秒（仅用于结果元数据）。
        :param end: 原音频中的结束秒（仅用于结果元数据）。
        :param for_primary: 是否按主引擎设备配置加载模型。
        :param audio_duration: 已探测的音频时长；省略时在此探测。
        :param hotword: 传给 FunASR 解码器的房间专属热词串。
        :returns: :class:`ASRTranscriptResult`。
        """
        measured_duration = audio_duration if audio_duration is not None else _probe_audio_duration(audio_path)
        t0 = time.time()
        generate_kwargs: dict[str, object] = {
            "input": [audio_path],
            "cache": {},
            "batch_size_s": 0,
            "language": "中文",
            "sentence_timestamp": True,
        }
        if hotword:
            generate_kwargs["hotword"] = hotword
        role = "primary" if for_primary else "review"
        with model_pool.use(role, self.nano_identity, lambda: self._load_funasr(for_primary=for_primary)) as model:
            result = model.generate(**generate_kwargs)
        elapsed = time.time() - t0
        logger.info("Fun-ASR-Nano 转写完成, 耗时 {:.1f}s", elapsed)
        asr_metrics.record_backend_call("funasr-nano", elapsed, success=bool(result))

        if not result or len(result) == 0:
            return ASRTranscriptResult(
                text="",
                language="zh",
                backend="funasr-nano",
                model_id=self.MODEL_ID_NANO,
                model_revision=self.nano_revision,
                inference_duration=elapsed,
                audio_duration=measured_duration,
                real_time_factor=_compute_real_time_factor(elapsed, measured_duration),
            )

        res = result[0]
        text = str(res.get("text", "")).strip()
        char_conf = res.get("confidence", None)

        # 构建 segments
        norm_conf: float | None = None
        if char_conf is not None:
            try:
                norm_conf = max(0.0, min(1.0, float(char_conf)))
            except (TypeError, ValueError):
                norm_conf = None

        segments: list[ASRSegmentResult] = []
        sentences = res.get("sentence_info", []) or []
        for sentence in sentences:
            if not isinstance(sentence, dict):
                continue
            sentence_text = str(sentence.get("text", "")).strip()
            if not sentence_text:
                continue
            sentence_start = float(sentence.get("start", 0.0) or 0.0) / 1000.0
            sentence_end = float(sentence.get("end", 0.0) or 0.0) / 1000.0
            sentence_conf = sentence.get("confidence")
            sentence_norm = _normalize_confidence_sentence(sentence) if sentence_conf is not None else None
            segments.append(
                ASRSegmentResult(
                    start=start + sentence_start,
                    end=start + sentence_end,
                    text=sentence_text,
                    raw_confidence=sentence_conf,
                    confidence_type="nano-sentence-confidence" if sentence_conf is not None else None,
                    normalized_confidence=sentence_norm,
                    confidence_available=sentence_norm is not None,
                    language="zh",
                    metadata={"timestamp_source": "provider"}
                    if sentence.get("start") is not None and sentence.get("end") is not None
                    else {},
                )
            )

        if not text and segments:
            text = "".join(segment.text for segment in segments)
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
                    language="zh",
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
            language="zh",
        )

    def transcribe_funasr(
        self,
        audio_path: str,
        initial_prompt: str | None = None,
    ) -> ASRTranscriptResult:
        """使用 Fun-ASR-Nano 作为整段音频的主识别引擎。

        :param audio_path: 音频文件路径。
        :param initial_prompt: 房间级热词，传给 FunASR ``hotword`` 参数。
        :returns: 带主引擎 provenance 与可选 SenseVoice 特征的统一结果。
        """
        audio_duration = _probe_audio_duration(audio_path)
        result = self._transcribe_funasr_audio(
            audio_path,
            0.0,
            audio_duration,
            for_primary=True,
            audio_duration=audio_duration,
            hotword=initial_prompt,
        )
        result.base_text = result.text
        result.final_text = result.text
        result.primary_backend = "funasr-nano"
        result.primary_status = "success" if result.text else "failed"

        if self._use_sensevoice:
            try:
                result.emotions = self._detect_auxiliary(audio_path)
            except Exception as exc:
                logger.warning("SenseVoice 辅助特征检测失败: {}", exc)
        return result

    def transcribe_segment(
        self,
        audio_path: str,
        start: float,
        end: float,
    ) -> ASRTranscriptResult:
        """用 Fun-ASR-Nano 复核已经截取的局部音频。

        :param audio_path: 已截取的局部音频 WAV 路径。
        :param start: 原音频中的起始秒。
        :param end: 原音频中的结束秒。
        :returns: :class:`ASRTranscriptResult`。
        """
        if not self._use_funasr:
            return ASRTranscriptResult(
                text="",
                language="zh",
                backend="funasr-nano",
                model_id=self.MODEL_ID_NANO,
                model_revision=self.nano_revision,
            )
        return self._transcribe_funasr_audio(audio_path, start, end)


# ═══════════════════════════════════════════════════════════
# FasterWhisper 兜底后端 (保留, V0.1.12 作为 fallback)
# ═══════════════════════════════════════════════════════════


class FasterWhisperBackend:
    """基于 faster-whisper 的本地转写后端 (兜底引擎)。"""

    def __init__(
        self,
        model_size: str | None = None,
        device: str | None = None,
        compute_type: str | None = None,
    ) -> None:
        import os as _os

        models_dir = _os.environ.get("BLC_MODELS_DIR", "")
        if models_dir:
            whisper_local = Path(models_dir) / "whisper"
            if whisper_local.is_dir():
                self.model_size = str(whisper_local)
                logger.info("Whisper: using local Engine Pack model at {}", self.model_size)
            else:
                self.model_size = model_size or settings.whisper_model
        else:
            self.model_size = model_size or settings.whisper_model
        self.device = device or settings.asr_fallback_device or settings.whisper_device
        self.compute_type = compute_type or settings.whisper_compute_type

    @property
    def model_identity(self) -> str:
        """包含显式设备与精度，防止不同构造参数复用同一实例。"""
        return f"{self.model_size}@{self.device}:{self.compute_type}"

    def _load_model(self):  # noqa: ANN202
        return _load_whisper_model(self.model_size, self.device, self.compute_type)

    def transcribe(
        self,
        audio_path: str,
        initial_prompt: str | None = None,
    ) -> ASRTranscriptResult:
        """Whisper 转写 (兜底) — V0.1.12.2: 返回统一结果。

        :param audio_path: 文件路径。
        :param initial_prompt: hotwords 引导。
        :returns: :class:`ASRTranscriptResult`。
        """
        from app.analysis.transcription.progress import report_progress
        from app.analysis.transcription.speech_evidence import no_speech_result

        empty = no_speech_result(audio_path, backend="whisper")
        if empty is not None:
            report_progress("result_ready", backend="whisper", result_type="no_speech", segment_count=0)
            return empty
        audio_duration = _probe_audio_duration(audio_path)
        kwargs: dict = {"vad_filter": True, "word_timestamps": True}
        if initial_prompt:
            kwargs["initial_prompt"] = initial_prompt
        t0 = time.time()
        with model_pool.use("fallback", self.model_identity, self._load_model) as model:
            actual_device = str(model.model.device)
            fw_segments, info = model.transcribe(audio_path, **kwargs)
            report_progress("result_iteration", backend="whisper")

            segments: list[ASRSegmentResult] = []
            all_text: list[str] = []
            for seg in fw_segments:
                seg_words: list[Word] = []
                for w in seg.words or []:
                    seg_words.append(Word(word=w.word, start=float(w.start), end=float(w.end)))

                segments.append(
                    ASRSegmentResult(
                        start=float(seg.start),
                        end=float(seg.end),
                        text=seg.text.strip(),
                        raw_confidence=seg.avg_logprob,
                        confidence_type="avg_logprob",
                        normalized_confidence=_normalize_whisper_logprob(seg.avg_logprob),
                        confidence_available=True,
                        language=info.language,
                        words=seg_words,
                        metadata={"timestamp_source": "provider"},
                    )
                )
                all_text.append(seg.text)

        elapsed = time.time() - t0
        full_text = "".join(all_text).strip()
        library = (
            prepare_cublas(managed_only=os.environ.get("BLC_PORTABLE") == "1") if actual_device == "cuda" else None
        )
        report_progress("result_ready", backend="whisper", result_type="speech", segment_count=len(segments))
        logger.info("Whisper 兜底转写完成, 耗时 {:.1f}s, 语言={}", elapsed, info.language)
        asr_metrics.record_backend_call("whisper", elapsed, success=True)
        asr_metrics.record_fallback()
        if audio_duration > 0:
            asr_metrics.record_rtf(elapsed / audio_duration)

        return ASRTranscriptResult(
            text=full_text,
            segments=segments,
            backend="whisper",
            model_id=self.model_size,
            model_revision=None,
            inference_duration=elapsed,
            audio_duration=audio_duration,
            real_time_factor=_compute_real_time_factor(elapsed, audio_duration),
            language=info.language,
            metadata={"cuda_libraries": library.payload()} if library is not None else {},
        )

    def transcribe_segment(
        self,
        audio_path: str,
        start: float,
        end: float,
    ) -> ASRTranscriptResult:
        """Whisper 不支持片段转写, 直接全文转写。"""
        return self.transcribe(audio_path)


def _load_whisper_model(model_size: str, device: str, compute_type: str) -> WhisperModel:
    """创建 WhisperModel；实例由推理模型池独占管理。

    V0.1.13: 加载前检查系统资源, 不足时根据 asr_resource_policy 决定抛异常或仅警告。
    """
    cuda_index = require_whisper_device(device)
    if device == "auto":
        device = "cuda" if cuda_index is not None else "cpu"
    # V0.1.13: ASR resource detection before model loading
    from app.core.asr_detection import check_resources_sufficient

    ok, msg = check_resources_sufficient(model_size, device)
    policy = getattr(settings, "asr_resource_policy", "warn")
    if not ok:
        if policy == "strict":
            raise RuntimeError(f"ASR 模型加载被阻止: {msg} (asr_resource_policy={policy})")
        logger.warning("ASR 资源告警: {} (policy={})", msg, policy)

    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            '未安装 faster-whisper。请执行: pip install -e ".[asr]"。'
            "若当前 Python 版本无 ctranslate2 预编译包, 请改用 3.11/3.12 虚拟环境。"
        ) from exc
    logger.info(
        "加载 Whisper 兜底模型 model={} device={} compute={}",
        model_size,
        device,
        compute_type,
    )
    try:
        if cuda_index is not None:
            return WhisperModel(model_size, device="cuda", device_index=cuda_index, compute_type=compute_type)
        return WhisperModel(model_size, device=device, compute_type=compute_type)
    except ValueError as exc:
        if not _is_unsupported_compute_type_error(exc, compute_type):
            raise

        logger.warning(
            "Whisper compute_type={} 不受 device={} 支持，改用 CTranslate2 auto 重试: {}",
            compute_type,
            device,
            exc,
        )
        if cuda_index is not None:
            return WhisperModel(model_size, device="cuda", device_index=cuda_index, compute_type="auto")
        return WhisperModel(model_size, device=device, compute_type="auto")


def _is_unsupported_compute_type_error(exc: ValueError, compute_type: str) -> bool:
    """Return whether CTranslate2 rejected the requested computation type."""
    requested = compute_type.strip().lower()
    if not requested or requested in {"auto", "default"}:
        return False
    message = str(exc).strip().lower()
    return message.startswith(f"requested {requested} compute type")


# ═══════════════════════════════════════════════════════════
# 辅助函数: 局部音频截取 + 风险评分 (V0.1.12.2 新增)
# ═══════════════════════════════════════════════════════════


def _extract_audio_segment(
    audio_path: str,
    start: float,
    end: float,
    context_s: float = 1.5,
) -> str | None:
    """用 FFmpeg 从原始音频中截取局部 WAV 用于复核。

    :param audio_path: 原始音频文件路径。
    :param start: 原始音频中起始秒。
    :param end: 原始音频中结束秒。
    :param context_s: 前后上下文秒数。
    :returns: 临时 WAV 路径, 失败返回 None。
    """
    import subprocess as _sp

    audio_dur = _probe_audio_duration(audio_path)
    if audio_dur <= 0:
        logger.warning("无法探测音频时长, 跳过局部截取: {}", audio_path)
        return None

    clip_start = max(0.0, start - context_s)
    clip_end = min(audio_dur, end + context_s)
    duration = clip_end - clip_start
    if duration <= 0.1:
        logger.warning("截取窗口过小 ({:.2f}s), 跳过局部复核", duration)
        return None

    # 专用临时目录
    tmp_dir = Path(settings.storage_root) / "tmp" / "asr_review"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = tmp_dir / f"blc_review_{uuid.uuid4().hex[:12]}.wav"

    cmd = [
        settings.ffmpeg_path,
        "-y",
        "-v",
        "error",
        "-ss",
        f"{clip_start:.3f}",
        "-t",
        f"{duration:.3f}",
        "-i",
        str(audio_path),
        "-ac",
        "1",
        "-ar",
        "16000",
        "-sample_fmt",
        "s16",
        str(tmp_path),
    ]
    try:
        _sp.run(cmd, check=True, timeout=30, capture_output=True)
    except Exception as exc:
        logger.warning("FFmpeg 局部音频截取失败 file={}: {}", audio_path, safe_exception_summary(exc))
        return None

    if not tmp_path.exists() or tmp_path.stat().st_size < 1000:
        logger.warning("截取音频过小或不存在: {}", tmp_path)
        return None

    return str(tmp_path)


def _cleanup_review_temp(temp_path: str | None) -> None:
    """清理复核临时音频文件。"""
    if temp_path is None:
        return
    try:
        Path(temp_path).unlink(missing_ok=True)
    except OSError:
        pass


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

    :param base_text: Paraformer 原始文本。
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


# ═══════════════════════════════════════════════════════════
# ASR 流水线工具 (FunASR → Paraformer → Whisper，SenseVoice 辅助)
# ═══════════════════════════════════════════════════════════
