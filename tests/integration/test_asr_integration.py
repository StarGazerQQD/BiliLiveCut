from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.analysis.transcription.models import ASRSegmentResult, ASRTranscriptResult
from app.analysis.transcription.pipeline import ASRPipeline
from app.core.config import settings

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("case", ["success", "empty", "repetition", "local_loop", "exception"])
def test_nano_pipeline_keeps_primary_result_or_original_error(
    case: str, monkeypatch: pytest.MonkeyPatch, pcm_wav: Path
) -> None:
    prefix = "".join(f"这是第{index}段正常内容，主播正在讲解当前画面。" for index in range(12))
    suffix = "".join(f"之后主播继续讲解第{index}种玩法和队伍安排。" for index in range(12))
    phrase = "等一下我们先看看"
    inputs = {
        "success": "现在开始讲解这一场比赛。",
        "empty": "",
        "repetition": phrase * 20,
        "local_loop": prefix + phrase * 4 + suffix,
    }
    loads: list[str] = []
    calls: list[str] = []
    original = OSError("nano crashed")

    class SDK:
        def __init__(self, *, model: str, **kwargs: object) -> None:
            loads.append(model)

        def generate(self, **kwargs: object) -> list[dict[str, str]]:
            calls.append(case)
            if case == "exception":
                raise original
            return [{"text": inputs[case]}]

    monkeypatch.delenv("BLC_MODELS_DIR", raising=False)
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=SDK))
    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_sensevoice", False)
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    pipeline = ASRPipeline()
    if case in {"empty", "repetition"}:
        with pytest.raises(RuntimeError, match="ASREmptyOutput" if case == "empty" else "ASRQualityError"):
            pipeline.transcribe(str(pcm_wav))
    elif case == "exception":
        with pytest.raises(OSError) as caught:
            pipeline.transcribe(str(pcm_wav))
        assert caught.value is original
    else:
        result = pipeline.transcribe(str(pcm_wav))
        assert result.base_text == inputs[case]
        assert result.backend == result.primary_backend == "funasr-nano"
        assert result.fallback_backend == ""
        if case == "local_loop":
            assert result.final_text == prefix + phrase * 2 + suffix
            assert result.metadata["repetition_repair"]["applied"] is True
        else:
            assert result.final_text == inputs[case]
    assert calls == [case]
    assert loads == ["FunAudioLLM/Fun-ASR-Nano-2512"]


class TestASRTranscriptResultIntegration:
    """统一结果模型集成测试。"""

    def test_result_construction(self) -> None:
        result = ASRTranscriptResult(
            text="完整文本测试",
            language="zh",
            backend="paraformer",
            model_id="paraformer-zh",
            model_revision="v2.0.4",
        )
        assert result.backend == "paraformer"
        assert result.final_text_source == "primary"

    def test_review_fields_populated(self) -> None:
        """复核字段可正常填充。"""
        result = ASRTranscriptResult(
            text="原文本",
            base_text="原文本",
            review_text="复核文本",
            final_text="复核文本",
            review_triggered=True,
            review_risk_score=0.82,
            review_backend="funasr-nano",
            final_text_source="review",
            review_reasons=["low_confidence", "hotword_conflict"],
        )
        assert result.review_triggered is True
        assert result.final_text_source == "review"


class TestSegments:
    """Segments 相关逻辑。"""

    def test_segment_confidence_chain(self) -> None:
        """句段置信度链。"""
        seg = ASRSegmentResult(
            start=0.0,
            end=3.0,
            text="你好世界",
            raw_confidence=0.9,
            confidence_type="paraformer-sentence-confidence",
            normalized_confidence=0.9,
            confidence_available=True,
        )
        assert seg.confidence_available
        assert seg.normalized_confidence == 0.9
        assert seg.raw_confidence == 0.9

    def test_no_confidence_segment(self) -> None:
        """无置信度句段。"""
        seg = ASRSegmentResult(
            start=0.0,
            end=3.0,
            text="无置信度文本",
        )
        assert seg.confidence_available is False
        assert seg.raw_confidence is None
        assert seg.normalized_confidence is None
