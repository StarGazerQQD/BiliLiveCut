from __future__ import annotations

from functools import lru_cache

import numpy as np
from numpy.typing import NDArray


@lru_cache(maxsize=2)
def _plan(high_freq: int) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    window = np.hanning(400) ** 0.85
    edges = 1127 * np.log1p(np.array([20, 8000 + high_freq]) / 700)
    centers = np.linspace(*edges, 82)[1:-1]
    mel = 1127 * np.log1p(np.arange(256) * (16000 / 512) / 700)
    filters = np.maximum(0.0, 1 - np.abs(mel[:, None] - centers) / ((edges[1] - edges[0]) / 81))
    return window, filters


def kaldi_fbank_f32(
    samples: NDArray[np.float32], *, high_freq: int = 0, subtract_mean: bool = False
) -> NDArray[np.float32]:
    """以对称延拓、Povey 窗及功率谱计算固定 80 维对数 Mel 特征。"""
    if high_freq not in (0, -400):
        raise ValueError("不支持的声学频率上限")
    if samples.ndim != 1 or samples.size < 400:
        raise ValueError("声学输入需要至少 400 个单声道样本")
    if not np.isfinite(samples).all():
        raise ValueError("声学输入包含非有限值")
    window, filters = _plan(high_freq)
    padded = np.pad(samples, (120, 200), mode="symmetric")
    frames = np.lib.stride_tricks.sliding_window_view(padded, 400)[::160][: (len(samples) + 80) // 160]
    signal = frames - frames.mean(axis=1, keepdims=True, dtype=np.float64)
    signal -= 0.97 * np.concatenate((signal[:, :1], signal[:, :-1]), axis=1)
    power = np.abs(np.fft.rfft(signal * window, n=512, axis=1)[:, :256]) ** 2
    features = np.log(np.maximum(power @ filters, np.finfo(np.float32).eps)).astype(np.float32)
    if subtract_mean:
        features -= features.mean(axis=0, dtype=np.float64).astype(np.float32)
    return features
