"""本地主 ASR 时长分桶动态批处理、双缓冲预取、占空比节流与 eco 空闲卸载测试（T2.7）。"""

from __future__ import annotations

import sys
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import numpy as np
import pytest
import torch

from app.analysis import model_pool as model_pool_mod
from app.analysis.model_pool import ModelPool
from app.analysis.transcription import vad
from app.analysis.transcription.local_audio import SpeechChunkSpec, build_duration_bucketed_batches
from app.analysis.transcription.models import recognition_evidence
from app.analysis.transcription.pipeline import ASRPipeline
from app.analysis.transcription.qwen import QwenASRBackend
from app.core import resource_governor
from app.core.config import settings

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


def _write_wav(path: Path, sample_count: int) -> None:
    pcm = (np.sin(np.arange(sample_count) * 2 * np.pi * 220 / 16000) * 5000).astype("<i2")
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(pcm.tobytes())


def test_duration_bucketed_batches_group_similar_lengths_and_keep_eco_sequential() -> None:
    specs = [
        SpeechChunkSpec(index=0, begin=0, stop=16000 * 25, start_s=0.0, end_s=25.0),
        SpeechChunkSpec(index=1, begin=400000, stop=400000 + 16000 * 3, start_s=25.0, end_s=28.0),
        SpeechChunkSpec(index=2, begin=500000, stop=500000 + 16000 * 24, start_s=31.25, end_s=55.25),
        SpeechChunkSpec(index=3, begin=900000, stop=900000 + 16000 * 4, start_s=56.25, end_s=60.25),
    ]
    eco_batches = build_duration_bucketed_batches(specs, batch_size=1)
    assert [[item.index for item in b] for b in eco_batches] == [[0], [1], [2], [3]]

    bucketed = build_duration_bucketed_batches(specs, batch_size=2)
    # 短句 (index 1: 3s, index 3: 4s) 同批，长句 (index 2: 24s, index 0: 25s) 同批
    assert [[item.index for item in b] for b in bucketed] == [[1, 3], [2, 0]]


def test_funasr_incomplete_batch_is_not_assigned_to_first_chunk(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    wav_path = tmp_path / "two-spans.wav"
    _write_wav(wav_path, 16000 * 45)
    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    monkeypatch.setattr(settings, "asr_vad_max_segment_s", 30)
    monkeypatch.setattr(settings, "performance_profile", "custom")
    monkeypatch.setattr(settings, "performance_asr_batch_size", 2)
    calls: list[int] = []

    class IncompleteNano:
        def generate(self, **kwargs: object) -> list[dict[str, str]]:
            inputs = kwargs["input"]
            assert isinstance(inputs, list)
            calls.append(len(inputs))
            return [{"text": "无法确定这条结果属于哪一段。"}]

    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **_kw: IncompleteNano()))
    with pytest.raises(ValueError, match="批量识别返回条数与输入不一致"):
        ASRPipeline().transcribe(str(wav_path))
    assert calls == [2]


@pytest.mark.parametrize("batch_size", [1, 3])
@pytest.mark.parametrize("empty", ["middle", "all", "missing"])
def test_local_asr_keeps_nonempty_windows_only_for_valid_partial_output(
    tmp_path: Path, monkeypatch: MonkeyPatch, batch_size: int, empty: str
) -> None:
    from silero_vad import sequence_vad

    path = tmp_path / "speech.wav"
    _write_wav(path, 16000 * 11)
    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_vad_enabled", True)
    monkeypatch.setattr(settings, "asr_sensevoice", False)
    monkeypatch.setattr(settings, "performance_profile", "custom")
    monkeypatch.setattr(settings, "performance_asr_batch_size", batch_size)

    def detect(audio: np.ndarray, model: object, **options: object) -> list[dict[str, int]]:
        assert options["min_speech_duration_ms"] == 150
        return [{"start": start * 16000, "end": end * 16000} for start, end in [(0, 4), (5, 6), (8, 11)]]

    def generate(**options: object) -> list[dict[str, str]]:
        inputs = options["input"]
        assert isinstance(inputs, list)
        output: list[dict[str, str]] = []
        for tensor in inputs:
            if tensor.numel() == 16000 or empty == "all":
                output.append({} if empty == "missing" else {"text": " "})
            else:
                output.append({"text": "主播介绍了挑战规则。" if tensor.numel() == 64000 else "最后完成了挑战。"})
        return output

    # 该用例通过 Silero SDK 边界提供已知人声窗口，原生路径另用真实 ONNX 对照。
    monkeypatch.setattr(vad.dispatcher, "_rust_backend", None)
    monkeypatch.setattr(sequence_vad, "get_speech_timestamps_sequence", detect)
    sdk = SimpleNamespace(generate=generate)
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **kwargs: sdk))
    if empty == "all":
        with pytest.raises(RuntimeError, match="ASREmptyOutput"):
            ASRPipeline().transcribe(str(path))
    elif empty == "missing":
        with pytest.raises(ValueError, match="无效的转写文本"):
            ASRPipeline().transcribe(str(path))
    else:
        result = ASRPipeline().transcribe(str(path))
        assert result.text == "主播介绍了挑战规则。\n最后完成了挑战。"
        assert [(segment.start, segment.end) for segment in result.segments] == [(0, 4), (8, 11)]
        assert recognition_evidence(result)["asr_empty_windows"] == [{"start_s": 5, "end_s": 6}]
        assert result.result_type == "speech"


@pytest.mark.parametrize(
    ("count", "sizes"),
    [(399, [400]), (80000, [80000]), (80001, [40000, 40001]), (163999, [80000, 41999, 42000]), (84000, [80000, 4000])],
)
def test_nano_and_sensevoice_avoid_tiny_tails_and_preserve_source_time(
    tmp_path: Path, monkeypatch: MonkeyPatch, count: int, sizes: list[int]
) -> None:
    path = tmp_path / "short-tail.wav"
    _write_wav(path, count)
    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    monkeypatch.setattr(settings, "asr_vad_max_segment_s", 5)
    monkeypatch.setattr(settings, "asr_sensevoice", True)
    monkeypatch.setattr(settings, "asr_sensevoice_enabled", True)
    monkeypatch.setattr(settings, "performance_profile", "eco")
    primary: list[int] = []
    auxiliary: list[int] = []

    def generate(**options: object) -> list[dict[str, str]]:
        inputs = options["input"]
        if isinstance(inputs, list):
            primary.append(inputs[0].numel())
            return [{"text": f"第{len(primary)}次尝试顺利完成。"}]
        assert isinstance(inputs, np.ndarray)
        auxiliary.append(len(inputs))
        return [{"text": "<|Laughter|>"}]

    sdk = SimpleNamespace(generate=generate)
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **kwargs: sdk))
    result = ASRPipeline().transcribe(str(path))
    assert primary == auxiliary == sizes
    assert result.metadata["audio_evidence"]["sample_count"] == count
    assert result.segments[-1].end == result.emotions[-1].end == count / 16000
    assert all(left.end == right.start for left, right in zip(result.segments, result.segments[1:], strict=False))


def test_funasr_turbo_batched_order_vs_eco_duty_cycle_throttling(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    wav_path = tmp_path / "multi_span.wav"
    _write_wav(wav_path, 16000 * 80)

    # 4 段长短交替的 VAD 语音区间：20s, 3s, 19s, 4s
    fake_spans = [
        (0, 16000 * 20),
        (16000 * 22, 16000 * 25),
        (16000 * 28, 16000 * 47),
        (16000 * 50, 16000 * 54),
    ]
    monkeypatch.setattr(vad, "speech_spans", lambda *_a, **_kw: fake_spans)
    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_vad_enabled", True)
    monkeypatch.setattr(settings, "asr_sensevoice", False)

    batch_sizes_seen: list[int] = []
    throttle_calls: list[float] = []

    def fake_throttle(elapsed_s: float, **_kwargs: object) -> float:
        throttle_calls.append(elapsed_s)
        return 0.0

    monkeypatch.setattr(resource_governor, "throttle_gpu_duty_cycle", fake_throttle)

    class BatchAwareNano:
        def generate(self, **kwargs: object) -> list[dict[str, object]]:
            inputs = kwargs["input"]
            assert isinstance(inputs, list)
            batch_sizes_seen.append(len(inputs))
            # 按采样长度生成唯一可识别文本，验证乱序分桶后仍严格按原时间轴拼装
            out = []
            for tensor in inputs:
                sec = round(int(tensor.shape[0]) / 16000)
                out.append(
                    {
                        "text": f"时长{sec}秒语音段内容完整。",
                        "sentence_info": [{"text": f"时长{sec}秒语音段内容完整。", "start": 0, "end": sec * 1000}],
                    }
                )
            return out

    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **_kw: BatchAwareNano()))

    # 1) turbo 档：batch_size=8，4 段一次批量推理完成，且重排回 20s -> 3s -> 19s -> 4s 时间顺序
    monkeypatch.setattr(settings, "performance_profile", "turbo")
    turbo_res = ASRPipeline().transcribe(str(wav_path))
    assert batch_sizes_seen == [4]
    assert throttle_calls == []
    assert turbo_res.text.splitlines() == [
        "时长20秒语音段内容完整。",
        "时长3秒语音段内容完整。",
        "时长19秒语音段内容完整。",
        "时长4秒语音段内容完整。",
    ]
    assert [round(seg.start) for seg in turbo_res.segments] == [0, 22, 28, 50]

    # 2) eco 档：batch_size=1，逐段串行并在段间调用 3 次占空比微休眠
    batch_sizes_seen.clear()
    throttle_calls.clear()
    monkeypatch.setattr(settings, "performance_profile", "eco")
    eco_res = ASRPipeline().transcribe(str(wav_path))
    assert batch_sizes_seen == [1, 1, 1, 1]
    assert len(throttle_calls) == 3
    assert eco_res.text == turbo_res.text


@pytest.mark.parametrize("failure", ["recover", "persistent", "other"])
def test_nano_retries_only_the_failed_batch_and_remaining_windows_after_oom(
    tmp_path: Path, monkeypatch: MonkeyPatch, failure: str
) -> None:
    path = tmp_path / "retry.wav"
    _write_wav(path, 16000 * 29)
    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    monkeypatch.setattr(settings, "asr_vad_max_segment_s", 5)
    monkeypatch.setattr(settings, "asr_sensevoice", False)
    monkeypatch.setattr(settings, "performance_profile", "custom")
    monkeypatch.setattr(settings, "performance_asr_batch_size", 2)
    widths: list[int] = []
    lines = iter(
        [
            "尾声准备结束直播。",
            "开场介绍挑战规则。",
            "抽取第一个任务。",
            "展示新的装备。",
            "进入下一段挑战。",
            "宣布最后的成绩。",
        ]
    )

    def generate(**options: object) -> list[dict[str, str]]:
        inputs = options["input"]
        assert isinstance(inputs, list) and options["batch_size"] == len(inputs)
        assert options["hotwords"] == ["第一关", "第二关"]
        widths.append(len(inputs))
        if len(widths) == 2:
            if failure == "other":
                raise RuntimeError("模型输出异常")
            inputs[0].zero_()
            raise torch.cuda.OutOfMemoryError("batch")
        if len(widths) == 3 and failure == "persistent":
            raise torch.cuda.OutOfMemoryError("single")
        assert all(tensor.count_nonzero() for tensor in inputs)
        return [{"text": next(lines)} for _ in inputs]

    sdk = SimpleNamespace(generate=generate)
    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **kwargs: sdk))
    pipeline = ASRPipeline()
    if failure == "persistent":
        with pytest.raises(torch.cuda.OutOfMemoryError, match="single"):
            pipeline.transcribe(str(path), "第一关,第二关")
        assert widths == [2, 2, 1]
    elif failure == "other":
        with pytest.raises(RuntimeError, match="模型输出异常"):
            pipeline.transcribe(str(path), "第一关,第二关")
        assert widths == [2, 2]
    else:
        result = pipeline.transcribe(str(path), "第一关,第二关")
        assert widths == [2, 2, 1, 1, 1, 1]
        assert result.metadata["asr_batches_executed"] == len(widths)
        assert recognition_evidence(result)["asr_batch_oom_fallback"] is True
        assert [seg.start for seg in result.segments] == [0, 5, 10, 15, 20, 25]
        assert result.text.startswith("开场介绍挑战规则。") and result.text.endswith("尾声准备结束直播。")


@pytest.mark.parametrize("batch_oom", [False, True])
def test_qwen_backend_requests_sdpa_and_supports_batched_decode(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    batch_oom: bool,
) -> None:
    model_dir = tmp_path / "qwen3_asr"
    model_dir.mkdir()
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "asr_primary", "qwen3_asr")
    monkeypatch.setattr(settings, "asr_vad_enabled", True)
    monkeypatch.setattr(settings, "asr_sensevoice", False)
    monkeypatch.setattr(settings, "performance_profile", "balanced")

    wav_path = tmp_path / "qwen_batch.wav"
    _write_wav(wav_path, 16000 * 20)
    monkeypatch.setattr(vad, "speech_spans", lambda *_a, **_kw: [(0, 16000 * 5), (16000 * 8, 16000 * 14)])

    seen_attn: list[str | None] = []
    seen_batch_widths: list[int] = []

    class BatchInputs(dict[str, torch.Tensor]):
        def to(self, _device: torch.device, _dtype: torch.dtype) -> BatchInputs:
            return self

    class Processor:
        @classmethod
        def from_pretrained(cls, _source: str, **_opts: object) -> Processor:
            return cls()

        def apply_transcription_request(
            self,
            *,
            audio: object,
            prompt: str | None,
            language: str | None,
            return_tensors: str,
        ) -> BatchInputs:
            _ = prompt, language, return_tensors
            batch_n = len(audio) if isinstance(audio, list) else 1
            seen_batch_widths.append(batch_n)
            return BatchInputs(input_ids=torch.ones((batch_n, 3), dtype=torch.long))

        def decode(self, generated: torch.Tensor, *, return_format: str) -> list[dict[str, str]]:
            assert return_format == "parsed"
            return [
                {"transcription": f"第{idx + 1}条Qwen批量识别正文。", "language": "Chinese"}
                for idx in range(generated.shape[0])
            ]

    class Model:
        device = torch.device("cpu")
        dtype = torch.float32
        generation_config = SimpleNamespace(eos_token_id=9)

        @classmethod
        def from_pretrained(
            cls,
            _source: str,
            *,
            dtype: torch.dtype,
            attn_implementation: str | None = None,
            **_opts: object,
        ) -> Model:
            _ = dtype
            seen_attn.append(attn_implementation)
            return cls()

        def to(self, _device: str) -> Model:
            return self

        def eval(self) -> Model:
            return self

        def generate(self, **inputs: torch.Tensor) -> torch.Tensor:
            bsz = inputs["input_ids"].shape[0]
            if batch_oom and bsz > 1:
                raise torch.cuda.OutOfMemoryError("batch")
            out = torch.full((bsz, 5), 9, dtype=torch.long)
            out[:, :3] = 1
            out[:, 3] = 7
            return out

    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(AutoProcessor=Processor, AutoModelForMultimodalLM=Model),
    )

    result = QwenASRBackend().transcribe(str(wav_path))
    assert seen_attn == ["sdpa"]
    assert seen_batch_widths == ([2, 1, 1] if batch_oom else [2])
    assert result.metadata.get("asr_batch_oom_fallback", False) is batch_oom
    assert len(result.segments) == 2
    assert result.language == "Chinese"


@pytest.mark.parametrize("profile", ["balanced", "turbo", "custom"])
@pytest.mark.parametrize("timeout", [0, 3600])
def test_model_pool_respects_non_eco_timeout(
    temp_db: None, monkeypatch: MonkeyPatch, profile: str, timeout: int
) -> None:
    clock = [100.0]
    monkeypatch.setattr(model_pool_mod, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    monkeypatch.setattr(settings, "asr_primary_keep_loaded", False)
    monkeypatch.setattr(settings, "asr_model_idle_unload_seconds", timeout)
    monkeypatch.setattr(settings, "performance_profile", profile)
    pool = ModelPool()
    with pool.use("primary", "fixture", object):
        pass
    clock[0] += 3599.0
    assert pool.cleanup_idle() == 0
    clock[0] += 1.0
    assert pool.cleanup_idle() == int(timeout > 0)


def test_model_pool_eco_mode_proactively_unloads_idle_resident_models(
    temp_db: None,
    monkeypatch: MonkeyPatch,
) -> None:
    clock = [100.0]
    monkeypatch.setattr(model_pool_mod, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    monkeypatch.setattr(settings, "asr_primary_keep_loaded", True)
    monkeypatch.setattr(settings, "asr_model_idle_unload_seconds", 900)

    pool = ModelPool()
    with pool.use("primary", "resident-gpu-model", object):
        pass

    # balanced 模式下 keep_loaded=True 的主模型保持常驻
    monkeypatch.setattr(settings, "performance_profile", "balanced")
    clock[0] = 400.0
    assert pool.cleanup_idle() == 0
    assert len(pool.infos()) == 1

    # 切入 eco（或录制自动避让 eco）后，超过 180s 空闲上限主动卸载释放显存
    monkeypatch.setattr(settings, "performance_profile", "eco")
    clock[0] = 250.0  # 仅空闲 150s (< 180s)
    assert pool.cleanup_idle() == 0
    clock[0] = 285.0  # 空闲 185s (>= 180s)
    assert pool.cleanup_idle() == 1
    assert pool.infos() == []
