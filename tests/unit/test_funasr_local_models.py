from __future__ import annotations

import gc
import sys
import weakref
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.analysis.model_pool import model_pool
from app.analysis.transcription.backends import FunASRBackend
from app.analysis.transcription.models import ASRSegmentResult, Word
from app.analysis.transcription.pipeline import ASRPipeline
from app.core.config import settings

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


@pytest.mark.parametrize(
    ("component", "loader", "repository", "revision"),
    [
        ("funasr_nano", "_load_funasr", FunASRBackend.MODEL_ID_NANO, FunASRBackend._REVISION_NANO),
        ("sensevoice", "_load_sensevoice", FunASRBackend.MODEL_ID_SENSEVOICE, FunASRBackend._REVISION_SENSEVOICE),
    ],
)
@pytest.mark.parametrize("portable", [False, True])
def test_models_use_selected_source_without_extra_weights(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    component: str,
    loader: str,
    repository: str,
    revision: str,
    portable: bool,
) -> None:
    captured: list[dict[str, object]] = []

    def load(**kwargs: object) -> object:
        captured.append(kwargs)
        return SimpleNamespace()

    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=load))
    if portable:
        monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
        (tmp_path / component).mkdir()
    else:
        monkeypatch.delenv("BLC_MODELS_DIR", raising=False)
    getattr(FunASRBackend(), loader)()
    expected = {
        "model": str(tmp_path / component) if portable else repository,
        "device": "cpu",
        "hub": "ms",
        "disable_update": True,
    }
    if not portable:
        expected["model_revision"] = revision
    assert captured == [expected]


def test_nano_generate_uses_batched_input_cache_and_sentence_timestamps(monkeypatch: MonkeyPatch) -> None:
    """Nano 推理参数应适配 VAD 长音频，并解析句级时间戳。"""
    captured: dict[str, object] = {}

    class FakeModel:
        def generate(self, **kwargs: object) -> list[dict[str, object]]:
            captured.update(kwargs)
            return [
                {
                    "text": "第一句。第二句。",
                    "sentence_info": [
                        {"text": "第一句。", "start": 1000, "end": 2500, "confidence": 0.9},
                        {"text": "第二句。", "start": 2500, "end": 4000, "confidence": 0.8},
                    ],
                }
            ]

    backend = FunASRBackend(sensevoice=False)
    monkeypatch.setattr(backend, "_load_funasr", lambda: FakeModel())
    result = backend._transcribe_funasr_audio("normalized.wav", 10.0, 20.0, audio_duration=10.0)

    assert captured == {
        "input": ["normalized.wav"],
        "cache": {},
        "batch_size": 1,
        "batch_size_s": 0,
        "sentence_timestamp": True,
    }
    assert [(item.start, item.end, item.text) for item in result.segments] == [
        (11.0, 12.5, "第一句。"),
        (12.5, 14.0, "第二句。"),
    ]
    assert all(item.metadata.get("timestamp_source") == "provider" for item in result.segments)
    assert result.language is None
    assert all(item.language is None for item in result.segments)


def test_nano_generate_receives_room_hotwords(monkeypatch: MonkeyPatch, pcm_wav: Path) -> None:
    """Fun-ASR-Nano 主引擎也必须接收直播间专属词典。"""
    captured: dict[str, object] = {}

    class FakeModel:
        def generate(self, **kwargs: object) -> list[dict[str, object]]:
            captured.update(kwargs)
            return [{"text": "专属词"}]

    backend = FunASRBackend(sensevoice=False)
    monkeypatch.setattr(backend, "_load_funasr", lambda: FakeModel())
    monkeypatch.setattr(settings, "asr_vad_enabled", False)

    backend.transcribe_funasr(str(pcm_wav), "查理斯, 亚运冠军")

    assert captured["hotwords"] == ["查理斯", "亚运冠军"]


@pytest.mark.parametrize("exact", [True, False])
def test_large_nano_block_preserves_word_identity_at_boundaries(exact: bool) -> None:
    from app.analysis.transcription.backends import _assign_nano_words

    words = [Word("甲　𐐀", i, i + 1) for i in range(160)]
    segments = [
        ASRSegmentResult(0, 50, "甲" if exact else "另"),
        ASRSegmentResult(50, 60, " "),
        ASRSegmentResult(60, 160, "𐐀" + "甲𐐀" * 159),
    ]
    _assign_nano_words(segments, words)
    assert [len(s.words) for s in segments] == ([1, 0, 159] if exact else [50, 10, 100])
    assert all(a is b for a, b in zip(words, [w for s in segments for w in s.words], strict=True))


@pytest.mark.parametrize("left,right", [("你好。", "世界"), ("你好", "。世界"), ("你好", "世界")])
def test_nano_assigns_each_boundary_word_once(left: str, right: str) -> None:
    from app.analysis.transcription.timing import asr_timing

    result = FunASRBackend(sensevoice=False)._parse_nano_output(
        {
            "text": "你好。世界",
            "sentence_info": [{"start": 0, "end": 1000, "text": left}, {"start": 1000, "end": 2000, "text": right}],
            "timestamps": [
                {"token": "你好", "start_time": 0.3, "end_time": 1.1},
                {"token": "。", "start_time": 1, "end_time": 1},
                {"token": "世界", "start_time": 1.1, "end_time": 1.9},
            ],
        },
        start=0,
        end=2,
        measured_duration=2,
        elapsed=0.1,
    )
    assert [word.word for word in result.segments[0].words] == (["你好", "。"] if left.endswith("。") else ["你好"])
    timing, words = asr_timing(result, "hotspot_window", 20, 22)
    assert [word["w"] for word in words] == ["你好", "。", "世界"]
    assert words[0]["end"] == 21.1 and words[1]["start"] == words[1]["end"] == 21
    assert timing["precision"] == "word"


@pytest.mark.parametrize("last_token", ["。", "別"])
def test_nano_word_times_follow_final_text_and_source_offset(monkeypatch: MonkeyPatch, last_token: str) -> None:
    class FakeModel:
        def generate(self, **kwargs: object) -> list[dict[str, object]]:
            return [
                {
                    "text": "ありがとう。",
                    "language": "ja",
                    "timestamps": [
                        {"token": "ありがとう", "start_time": 0.2, "end_time": 0.9},
                        {"token": last_token, "start_time": 0.9, "end_time": 0.9},
                    ],
                    "ctc_timestamps": [{"token": "別", "start_time": 0.1, "end_time": 2}],
                }
            ]

    backend = FunASRBackend(sensevoice=False)
    monkeypatch.setattr(backend, "_load_funasr", lambda: FakeModel())
    result = backend._transcribe_funasr_audio("normalized.wav", 10.0, 13.0, audio_duration=3.0)
    assert result.language == "ja"
    actual = [(word.word, word.start, word.end) for word in result.segments[0].words]
    assert actual == ([("ありがとう", 10.2, 10.9), ("。", 10.9, 10.9)] if last_token == "。" else [])


@pytest.mark.parametrize("failure_point", ["load", "inference"])
def test_failed_nano_releases_resources_and_recovers(
    pcm_wav: Path, monkeypatch: MonkeyPatch, failure_point: str
) -> None:
    refs: list[weakref.ReferenceType[SDK]] = []
    calls: list[str] = []
    failing = True

    class SDK:
        def __init__(self, **kwargs: object) -> None:
            assert kwargs["model"] == FunASRBackend.MODEL_ID_NANO
            calls.append("load")
            refs.append(weakref.ref(self))
            if failing and failure_point == "load":
                raise OSError("invalid weights")

        def generate(self, **kwargs: object) -> list[dict[str, str]]:
            calls.append("infer")
            if failing:
                raise OSError("invalid weights")
            return [{"text": "主播正在讲解当前画面的玩法。"}]

    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    monkeypatch.delenv("BLC_MODELS_DIR", raising=False)
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=SDK))
    pipeline = ASRPipeline()
    for _ in range(2):
        with pytest.raises(OSError, match="invalid weights"):
            pipeline.transcribe(str(pcm_wav))
    gc.collect()
    if failure_point == "load":
        assert all(ref() is None for ref in refs)
    assert all(info["active_users"] == 0 for info in model_pool.infos())
    failing = False
    result = pipeline.transcribe(str(pcm_wav))
    assert result.backend == "funasr-nano" and not result.fallback_backend
    assert calls.count("load") == (3 if failure_point == "load" else 1)


@pytest.mark.parametrize("reply", [[None], [{"text": None}], [{"text": 17}]])
def test_nano_rejects_invalid_text(monkeypatch: MonkeyPatch, pcm_wav: Path, reply: object) -> None:
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    sdk = SimpleNamespace(generate=lambda **kwargs: reply)
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **kwargs: sdk))
    with pytest.raises(ValueError, match="无效的转写文本"):
        ASRPipeline().transcribe(str(pcm_wav))


@pytest.mark.parametrize(
    "invalid,reason",
    [
        ({"language": ["private-example"]}, "语言字段"),
        ({"sentence_info": [{"text": "句子", "start": "private-example", "end": 80}]}, "句级时间"),
    ],
)
def test_invalid_nano_metadata_excludes_input_from_error(
    monkeypatch: MonkeyPatch, pcm_wav: Path, invalid: dict[str, object], reason: str
) -> None:
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    sdk = SimpleNamespace(generate=lambda **kwargs: [{"text": "测试识别结果。", **invalid}])
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **kwargs: sdk))
    with pytest.raises(ValueError, match=reason) as caught:
        ASRPipeline().transcribe(str(pcm_wav))
    assert "private-example" not in str(caught.value)


@pytest.mark.parametrize("reply", [[None], [{"text": None}], []])
def test_unavailable_auxiliary_preserves_primary(monkeypatch: MonkeyPatch, pcm_wav: Path, reply: object) -> None:
    def load(**kwargs: object) -> object:
        value = reply if kwargs["model"] == FunASRBackend.MODEL_ID_SENSEVOICE else [{"text": "主播正在讲解玩法。"}]
        return SimpleNamespace(generate=lambda **kwargs: value)

    monkeypatch.delenv("BLC_MODELS_DIR", raising=False)
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    monkeypatch.setattr(settings, "asr_sensevoice", True)
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=load))
    result = ASRPipeline().transcribe(str(pcm_wav))
    assert result.primary_status == "success" and result.text == "主播正在讲解玩法。"
    assert result.metadata["sensevoice_status"] == "unavailable"
    assert result.metadata["sensevoice_error_type"] == "ValueError"


@pytest.mark.parametrize("legacy", ["whisper", "paraformer"])
def test_retired_selection_requires_explicit_replacement(monkeypatch: MonkeyPatch, pcm_wav: Path, legacy: str) -> None:
    monkeypatch.setattr(settings, "asr_primary", legacy)
    with pytest.raises(ValueError, match=legacy):
        ASRPipeline().transcribe(str(pcm_wav))
