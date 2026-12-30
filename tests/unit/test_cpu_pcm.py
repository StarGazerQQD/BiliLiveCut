"""PCM CPU 内核与真实 WAV 输入的数值、字节序和取消回归。"""

from __future__ import annotations

import math
import random
import struct
import subprocess
import sys
import threading
import time
import wave
from collections.abc import Callable
from pathlib import Path

import pytest

from app.accelerators import dispatcher
from app.accelerators.python_fallback.speedups_round2 import pcm16_statistics as reference
from app.analysis.transcription.audio_normalization import inspect_pcm_audio

Kernel = Callable[[bytes], tuple[int, int, int]]


@pytest.mark.parametrize("kernel", [reference, dispatcher.pcm16_statistics])
@pytest.mark.parametrize("values", [[], [0], [-32768], [32767], [-32768, 32767, -1, 1, 0, 256], [123] * 65537])
def test_pcm_exact_integers(kernel: Kernel, values: list[int]) -> None:
    raw = struct.pack(f"<{len(values)}h", *values)
    assert kernel(raw) == (len(values), sum(v * v for v in values), max(map(abs, values), default=0))


@pytest.mark.parametrize("kernel", [reference, dispatcher.pcm16_statistics])
def test_pcm_covers_every_int16_value_and_internal_block_boundary(kernel: Kernel) -> None:
    values = list(range(-32768, 32768)) * 3 + [-32768]
    raw = struct.pack(f"<{len(values)}h", *values)
    assert kernel(raw) == (len(values), sum(v * v for v in values), 32768)
    assert kernel(bytes([0, 1, 1, 0, 255, 127, 0, 128])) == (4, 256**2 + 1 + 32767**2 + 32768**2, 32768)


@pytest.mark.parametrize("kernel", [reference, dispatcher.pcm16_statistics])
@pytest.mark.parametrize("raw", [b"x", b"abc", bytes(131073)], ids=["one-byte", "three-bytes", "odd-block"])
def test_pcm_rejects_partial_sample(kernel: Kernel, raw: bytes) -> None:
    with pytest.raises(ValueError, match="不完整采样"):
        kernel(raw)


def test_pcm_random_blocks_match_integer_oracle() -> None:
    rng = random.Random(1809)
    for size in [1, 2, 17, 63, 65535, 65536, 65537, 131073]:
        values = [rng.randrange(-32768, 32768) for _ in range(size)]
        raw = struct.pack(f"<{size}h", *values)
        assert dispatcher.pcm16_statistics(raw) == reference(raw)


def write_wav(path: Path, samples: list[int]) -> None:
    """生成固定小端 PCM16 测试音频。"""
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(struct.pack(f"<{len(samples)}h", *samples))


@pytest.mark.parametrize("count", [101, 530017])
def test_streamed_audio_matches_whole_signal(tmp_path: Path, count: int) -> None:
    import numpy as np

    from app.analysis.audio import analyze_audio, compute_rms_envelope, extract_pcm, find_silences

    samples = [100] * (count // 2) + [24000] * (count - count // 2)
    path = tmp_path / "long.wav"
    write_wav(path, samples)
    pcm = extract_pcm(str(path))
    np.testing.assert_array_equal(pcm, np.asarray(samples, dtype=np.float32) / 32768)
    expected_time, expected_value = compute_rms_envelope(pcm)
    result = analyze_audio(str(path))
    np.testing.assert_array_equal(result.times, expected_time)
    np.testing.assert_array_equal(result.rms, expected_value)
    assert result.duration_s == count / 16000
    assert result.silences == find_silences(expected_time, expected_value)


@pytest.mark.parametrize("cancel", [False, True])
def test_stalled_pcm_pipe_is_interrupted_and_joined(monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    from app.analysis import audio
    from app.core.cancellation import OperationCancelledError, cancellation_scope
    from app.pipeline import lifecycle

    command = [sys.executable, "-c", "import time; time.sleep(30)"]
    monkeypatch.setattr(audio, "_ffmpeg_pcm_command", lambda _path, *, timeline_s=None: command)
    before = set(lifecycle._subprocesses)
    start = time.monotonic()
    with cancellation_scope(lambda: cancel and time.monotonic() - start > 0.15):
        with pytest.raises(OperationCancelledError if cancel else RuntimeError) as exc:
            audio._stream_pcm_frames("silent-pipe", 1600, timeout=10 if cancel else 0.3)
    if not cancel:
        assert isinstance(exc.value.__cause__, subprocess.TimeoutExpired)
    assert time.monotonic() - start < 8
    assert set(lifecycle._subprocesses) == before
    assert not any(t.name.startswith("blc-pcm") for t in threading.enumerate())


def test_long_vad_input_retains_one_contiguous_timeline(tmp_path: Path) -> None:
    import numpy as np

    from app.analysis.transcription.vad import _BLOCK_FRAMES, read_pcm

    samples = [0] * (_BLOCK_FRAMES - 1) + [-32768, 32767, 42]
    path = tmp_path / "vad.wav"
    write_wav(path, samples)
    audio = read_pcm(str(path))
    assert isinstance(audio, np.memmap)
    assert audio.flags.c_contiguous and audio.dtype == np.float32
    np.testing.assert_array_equal(audio, np.asarray(samples, dtype=np.float32) / 32768)
    with path.open("r+b") as stream:
        stream.truncate(path.stat().st_size - 2)
    with pytest.raises(ValueError, match="样本数"):
        read_pcm(str(path))


def test_wav_evidence_preserves_energy_across_blocks(tmp_path: Path) -> None:
    samples = [-32768, 32767, 0, -100, 200] * 28000
    path = tmp_path / "audio.wav"
    write_wav(path, samples)
    evidence = inspect_pcm_audio(str(path))
    assert evidence.sample_count == len(samples)
    assert evidence.duration_s == len(samples) / 16000
    assert evidence.rms == math.sqrt(sum(v * v for v in samples) / len(samples)) / 32768
    assert evidence.peak == 1.0


def test_wav_cancellation_between_blocks_still_aborts(tmp_path: Path) -> None:
    path = tmp_path / "audio.wav"
    write_wav(path, [1] * 131073)
    calls = 0

    def cancel() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("cancelled scan")

    with pytest.raises(RuntimeError, match="cancelled scan"):
        inspect_pcm_audio(str(path), check_cancelled=cancel)
    assert calls == 2


@pytest.mark.parametrize("remove", [1, 2, 4])
def test_wav_truncation_still_rejected(tmp_path: Path, remove: int) -> None:
    path = tmp_path / "audio.wav"
    write_wav(path, [-32768, 32767, 0])
    path.write_bytes(path.read_bytes()[:-remove])
    with pytest.raises(ValueError, match="不完整采样|帧数无效"):
        inspect_pcm_audio(str(path))


@pytest.mark.parametrize("kernel", [reference, dispatcher.pcm16_statistics])
@pytest.mark.parametrize("raw", [None, bytearray(b"ab"), memoryview(b"ab"), "ab", 2])
def test_pcm_rejects_nonimmutable_bytes(kernel: Kernel, raw: object) -> None:
    with pytest.raises(TypeError):
        kernel(raw)  # type: ignore[arg-type]


def test_waveform_peaks_exact_rounding_across_all_int16_values() -> None:
    from app.accelerators.python_fallback.speedups_round2 import pcm16_waveform_peaks as py_peaks

    all_i16 = list(range(-32768, 32768))
    raw = struct.pack(f"<{len(all_i16)}h", *all_i16)
    expected = [round(abs(v) / 32768.0, 4) for v in all_i16]
    assert dispatcher.pcm16_waveform_peaks(raw, len(all_i16)) == expected
    assert py_peaks(raw, len(all_i16)) == expected
    assert dispatcher.pcm16_waveform_peaks(raw, 400) == py_peaks(raw, 400)
    assert dispatcher.pcm16_waveform_peaks(b"\x00\x00", 8) == [0.0] * 8
    assert dispatcher.pcm16_waveform_peaks(b"", 0) == []
    for resolution in (-100, -1, 0):
        assert dispatcher.pcm16_waveform_peaks(raw, resolution) == py_peaks(raw, resolution) == []


@pytest.mark.parametrize("chunk_step", [1, 3, 17, 1601, 65536])
def test_pcm_stream_accumulator_arbitrary_odd_byte_chunk_boundaries(chunk_step: int) -> None:
    import numpy as np

    from app.accelerators.python_fallback.speedups_round2 import PcmStreamAccumulator as PyAcc

    rng = random.Random(202612 + chunk_step)
    samples = [rng.randrange(-32768, 32768) for _ in range(1600 * 5 + 37)]
    raw = struct.pack(f"<{len(samples)}h", *samples)

    native_acc = dispatcher.create_pcm_stream_accumulator(1600)
    py_acc = PyAcc(1600)
    for pos in range(0, len(raw), chunk_step):
        piece = raw[pos : pos + chunk_step]
        native_acc.feed(piece)
        py_acc.feed(piece)

    n_count, n_bytes = native_acc.finish()
    p_count, p_bytes = py_acc.finish()
    assert n_count == p_count == len(samples)
    np.testing.assert_array_equal(
        np.frombuffer(n_bytes, dtype="<f4"),
        np.frombuffer(p_bytes, dtype="<f4"),
    )

    broken_acc = dispatcher.create_pcm_stream_accumulator(1600)
    broken_acc.feed(b"\x01\x02\x03")
    with pytest.raises(ValueError, match="不完整"):
        broken_acc.finish()
