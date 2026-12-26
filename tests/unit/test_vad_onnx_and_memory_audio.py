"""本地 VAD ONNX Runtime 线程配额 / DirectML 适配与零落盘内存音频共享测试（T2.6）。"""

from __future__ import annotations

import struct
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import numpy as np
import pytest

from app.analysis.transcription import audio_normalization, vad
from app.analysis.transcription.onnx_runtime import (
    build_onnx_session_options,
    create_governed_onnx_session,
    select_onnx_providers,
)
from app.analysis.transcription.pipeline import ASRPipeline
from app.core.asr_devices import device_report
from app.core.config import settings

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


def _write_pcm16_wav(path: Path, samples: np.ndarray) -> None:
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(samples.astype("<i2").tobytes())


def test_select_onnx_providers_handles_directml_cuda_and_cpu() -> None:
    win_dml = ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert select_onnx_providers("cpu", available_providers=win_dml, platform_name="nt") == ["CPUExecutionProvider"]
    assert select_onnx_providers("dml", available_providers=win_dml, platform_name="nt") == [
        "DmlExecutionProvider",
        "CPUExecutionProvider",
    ]
    assert select_onnx_providers("directml", available_providers=win_dml, platform_name="nt") == [
        "DmlExecutionProvider",
        "CPUExecutionProvider",
    ]
    assert select_onnx_providers("auto", available_providers=win_dml, platform_name="nt") == [
        "DmlExecutionProvider",
        "CPUExecutionProvider",
    ]
    # POSIX 下即使传入 dml 也优雅回退至 CPUExecutionProvider
    assert select_onnx_providers("dml", available_providers=win_dml, platform_name="posix") == ["CPUExecutionProvider"]
    cuda_and_dml = ["CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider"]
    assert select_onnx_providers("cuda:0", available_providers=cuda_and_dml, platform_name="nt") == [
        "CUDAExecutionProvider",
        "CPUExecutionProvider",
    ]


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("fallback", [False, True])
def test_onnx_explicit_cuda_index_and_pool_device(
    monkeypatch: MonkeyPatch, tmp_path: Path, index: int, fallback: bool
) -> None:
    import onnxruntime as ort

    from app.analysis.model_pool import ModelPool
    from app.analysis.transcription.onnx_runtime import try_load_onnx_sensevoice

    providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
    received = []

    def session_factory(path: str, **kwargs: object) -> SimpleNamespace:
        received.append(kwargs.get("provider_options"))
        return SimpleNamespace(
            get_providers=lambda: providers[1:] if fallback else providers,
            get_provider_options=lambda: {providers[0]: {"device_id": str(index)}},
        )

    monkeypatch.setattr(ort, "get_available_providers", lambda: providers)
    monkeypatch.setattr(ort, "InferenceSession", session_factory)
    monkeypatch.setitem(
        sys.modules,
        "funasr_onnx",
        SimpleNamespace(
            SenseVoiceSmall=lambda *args, **kwargs: SimpleNamespace(ort_infer=SimpleNamespace(session=None))
        ),
    )
    (tmp_path / "model.onnx").touch()
    requested = f"cuda:{index}"
    monkeypatch.setattr(settings, "asr_auxiliary_device", requested)
    pool = ModelPool()
    with pool.use("auxiliary", "sensevoice", lambda: try_load_onnx_sensevoice(tmp_path, requested)) as model:
        assert model is not None
        assert received == [[{"device_id": str(index)}, {}]]
        assert pool.infos()[0]["device"] == ("cpu" if fallback else requested)


def test_onnx_session_options_disables_mem_pattern_for_directml_and_sets_threads() -> None:
    dml_opts = build_onnx_session_options(
        cpu_threads=2,
        providers=["DmlExecutionProvider", "CPUExecutionProvider"],
    )
    assert dml_opts.intra_op_num_threads == 2
    assert dml_opts.inter_op_num_threads == 1
    assert dml_opts.enable_mem_pattern is False

    cpu_opts = build_onnx_session_options(
        cpu_threads=3,
        providers=["CPUExecutionProvider"],
    )
    assert cpu_opts.intra_op_num_threads == 3
    assert cpu_opts.enable_mem_pattern is True


def test_governed_onnx_session_falls_back_to_cpu_when_hw_provider_fails(monkeypatch: MonkeyPatch) -> None:
    import onnxruntime as ort

    attempts: list[list[str]] = []
    real_session = ort.InferenceSession

    def fake_session(model_path: str, sess_options: object = None, providers: list[str] | None = None):
        prov = list(providers or [])
        attempts.append(prov)
        if "DmlExecutionProvider" in prov:
            raise RuntimeError("DirectML adapter unavailable")
        return real_session(model_path, sess_options=sess_options, providers=prov)

    monkeypatch.setattr(
        "app.analysis.transcription.onnx_runtime.select_onnx_providers",
        lambda _dev: ["DmlExecutionProvider", "CPUExecutionProvider"],
    )
    monkeypatch.setattr(ort, "InferenceSession", fake_session)

    session, active = create_governed_onnx_session(
        vad._silero_sequence_onnx_path(),
        preferred_device="dml",
        explicit_threads=1,
    )
    assert active == "CPUExecutionProvider"
    assert attempts == [["DmlExecutionProvider", "CPUExecutionProvider"], ["CPUExecutionProvider"]]
    assert "CPUExecutionProvider" in session.get_providers()


@pytest.mark.parametrize("provider", ["DmlExecutionProvider", "CPUExecutionProvider"])
def test_vad_serializes_only_the_active_directml_session(monkeypatch: MonkeyPatch, provider: str) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import onnxruntime as ort

    entered = Event()
    overlap = Event()
    release = Event()
    original = ort.InferenceSession.run

    def run(session: ort.InferenceSession, outputs: list[str], inputs: dict[str, np.ndarray]) -> list[np.ndarray]:
        if entered.is_set():
            overlap.set()
        entered.set()
        assert release.wait(5)
        return original(session, outputs, inputs)

    monkeypatch.setattr(vad, "_session_cache", {})
    monkeypatch.setattr(ort.InferenceSession, "get_providers", lambda _: [provider])
    monkeypatch.setattr(ort.InferenceSession, "run", run)
    model = vad._load_model(device="cpu")
    assert isinstance(model.session, vad._DirectMLSession) == (provider == "DmlExecutionProvider")
    samples = np.zeros(16000, dtype=np.float32)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(vad.speech_spans, samples, device="cpu")
        try:
            assert entered.wait(5)
            second = executor.submit(vad.speech_spans, samples, device="cpu")
            assert overlap.wait(2 if provider == "CPUExecutionProvider" else 0.3) == (
                provider == "CPUExecutionProvider"
            )
        finally:
            release.set()
        assert first.result() == second.result() == []


def test_silero_sequence_matches_sdk_across_blocks_and_partial_frames(tmp_path: Path) -> None:
    from silero_vad.sequence_vad import get_speech_timestamps_sequence

    model = vad._load_model(device="cpu")
    reference = vad._build_governed_silero_sequence(model.session)
    samples = np.memmap(tmp_path / "input.pcm", mode="w+", shape=(262145,), dtype=np.float32)
    samples[:] = np.random.default_rng(61).standard_normal(samples.size, dtype=np.float32)
    for count in (0, 1, 511, 512, 513, 262145):
        audio = samples[:count][::-1]
        np.testing.assert_array_equal(model.audio_forward(audio), reference.audio_forward(audio))
        spans = get_speech_timestamps_sequence(
            audio,
            reference,
            min_speech_duration_ms=150,
            min_silence_duration_ms=2000,
            speech_pad_ms=400,
            max_speech_duration_s=4,
        )
        assert vad.speech_spans(audio[None, :], min_speech_ms=150, max_seconds=4, device="cpu") == [
            (s["start"], s["end"]) for s in spans
        ]
    with pytest.raises(ValueError):
        vad.speech_spans(samples[:10].reshape(2, 5), device="cpu")


def test_silero_boundaries_match_official_probability_rules() -> None:
    from silero_vad.utils_vad import get_speech_timestamps_from_probs

    if vad.dispatcher.get_backend() != "Rust":
        return
    native = vad.dispatcher.require_native_backend()
    for raw in (
        [0.5] * 5 + [0.34] * 64 + [0.5] * 5,
        [0.5] * 5 + [0.35] * 65 + [0.49] * 5,
        [0.5] * 180,
        *[([0.6] * 10 + [0.2] * n) * 4 + [0.6] * 20 for n in (3, 4, 62, 63, 64)],
        np.random.default_rng(17).choice([0.0, 0.35, 0.49, 0.5, 1.0], 4097),
    ):
        values = np.asarray(raw, dtype=np.float32)
        for limit in (1.5, 3, 30, float("inf")):
            for minimum in (0, 150, 160):
                samples = len(values) * 512 - 39
                expected = get_speech_timestamps_from_probs(
                    values,
                    min_speech_duration_ms=minimum,
                    min_silence_duration_ms=2000,
                    speech_pad_ms=400,
                    max_speech_duration_s=limit,
                    audio_length_samples=samples,
                )
                assert native.silero_spans(values.tobytes(), samples, limit, minimum, vad._SILENCE_THRESHOLD) == [
                    (s["start"], s["end"]) for s in expected
                ]
    with pytest.raises(ValueError, match="帧数"):
        native.silero_spans(b"", 512, 30, 0, vad._SILENCE_THRESHOLD)
    with pytest.raises(ValueError, match="帧块"):
        native.silero_block(bytes(64 * 4), False)


def test_silero_native_cold_start_does_not_load_torch() -> None:
    if vad.dispatcher.get_backend() == "Rust":
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys,numpy as np; from app.analysis.transcription import vad; assert vad.dispatcher.get_backend()=='Rust'; assert vad.speech_spans(np.zeros(16000,dtype=np.float32),device='cpu')==[]; assert 'torch' not in sys.modules",
            ],
            check=True,
            timeout=90,
        )


def test_vad_respects_performance_governor_threads_and_runs_without_torch(monkeypatch: MonkeyPatch) -> None:
    from app.core import resource_governor

    vad._session_cache.clear()
    monkeypatch.setattr(settings, "performance_profile", "eco")
    eco_budget = resource_governor.current_budget()
    eco_model = vad._load_model()
    assert eco_model.session.get_session_options().intra_op_num_threads == min(4, eco_budget.cpu_threads)

    monkeypatch.setattr(settings, "performance_profile", "custom")
    monkeypatch.setattr(settings, "performance_max_cpu_threads", 1)
    custom_1 = vad._load_model()
    assert custom_1.session.get_session_options().intra_op_num_threads == 1

    monkeypatch.setattr(settings, "performance_max_cpu_threads", 3)
    custom_3 = vad._load_model()
    expected_threads = min(3, max(1, (subprocess.os.cpu_count() or 1)))
    assert custom_3.session.get_session_options().intra_op_num_threads == min(4, expected_threads)

    silence = np.zeros(16000 * 2, dtype=np.float32)
    assert vad.speech_spans(silence) == []

    report = device_report("onnx", "dml")
    assert report["active_provider"] in {"DmlExecutionProvider", "CPUExecutionProvider"}
    assert report["ok"] is (report["active_provider"] == "DmlExecutionProvider")
    if not report["ok"]:
        assert "回退至 CPU" in str(report["error"])


@pytest.mark.parametrize("device", ["cuda", "CUDA:1", "gpu", "dml", "directml", "cpu", "auto"])
def test_onnx_cpu_only_diagnostics_distinguish_automatic_and_explicit_devices(
    monkeypatch: MonkeyPatch, device: str
) -> None:
    import onnxruntime as ort

    monkeypatch.setattr(ort, "get_available_providers", lambda: ["CPUExecutionProvider"])
    report = device_report("onnx", device)
    assert report["requested"] == device
    assert report["active_provider"] == "CPUExecutionProvider"
    assert report["cuda_available"] is False
    if device in {"cpu", "auto"}:
        assert report["ok"] is True and "error" not in report
    else:
        assert report["ok"] is False and "回退至 CPU" in str(report["error"])


def test_onnx_diagnostics_distinguish_cuda_from_directml(monkeypatch: MonkeyPatch) -> None:
    import onnxruntime as ort

    from app.analysis.transcription import onnx_runtime

    monkeypatch.setattr(ort, "get_available_providers", lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"])
    cuda = device_report("onnx", "cuda:0")
    assert cuda["ok"] is True and cuda["active_provider"] == "CUDAExecutionProvider"
    assert cuda["cuda_available"] is True
    monkeypatch.setattr(ort, "get_available_providers", lambda: ["DmlExecutionProvider", "CPUExecutionProvider"])
    monkeypatch.setattr(onnx_runtime, "os", SimpleNamespace(name="nt"))
    for device in ("dml", "gpu", "auto", "cuda"):
        report = device_report("onnx", device)
        assert report["ok"] is (device != "cuda")
        assert report["active_provider"] == "DmlExecutionProvider"
        assert report["cuda_available"] is False
    monkeypatch.setattr(onnx_runtime, "os", SimpleNamespace(name="posix"))
    assert device_report("onnx", "dml")["ok"] is False
    monkeypatch.setattr(ort, "get_available_providers", lambda: [])
    assert device_report("onnx", "auto")["ok"] is False


def test_local_asr_pipeline_shares_memory_audio_with_zero_temp_files_or_memmap(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    # 构造 70 秒（> 60s _BLOCK_FRAMES 阈值）的标准 16kHz 单声道 WAV，旧路径会触发两次 16k WAV 扫描 + 两次 memmap 临时文件写入
    sample_count = 16000 * 70
    pcm = np.zeros(sample_count, dtype="<i2")
    pcm[16000:32000] = 4000
    wav_path = tmp_path / "long_segment.wav"
    _write_pcm16_wav(wav_path, pcm)

    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    monkeypatch.setattr(settings, "asr_sensevoice", True)
    monkeypatch.setattr(settings, "asr_sensevoice_enabled", True)
    monkeypatch.setattr(settings, "asr_vad_max_segment_s", 30)
    monkeypatch.setattr(settings, "performance_profile", "custom")
    monkeypatch.setattr(settings, "performance_asr_batch_size", 3)

    def fail_temp_disk(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("本地内存音频共享路径不应创建临时 WAV 目录或临时 memmap 文件")

    monkeypatch.setattr(audio_normalization, "TemporaryDirectory", fail_temp_disk)
    monkeypatch.setattr(vad, "read_pcm", fail_temp_disk)
    monkeypatch.setattr(tempfile, "TemporaryFile", fail_temp_disk)

    batch_lengths: list[list[int]] = []

    def fake_nano_generate(**kwargs: object) -> list[dict[str, str]]:
        import torch

        inputs = kwargs["input"]
        assert isinstance(inputs, list) and len(inputs) == kwargs.get("batch_size", 1)
        lengths: list[int] = []
        for samples in inputs:
            assert isinstance(samples, torch.Tensor) and samples.ndim == 1
            lengths.append(samples.numel())
            samples.fill_(1)
        batch_lengths.append(lengths)
        return [
            {"text": f"第{i}段零落盘内存共享转写完成，主播正在演示第{i}关卡战术细节。"}
            for i in range(1, len(inputs) + 1)
        ]

    auxiliary_windows: list[np.ndarray] = []

    def read_window(**kwargs: object) -> list[dict[str, str]]:
        window = kwargs["input"]
        assert isinstance(window, np.ndarray) and window.flags.writeable
        auxiliary_windows.append(window)
        return [{"text": "<|Laughter|><|Singing|><|BGM|><|Applause|>"}]

    def fake_auto_model(**kwargs: object) -> object:
        model_name = str(kwargs.get("model", ""))
        if "SenseVoice" in model_name or "sensevoice" in model_name:
            return SimpleNamespace(generate=read_window)
        return SimpleNamespace(generate=fake_nano_generate)

    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=fake_auto_model))

    result = ASRPipeline().transcribe(str(wav_path))
    assert batch_lengths == [[16000 * 10, 16000 * 30, 16000 * 30]]
    np.testing.assert_array_equal(np.concatenate(auxiliary_windows), pcm.astype(np.float32) / 32768)
    assert "零落盘内存共享" in result.text
    assert result.metadata["sensevoice_status"] == "available"
    assert any(ev.event_type == "laughter" for ev in result.emotions)
    assert {"singing", "music", "applause"} <= {ev.event_type for ev in result.emotions}
    assert result.metadata["audio_evidence"]["sample_count"] == sample_count


def test_decode_asr_audio_in_memory_streams_mpegts_and_window_via_pipe(tmp_path: Path) -> None:
    ts_path = tmp_path / "clip.ts"
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "4",
            "-ac",
            "2",
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            str(ts_path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )

    full_buf = audio_normalization.decode_asr_audio_in_memory(str(ts_path))
    assert full_buf.samples.flags.c_contiguous
    assert full_buf.samples.dtype == np.float32
    assert 3.8 <= full_buf.evidence.duration_s <= 4.2
    assert full_buf.evidence.rms > 0.03

    win_buf = audio_normalization.decode_asr_audio_in_memory(str(ts_path), start_s=1.0, end_s=2.5)
    assert win_buf.evidence.sample_count == int(1.5 * 16000)
    assert win_buf.evidence.rms > 0.03

    with pytest.raises(ValueError, match="窗口无效"):
        audio_normalization.decode_asr_audio_in_memory(str(ts_path), start_s=3.0, end_s=2.0)

    # 非 16kHz WAV 也会自动走管道重采样为 16kHz 内存缓冲区
    wav_8k = tmp_path / "8k.wav"
    with wave.open(str(wav_8k), "wb") as w:
        w.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        w.writeframes(struct.pack("<8000h", *([6000] * 8000)))
    resampled = audio_normalization.decode_asr_audio_in_memory(str(wav_8k))
    assert resampled.evidence.sample_count == 16000
