"""音频特征提取。

通过 FFmpeg 将片段解码为 16kHz 单声道 PCM,在内存中计算:

* RMS 能量包络(用于音量峰值打分);
* 静音区间(用于把切片边界吸附到自然停顿,避免断在词中间)。

长音频经临时文件分块计算，保留完整时间轴和全局峰值。
"""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from typing import BinaryIO

import numpy as np
from loguru import logger

from app.accelerators.dispatcher import (
    audio_peak_offsets as select_audio_peak_offsets,
)
from app.accelerators.dispatcher import find_silence_ranges
from app.core.config import settings
from app.core.process_control import run_cancellable
from app.core.sanitize import safe_exception_summary

# 解码目标参数:16kHz 足够语音分析,单声道降低数据量。
_SAMPLE_RATE = 16000


@dataclass(slots=True)
class AudioFeatures:
    """片段的音频特征。

    :param sample_rate: 采样率(Hz)。
    :param hop_s: RMS 包络的帧步长(秒)。
    :param times: 每个 RMS 帧的中心时间(秒),形状 ``(n,)``。
    :param rms: 每帧 RMS 能量(已归一化到峰值=1),形状 ``(n,)``。
    :param duration_s: 音频总时长(秒)。
    :param silences: 静音区间列表 ``[(start_s, end_s), ...]``。
    """

    sample_rate: int
    hop_s: float
    times: np.ndarray
    rms: np.ndarray
    duration_s: float
    silences: list[tuple[float, float]]

    def peak_offset(self) -> float:
        """返回能量最高帧对应的时间偏移(秒)。

        :returns: 峰值时间(秒);无数据时返回 0。
        """
        if self.rms.size == 0:
            return 0.0
        return float(self.times[int(np.argmax(self.rms))])

    def peak_offsets(
        self,
        *,
        limit: int = 4,
        min_distance_s: float = 25.0,
        min_prominence: float = 0.15,
    ) -> list[float]:
        """返回按时间排序、彼此分离的局部能量峰值。

        全局最大值始终保留；其余局部峰值必须明显高于中位能量，并与已选
        峰值保持 ``min_distance_s`` 间隔。这样一个五分钟录制分段可以产生
        多个独立高光判断窗口，同时避免同一阵笑声被重复打点。

        :param limit: 最多返回的峰值数。
        :param min_distance_s: 峰值之间的最小时间距离（秒）。
        :param min_prominence: 相对中位能量的最小突出度。
        :returns: 峰值时间偏移列表（秒，升序）。
        """
        return select_audio_peak_offsets(
            self.times,
            self.rms,
            limit=limit,
            min_distance_s=min_distance_s,
            min_prominence=min_prominence,
        )

    def volume_score(self) -> float:
        """计算音量维度的高光分(0-1)。

        思路:峰值相对于中位数的"突出程度"。安静片段中位数低、突发声音
        峰值高,比值越大越可能是爆点。用 ``1 - median/peak`` 近似突出度。

        :returns: 归一化音量分(0-1)。
        """
        if self.rms.size == 0:
            return 0.0
        peak = float(np.max(self.rms))
        median = float(np.median(self.rms))
        if peak <= 1e-6:
            return 0.0
        prominence = 1.0 - (median / peak)
        return float(np.clip(prominence, 0.0, 1.0))


def analysis_probe_offsets(
    peak_offsets: list[float],
    *,
    duration_s: float,
    limit: int,
    min_distance_s: float,
) -> list[float]:
    """用真实音量峰值与均匀覆盖点组成分散的高光分析探针。

    音量峰值只是一种触发信号；直播中的语言梗、反转和低声量事件不能因为
    没有明显音量局部极值而完全不被分析。函数优先保留真实峰值，再从等分
    时间轴中选择离现有探针最远的点，直到达到配置上限。
    """
    if limit <= 0 or duration_s <= 0:
        return []
    duration = float(duration_s)
    minimum_distance = max(0.0, float(min_distance_s))
    selected: list[float] = []
    for raw_offset in peak_offsets:
        offset = max(0.0, min(float(raw_offset), duration))
        if any(abs(offset - existing) < minimum_distance for existing in selected):
            continue
        selected.append(offset)
        if len(selected) >= limit:
            return sorted(selected)

    anchors = [duration * index / (limit + 1) for index in range(1, limit + 1)]
    while anchors and len(selected) < limit:
        offset = max(
            anchors,
            key=lambda item: min((abs(item - existing) for existing in selected), default=duration),
        )
        anchors.remove(offset)
        if any(abs(offset - existing) < minimum_distance for existing in selected):
            continue
        selected.append(offset)
    return sorted(selected)


def _decode_pcm(path: str, stream: BinaryIO) -> int:
    """用 FFmpeg 把媒体文件解码为临时 PCM16 流，返回样本数。

    FFmpeg 参数说明:

    * ``-i path``:输入文件;
    * ``-vn``:忽略视频流,只处理音频;
    * ``-ac 1``:混为单声道;
    * ``-ar 16000``:重采样到 16kHz;
    * ``-f s16le``:输出 16-bit 小端有符号 PCM(裸流);
    * ``-acodec pcm_s16le``:对应编码器;
    * ``pipe:1``:由调用方将 stdout 重定向至自动清理的临时文件。

    :param path: 媒体文件路径。
    :returns: 单声道采样数。
    :raises RuntimeError: FFmpeg 执行失败时。
    """
    cmd = [
        settings.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        path,
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(_SAMPLE_RATE),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]
    try:
        from app.pipeline.lifecycle import shutdown_event

        run_cancellable(
            cmd, stdout=stream, stderr=subprocess.PIPE, check=True, timeout=600, cancel_check=shutdown_event.is_set
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"FFmpeg 解码音频失败: {safe_exception_summary(exc)}") from exc

    size = stream.seek(0, 2)
    stream.seek(0)
    if size % 2:
        raise ValueError("解码得到不完整的 PCM16 采样")
    if not size:
        logger.warning("片段无音频数据: {}", path)
    return size // 2


def extract_pcm(path: str) -> np.ndarray:
    """为需要完整波形的调用方返回归一化单声道 float32 数组。"""
    with tempfile.TemporaryFile() as stream:
        count = _decode_pcm(path, stream)
        result = np.empty(count, dtype=np.float32)
        for start in range(0, count, 65536):
            target = result[start : start + 65536]
            target[:] = np.frombuffer(stream.read(2 * target.size), dtype="<i2")
            target /= np.float32(32768)
        return result


def compute_rms_envelope(
    pcm: np.ndarray,
    sample_rate: int = _SAMPLE_RATE,
    hop_s: float = 0.1,
) -> tuple[np.ndarray, np.ndarray]:
    """计算逐帧 RMS 能量包络,并归一化到峰值为 1。

    :param pcm: 单声道 PCM 浮点数组。
    :param sample_rate: 采样率。
    :param hop_s: 帧步长(秒),默认 100ms。
    :returns: ``(times, rms)``,均为一维数组;无数据时返回两个空数组。
    """
    if pcm.size == 0:
        return np.zeros(0), np.zeros(0)

    hop = max(1, int(sample_rate * hop_s))
    n_frames = pcm.size // hop
    if n_frames == 0:
        n_frames = 1
        frames = pcm[np.newaxis, :]
    else:
        frames = pcm[: n_frames * hop].reshape(n_frames, hop)

    rms = np.sqrt(np.mean(frames**2, axis=1) + 1e-12)
    return _normalize_envelope(rms, hop_s)


def _normalize_envelope(rms: np.ndarray, hop_s: float) -> tuple[np.ndarray, np.ndarray]:
    n_frames = len(rms)
    if not n_frames:
        return np.zeros(0), np.zeros(0)
    peak = float(np.max(rms))
    if peak > 1e-9:
        rms = rms / peak  # 归一化便于跨片段比较与阈值设定

    times = (np.arange(n_frames) + 0.5) * hop_s
    return times, rms


def find_silences(
    times: np.ndarray,
    rms: np.ndarray,
    threshold_ratio: float = 0.15,
    min_silence_s: float = 0.3,
) -> list[tuple[float, float]]:
    """从 RMS 包络中检测静音区间。

    低于 ``threshold_ratio``(相对归一化峰值)且持续不短于 ``min_silence_s``
    的连续帧视为一段静音。这些区间用于将切片边界吸附到自然停顿处。

    :param times: 帧中心时间数组。
    :param rms: 归一化 RMS 数组。
    :param threshold_ratio: 静音阈值(占峰值比例)。
    :param min_silence_s: 最短静音时长(秒)。
    :returns: 静音区间列表 ``[(start_s, end_s), ...]``。
    """
    return find_silence_ranges(
        times,
        rms,
        threshold_ratio=threshold_ratio,
        min_silence_s=min_silence_s,
    )


def analyze_audio(path: str, hop_s: float = 0.1) -> AudioFeatures:
    """对一个媒体文件做完整音频分析。

    :param path: 媒体文件路径。
    :param hop_s: RMS 帧步长(秒)。
    :returns: :class:`AudioFeatures`。
    """
    with tempfile.TemporaryFile() as stream:
        count = _decode_pcm(path, stream)
        hop = max(1, int(_SAMPLE_RATE * hop_s))
        frames = max(1, count // hop) if count else 0
        width = min(hop, count)
        values = np.empty(frames, dtype=np.float32)
        block = max(1, 262144 // hop)
        for start in range(0, frames, block):
            target = values[start : start + block]
            raw = stream.read(2 * width * len(target))
            chunk = np.frombuffer(raw, dtype="<i2").astype(np.float32).reshape(-1, width)
            chunk /= np.float32(32768)
            target[:] = np.sqrt(np.mean(chunk**2, axis=1) + 1e-12)
    times, rms = _normalize_envelope(values, hop_s)
    duration = count / _SAMPLE_RATE
    silences = find_silences(times, rms)
    return AudioFeatures(
        sample_rate=_SAMPLE_RATE,
        hop_s=hop_s,
        times=times,
        rms=rms,
        duration_s=duration,
        silences=silences,
    )


def snap_to_silence(
    target_s: float,
    silences: list[tuple[float, float]],
    max_shift_s: float = 5.0,
) -> float:
    """把一个目标时间点吸附到最近静音区间的中点,避免切在词中间。

    若最近的静音中点距目标超过 ``max_shift_s``,则保持原值(不强行远移)。

    :param target_s: 期望的切点时间(秒)。
    :param silences: 静音区间列表。
    :param max_shift_s: 允许的最大吸附位移(秒)。
    :returns: 吸附后的切点时间(秒)。
    """
    if not silences:
        return target_s
    midpoints = [(s + e) / 2.0 for s, e in silences]
    nearest = min(midpoints, key=lambda m: abs(m - target_s))
    if abs(nearest - target_s) <= max_shift_s:
        return nearest
    return target_s
