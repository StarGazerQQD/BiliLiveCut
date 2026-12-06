from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import torch
from numpy.typing import NDArray

from app.analysis.model_pool import model_pool
from app.analysis.transcription.pipeline import ASRPipeline
from app.analysis.transcription.qwen import QwenASRBackend
from app.core.config import settings


@pytest.mark.parametrize("primary", ["whisper", "paraformer"])
def test_archived_engine_requires_user_selection_before_inference(
    primary: str, monkeypatch: pytest.MonkeyPatch, pcm_wav: Path
) -> None:
    monkeypatch.setattr(settings, "asr_primary", primary)
    with pytest.raises(ValueError, match=f"{primary} 已退出支持"):
        ASRPipeline().transcribe(str(pcm_wav))
    assert model_pool.infos() == []


def test_missing_optional_qwen_stops_before_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    with pytest.raises(FileNotFoundError, match="Qwen3-ASR"):
        QwenASRBackend().load()


@pytest.mark.parametrize("ending", [9, 8])
def test_qwen_decodes_only_complete_generated_tokens(
    tmp_path: Path, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, ending: int
) -> None:
    model_dir = tmp_path / "qwen3_asr"
    model_dir.mkdir()
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "asr_primary", "qwen3_asr")
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    monkeypatch.setattr(settings, "asr_sensevoice", False)
    loaded: list[str] = []
    audio_samples: list[int] = []

    class Inputs(dict[str, torch.Tensor]):
        def to(self, device: torch.device, dtype: torch.dtype) -> Inputs:
            assert device.type == "cpu" and dtype == torch.float32
            return self

    class Processor:
        @classmethod
        def from_pretrained(cls, source: str, *, local_files_only: bool) -> Processor:
            assert local_files_only
            loaded.append(source)
            return cls()

        def apply_transcription_request(
            self, *, audio: NDArray[np.float32], prompt: str, language: str | None, return_tensors: str
        ) -> Inputs:
            assert prompt == "番組" and language is None and return_tensors == "pt"
            audio_samples.append(len(audio))
            return Inputs(input_ids=torch.tensor([[1, 2]]))

        def decode(self, value: torch.Tensor, *, return_format: str) -> list[dict[str, str]]:
            assert value.tolist() == [[3, 9]] and return_format == "parsed"
            assert model_pool.infos()[0]["active_users"] == 1
            return [{"transcription": "今日はありがとう。", "language": "Japanese"}]

    class Model:
        device = torch.device("cpu")
        dtype = torch.float32
        generation_config = SimpleNamespace(eos_token_id=[9, 10])

        @classmethod
        def from_pretrained(cls, source: str, *, local_files_only: bool, dtype: torch.dtype) -> Model:
            assert local_files_only and dtype == torch.float32
            loaded.append(source)
            return cls()

        def to(self, device: str) -> Model:
            assert device == "cpu"
            return self

        def eval(self) -> Model:
            return self

        def generate(self, **inputs: torch.Tensor) -> torch.Tensor:
            assert inputs["input_ids"].tolist() == [[1, 2]]
            return torch.tensor([[1, 2, 3, ending]])

    monkeypatch.setitem(
        sys.modules, "transformers", SimpleNamespace(AutoProcessor=Processor, AutoModelForMultimodalLM=Model)
    )
    pipeline = ASRPipeline()
    if ending == 8:
        with pytest.raises(RuntimeError, match="缺少结束标记"):
            pipeline.transcribe(str(pcm_wav), "番組")
    else:
        result = pipeline.transcribe(str(pcm_wav), "番組")
        assert result.text == "今日はありがとう。" and result.language == "Japanese"
        assert result.primary_backend == "qwen3_asr" and result.primary_status == "success"
        assert result.metadata["primary_invoked"] is True and result.metadata["sensevoice_status"] == "disabled"
        assert [(s.start, s.end, s.words) for s in result.segments] == [(0, 8.336, [])]
        assert result.segments[0].normalized_confidence is None
    assert loaded == [str(model_dir), str(model_dir)] and audio_samples == [133376]
    assert model_pool.infos()[0]["active_users"] == 0
