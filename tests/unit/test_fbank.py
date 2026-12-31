from __future__ import annotations

import subprocess
import sys

import numpy as np
import pytest

from app.accelerators import dispatcher
from app.accelerators.python_fallback._fbank import kaldi_fbank_f32 as reference
from app.models.optional_assets import CTC_DEPS, SPEAKER_DEPS


@pytest.mark.parametrize("size", [400, 401, 559, 560, 16000, 32083])
@pytest.mark.parametrize("high,center", [(-400, False), (0, True)])
def test_acoustic_features_match_symmetric_windows_on_strided_samples(size: int, high: int, center: bool) -> None:
    samples = np.random.default_rng(451).uniform(-1, 1, size * 2).astype(np.float32)[::-2]
    samples.flags.writeable = False
    result = dispatcher.kaldi_fbank_f32(samples, high_freq=high, subtract_mean=center)
    assert result.shape == ((size + 80) // 160, 80)
    assert result.dtype == np.float32 and result.flags.c_contiguous
    np.testing.assert_allclose(result, reference(samples, high_freq=high, subtract_mean=center), rtol=0, atol=2e-6)
    if center:
        np.testing.assert_allclose(result.mean(axis=0, dtype=np.float64), 0, atol=1e-6)


def test_ctc_and_speaker_features_match_torchaudio_reference_edges() -> None:
    # TorchAudio 2.11.1 CPU，首尾帧每隔十个频带抽取一个，独立于两个新实现。
    samples = np.random.default_rng(991).uniform(-0.4, 0.4, 160060).astype(np.float32)
    ctc = dispatcher.kaldi_fbank_f32(samples, high_freq=-400)
    speaker = dispatcher.kaldi_fbank_f32(samples, subtract_mean=True)
    np.testing.assert_allclose(
        ctc[[0, -1], ::10],
        [
            [-5.058710, -2.110003, 0.216761, 0.388040, 2.610474, 2.801076, 1.732953, 5.555891],
            [-7.735764, -2.053160, -0.662002, 1.076465, 1.990187, 2.620248, 3.188846, 4.890078],
        ],
        rtol=0,
        atol=1e-4,
    )
    np.testing.assert_allclose(
        speaker[[0, -1], ::10],
        [
            [0.740160, 0.590967, 0.516685, -0.544096, 0.399822, 0.416406, 0.354741, 0.369937],
            [-2.003987, 0.168087, -0.137651, 0.270594, 0.311023, -0.183958, -0.018717, 0.795122],
        ],
        rtol=0,
        atol=1e-4,
    )


def test_fbank_silence_and_invalid_inputs() -> None:
    samples = np.zeros(800, dtype=np.float32)
    for kernel in (dispatcher.kaldi_fbank_f32, reference):
        np.testing.assert_allclose(kernel(samples), np.log(np.finfo(np.float32).eps))
        np.testing.assert_array_equal(kernel(samples, subtract_mean=True), np.zeros((5, 80)))
        with pytest.raises(ValueError, match="频率"):
            kernel(samples, high_freq=-8000)
        for bad in (samples[:399], samples[None], np.full(400, np.inf, dtype=np.float32)):
            with pytest.raises(ValueError, match="声学输入"):
                kernel(bad)


def test_fbank_in_fresh_process_does_not_import_torch() -> None:
    assert {"torch", "torchaudio"}.isdisjoint(CTC_DEPS + SPEAKER_DEPS)
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, numpy as np; from app.accelerators.dispatcher import kaldi_fbank_f32; "
            "kaldi_fbank_f32(np.zeros(400, dtype=np.float32)); assert not {'torch', 'torchaudio'} & sys.modules.keys()",
        ],
        check=True,
        timeout=30,
    )
