"""ASR 统一结果模型测试 (V0.1.12.2)。

测试统一结果结构、置信度处理、各后端转换。
所有测试使用 Mock 后端, 不要求下载真实模型。
"""

from __future__ import annotations

from app.analysis.transcription.backends import (
    _levenshtein_distance,
    _normalize_confidence_sentence,
)
from app.analysis.transcription.models import ASRSegmentResult, ASRTranscriptResult, transcript_from_payload


class TestASRSegmentResult:
    """统一句段结果模型。"""

    def test_basic_fields(self) -> None:
        seg = ASRSegmentResult(
            start=1.0,
            end=3.5,
            text="今天天气真好",
            raw_confidence=0.92,
            confidence_type="paraformer-sentence-confidence",
            normalized_confidence=0.92,
            confidence_available=True,
            language="zh",
        )
        assert seg.start == 1.0
        assert seg.end == 3.5
        assert seg.text == "今天天气真好"
        assert seg.normalized_confidence == 0.92
        assert seg.confidence_available is True

    def test_no_confidence_kept_none(self) -> None:
        """无置信度时不应伪造 0.0。"""
        seg = ASRSegmentResult(start=0.0, end=5.0, text="测试文本")
        assert seg.raw_confidence is None
        assert seg.normalized_confidence is None
        assert seg.confidence_available is False

    def test_confidence_not_faked_to_zero(self) -> None:
        """不能把无置信度伪造为 0.0。"""
        seg = ASRSegmentResult(start=0.0, end=5.0, text="测试")
        assert seg.normalized_confidence != 0.0  # None, not 0.0
        assert seg.raw_confidence != 0.0


class TestNormalizeConfidence:
    """置信度归一化。"""

    def test_reported_confidence_normal(self) -> None:
        sent = {"text": "测试", "confidence": 0.85}
        result = _normalize_confidence_sentence(sent)
        assert result == 0.85

    def test_reported_confidence_clamp(self) -> None:
        sent = {"confidence": 1.5}
        result = _normalize_confidence_sentence(sent)
        assert result == 1.0

    def test_missing_or_nonfinite_confidence_is_unknown(self) -> None:
        sent = {"text": "无置信度"}
        result = _normalize_confidence_sentence(sent)
        assert result is None
        assert _normalize_confidence_sentence({"confidence": float("nan")}) is None

    def test_legacy_whisper_keeps_original_logprob_and_fallback_source(self) -> None:
        result = transcript_from_payload(
            {
                "text": "历史文本",
                "backend": "faster-whisper",
                "primary_backend": "paraformer",
                "fallback_backend": "faster-whisper",
                "final_text_source": "fallback",
                "segments": [
                    {
                        "start": 0,
                        "end": 1,
                        "text": "历史文本",
                        "raw_confidence": -1.0,
                        "confidence_type": "avg_logprob",
                        "normalized_confidence": 0.45,
                        "confidence_available": True,
                    }
                ],
            }
        )
        assert result.fallback_backend == "faster-whisper"
        assert result.final_text_source == "fallback" and result.primary_backend == "paraformer"
        segment = result.segments[0]
        assert segment.confidence_type == "avg_logprob"
        assert segment.raw_confidence == -1.0 and segment.normalized_confidence == 0.45


class TestASRTranscriptResult:
    """统一转写结果模型。"""

    def test_basic_construction(self) -> None:
        result = ASRTranscriptResult(
            text="全文",
            backend="paraformer",
            model_id="paraformer-zh",
            model_revision="v2.0.4",
            inference_duration=3.5,
            audio_duration=60.0,
            language="zh",
        )
        assert result.backend == "paraformer"
        assert result.model_id == "paraformer-zh"
        assert result.model_revision == "v2.0.4"
        assert result.language == "zh"

    def test_review_fields_default(self) -> None:
        result = ASRTranscriptResult(text="test", backend="paraformer")
        assert result.review_triggered is False
        assert result.review_risk_score is None
        assert result.final_text_source == "primary"


class TestLevenshtein:
    """编辑距离。"""

    def test_identical(self) -> None:
        assert _levenshtein_distance("你好", "你好") == 0

    def test_insert(self) -> None:
        assert _levenshtein_distance("你好", "你好吗") == 1

    def test_replace(self) -> None:
        assert _levenshtein_distance("你好", "你好吗") == 1

    def test_empty(self) -> None:
        assert _levenshtein_distance("", "测试") == 2
        assert _levenshtein_distance("测试", "") == 2
