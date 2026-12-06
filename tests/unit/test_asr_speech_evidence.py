"""空语音必须有真实音频证据；SDK/VAD 仅在外部模型边界使用替身。"""

from __future__ import annotations

import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app.analysis.transcription.audio_normalization import inspect_pcm_audio, normalized_asr_audio
from app.analysis.transcription.backends import FunASRBackend
from app.analysis.transcription.models import ASRTranscriptResult
from app.analysis.transcription.pipeline import ASRPipeline
from app.analysis.transcription.speech_evidence import no_speech_result, require_final_result
from app.core.config import settings


@pytest.mark.parametrize("signal", ["silence", "music", "noise"])
def test_valid_non_speech_bypasses_primary_and_preserves_evidence(
    pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, signal: str
) -> None:
    count = 133376
    samples = np.zeros(count, dtype="<i2")
    if signal == "music":
        samples = (np.sin(np.arange(count) * 2 * np.pi * 440 / 16000) * 6000).astype("<i2")
    elif signal == "noise":
        samples = np.random.default_rng(42).integers(-2000, 2000, count, dtype="<i2")
    with wave.open(str(pcm_wav), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(samples.tobytes())

    def forbidden(**kwargs: object) -> object:
        pytest.fail("Silero 确认无人声时调用了转写模型")

    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=forbidden))
    result = ASRPipeline().transcribe(str(pcm_wav))
    assert result.result_type == "no_speech"
    assert result.audio_duration == 8.336
    assert result.backend == "silero-vad"
    assert result.primary_status == "not_run"
    assert result.metadata["primary_invoked"] is False
    assert result.metadata["audio_evidence"]["sample_count"] == count
    assert (result.metadata["audio_evidence"]["rms"] == 0) == (signal == "silence")
    require_final_result(result)


@pytest.mark.parametrize("response", [[], [{"text": ""}]])
def test_empty_recognition_without_vad_is_failure(
    pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, response: list[dict[str, str]]
) -> None:
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    sdk = SimpleNamespace(generate=lambda **kwargs: response)
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **kwargs: sdk))
    with pytest.raises(RuntimeError, match="ASREmptyOutput"):
        ASRPipeline().transcribe(str(pcm_wav))


def test_no_speech_preserves_sensevoice_signal(pcm_wav: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "asr_sensevoice", True)
    sdk = SimpleNamespace(generate=lambda **kwargs: [{"text": "<|BGM|><|Laughter|>"}])
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **kwargs: sdk))
    result = ASRPipeline().transcribe(str(pcm_wav))
    assert result.result_type == "no_speech"
    assert result.metadata["sensevoice_status"] == "available"
    assert {e.event_type for e in result.emotions} == {"music", "laughter"}
    assert all(e.start == 0 and e.end == result.audio_duration and e.confidence is None for e in result.emotions)


def test_model_error_propagates_without_alternate_engine(pcm_wav: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    calls: list[str] = []

    def broken(**kwargs: object) -> object:
        calls.append(str(kwargs["model"]))
        raise ValueError("invalid model weights")

    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=broken))
    with pytest.raises(ValueError, match="invalid model weights"):
        ASRPipeline().transcribe(str(pcm_wav))
    assert calls == [FunASRBackend.MODEL_ID_NANO]


def test_selected_gpu_failure_preserves_cause(pcm_wav: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import torch

    from app.core.asr_failures import ASRDeviceError, ASRUnavailableError

    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    monkeypatch.setattr(settings, "asr_primary_device", "cuda")
    monkeypatch.setattr(torch.version, "cuda", None)
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **kwargs: pytest.fail("错误设备")))
    with pytest.raises(ASRUnavailableError) as caught:
        ASRPipeline().transcribe(str(pcm_wav))
    assert isinstance(caught.value.__cause__, ASRDeviceError)
    assert caught.value.__cause__.failure.code == "cpu_build"


@pytest.mark.parametrize(
    "metadata", [{}, {"vad_speech_segments": False}, {"vad_speech_segments": 0, "audio_evidence": {}}]
)
def test_no_speech_requires_valid_evidence(metadata: dict[str, object]) -> None:
    with pytest.raises(RuntimeError, match="ASRNoSpeechEvidence"):
        require_final_result(ASRTranscriptResult(text="", result_type="no_speech", metadata=metadata))


@pytest.mark.parametrize("corruption", ["zero_file", "zero_frames", "truncated", "missing"])
def test_invalid_input_is_not_no_speech(pcm_wav: Path, corruption: str) -> None:
    if corruption == "zero_file":
        pcm_wav.write_bytes(b"")
    elif corruption == "zero_frames":
        with wave.open(str(pcm_wav), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"")
    elif corruption == "truncated":
        pcm_wav.write_bytes(pcm_wav.read_bytes()[:-100])
    else:
        pcm_wav.unlink()
    with pytest.raises((ValueError, EOFError, wave.Error, FileNotFoundError)):
        no_speech_result(str(pcm_wav), backend="whisper")


def test_vad_decoder_mismatch_is_failure(pcm_wav: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.analysis.transcription.speech_evidence.read_pcm", lambda source: np.zeros(3))
    with pytest.raises(ValueError, match="不一致"):
        no_speech_result(str(pcm_wav), backend="whisper")


def test_pcm_scan_observes_cancellation(pcm_wav: Path) -> None:
    def cancelled() -> None:
        raise RuntimeError("cancelled scan")

    with pytest.raises(RuntimeError, match="cancelled scan"):
        inspect_pcm_audio(str(pcm_wav), check_cancelled=cancelled)
    with pytest.raises(RuntimeError, match="cancelled scan"):
        with normalized_asr_audio(str(pcm_wav), check_cancelled=cancelled):
            pytest.fail("不能返回已取消音频")
