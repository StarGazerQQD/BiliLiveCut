"""为 ASR 标准化媒体输入。"""

from __future__ import annotations

import math
import subprocess
import wave
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast

import numpy as np
from loguru import logger

from app.accelerators.dispatcher import pcm16_float32, pcm16_statistics
from app.core import resource_governor
from app.core.config import settings
from app.core.execution import resource_scope
from app.core.process_control import run_cancellable

if TYPE_CHECKING:
    from numpy.typing import NDArray

_ASR_SAMPLE_RATE = 16_000
_NORMALIZE_TIMEOUT_S = 300


@dataclass(frozen=True)
class AudioEvidence:
    """来自已完整读取 PCM 样本的事实；不使用探测失败的零值。"""

    sample_count: int
    sample_rate: int
    duration_s: float
    rms: float
    peak: float


@dataclass(frozen=True, slots=True)
class NormalizedAudioBuffer:
    """零落盘内存共享的 16kHz 单声道标准化音频，同时供 VAD、主 ASR 与辅助模型只读切片复用。"""

    samples: NDArray[np.float32]
    evidence: AudioEvidence
    source_path: str


def _pcm16_evidence(raw: bytes) -> AudioEvidence:
    if not raw:
        raise ValueError("ASR 音频解码为空")
    count, square_sum, peak = pcm16_statistics(raw)
    if count <= 0:
        raise ValueError("ASR 音频无有效采样")
    return AudioEvidence(
        sample_count=count,
        sample_rate=_ASR_SAMPLE_RATE,
        duration_s=count / _ASR_SAMPLE_RATE,
        rms=math.sqrt(square_sum / count) / 32768.0,
        peak=peak / 32768.0,
    )


def pcm16_buffer(raw: bytes | bytearray, evidence: AudioEvidence, source_path: str) -> NormalizedAudioBuffer:
    """将已校验的单声道 PCM 转为各本地引擎共用的只读样本。"""
    if evidence.sample_rate != _ASR_SAMPLE_RATE or not raw or len(raw) != evidence.sample_count * 2:
        raise ValueError("ASR PCM 长度或采样率与音频信息不符")
    samples = np.multiply(np.frombuffer(raw, dtype="<i2"), np.float32(1 / 32768), dtype=np.float32)
    samples.flags.writeable = False
    return NormalizedAudioBuffer(samples=samples, evidence=evidence, source_path=source_path)


def pcm16_frame_buffer(frames: Iterator[bytes], evidence: AudioEvidence, source_path: str) -> NormalizedAudioBuffer:
    """按收到的帧逐段归一化，避免同时持有整段原始采样和浮点数组。"""
    count = evidence.sample_count
    if evidence.sample_rate != _ASR_SAMPLE_RATE or type(count) is not int or count <= 0:
        raise ValueError("ASR PCM 长度或采样率与音频信息不符")
    # 常规分段只分配一次。超过一小时的声明按实收长度增长，避免由畸形头部触发巨额预分配。
    samples = np.empty(count, dtype=np.float32) if count <= 3600 * _ASR_SAMPLE_RATE else None
    growing = bytearray()
    offset = 0
    for frame in frames:
        end = offset + len(frame) // 2
        if not frame or end > count:
            raise ValueError("ASR PCM 帧长度与音频信息不符")
        converted = pcm16_float32(frame)
        if samples is None:
            growing.extend(converted)
        else:
            samples[offset:end] = np.frombuffer(converted, dtype=np.float32)
        offset = end
    if offset != count:
        raise ValueError("ASR PCM 帧不完整")
    if samples is None:
        samples = np.frombuffer(memoryview(growing).toreadonly(), dtype=np.float32)
    samples.flags.writeable = False
    return NormalizedAudioBuffer(samples, evidence, source_path)


def decode_asr_audio_in_memory(
    source_path: str,
    *,
    start_s: float | None = None,
    end_s: float | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> NormalizedAudioBuffer:
    """将源媒体或局部时间窗直接标准化为内存只读 ``float32`` 缓冲区，消除临时 WAV 与二次 memmap 落盘。"""
    raw, evidence = decode_asr_pcm16(source_path, start_s=start_s, end_s=end_s, check_cancelled=check_cancelled)
    return pcm16_buffer(raw, evidence, source_path)


def decode_asr_pcm16(
    source_path: str,
    *,
    start_s: float | None = None,
    end_s: float | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> tuple[bytes, AudioEvidence]:
    """保留原始 PCM16，供断点摘要和进程间传输复用。"""
    window_mode = start_s is not None or end_s is not None
    start = 0.0
    end = 0.0
    if window_mode:
        start = max(0.0, float(0.0 if start_s is None else start_s))
        end = float(0.0 if end_s is None else end_s)
        if end <= start:
            raise ValueError(f"热点 ASR 窗口无效: start={start:.3f}s end={end:.3f}s")

    source = Path(source_path)
    if not source.is_file():
        raise RuntimeError(f"ASR 输入文件不存在: {source}")

    if not window_mode and source.suffix.casefold() in {".wav", ".wave"}:
        try:
            with wave.open(str(source), "rb") as audio:
                standard = (audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getcomptype()) == (
                    1,
                    2,
                    _ASR_SAMPLE_RATE,
                    "NONE",
                )
                if standard:
                    expected = audio.getnframes()
                    chunks: list[bytes] = []
                    count = 0
                    square_sum = 0
                    peak = 0
                    while block := audio.readframes(65536):
                        if check_cancelled is not None:
                            check_cancelled()
                        b_cnt, b_sq, b_pk = pcm16_statistics(block)
                        count += b_cnt
                        square_sum += b_sq
                        peak = max(peak, b_pk)
                        chunks.append(block)
                    if count == 0 or count != expected:
                        raise ValueError(f"ASR WAV 帧数无效: declared={expected} decoded={count}")
                    joined = b"".join(chunks) if len(chunks) != 1 else chunks[0]
                    return joined, AudioEvidence(
                        count,
                        _ASR_SAMPLE_RATE,
                        count / _ASR_SAMPLE_RATE,
                        math.sqrt(square_sum / count) / 32768.0,
                        peak / 32768.0,
                    )
        except (wave.Error, EOFError):
            pass

    def cancelled() -> bool:
        if check_cancelled is not None:
            check_cancelled()
        return False

    cancelled()
    command = [
        settings.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        *resource_governor.ffmpeg_thread_args(),
        "-i",
        str(source),
    ]
    if window_mode:
        command.extend(["-ss", f"{start:.3f}", "-t", f"{end - start:.3f}"])
    command.extend(
        [
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(_ASR_SAMPLE_RATE),
            "-f",
            "s16le",
            "-c:a",
            "pcm_s16le",
            "pipe:1",
        ]
    )

    label = "热点 ASR 音频截取" if window_mode else "ASR 音频标准化"
    try:
        with resource_scope():
            completed = cast(
                subprocess.CompletedProcess[bytes],
                run_cancellable(
                    command,
                    cancel_check=cancelled,
                    capture_output=True,
                    text=False,
                    timeout=_NORMALIZE_TIMEOUT_S,
                ),
            )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{label}超时（>{_NORMALIZE_TIMEOUT_S}s）: {source}") from exc
    except OSError as exc:
        raise RuntimeError(f"无法启动 FFmpeg 执行{label}: {exc}") from exc

    raw_out = completed.stdout or b""
    if completed.returncode != 0 or not raw_out:
        err_text = (completed.stderr or b"").decode("utf-8", errors="replace").strip() or "FFmpeg 未生成音频"
        raise RuntimeError(f"{label}失败: {err_text[:500]}")

    cancelled()
    return raw_out, _pcm16_evidence(raw_out)


def inspect_pcm_audio(path: str, *, check_cancelled: Callable[[], None] | None = None) -> AudioEvidence:
    """校验标准 WAV 的真实帧数并计算能量，拒绝空音轨、截断和格式错配。"""
    with wave.open(path, "rb") as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getcomptype()) != (
            1,
            2,
            _ASR_SAMPLE_RATE,
            "NONE",
        ):
            raise ValueError("ASR 需要 16kHz 单声道 PCM16 WAV")
        expected = audio.getnframes()
        count = 0
        square_sum = 0
        peak = 0
        while raw := audio.readframes(65536):
            if check_cancelled is not None:
                check_cancelled()
            block_count, block_square_sum, block_peak = pcm16_statistics(raw)
            count += block_count
            square_sum += block_square_sum
            peak = max(peak, block_peak)
        if count == 0 or count != expected:
            raise ValueError(f"ASR WAV 帧数无效: declared={expected} decoded={count}")
        return AudioEvidence(
            count, _ASR_SAMPLE_RATE, count / _ASR_SAMPLE_RATE, math.sqrt(square_sum / count) / 32768, peak / 32768
        )


def _run_normalization(
    command: list[str], check_cancelled: Callable[[], None] | None
) -> subprocess.CompletedProcess[str]:
    """统一监管 FFmpeg；确认进程树退出后才允许清理临时音频。"""

    def cancelled() -> bool:
        if check_cancelled is not None:
            check_cancelled()
        return False

    cancelled()
    with resource_scope():
        return cast(
            subprocess.CompletedProcess[str],
            run_cancellable(
                command,
                cancel_check=cancelled,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_NORMALIZE_TIMEOUT_S,
            ),
        )


@contextmanager
def normalized_asr_audio(source_path: str, *, check_cancelled: Callable[[], None] | None = None) -> Iterator[str]:
    """把非 WAV 媒体解码为临时的 16kHz 单声道 PCM WAV。

    录制器产出的是带视频流的 TS；直接把五分钟 TS 交给生成式 ASR 容易让
    解码器处理超长单句。WAV 输入通常来自本模块或局部复核截取，可直接复用。

    :param source_path: 原始媒体文件路径。
    :yields: 可供 ASR 使用的 WAV 路径或原始 WAV 路径。
    :raises RuntimeError: 文件不存在、FFmpeg 超时或转换失败时。
    """
    source = Path(source_path)
    if not source.is_file():
        raise RuntimeError(f"ASR 输入文件不存在: {source}")
    if source.suffix.casefold() in {".wav", ".wave"}:
        try:
            with wave.open(str(source), "rb") as audio:
                standard = (audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getcomptype()) == (
                    1,
                    2,
                    _ASR_SAMPLE_RATE,
                    "NONE",
                )
        except (wave.Error, EOFError):
            standard = False  # 其他合法 WAV 编码交由 FFmpeg；损坏输入由解码错误报告。
        if standard:
            inspect_pcm_audio(str(source), check_cancelled=check_cancelled)
            yield str(source)
            return

    with TemporaryDirectory(prefix="blc-asr-") as temp_dir:
        output = Path(temp_dir) / "audio-16k-mono.wav"
        command = [
            settings.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            *resource_governor.ffmpeg_thread_args(),
            "-y",
            "-i",
            str(source),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(_ASR_SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(output),
        ]
        try:
            completed = _run_normalization(command, check_cancelled)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"ASR 音频标准化超时（>{_NORMALIZE_TIMEOUT_S}s）: {source}") from exc
        except OSError as exc:
            raise RuntimeError(f"无法启动 FFmpeg 标准化 ASR 音频: {exc}") from exc

        if completed.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
            detail = (completed.stderr or completed.stdout or "FFmpeg 未生成音频").strip()
            raise RuntimeError(f"ASR 音频标准化失败: {detail[:500]}")

        inspect_pcm_audio(str(output), check_cancelled=check_cancelled)
        logger.debug("ASR 输入已标准化: {} -> {}", source, output)
        yield str(output)


@contextmanager
def normalized_asr_audio_window(
    source_path: str,
    start_s: float,
    end_s: float,
    *,
    check_cancelled: Callable[[], None] | None = None,
) -> Iterator[str]:
    """截取并标准化一个热点 ASR 局部窗口。

    窗口使用源媒体内的秒偏移；输出始终为 16kHz 单声道 PCM WAV，避免
    局部任务依赖系统编解码器或污染后台完整转写输入。

    :param source_path: 原始媒体文件路径。
    :param start_s: 窗口起始秒偏移（含）。
    :param end_s: 窗口结束秒偏移（不含）。
    :yields: 临时 WAV 路径。
    :raises ValueError: 窗口无效时。
    :raises RuntimeError: 输入、FFmpeg 或输出不可用时。
    """
    start = max(0.0, float(start_s))
    end = float(end_s)
    if end <= start:
        raise ValueError(f"热点 ASR 窗口无效: start={start:.3f}s end={end:.3f}s")

    source = Path(source_path)
    if not source.is_file():
        raise RuntimeError(f"ASR 输入文件不存在: {source}")

    with TemporaryDirectory(prefix="blc-asr-window-") as temp_dir:
        output = Path(temp_dir) / "hotspot-16k-mono.wav"
        command = [
            settings.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            *resource_governor.ffmpeg_thread_args(),
            "-y",
            "-i",
            str(source),
            "-ss",
            f"{start:.3f}",
            "-t",
            f"{end - start:.3f}",
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(_ASR_SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(output),
        ]
        try:
            completed = _run_normalization(command, check_cancelled)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"热点 ASR 音频截取超时（>{_NORMALIZE_TIMEOUT_S}s）: {source}") from exc
        except OSError as exc:
            raise RuntimeError(f"无法启动 FFmpeg 截取热点 ASR 音频: {exc}") from exc

        if completed.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
            detail = (completed.stderr or completed.stdout or "FFmpeg 未生成音频").strip()
            raise RuntimeError(f"热点 ASR 音频截取失败: {detail[:500]}")

        inspect_pcm_audio(str(output), check_cancelled=check_cancelled)
        logger.debug("热点 ASR 输入已截取: {} [{:.3f}, {:.3f}) -> {}", source, start, end, output)
        yield str(output)
