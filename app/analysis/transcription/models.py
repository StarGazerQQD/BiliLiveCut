"""转写、辅助声音事件和可回读的历史识别结果。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import TypeAdapter

REMOTE_PROMPT_LIMIT = 4096

# ═══════════════════════════════════════════════════════════
# 统一 ASR 结果模型 (V0.1.12.2)
# ═══════════════════════════════════════════════════════════


@dataclass(slots=True)
class Word:
    """一个词及其时间戳(秒, 相对片段起点)。"""

    word: str
    start: float
    end: float


@dataclass(slots=True)
class EmotionEvent:
    """SenseVoice 检测到的辅助事件 (V0.1.12.2: 必须有真实时间范围)。"""

    event_type: str  # "laughter" / "music" / "applause" / "emotion:HAPPY" / ...
    start: float  # 秒, 不得为 0.0 除非整个音频为此事件 (需明确标记)
    end: float
    confidence: float | None = None


@dataclass(slots=True)
class ASRSegmentResult:
    """单句 ASR 结果 (V0.1.12.2 新增)。

    不同后端置信度定义不同, 通过 ``confidence_type`` 区分:
      - ``paraformer-sentence-confidence``: Paraformer sentence_info[].confidence (0-1)
      - ``avg_logprob``: Whisper segment.avg_logprob (负值, 越大越可信)
      - ``char-confidence``: Fun-ASR-Nano 字级置信度
      - ``none``: 无置信度

    禁止给无置信度的句子伪造 ``raw_confidence = 0.0``。
    """

    start: float
    end: float
    text: str

    raw_confidence: float | None = None
    confidence_type: str | None = None
    normalized_confidence: float | None = None  # 统一 0-1, 越高越可信
    confidence_available: bool = False

    language: str | None = None
    words: list[Word] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


@dataclass(slots=True)
class ASRTranscriptResult:
    """整段转写结果 (V0.1.12.2 新增)。

    后续高光、复核和运维代码只读取此统一结构。
    """

    text: str  # 全文
    result_type: Literal["speech", "no_speech"] = "speech"
    segments: list[ASRSegmentResult] = field(default_factory=list)

    backend: str = ""
    model_id: str = ""
    model_revision: str | None = None

    inference_duration: float = 0.0
    audio_duration: float = 0.0
    real_time_factor: float | None = None

    language: str | None = None
    metadata: dict = field(default_factory=dict)

    # 复核相关 (Phase 2 填充)
    base_text: str = ""  # 主引擎原始文本
    review_text: str = ""  # 复核文本
    final_text: str = ""  # 合并后最终文本
    review_triggered: bool = False
    review_risk_score: float | None = None
    review_reasons: list[str] = field(default_factory=list)
    review_backend: str = ""
    final_text_source: str = "primary"  # "primary" / "review" / "fallback" / "manual_review_needed" / "none"
    reviewed_segments: list[dict] = field(default_factory=list)

    # V0.1.12.4: fallback 追踪
    primary_backend: str = ""
    primary_status: str = ""  # "" / "success" / "failed"
    primary_error_type: str = ""
    primary_error_message: str = ""
    fallback_backend: str = ""
    fallback_trigger_reason: str = ""  # primary_empty_output / primary_exception / primary_degenerate_repetition

    # 辅助特征
    emotions: list[EmotionEvent] = field(default_factory=list)

    # V0.1.14.11: 模型 provenance (实际解析后的模型标识)
    model_source: str = ""  # "local" / "online" / "fallback" / "remote"
    model_catalog_id: str = ""  # 保留产生该记录的模型目录 ID
    loaded_from: str = ""  # 实际加载路径、仓库 ID 或远程服务基础地址
    aligned_words: list[Word] = field(default_factory=list)


def prompt_evidence(
    result: ASRTranscriptResult, terms: list[str], sources: dict[str, list[str]], aliases: dict[str, str]
) -> dict[str, object]:
    """登记引擎实际接收的提示范围，保留已应用的文本别名。"""
    prompt = ", ".join(terms)
    if result.metadata.get("primary_invoked") is False:
        prompt = ""
    elif result.backend == "openai_compatible":
        prompt = prompt[:REMOTE_PROMPT_LIMIT]
    used: dict[str, list[str]] = {}
    end = 0
    for term in terms:
        end += len(term)
        if end > len(prompt):
            break
        if term in sources:
            used[term] = sources[term]
        end += 2
    return {"asr_prompt": prompt or None, "asr_hint_sources": used, "asr_aliases": aliases}


def recognition_evidence(result: ASRTranscriptResult) -> dict[str, object]:
    """保留可核对的检测结果、实际模型调用和辅助特征状态。"""
    keys = (
        "audio_evidence",
        "primary_invoked",
        "vad_backend",
        "vad_speech_segments",
        "asr_empty_windows",
        "asr_batch_oom_fallback",
        "sensevoice_status",
        "sensevoice_error_type",
        "repetition_repair",
        "forced_alignment",
        "speaker_status",
    )
    evidence = {key: result.metadata[key] for key in keys if key in result.metadata}
    evidence.update(
        result_type=result.result_type, primary_backend=result.primary_backend, primary_status=result.primary_status
    )
    if result.metadata.get("sensevoice_status") == "available" or result.emotions or result.reviewed_segments:
        evidence.update(
            emotions=[
                {"type": event.event_type, "start": event.start, "end": event.end, "confidence": event.confidence}
                for event in result.emotions
            ],
            reviewed_segments=result.reviewed_segments,
            engine=result.backend,
        )
    return evidence


def transcript_from_payload(value: object) -> ASRTranscriptResult:
    """将 IPC 和持久断点的同一 dataclass 结构恢复为完整转写结果。"""
    return TypeAdapter(ASRTranscriptResult).validate_python(value)


def _segment_to_confidence(seg: ASRSegmentResult) -> float | None:
    """获取句子的归一化置信度 (0-1), 无则返回 None。"""
    if seg.confidence_available and seg.normalized_confidence is not None:
        return seg.normalized_confidence
    return None


# ═══════════════════════════════════════════════════════════
# 后端协议
# ═══════════════════════════════════════════════════════════


class TranscriberBackend(Protocol):
    """转写后端协议 (V0.1.12.2: 主接口返回 ASRTranscriptResult)。"""

    def transcribe(
        self,
        audio_path: str,
        initial_prompt: str | None = None,
    ) -> ASRTranscriptResult:
        """转写音频文件。"""
        ...

    def transcribe_segment(
        self,
        audio_path: str,
        start: float,
        end: float,
    ) -> ASRTranscriptResult:
        """转写音频片段 (用于复核)。"""
        ...
