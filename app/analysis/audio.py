"""音频特征提取。

通过 FFmpeg 将片段流式解码为 16kHz 单声道 PCM16 管道,在常数级内存中单遍计算:

* RMS 能量包络(用于音量峰值打分);
* 静音区间(用于把切片边界吸附到自然停顿,避免断在词中间)。

长音频直接经 64KB 管道块喂入原生流式累加器，零临时磁盘文件落盘并完整保留时间轴与全局峰值。
"""

from __future__ import annotations

import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
from loguru import logger

from app.accelerators.dispatcher import (
    audio_peak_offsets as select_audio_peak_offsets,
)
from app.accelerators.dispatcher import (
    create_pcm_stream_accumulator,
    find_silence_ranges,
)
from app.core.cancellation import check_cancellation
from app.core.config import settings
from app.core.process_control import (
    ProcessShutdownError,
    run_cancellable,
    terminate_owned_process,
)
from app.core.process_spawn import spawn_owned
from app.core.resource_governor import apply_subprocess_priority, ffmpeg_thread_args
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
    :param raw_rms_peak: 归一化前的帧能量峰值，历史特征可能未保存。
    """

    sample_rate: int
    hop_s: float
    times: np.ndarray
    rms: np.ndarray
    duration_s: float
    silences: list[tuple[float, float]]
    raw_rms_peak: float | None = None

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


def _ffmpeg_pcm_command(path: str, *, timeline_s: float | None = None) -> list[str]:
    """构造受主机性能预算（T2.0）线程数约束的 FFmpeg PCM16 管道解码命令。"""
    filters: list[str] = []
    if timeline_s is not None:
        # 只恢复时间戳证明的内部缺口，不延长已经中断的尾音。
        filters = [
            "-map",
            "0:a:0",
            "-af",
            f"aresample={_SAMPLE_RATE}:async=1:first_pts=0,atrim=duration={timeline_s:.6f}",
        ]
    return [
        settings.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        *ffmpeg_thread_args(),
        "-i",
        path,
        "-vn",
        *filters,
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


def _decode_pcm_bytes(path: str) -> bytes:
    """用 FFmpeg 在内存管道中直接解码为 PCM16 字节流，零临时文件落盘。"""
    cmd = _ffmpeg_pcm_command(path)
    try:
        from app.pipeline.lifecycle import shutdown_event

        completed = run_cancellable(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
            timeout=600,
            cancel_check=shutdown_event.is_set,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"FFmpeg 解码音频失败: {safe_exception_summary(exc)}") from exc

    raw = bytes(completed.stdout or b"")
    if len(raw) % 2:
        raise ValueError("解码得到不完整的 PCM16 采样")
    if not raw:
        logger.warning("片段无音频数据: {}", path)
    return raw


def _stream_pcm_frames(
    path: str, hop_samples: int, *, timeout: float = 600.0, timeline_s: float | None = None
) -> tuple[int, np.ndarray]:
    """以固定 64KB 管道块流式消费 FFmpeg `s16le` 输出，单遍生成每帧原始 RMS 数组。"""
    from app.pipeline.lifecycle import shutdown_event, track_subprocess, untrack_subprocess

    if shutdown_event.is_set():
        raise ProcessShutdownError("服务正在关闭，不再启动音频分析命令")

    cmd = _ffmpeg_pcm_command(path, timeline_s=timeline_s)
    accumulator = create_pcm_stream_accumulator(hop_samples)
    stderr_chunks = bytearray()

    try:
        process, tree = spawn_owned(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"FFmpeg 解码音频失败: {safe_exception_summary(exc)}") from exc

    track_subprocess(process, tree)

    def _drain_stderr() -> None:
        err_pipe = process.stderr
        if err_pipe is None:
            return
        with err_pipe:
            while piece := err_pipe.read(4096):
                if len(stderr_chunks) < 65536:
                    stderr_chunks.extend(piece[: 65536 - len(stderr_chunks)])

    def _drain_stdout() -> None:
        out_pipe = process.stdout
        assert out_pipe is not None
        with out_pipe:
            while chunk := out_pipe.read(65536):
                accumulator.feed(chunk)

    deadline = time.monotonic() + timeout
    try:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="blc-pcm") as readers:
            try:
                apply_subprocess_priority(process.pid)
                streams = (readers.submit(_drain_stdout), readers.submit(_drain_stderr))
                while True:
                    if shutdown_event.is_set():
                        raise ProcessShutdownError("服务关闭，中止音频流式解码")
                    check_cancellation(force=False)
                    for reader in streams:
                        if reader.done():
                            reader.result()
                    if process.poll() is not None and all(reader.done() for reader in streams):
                        for reader in streams:
                            reader.result()
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(cmd, timeout, stderr=bytes(stderr_chunks))
                    shutdown_event.wait(min(0.05, remaining))
            finally:
                # 管道可能没有任何输出，必须先终止进程树再等待读取线程退出。
                terminate_owned_process(process, tree, drain_output=False)
            if process.returncode != 0:
                raise subprocess.CalledProcessError(process.returncode, cmd, stderr=bytes(stderr_chunks))
    except ProcessShutdownError:
        raise
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"FFmpeg 解码音频失败: {safe_exception_summary(exc)}") from exc
    finally:
        if process.poll() is not None:
            untrack_subprocess(process)

    sample_count, packed_f32 = accumulator.finish()
    if sample_count == 0:
        logger.warning("片段无音频数据: {}", path)
        return 0, np.empty(0, dtype=np.float32)
    values = np.frombuffer(packed_f32, dtype="<f4").astype(np.float32, copy=True)
    return sample_count, values


def extract_pcm(path: str) -> np.ndarray:
    """为需要完整波形的调用方返回归一化单声道 float32 数组（零临时磁盘文件）。"""
    raw = _decode_pcm_bytes(path)
    count = len(raw) // 2
    if count == 0:
        return np.empty(0, dtype=np.float32)
    result = np.empty(count, dtype=np.float32)
    for start in range(0, count, 65536):
        end = min(count, start + 65536)
        target = result[start:end]
        target[:] = np.frombuffer(memoryview(raw)[start * 2 : end * 2], dtype="<i2")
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


def analyze_audio(path: str, hop_s: float = 0.1, *, timeline_s: float | None = None) -> AudioFeatures:
    """对一个媒体文件做流式单遍音频分析（零临时文件落盘）。

    :param path: 媒体文件路径。
    :param hop_s: RMS 帧步长(秒)。
    :param timeline_s: 按时间戳恢复内部缺口时的原片时长上限，默认按样本计时。
    :returns: :class:`AudioFeatures`。
    """
    hop = max(1, int(_SAMPLE_RATE * hop_s))
    count, values = _stream_pcm_frames(path, hop, timeline_s=timeline_s)
    raw_rms_peak = float(np.max(values)) if values.size else 0.0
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
        raw_rms_peak=raw_rms_peak,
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
