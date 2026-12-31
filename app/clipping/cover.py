"""P3 / T2.3 封面候选提取与面向过程裸帧评分管线。

通过单进程批量 FFmpeg 灰度裸帧管道（`-pix_fmt gray -f rawvideo pipe:1`）提取全部候选时刻缩略帧，
直接交由统一 Rust 扩展面向过程 SIMD 内核单遍计算平均亮度与 3×3 拉普拉斯清晰度方差，配合进程级缓存
人脸分类器完成综合排序，最终仅对胜出的 Top N 帧导出高质量 JPEG 封面：
- 消除原本 `3 * count` 次临时 JPEG 全量编码落盘与每帧 3 次重复 `cv2.imread` 解码；
- 无 OpenCV / Pillow 的精简运行时环境同样具备完整的亮度与清晰度评估能力；
- 统一接入 `T2.0` `Performance Governor` 线程预算与后台进程低调度优先级。
"""

from __future__ import annotations

import json
import math
import subprocess
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger

from app.accelerators.dispatcher import batch_grayscale_frame_metrics
from app.core.config import settings
from app.core.process_control import run_cancellable
from app.core.resource_governor import current_budget, ffmpeg_filter_args, ffmpeg_thread_args, sync_native_threads
from app.core.sanitize import safe_exception_summary

_RAW_BATCH_SIZE = 12


@lru_cache(maxsize=1)
def _cached_face_cascade() -> Any | None:
    """进程级缓存 OpenCV Haar 人脸分类器，避免逐帧重读 930KB XML。"""
    try:
        import cv2

        cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        return None if cascade.empty() else cascade
    except Exception:  # noqa: BLE001
        return None


def _detect_face_score_gray(gray_bytes: bytes, width: int, height: int) -> float:
    """直接在内存灰度裸帧切片上检测人脸（0=无，1=有，无 cv2 时返回 0.5 中性分）。"""
    cascade = _cached_face_cascade()
    if cascade is None:
        return 0.5
    try:
        import numpy as np

        gray = np.frombuffer(gray_bytes, dtype=np.uint8).reshape(height, width)
        faces = cascade.detectMultiScale(gray, 1.1, 4)
        return 1.0 if len(faces) > 0 else 0.0
    except Exception:  # noqa: BLE001
        return 0.5


def _probe_video_meta(video_path: Path, cancel_check: Callable[[], bool] | None = None) -> tuple[float, int, int]:
    """单次 ffprobe 同时读取视频总时长与首路视频流宽高。"""
    try:
        result = run_cancellable(
            [
                settings.ffprobe_path,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:format=duration",
                "-print_format",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cancel_check=cancel_check,
            check=True,
            timeout=10,
        )
        info = json.loads(result.stdout)
        duration = float(info.get("format", {}).get("duration", 0) or 0)
        streams = info.get("streams") or [{}]
        width = int(streams[0].get("width", 0) or 0)
        height = int(streams[0].get("height", 0) or 0)
        return duration, width, height
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        logger.warning("封面媒体探测失败 file={}: {}", video_path, safe_exception_summary(exc))
        return 0.0, 0, 0


def _analysis_dimensions(src_w: int, src_h: int) -> tuple[int, int]:
    """计算保持宽高比的轻量偶数灰度分析分辨率（上限宽 320）。"""
    if src_w <= 0 or src_h <= 0:
        return 320, 180
    target_w = max(16, min(320, src_w - (src_w % 2)))
    target_h = max(16, int(round(src_h * target_w / max(src_w, 1))))
    if target_h % 2:
        target_h += 1
    return target_w, target_h


def _extract_single_raw_gray(
    video_path: Path,
    ts: float | None,
    width: int,
    height: int,
    cancel_check: Callable[[], bool] | None = None,
) -> bytes | None:
    """提取单帧灰度裸流，供批量定位回退和单张图片诊断使用。"""
    frame_bytes = width * height
    cmd = [
        settings.ffmpeg_path,
        "-hide_banner",
        "-v",
        "error",
        *ffmpeg_thread_args(),
        # 单张 JPEG 可能无法寻址，连定位到零也会跳过唯一的一帧。
        *(["-ss", f"{ts:.3f}"] if ts is not None else []),
        "-i",
        str(video_path),
        *ffmpeg_thread_args(),
        "-frames:v",
        "1",
        "-vf",
        f"scale={width}:{height}:flags=fast_bilinear,format=gray",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    completed = run_cancellable(cmd, capture_output=True, check=True, timeout=10, cancel_check=cancel_check)
    raw = bytes(completed.stdout or b"")
    return raw[:frame_bytes] if len(raw) >= frame_bytes else None


def _extract_raw_grayscale_candidates(
    video_path: Path,
    timestamps: list[tuple[int, float]],
    width: int,
    height: int,
    cancel_check: Callable[[], bool] | None = None,
) -> list[tuple[int, float, bytes]]:
    """批量通过单进程 FFmpeg 多输入关键帧定位提取全部候选时刻的灰度裸帧。"""
    frame_bytes = width * height
    extracted: list[tuple[int, float, bytes]] = []

    for offset in range(0, len(timestamps), _RAW_BATCH_SIZE):
        batch = timestamps[offset : offset + _RAW_BATCH_SIZE]
        m = len(batch)
        budget = current_budget()
        cmd = [
            settings.ffmpeg_path,
            "-hide_banner",
            "-v",
            "error",
            *ffmpeg_filter_args(budget),
        ]
        filter_parts: list[str] = []
        for idx, (_orig_idx, ts) in enumerate(batch):
            cmd += [*ffmpeg_thread_args(budget, streams=m), "-ss", f"{ts:.3f}", "-i", str(video_path)]
            filter_parts.append(
                f"[{idx}:v:0]trim=start=0,setpts=PTS-STARTPTS,trim=end_frame=1,"
                f"scale={width}:{height}:flags=fast_bilinear,format=gray[v{idx}]"
            )
        if m > 1:
            concat_inputs = "".join(f"[v{idx}]" for idx in range(m))
            filter_parts.append(f"{concat_inputs}concat=n={m}:v=1:a=0[vout]")
            out_label = "[vout]"
        else:
            out_label = "[v0]"
        cmd += [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            out_label,
            *ffmpeg_thread_args(budget),
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "pipe:1",
        ]
        try:
            completed = run_cancellable(cmd, capture_output=True, check=True, timeout=30, cancel_check=cancel_check)
            raw = bytes(completed.stdout or b"")
            if len(raw) == m * frame_bytes:
                for idx, (orig_idx, ts) in enumerate(batch):
                    start = idx * frame_bytes
                    extracted.append((orig_idx, ts, raw[start : start + frame_bytes]))
                continue
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("批量灰度抽帧回退逐帧定位 file={}: {}", video_path, safe_exception_summary(exc))

        # 末尾时间戳可能触及容器 EOF 导致合并帧数不足，逐帧定位兜底且遇工具故障立即中止刷屏。
        for orig_idx, ts in batch:
            try:
                single = _extract_single_raw_gray(video_path, ts, width, height, cancel_check)
                if single is not None:
                    extracted.append((orig_idx, ts, single))
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("封面抽帧失败 file={} offset={}: {}", video_path, ts, safe_exception_summary(exc))
                return extracted

    return extracted


def _export_selected_jpeg(
    video_path: Path,
    ts: float,
    cover_path: Path,
    cancel_check: Callable[[], bool] | None = None,
    *,
    title_filter: str = "",
) -> bool:
    """仅为最终入选的 Top 候选帧导出高质量原尺寸 JPEG。"""
    try:
        run_cancellable(
            [
                settings.ffmpeg_path,
                "-hide_banner",
                "-y",
                "-v",
                "error",
                *ffmpeg_thread_args(),
                "-ss",
                f"{ts:.3f}",
                "-i",
                str(video_path),
                *(["-vf", title_filter] if title_filter else []),
                *ffmpeg_thread_args(),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(cover_path),
            ],
            cancel_check=cancel_check,
            capture_output=True,
            check=True,
            timeout=10,
        )
        if not cover_path.is_file():
            return False
        if cover_path.stat().st_size > 1000:
            return True
        # 低分辨率纯色 JPEG 可能不足 1 KB，此时核对图像尺寸。
        _, width, height = _probe_video_meta(cover_path, cancel_check)
        return width > 0 and height > 0
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("封面导出失败 file={} offset={}: {}", video_path, ts, safe_exception_summary(exc))
        return False


def _probe_duration(video_path: str | Path) -> float:
    """兼容单文件时长探测辅助入口，直接复用 ``_probe_video_meta``。"""
    vp = Path(video_path)
    if not vp.is_file():
        return 0.0
    duration_s, _w, _h = _probe_video_meta(vp)
    return duration_s if math.isfinite(duration_s) and duration_s > 0 else 0.0


def _decode_image_to_gray(image_path: str | Path) -> tuple[bytes, int, int] | None:
    """将本地单张图片解码为 8-bit 灰度裸流，供文件级单测与诊断复用同一套 SIMD 指标核。"""
    p = Path(image_path)
    if not p.is_file():
        return None
    _, width, height = _probe_video_meta(p)
    if width <= 0 or height <= 0 or width * height > 64 * 1024 * 1024:
        return None
    try:
        raw = _extract_single_raw_gray(p, None, width, height)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("封面图片解码失败 file={}: {}", p, safe_exception_summary(exc))
        return None
    return (raw, width, height) if raw is not None else None


def _detect_blur(image_path: str | Path) -> float:
    """单张图片模糊度评分兼容辅助函数（复用 Rust ``batch_grayscale_frame_metrics``）。"""
    decoded = _decode_image_to_gray(image_path)
    if decoded is None:
        return 0.0
    raw, width, height = decoded
    if width < 3 or height < 3:
        return 0.0
    metrics = batch_grayscale_frame_metrics(raw, width, height)
    return float(metrics[0][1]) if metrics else 0.0


def _detect_brightness(image_path: str | Path) -> float:
    """单张图片平均亮度兼容辅助函数（复用 Rust ``batch_grayscale_frame_metrics``）。"""
    decoded = _decode_image_to_gray(image_path)
    if decoded is None:
        return 0.0
    raw, width, height = decoded
    metrics = batch_grayscale_frame_metrics(raw, width, height)
    return float(metrics[0][0]) if metrics else 0.0


def _detect_face_score(image_path: str | Path) -> float:
    """单张图片人脸评分兼容辅助函数（无 cv2 或文件缺失时返回中性/零分）。"""
    decoded = _decode_image_to_gray(image_path)
    if decoded is None:
        return 0.5 if _cached_face_cascade() is None else 0.0
    raw, width, height = decoded
    return _detect_face_score_gray(raw, width, height)


def _score_frames(
    vp: Path,
    indexed_timestamps: list[tuple[int, float]],
    src_w: int,
    src_h: int,
    cancel_check: Callable[[], bool] | None = None,
) -> list[tuple[float, int, float, float, float]]:
    analysis_w, analysis_h = _analysis_dimensions(src_w, src_h)
    raw_frames = _extract_raw_grayscale_candidates(vp, indexed_timestamps, analysis_w, analysis_h, cancel_check)
    if not raw_frames:
        return []
    packed_stream = b"".join(frame for _, _, frame in raw_frames)
    sync_native_threads()
    metrics = batch_grayscale_frame_metrics(packed_stream, analysis_w, analysis_h)
    scored_candidates: list[tuple[float, int, float, float, float]] = []
    for (orig_idx, ts, gray_bytes), (brightness, blur) in zip(raw_frames, metrics, strict=True):
        face_score = _detect_face_score_gray(gray_bytes, analysis_w, analysis_h)
        blur_norm = max(0.0, min(1.0, blur / 500.0))
        bright_dist = abs(brightness - 128.0) / 128.0
        score = blur_norm * 0.5 + (1.0 - bright_dist) * 0.3 + face_score * 0.2
        scored_candidates.append((round(score, 3), orig_idx, ts, round(blur, 1), round(brightness, 1)))
    return sorted(scored_candidates, key=lambda item: (-item[0], item[1]))


def export_clip_cover(
    video: Path,
    destination: Path,
    peak: float,
    duration: float,
    width: int,
    height: int,
    cancel_check: Callable[[], bool] | None,
    *,
    peak_first: bool = False,
    body_start: float = 0,
    body_duration: float | None = None,
    title_filter: str = "",
) -> bool:
    """竖屏封面优先提取正片峰值，其他候选按灰度得分排序。"""
    span = duration if body_duration is None else min(duration - body_start, body_duration)
    last = body_start + max(0.0, span - 0.05)
    times = dict.fromkeys(
        round(min(last, max(body_start, t)), 3)
        for t in (peak, body_start + span / 4, body_start + span / 2, body_start + span * 0.75)
    )
    temporary = destination.with_name(f".{uuid4().hex}.jpg")
    try:
        if peak_first:
            first = next(iter(times))
            if _export_selected_jpeg(video, first, temporary, cancel_check, title_filter=title_filter):
                temporary.replace(destination)
                return True
            temporary.unlink(missing_ok=True)
            times.pop(first)
        scores = _score_frames(video, list(enumerate(times)), width, height, cancel_check) if times else []
        for _, _, ts, _, _ in scores:
            if _export_selected_jpeg(video, ts, temporary, cancel_check, title_filter=title_filter):
                temporary.replace(destination)
                return True
            temporary.unlink(missing_ok=True)
        logger.warning("未能导出成片封面 file={}", video)
        return False
    finally:
        temporary.unlink(missing_ok=True)


def extract_cover_candidates(
    video_path: str | Path,
    count: int = 5,
    out_dir: str | Path | None = None,
    *,
    session_id: int | None = None,
) -> list[dict]:
    """从视频中抽取多帧封面候选并按质量排序。

    :param video_path: 视频文件路径。
    :param count: 返回的封面数。
    :param out_dir: 输出目录(默认持久化至场次封面目录)。
    :returns: ``[{file_path, score, blur_score, brightness, timestamp_s}]`` 列表(按 score 降序)。
    """
    if count <= 0:
        return []
    vp = Path(video_path)
    if not vp.exists():
        logger.warning("视频文件不存在: {}", video_path)
        return []

    duration_s, src_w, src_h = _probe_video_meta(vp)
    if not math.isfinite(duration_s) or duration_s <= 0:
        return []

    margin = 1.0 if duration_s > 2.0 else 0.0
    usable = duration_s - 2.0 * margin
    total_probes = count * 3
    step = usable / total_probes
    max_safe_ts = max(0.0, duration_s - 0.05)
    indexed_timestamps = [(i, min(max_safe_ts, margin + i * step)) for i in range(total_probes)]

    scored_candidates = _score_frames(vp, indexed_timestamps, src_w, src_h)
    if not scored_candidates:
        return []

    target_dir = Path(out_dir) if out_dir else None
    if target_dir is not None:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("无法创建封面输出目录，改用场次封面目录: {}", safe_exception_summary(exc))
            target_dir = None

    created_persistent = False
    if target_dir is None:
        from app.core.paths import session_clips_dir

        target_dir = session_clips_dir(session_id) / "covers" / uuid4().hex
        target_dir.mkdir(parents=True, exist_ok=True)
        created_persistent = True

    results: list[dict] = []
    for score_val, orig_idx, ts, blur_val, bright_val in scored_candidates:
        if len(results) >= count:
            break
        cover_path = target_dir / f"cover_{orig_idx:03d}.jpg"
        if _export_selected_jpeg(vp, ts, cover_path):
            results.append(
                {
                    "file_path": str(cover_path),
                    "score": score_val,
                    "blur_score": blur_val,
                    "brightness": bright_val,
                    "timestamp_s": round(ts, 1),
                }
            )
        else:
            cover_path.unlink(missing_ok=True)

    if created_persistent and not results:
        try:
            target_dir.rmdir()
        except OSError:
            pass

    return results
