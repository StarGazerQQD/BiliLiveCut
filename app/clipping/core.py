"""切片生成与后处理。

把一个高光候选(可能跨多个原始片段)生成为可投稿的 MP4:

1. 选出覆盖候选时间区间的原始片段并用 FFmpeg concat 拼接;
2. 按候选的精确起止时间(含上下文留白)精剪;
3. 后处理:响度标准化 / 去首尾静默 /(可选)竖屏重构 /(可选)烧录字幕;
4. 抽取封面帧;
5. 探测时长/分辨率,计算内容指纹,写入 ``final_clips`` 并更新候选状态。

所有 FFmpeg 参数均在代码中逐项注释说明。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from loguru import logger
from sqlmodel import Session, select

from app.accelerators.dispatcher import group_srt_blocks
from app.analysis.session_coverage import transcripts_by_segment
from app.analysis.speaker_turns import speaker_at, stored_turns
from app.analysis.timeline import datetime_epoch
from app.analysis.transcript_windows import extract_transcript_window
from app.analysis.transcription.timing import stored_sentences
from app.clipping._portrait import portrait_filter, portrait_options, short_title
from app.clipping.approved_sources import ApprovedSources, for_render, subtitle_rows
from app.clipping.cover import export_clip_cover
from app.clipping.danmaku import write_danmaku_ass
from app.clipping.drafts import ClipDraft, input_fingerprint, publication, publish_draft, version_fingerprint
from app.clipping.models import ClipOptions, validate_card_color
from app.clipping.subtitles import break_settings, default_template, karaoke_subtitles, styled_subtitles
from app.clipping.title_cards import title_card_inputs
from app.core.cancellation import cancellation_requested
from app.core.config import settings
from app.core.ffmpeg_errors import FfmpegErrorType, FfmpegRenderError, classify_ffmpeg_error
from app.core.metrics import record_render_time
from app.core.paths import resolve_storage_path, session_clips_dir, to_storage_relative
from app.core.process_control import ProcessCancelledError, run_cancellable
from app.core.resource_governor import (
    EncoderCapacityExceeded,
    acquire_hw_encoder,
    current_budget,
    ffmpeg_filter_args,
    ffmpeg_thread_args,
)
from app.core.runtime_settings import configured_task
from app.db.candidate_origin import is_chronicle_key
from app.db.entities import (
    ClipVariant,
    ClipVariantType,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    RawSegment,
    RenderStatus,
)
from app.db.session import get_session
from app.recording.source_location import SegmentCoverage, can_concat_sections

if TYPE_CHECKING:
    from app.core.resource_governor import ResourceBudget
    from app.pipeline.lease import TaskLease

# 竖屏目标分辨率(适合手机端短视频)。
_VERT_W, _VERT_H = 1080, 1920


def _as_utc_naive(value: datetime) -> datetime:
    """把时间统一为 SQLite 使用的 UTC-naive 表示。"""
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def select_covering_segments(
    session_id: int,
    start_ts: datetime,
    end_ts: datetime,
) -> list[RawSegment]:
    """选出与候选时间区间有重叠的原始片段(按序号排序)。

    :param session_id: 会话 id。
    :param start_ts: 候选起点。
    :param end_ts: 候选终点。
    :returns: 覆盖该区间的片段列表(按 ``seq`` 升序)。
    """
    normalized_start = _as_utc_naive(start_ts)
    normalized_end = _as_utc_naive(end_ts)
    with get_session() as db:
        rows = db.exec(
            select(RawSegment).where(RawSegment.session_id == session_id).order_by(RawSegment.seq)  # type: ignore[arg-type]
        ).all()
    covering = [
        s
        for s in rows
        if s.start_ts is not None
        and s.end_ts is not None
        and _as_utc_naive(s.end_ts) > normalized_start
        and _as_utc_naive(s.start_ts) < normalized_end
    ]
    return covering


def validate_clip_boundary(
    session_id: int,
    start_ts: datetime,
    end_ts: datetime,
    *,
    max_duration_s: float,
    min_duration_s: float = 2.0,
    candidate_id: int | None = None,
) -> list[RawSegment]:
    """校验剪辑边界并返回完整覆盖该区间的原始片段。

    :raises ValueError: 边界非法、越界或录像存在缺口时。
    """
    start_ts = _as_utc_naive(start_ts)
    end_ts = _as_utc_naive(end_ts)
    duration_s = (end_ts - start_ts).total_seconds()
    if duration_s <= 0:
        raise ValueError("剪辑起点必须早于终点。")
    if duration_s < min_duration_s:
        raise ValueError(f"剪辑时长不能少于 {min_duration_s:g} 秒。")
    if duration_s > max_duration_s:
        raise ValueError(f"剪辑时长不能超过 {max_duration_s:g} 秒。")

    with get_session() as db:
        segments = db.exec(select(RawSegment).where(RawSegment.session_id == session_id)).all()
        media = SegmentCoverage(session_id, segments, start_ts)
        owner = (
            db.exec(
                select(HighlightEvent.segment_id).where(
                    HighlightEvent.candidate_id == candidate_id, HighlightEvent.session_id == session_id
                )
            ).first()
            if candidate_id is not None
            else None
        )
    if not media.intervals:
        raise ValueError("所选时间范围没有可用的原始录像。")
    if datetime_epoch(start_ts) < media.starts[0]:
        raise ValueError("剪辑起点早于现有录像范围。")
    if datetime_epoch(end_ts) > media.max_ends[-1]:
        raise ValueError("剪辑终点晚于现有录像范围。")
    location = media.locate("clip", start_ts, end_ts, time_basis="candidate_window", owner=owner)
    for span in location.spans:
        if span.status == "ambiguous":
            raise ValueError("所选时间范围有重叠录像，无法确认剪辑来源。")
        if span.status != "located" or span.segment_id is None:
            raise ValueError("所选时间范围存在录像缺口或来源时间未知。")
    sections = media.sections(location)
    if not can_concat_sections(sections):
        raise ValueError("该边界需要裁去原片交叠部分，无法按完整原片拼接。")
    return [section.segment for section in sections]


def _normalize_output_suffix(output_suffix: str | None) -> str:
    """把可选渲染版本标识规范化为安全的文件名后缀。"""
    if output_suffix is None:
        return ""
    normalized = re.sub(r"[^A-Za-z0-9_-]+", "-", output_suffix.strip()).strip("-_")
    if not normalized:
        raise ValueError("渲染版本标识不能为空。")
    return f"_{normalized[:64]}"


def probe_media(path: str, *, container_duration: bool = False) -> tuple[float, int, int]:
    """用 ffprobe 探测媒体时长与分辨率。

    :param path: 媒体文件路径。
    :param container_duration: 仅在复核旧断点时读取容器时长。
    :returns: ``(duration_s, width, height)``;失败时返回 ``(0, 0, 0)``。
    """
    cmd = [
        settings.ffprobe_path,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,duration:format=duration",
        "-of",
        "json",
        path,
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, check=True, timeout=30).stdout
        data = json.loads(out)
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr.decode("utf-8", errors="ignore") if exc.stderr else ""
        error_type = classify_ffmpeg_error(-1, stderr)
        logger.warning("ffprobe 探测超时 {}: [{}] {}", path, error_type.name, exc)
        return 0.0, 0, 0
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode("utf-8", errors="ignore") if exc.stderr else ""
        error_type = classify_ffmpeg_error(exc.returncode, stderr)
        logger.warning("ffprobe 探测失败 {}: [{}] {}", path, error_type.name, exc)
        return 0.0, 0, 0
    except json.JSONDecodeError as exc:
        logger.warning("ffprobe 探测失败 {}: JSON 解析异常 {}", path, exc)
        return 0.0, 0, 0
    duration = float(data.get("format", {}).get("duration", 0.0) or 0.0)
    streams = data.get("streams") or [{}]
    if not container_duration and streams[0].get("duration") not in (None, "", "N/A"):
        duration = float(streams[0]["duration"])
    width = int(streams[0].get("width", 0) or 0)
    height = int(streams[0].get("height", 0) or 0)
    return duration, width, height


def _checked_render(path: Path, expected: float) -> tuple[float, int, int]:
    """按视频轨检查有效时长，避免补音、片头和片尾掩盖缺失的画面。"""
    seconds, width, height = probe_media(str(path))
    if min(width, height) <= 0 or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("成片没有通过媒体校验")
    if seconds + 0.1 < expected:
        raise ValueError(f"成片视频时长不足，预期 {expected:.3f} 秒，实际 {seconds:.3f} 秒")
    return seconds, width, height


def _clip_window(
    concat_list: Path,
    options: ClipOptions,
    base: datetime,
    start: datetime,
    end: datetime,
    cancel_check: Callable[[], bool] | None,
) -> tuple[datetime, datetime, float, float]:
    """仅探测已验证窗口的首尾静音，所有轨道和派生版本共用实际边界。"""
    offset = max(0.0, (start - _as_utc_naive(base)).total_seconds())
    duration = (end - start).total_seconds()
    original = start, end, offset, duration
    if not options.remove_silence or duration <= 2:
        return original
    cmd, sound, graph, _ = _clip_input(
        concat_list, options, None, cancel_check, budget=current_budget(), loglevel="info", audio_only=True
    )
    # 混合音轨会给无声视频补静音，不能把这些画面当作可删除的空白。
    if not sound or graph:
        return original
    bounds = f"start={offset:.6f}:duration={duration:.6f}"
    cmd += [
        "-nostats",
        "-progress",
        "pipe:1",
        "-vn",
        "-sn",
        "-dn",
        "-map",
        "0:a:0",
        "-af",
        f"asetpts=PTS-STARTPTS,atrim={bounds},asetpts=PTS-STARTPTS,silencedetect=n=-40dB:d=0.3",
        "-f",
        "null",
        "-",
    ]
    result = run_cancellable(cmd, capture_output=True, timeout=600, cancel_check=cancel_check)
    diagnostic = result.stderr.decode("utf-8", errors="replace")
    if result.returncode:
        kind = classify_ffmpeg_error(result.returncode, diagnostic)
        raise FfmpegRenderError(f"首尾静音探测失败 [{kind.name}]，退出码 {result.returncode}", result.returncode, kind)
    # 音轨提前结束时，末尾没有样本，不能将静音探测的结束标记当作声音起点。
    progress = re.findall(rb"(?m)^out_time_us=(\d+)", result.stdout)
    if not progress:
        return original
    bounds_s = _silence_bounds(duration, int(progress[-1]), diagnostic)
    if bounds_s is None:
        return original
    left, right = bounds_s
    actual_start = start + timedelta(seconds=left)
    actual_end = start + timedelta(seconds=right)
    return actual_start, actual_end, offset + left, (actual_end - actual_start).total_seconds()


def _silence_bounds(duration: float, audio_end_us: int, diagnostic: str) -> tuple[float, float] | None:
    """容纳常见 AAC 尾帧差值，按实际音轨终点确认末尾静音。"""
    if audio_end_us < round(duration * 1_000_000) - 25_000:
        return None
    audio_end = min(duration, audio_end_us / 1_000_000)
    left, right = 0.0, duration
    quiet_start: float | None = None
    marker = r"(?m)^\[(?:Parsed_)?silencedetect(?:_\d+)? @ [^\]]+\] silence_(start|end): (\S+)"
    for edge, value in re.findall(marker, diagnostic):
        if edge == "start":
            quiet_start = float(value)
        elif quiet_start is not None:
            quiet_end = float(value)
            if quiet_start <= 0.001:
                left = max(0.0, quiet_end - 0.2)
            if quiet_end >= audio_end - 0.001:
                right = min(duration, quiet_start + 0.2)
            quiet_start = None
    return (left, right) if right - left >= 2 else None


def _build_audio_filter(options: ClipOptions) -> str:
    """构造音频滤镜链。

    * ``loudnorm``:EBU R128 响度标准化(I=-16 LUFS 为流媒体常用目标)。
    * ``asetpts``:把首个保留音频采样归零，避免 TS 的 AAC 预滚污染 MP4 起点。

    :param options: 切片选项。
    :returns: 逗号连接的音频滤镜串;无滤镜时为空字符串。
    """
    filters: list[str] = []
    if options.loudnorm:
        filters.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    # MPEG-TS 中音频和视频通常不会从完全相同的 PTS 起步。输出 MP4 前必须在
    # 所有会改变音频长度的滤镜之后归零，否则 AAC 预滚会让容器先于首个视频帧
    # 开始，剪辑软件便会把这段空窗显示成一帧黑画面。
    filters.append("asetpts=PTS-STARTPTS")
    return ",".join(filters)


def _escape_filter_value(value: str) -> str:
    """Escape an option value and then its filtergraph, without a shell layer."""
    for characters in ("\\':", "\\'[],;"):
        value = "".join("\\" + char if char in characters else char for char in value)
    return value


def _build_video_filter(
    options: ClipOptions,
    srt_path: Path | None,
    danmaku_path: Path | None = None,
    *,
    normalized: bool = False,
    hook_filter: str = "",
) -> str:
    """构造视频滤镜链。

    * 竖屏重构使用房间选定的模板，混合画幅在拼接前逐段完成布局。
    * 字幕:用 ``subtitles`` 滤镜烧录，分别处理选项值与滤镜图两层转义。
    * ``setpts``:让首个真实视频帧从 MP4 的 0 秒开始，消除 TS 转码首帧空窗。

    :param options: 切片选项。
    :param srt_path: 字幕文件路径(启用字幕时)。
    :param danmaku_path: 已校准到剪辑时间轴的安全 ASS 弹幕路径。
    :returns: 逗号连接的视频滤镜串;无滤镜时为空字符串。
    """
    # 先归零再做画面处理，尤其确保以切片本地时间生成的 SRT 在归零后的时间轴
    # 上烧录，不能让字幕滤镜先看到 TS 的原始非零 PTS。
    filters: list[str] = ["setpts=PTS-STARTPTS"]
    if options.vertical and not normalized:
        filters.append(portrait_filter(options))
    if options.danmaku and danmaku_path is not None:
        escaped = _escape_filter_value(danmaku_path.resolve().as_posix())
        filters.append(f"ass=filename={escaped}")
    if hook_filter:
        filters.append(hook_filter)
    if options.subtitle and srt_path is not None:
        escaped = _escape_filter_value(srt_path.resolve().as_posix())
        filters.append(f"subtitles=filename={escaped}:charenc=UTF-8")
    return ",".join(filters)


def _clip_filters(
    options: ClipOptions,
    srt_path: Path | None,
    cut_offset: float,
    duration: float,
    danmaku_path: Path | None = None,
    *,
    normalized: bool = False,
    hook_filter: str = "",
) -> tuple[str, str]:
    """先在拼接流内精剪，再归零并烧录剪辑相对字幕，不依赖 concat 随机寻址。"""
    bounds = f"start={cut_offset:.6f}:duration={duration:.6f}"
    audio = f"asetpts=PTS-STARTPTS,atrim={bounds}," + _build_audio_filter(options)
    video = f"setpts=PTS-STARTPTS,trim={bounds}," + _build_video_filter(
        options, srt_path, danmaku_path, normalized=normalized, hook_filter=hook_filter
    )
    return audio, video + ",pad=ceil(iw/2)*2:ceil(ih/2)*2"


def _write_clip_danmaku(
    segments: list[RawSegment], start_ts: datetime, duration: float, options: ClipOptions, work_dir: Path
) -> Path | None:
    """使用最终画面大小及同一剪辑窗口生成弹幕，关闭时不探测或查询。"""
    if not options.danmaku:
        return None
    if options.vertical:
        width, height = _VERT_W, _VERT_H
    else:
        _, width, height = probe_media(str(resolve_storage_path(segments[0].file_path)))
    return write_danmaku_ass(
        segments[0].session_id, start_ts, duration, width, height, options, work_dir / "danmaku.ass"
    )


def _write_concat_list(
    segments: list[RawSegment],
    work_dir: Path,
    cancel_check: Callable[[], bool] | None = None,
) -> Path:
    """生成 FFmpeg concat demuxer 所需的清单文件。

    :param segments: 覆盖区间的片段(按序)。
    :param work_dir: 临时工作目录。
    :param cancel_check: 分段探测时检查任务取消。
    :returns: 清单文件路径。
    """
    list_path = work_dir / "concat.txt"
    lines = []
    for index, seg in enumerate(segments):
        # concat demuxer 要求 POSIX 风格路径并对特殊字符转义。
        path = resolve_storage_path(seg.file_path)
        p = path.as_posix()
        if "\r" in p or "\n" in p:
            raise ValueError("拼接文件路径不能包含换行符")
        # 尾段可能足够长而掩盖中间缺帧。每次完整原片切换前核实实际时长。
        if index + 1 < len(segments):
            following = segments[index + 1]
            if not path.is_file():
                raise ValueError(f"拼接素材缺失，无法继续剪辑第 {index + 1} 段")
            if seg.start_ts is not None and following.start_ts is not None:
                required = (_as_utc_naive(following.start_ts) - _as_utc_naive(seg.start_ts)).total_seconds()
                probe_concat_media(str(path), cancel_check, transition_s=required)
        p = p.replace("'", "'\\''")
        lines.append(f"file '{p}'")
    list_path.write_text("\n".join(lines), encoding="utf-8")
    return list_path


def probe_concat_media(
    path: str,
    cancel_check: Callable[[], bool] | None,
    *,
    transition_s: float | None = None,
    container_clock: bool = False,
) -> tuple[float, int, int, bool]:
    """取得拼接所需的时间、偶数画幅和音轨信息。"""
    return probe_concat_streams(path, cancel_check, transition_s=transition_s, container_clock=container_clock)[:4]


def probe_concat_streams(
    path: str,
    cancel_check: Callable[[], bool] | None,
    *,
    transition_s: float | None = None,
    container_clock: bool = False,
) -> tuple[float, int, int, bool, float | None]:
    """同时返回视频首帧相对容器起点的偏移，起点未知时不推断空窗。"""
    result = run_cancellable(
        [
            settings.ffprobe_path,
            "-v",
            "error",
            "-of",
            "json",
            "-show_entries",
            "stream=codec_type,width,height,duration,start_time:format=duration,start_time",
            path,
        ],
        capture_output=True,
        check=True,
        timeout=10,
        cancel_check=cancel_check,
    )
    info = json.loads(result.stdout)
    streams = info.get("streams", [])
    video = next((item for item in streams if item.get("codec_type") == "video"), {})
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    duration = float(info.get("format", {}).get("duration") or 0)
    if not math.isfinite(duration) or duration <= 0 or min(width, height) <= 0:
        raise ValueError("拼接媒体时长或画幅无效")
    start, origin = video.get("start_time"), info["format"].get("start_time")
    offset = None
    if start not in (None, "", "N/A") and origin not in (None, "", "N/A"):
        offset = float(start) - float(origin)
        if not math.isfinite(offset):
            raise ValueError("拼接视频起始时间无效")
    if transition_s is not None:
        value = video.get("duration")
        seconds = duration if value in (None, "", "N/A") else float(value)
        if container_clock and value not in (None, "", "N/A"):
            # 歌回按容器时钟裁切，切换点需要比较末帧位置，不能仅比较视频流长度。
            if offset is not None:
                seconds += offset
        if not math.isfinite(seconds) or seconds + 0.1 < transition_s:
            raise ValueError(f"拼接视频时长不足，切换点需要 {transition_s:.3f} 秒，实际 {seconds:.3f} 秒")
        if abs(duration - transition_s) > 0.1 or seconds > transition_s + 0.1:
            raise ValueError("拼接素材的实际时长与分段切换点不一致")
    return (
        duration,
        width + width % 2,
        height + height % 2,
        any(item.get("codec_type") == "audio" for item in streams),
        offset,
    )


@dataclass(frozen=True)
class _TitleCards:
    """一次读取模板，主片和派生版本复用相同的文字及帧时长。"""

    intro: str = ""
    intro_s: float = 0
    outro: str = ""
    outro_s: float = 0

    def total(self, duration: float) -> float:
        """返回含片头和片尾的期望画面时长。"""
        return self.intro_s + duration + self.outro_s

    def wrap(self, graph: str, size: tuple[int, int] | None, sound: bool, duration: float, count: int) -> str:
        """在剪辑和字幕处理后拼接标题，画面独立计时以免静音轨掩盖缺帧。"""
        if size is None:
            raise ValueError("标题卡缺少视频画幅")
        width, height = size
        chains = [graph]
        for label, effect, seconds in (("intro", self.intro, self.intro_s), ("outro", self.outro, self.outro_s)):
            if not effect:
                continue
            source = f"color=c=black:s={width}x{height}:r=25:d={seconds:.6f},{effect},format=yuv420p,setsar=1"
            if count > 1:
                source += f",split={count}"
            chains.append(source + "".join(f"[{label}{i}]" for i in range(count)))
        for i in range(count):
            chains.append(f"[v{i}]format=yuv420p,setsar=1[body{i}]")
            parts = ([f"[intro{i}]"] if self.intro else []) + [f"[body{i}]"]
            if self.outro:
                parts.append(f"[outro{i}]")
            chains.append("".join(parts) + f"concat=n={len(parts)}:v=1:a=0[cv{i}]")
            if sound:
                delay = round(self.intro_s * 48000)
                audio = (
                    f"[a{i}]aformat=sample_rates=48000:channel_layouts=stereo,atrim=duration={duration:.6f},"
                    f"adelay=delays={delay}S:all=1,apad"
                )
            else:
                audio = "anullsrc=r=48000:cl=stereo"
            chains.append(f"{audio},atrim=duration={self.total(duration):.6f}[ca{i}]")
        return ";".join(chains)


def _card_text(value: str) -> str:
    """保留可见标题和行间换行，不把空文本传给 drawtext。"""
    return "".join(c for c in value if c == "\n" or unicodedata.category(c) not in {"Cc", "Cf", "Cs"}).strip()


def _prepare_cards(candidate_id: int, work_dir: Path) -> _TitleCards | None:
    with get_session() as db:
        inputs = title_card_inputs(db, db.get(HighlightCandidate, candidate_id))
    if inputs is None:
        return None
    tmpl, variables = inputs

    def card(
        name: str, text: str, seconds: float, family: str, size: int, color: str, background: str
    ) -> tuple[str, float]:
        text = _card_text(_resolve_variables(text, variables))
        if not text:
            return "", 0.0
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("标题卡时长必须为正有限值")
        path = work_dir / f"{name}.txt"
        path.write_text(text, encoding="utf-8")
        return _card_filter(path, family, size, color, background), math.ceil(seconds * 25) / 25

    intro, intro_s = card(
        "intro",
        tmpl.intro_text if tmpl.intro_enabled else "",
        tmpl.intro_duration_s,
        tmpl.intro_font_name,
        tmpl.intro_font_size,
        tmpl.intro_font_color,
        tmpl.intro_bg_color,
    )
    outro, outro_s = card(
        "outro",
        tmpl.outro_text if tmpl.outro_enabled else "",
        tmpl.outro_duration_s,
        tmpl.outro_font_name,
        tmpl.outro_font_size,
        tmpl.outro_font_color,
        tmpl.outro_bg_color,
    )
    return _TitleCards(intro, intro_s, outro, outro_s) if intro or outro else None


def _matches_family(name: str, family: str) -> bool:
    return any(part.strip().casefold() == family.casefold() for part in name.split(" (", 1)[0].split("&"))


def _windows_font_file(family: str) -> Path | None:
    if sys.platform != "win32":
        return None
    import winreg

    font_key = r"Software\Microsoft\Windows NT\CurrentVersion\Fonts"
    roots = (
        (winreg.HKEY_CURRENT_USER, Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Windows/Fonts"),
        (winreg.HKEY_LOCAL_MACHINE, Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"),
    )
    for hive, directory in roots:
        try:
            key = winreg.OpenKey(hive, font_key)
        except (FileNotFoundError, PermissionError):
            continue
        with key:
            for index in range(winreg.QueryInfoKey(key)[1]):
                name, filename, _ = winreg.EnumValue(key, index)
                if not _matches_family(name, family) or not isinstance(filename, str) or not filename:
                    continue
                font = directory / os.path.expandvars(filename)
                if font.is_absolute() and font.is_file():
                    return font
    return None


def _resolve_font(font_name: str) -> tuple[str, Path | None]:
    family = font_name.strip() or "sans"
    font_file = _windows_font_file(family)
    if sys.platform == "win32" and font_file is None and family.casefold() == "noto sans sc":
        for fallback in ("Microsoft YaHei", "Microsoft YaHei UI", "SimHei"):
            if path := _windows_font_file(fallback):
                return fallback, path
    return family, font_file


def _font_option(font_name: str) -> str:
    family, font_file = _resolve_font(font_name)
    if sys.platform == "win32" and font_file is None:
        # Windows 的 FFmpeg 可能没有 Fontconfig，必须显式提供已安装的字体文件。
        aliases = {"微软雅黑": "Microsoft YaHei", "黑体": "SimHei", "宋体": "SimSun"}
        for name in (aliases.get(family), "Microsoft YaHei", "Microsoft YaHei UI", "SimHei", "SimSun", "Arial"):
            if name and (font_file := _windows_font_file(name)):
                break
        if font_file is None:
            raise ValueError("未找到可供 FFmpeg 绘制标题的字体文件，请安装中文字体后重试")
    return (
        f"fontfile={_escape_filter_value(font_file.as_posix())}"
        if font_file is not None
        else f"font={_escape_filter_value(family)}"
    )


def _portrait_text(options: ClipOptions, directory: Path, *, cover: bool = False) -> str:
    if not options.portrait_title or not (options.peak_cover if cover else options.hook):
        return ""
    # 文案只经临时文本文件传递，关闭展开以保留百分号等特殊字符。
    title = directory / ("cover-title.txt" if cover else "hook-title.txt")
    text = short_title(options.portrait_title).strip()
    if not text:
        return ""
    title.write_text("\n".join(text[i : i + 12] for i in range(0, len(text), 12)), encoding="utf-8")
    font = _font_option("Noto Sans SC")
    common = f"drawtext=expansion=none:textfile={_escape_filter_value(title.resolve().as_posix())}:{font}:"
    if cover:
        return common + "fontcolor=0xFFE45C:fontsize=78:bordercolor=black:borderw=7:x=(w-text_w)/2:y=(h-text_h)*0.65"
    return (
        common + "fontcolor=white:fontsize=66:bordercolor=black:borderw=3:x=(w-text_w)/2:y=100:"
        "box=1:boxcolor=black@0.62:boxborderw=22:enable='lt(t,3)'"
    )


def _card_filter(title: Path, font_name: str, font_size: int, font_color: str, bg_color: str) -> str:
    font_option = _font_option(font_name)
    # 色度降采样前逐像素混色，避免共享色度样本被重复叠加。
    return (
        f"format=yuv444p,drawbox=color={validate_card_color(bg_color)}:t=fill,"
        f"drawtext=expansion=none:textfile={_escape_filter_value(title.as_posix())}:"
        f"{font_option}:fontcolor={validate_card_color(font_color)}:fontsize={font_size}:"
        "x=(w-text_w)/2:y=(h-text_h)/2:box=1:boxcolor=black@0.4:boxborderw=20"
    )


def _render_text_card(
    out_path: Path,
    text: str,
    duration_s: float,
    font_name: str,
    font_size: int,
    font_color: str,
    bg_color: str,
    width: int,
    height: int,
    *,
    options: ClipOptions | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> None:
    """用 FFmpeg color 源 + drawtext 生成文字标题卡视频。

    :param out_path: 输出文件路径。
    :param text: 显示文字。
    :param duration_s: 时长(秒)。
    :param font_name: 字体名。
    :param font_size: 字号。
    :param font_color: 文字颜色。
    :param bg_color: 背景颜色(支持透明度如 black@0.6)。
    :param width: 视频宽。
    :param height: 视频高。
    :param options: 当前任务的编码选项快照。
    """
    text = _card_text(text)
    if not text:
        raise ValueError("标题卡正文不能为空")
    encoding = (options or ClipOptions.from_settings()).video_encoding_args()
    try:
        with tempfile.TemporaryDirectory(prefix="blc_title_") as directory:
            title = Path(directory) / "title.txt"
            title.write_text(text, encoding="utf-8")
            cmd = [
                settings.ffmpeg_path,
                "-hide_banner",
                "-loglevel",
                "error",
                *ffmpeg_thread_args(),
                "-f",
                "lavfi",
                "-i",
                f"color=c=black:s={width}x{height}:d={duration_s}",
                "-vf",
                _card_filter(title, font_name, font_size, font_color, bg_color),
                *encoding,
                *ffmpeg_thread_args(),
                "-an",
                "-y",
                str(out_path),
            ]
            _run_governed_ffmpeg(
                cmd,
                options=options or ClipOptions.from_settings(),
                capture_output=True,
                check=True,
                timeout=60,
                cancel_check=cancel_check,
            )
        logger.info("标题卡已生成: {} ({}s)", out_path.name, duration_s)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("标题卡渲染超时（60秒）") from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode("utf-8", errors="ignore") if exc.stderr else ""
        error_type = classify_ffmpeg_error(exc.returncode, stderr)
        logger.warning("标题卡渲染失败 [{}]: {}", error_type.name, stderr)
        raise FfmpegRenderError(
            f"标题卡渲染失败（{error_type.name}，退出码 {exc.returncode}）", exc.returncode, error_type
        ) from exc


def _resolve_variables(text: str, vars_dict: dict[str, str]) -> str:
    """替换模板变量。

    :param text: 含 ``{key}`` 占位符的文本。
    :param vars_dict: 变量名->值映射。
    :returns: 替换后的文本。
    """
    import re

    def _repl(m: re.Match[str]) -> str:
        return vars_dict.get(m.group(1), m.group(0))

    return re.sub(r"\{(\w+)\}", _repl, text)


def _build_srt(
    segments: list[RawSegment], cut_offset: float, duration: float, snapshot: ApprovedSources | None = None
) -> str:
    return _subtitle_content(segments, cut_offset, duration, snapshot, styled=False)[1]


def _write_subtitles(
    work_dir: Path,
    segments: list[RawSegment],
    cut_offset: float,
    duration: float,
    snapshot: ApprovedSources | None,
    *,
    vertical: bool,
    karaoke: bool = False,
) -> Path | None:
    name, text = _subtitle_content(
        segments, cut_offset, duration, snapshot, styled=True, vertical=vertical, karaoke=karaoke
    )
    if not text:
        return None
    path = work_dir / name
    path.write_text(text, encoding="utf-8")
    return path


def _subtitle_content(
    segments: list[RawSegment],
    cut_offset: float,
    duration: float,
    snapshot: ApprovedSources | None,
    *,
    styled: bool,
    vertical: bool = False,
    karaoke: bool = False,
) -> tuple[str, str]:
    """从转写构造剪辑相对字幕，无词级时间戳时按正文长度与片段时长估时。

    片段内时间戳相对各自起点(录制时 reset),需按片段在拼接流中的累计偏移换算,
    再减去剪辑起点偏移,落在 ``[0, duration]`` 的词才保留。

    :param segments: 覆盖片段(按序)。
    :param cut_offset: 剪辑起点相对拼接流起点的偏移(秒)。
    :param duration: 剪辑时长(秒)。
    :returns: 字幕文件名与文本，未选择模板时使用 SRT。
    """
    with get_session() as db:
        if snapshot is None:
            by_seg = transcripts_by_segment(db, segments)
        else:
            by_seg = subtitle_rows(db, segments, snapshot)

        tmpl = default_template(db)
    max_chars, min_ms, max_ms, line_gap = break_settings(tmpl)

    entries: list[tuple[float, float, str]] = []
    timed: set[tuple[float, float, str]] = set()
    speakers: dict[tuple[float, float, str], str] = {}
    cumulative = 0.0
    estimated = False
    for seg in segments:
        segment_duration = seg.duration_s
        if segment_duration is None and seg.start_ts is not None and seg.end_ts is not None:
            segment_duration = (_as_utc_naive(seg.end_ts) - _as_utc_naive(seg.start_ts)).total_seconds()
        if segment_duration is None or segment_duration <= 0:
            raise ValueError(f"原始片段 {seg.id} 缺少有效时长，无法定位字幕。")
        transcript = by_seg.get(seg.id)
        start_s = max(0.0, cut_offset - cumulative)
        end_s = min(segment_duration, cut_offset + duration - cumulative)
        if transcript and end_s > start_s:
            aligned_rows = None
            if settings.asr_forced_alignment and transcript.words_json in (None, "", "[]"):
                from app.analysis.transcription.forced_alignment import align_text

                aligned = align_text(transcript.final_text, resolve_storage_path(seg.file_path))
                aligned_rows = aligned.subtitle_rows(segment_duration)
            window = extract_transcript_window(
                transcript.final_text,
                transcript.words_json if aligned_rows is None else None,
                decoded_words=aligned_rows,
                start_s=start_s,
                end_s=end_s,
                duration_s=segment_duration,
                sentences=stored_sentences(transcript.auxiliary_json),
            )
            if window.words or window.sentences:
                turns = stored_turns(transcript.auxiliary_json) if styled else []
                first_index = len(entries)
                for word in window.words:
                    start = cumulative + float(word["start"]) - cut_offset
                    end = cumulative + float(word["end"]) - cut_offset
                    if end > start and str(word["w"]).strip():
                        entries.append((max(0.0, start), min(duration, end), str(word["w"]).strip()))
                        if karaoke or turns:
                            timed.add(entries[-1])
                    elif (
                        (karaoke or turns)
                        and end == start
                        and len(entries) > first_index
                        and entries[-1] in timed
                        and str(word["w"]).strip()
                    ):
                        previous = entries[-1]
                        entries[-1] = (previous[0], previous[1], previous[2] + str(word["w"]).strip())
                        timed.add(entries[-1])
                for sentence in window.sentences:
                    entries.append(
                        (
                            cumulative + sentence["start"] - cut_offset,
                            cumulative + sentence["end"] - cut_offset,
                            sentence["text"],
                        )
                    )
                if turns:
                    for entry in entries[first_index:]:
                        if role := speaker_at(
                            turns, entry[0] + cut_offset - cumulative, entry[1] + cut_offset - cumulative
                        ):
                            speakers[entry] = role
            elif window.text:
                estimated = True
                start = cumulative + start_s - cut_offset
                end = cumulative + end_s - cut_offset
                sentences = re.findall(r"[^，。！？；,.!?;\n]+[，。！？；,.!?;]*", window.text)
                chunks = [
                    sentence[index : index + max_chars].strip()
                    for sentence in sentences
                    for index in range(0, len(sentence), max_chars)
                    if sentence[index : index + max_chars].strip()
                ]
                total_chars = sum(map(len, chunks))
                cursor = start
                for chunk in chunks:
                    next_cursor = min(end, cursor + (end - start) * len(chunk) / total_chars)
                    entries.append((cursor, next_cursor, chunk))
                    cursor = next_cursor
        cumulative += segment_duration
    if estimated:
        logger.info("字幕使用正文估时：部分转写无词级时间戳，字幕时间近似定位")

    entries.sort(key=lambda entry: entry[0])
    if styled and (speakers or (karaoke and timed)):
        family, _ = _resolve_font(tmpl.font_name if tmpl else "Noto Sans SC")
        return "sub.ass", karaoke_subtitles(
            tmpl, entries, timed, duration, family, speakers=speakers, vertical=vertical, highlight=karaoke
        )
    if styled and tmpl is not None:
        if vertical:
            tmpl = tmpl.model_copy(update={"play_res_x": _VERT_W, "play_res_y": _VERT_H})
        family, _ = _resolve_font(tmpl.font_name)
        return "sub.ass", styled_subtitles(tmpl, entries, duration, family)
    return "sub.srt", group_srt_blocks(
        entries,
        max_chars=max_chars,
        min_display_ms=min_ms,
        max_display_ms=max_ms,
        line_gap_ms=line_gap,
        duration_s=duration,
    )


def _group_srt(
    words: list[tuple[float, float, str]],
    max_chars: int = 14,
    min_display_ms: int = 800,
    max_display_ms: int = 5000,
    line_gap_ms: int = 200,
) -> str:
    """把词级条目聚合成 SRT 字幕块。

    :param words: ``(start, end, text)`` 列表。
    :param max_chars: 每条字幕最大字符数。
    :param min_display_ms: 最短显示时长(毫秒)。
    :param max_display_ms: 最长显示时长(毫秒)。
    :param line_gap_ms: 行间间隔(毫秒)。
    :returns: SRT 文本。
    """
    return group_srt_blocks(words, max_chars, min_display_ms, max_display_ms, line_gap_ms)


def _single_candidate(db: Session, candidate_id: int) -> HighlightCandidate:
    candidate = db.get(HighlightCandidate, candidate_id)
    if candidate is None:
        raise ValueError(f"候选不存在: id={candidate_id}")
    if is_chronicle_key(candidate.dedup_hash):
        raise ValueError("编年史首段不能独立出片，请在成片页查看完整编年史")
    return candidate


def render_clip_to_file(
    candidate_id: int,
    output_path: str | Path,
    options: ClipOptions | None = None,
    *,
    start_ts: datetime | None = None,
    end_ts: datetime | None = None,
    preview: bool = False,
) -> dict[str, object]:
    """纯渲染: 将候选切片生成到指定临时文件, 不写 DB, 不创建 FinalClip。

    此函数供 render_compute 使用, 确保 compute 阶段不产生 DB 写操作。

    :param candidate_id: HighlightCandidate ID。
    :param output_path: 目标文件路径 (通常是 lease 专属临时路径)。
    :param options: 切片选项; 默认取自配置。
    :param start_ts: 可选的显式剪辑起点，必须与 ``end_ts`` 同时提供。
    :param end_ts: 可选的显式剪辑终点，必须与 ``start_ts`` 同时提供。
    :param preview: 审片预览跳过成片专用的房间布局、标题卡和封面。
    :returns: 文件元数据 dict:
        {"file_path", "duration_s", "width", "height", "size_bytes", "content_hash"}
    :raises ValueError: 候选不存在或找不到覆盖片段时。
    :raises RuntimeError: FFmpeg 执行失败时。
    """
    from pathlib import Path as _P

    output_path = _P(output_path)
    options = options or ClipOptions.from_settings()

    with get_session() as db:
        cand = _single_candidate(db, candidate_id)
        if not preview:
            options = portrait_options(db, cand, options)
        session_id = cand.session_id
        if (start_ts is None) != (end_ts is None):
            raise ValueError("显式剪辑起点和终点必须同时提供。")
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).first()
        resolved_start_ts = _as_utc_naive(start_ts or (event.adjusted_start_ts if event else None) or cand.start_ts)
        resolved_end_ts = _as_utc_naive(end_ts or (event.adjusted_end_ts if event else None) or cand.end_ts)
        peak_ts = _as_utc_naive(cand.peak_ts)
        subtitle_snapshot = None if preview else for_render(db, event, resolved_start_ts, resolved_end_ts)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    segments = validate_clip_boundary(
        session_id,
        resolved_start_ts,
        resolved_end_ts,
        max_duration_s=float(options.max_duration_s),
        candidate_id=candidate_id,
    )
    if not segments:
        raise ValueError(f"候选 {candidate_id} 找不到覆盖的原始片段。")

    base_ts = segments[0].start_ts
    if base_ts is None:
        raise ValueError(f"原始片段 {segments[0].id} 缺少 start_ts,无法计算裁剪偏移。")

    with tempfile.TemporaryDirectory(prefix="blc_clip_") as tmp:
        work_dir = _P(tmp)
        concat_list = _write_concat_list(segments, work_dir, cancellation_requested)
        resolved_start_ts, resolved_end_ts, cut_offset, duration = _clip_window(
            concat_list, options, base_ts, resolved_start_ts, resolved_end_ts, cancellation_requested
        )
        peak_rel = min(duration, max(0.0, (peak_ts - resolved_start_ts).total_seconds()))

        srt_path: _P | None = None
        if options.subtitle:
            srt_path = _write_subtitles(
                work_dir,
                segments,
                cut_offset,
                duration,
                subtitle_snapshot,
                vertical=options.vertical,
                karaoke=options.karaoke,
            )

        danmaku_path = _write_clip_danmaku(segments, resolved_start_ts, duration, options, work_dir)
        cards = None if preview else _prepare_cards(candidate_id, work_dir)
        _run_ffmpeg_clip(
            concat_list,
            output_path,
            cut_offset,
            duration,
            options,
            srt_path,
            danmaku_path=danmaku_path,
            cancel_check=cancellation_requested,
            cards=cards,
        )
        if cards:
            peak_rel += cards.intro_s

    real_duration, width, height = _checked_render(output_path, cards.total(duration) if cards else duration)

    # 封面 (best-effort)
    cover_path = output_path.parent / f"{output_path.stem}.jpg"
    cover_ready = not preview and _grab_cover(
        output_path,
        cover_path,
        peak_rel,
        real_duration,
        width,
        height,
        cancellation_requested,
        options=options,
        body_duration=duration,
        intro=cards.intro_s if cards else 0,
    )

    content_hash = _file_sha1(output_path)
    size_bytes = output_path.stat().st_size

    return {
        "file_path": str(output_path),
        "cover_path": str(cover_path) if cover_ready else None,
        "duration_s": real_duration,
        "width": width,
        "height": height,
        "size_bytes": size_bytes,
        "start_ts": resolved_start_ts.isoformat(),
        "end_ts": resolved_end_ts.isoformat(),
        "content_hash": content_hash,
        "peak_rel": peak_rel,
        "candidate_id": candidate_id,
        "session_id": session_id,
    }


@configured_task
def prepare_clip(
    candidate_id: int,
    options: ClipOptions | None = None,
    *,
    start_ts: datetime | None = None,
    end_ts: datetime | None = None,
    output_suffix: str | None = None,
    progress_callback: Callable[[int, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    render_variants: bool = True,
    task_lease: TaskLease | None = None,
    copy_for_title: Callable[[FinalClip], FinalClip] | None = None,
) -> ClipDraft:
    """计算独占文件草稿；失败只清理本次预先声明的输出文件。"""
    suffix = output_suffix or (f"lease_{task_lease.lease_token}" if task_lease is not None else uuid4().hex)
    stem = f"clip_{candidate_id}{_normalize_output_suffix(suffix)}"
    with get_session() as db:
        candidate = _single_candidate(db, candidate_id)
        root = session_clips_dir(candidate.session_id)
    paths = tuple(
        root / f"{stem}{ending}"
        for ending in (
            ".mp4",
            ".jpg",
            "_archive.mp4",
            "_compressed.mp4",
            "_subtitled.mp4",
            "_clean.mp4",
        )
    )
    if any(path.exists() for path in paths):
        raise FileExistsError("当前执行的成片或辅助文件已存在，拒绝覆盖")
    prepared = False
    started = time.monotonic()
    try:
        draft = _prepare_clip(
            candidate_id,
            options,
            start_ts=start_ts,
            end_ts=end_ts,
            output_suffix=suffix,
            output_root=root,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            render_variants=render_variants,
            copy_for_title=copy_for_title,
        )
        record_render_time((time.monotonic() - started) * 1000)
        draft.artifacts = paths
        prepared = True
        return draft
    finally:
        if not prepared:
            for path in paths:
                path.unlink(missing_ok=True)


def _prepare_clip(
    candidate_id: int,
    options: ClipOptions | None = None,
    *,
    start_ts: datetime | None = None,
    end_ts: datetime | None = None,
    output_suffix: str,
    output_root: Path,
    progress_callback: Callable[[int, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    render_variants: bool = True,
    copy_for_title: Callable[[FinalClip], FinalClip] | None = None,
) -> ClipDraft:
    """计算主片与派生版本，仅返回未发布草稿。

    :param candidate_id: ``highlight_candidates`` 主键。
    :param options: 切片选项;默认取自配置。
    :param start_ts: 显式剪辑起点;必须与 ``end_ts`` 同时提供。
    :param end_ts: 显式剪辑终点;必须与 ``start_ts`` 同时提供。
    :param output_suffix: 本次执行的安全文件名后缀，用于保留多次渲染版本。
    :param progress_callback: 可选的进度回调。
    :param cancel_check: 可选的协作取消检查。
    :param render_variants: 是否继续生成派生版本。
    :returns: 尚未写入正式结果表的草稿。
    :raises ValueError: 候选不存在或找不到覆盖片段时。
    :raises RuntimeError: FFmpeg 执行失败时。
    """
    options = options or ClipOptions.from_settings()
    _report_progress(progress_callback, 8, "正在校验录像范围")
    _raise_if_cancelled(cancel_check)

    with get_session() as db:
        cand = _single_candidate(db, candidate_id)
        options = portrait_options(db, cand, options)
        source_fingerprint = input_fingerprint(db, candidate_id)
        published_fingerprint = input_fingerprint(db, candidate_id, after_publication=True)
        session_id = cand.session_id
        if output_root != session_clips_dir(session_id):
            raise ValueError("候选所属场次已变化，拒绝写入其他场次目录")
        if (start_ts is None) != (end_ts is None):
            raise ValueError("显式剪辑起点和终点必须同时提供。")
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).first()
        resolved_start_ts = _as_utc_naive(start_ts or (event.adjusted_start_ts if event else None) or cand.start_ts)
        resolved_end_ts = _as_utc_naive(end_ts or (event.adjusted_end_ts if event else None) or cand.end_ts)
        peak_ts = _as_utc_naive(cand.peak_ts)
        subtitle_snapshot = for_render(db, event, resolved_start_ts, resolved_end_ts)

    segments = validate_clip_boundary(
        session_id,
        resolved_start_ts,
        resolved_end_ts,
        max_duration_s=float(options.max_duration_s),
        candidate_id=candidate_id,
    )
    _report_progress(progress_callback, 15, "正在准备剪辑素材")
    _raise_if_cancelled(cancel_check)

    base_ts = segments[0].start_ts
    if base_ts is None:
        raise ValueError(f"原始片段 {segments[0].id} 缺少 start_ts,无法计算裁剪偏移。")

    output_stem = f"clip_{candidate_id}{_normalize_output_suffix(output_suffix)}"
    out_path = output_root / f"{output_stem}.mp4"
    cover_path = output_root / f"{output_stem}.jpg"
    if out_path.exists() or cover_path.exists():
        raise FileExistsError("当前执行的成片或封面路径已存在，拒绝覆盖")

    clip = FinalClip(candidate_id=candidate_id, file_path=to_storage_relative(out_path))
    copy_prepared = False
    with tempfile.TemporaryDirectory(prefix="blc_clip_") as tmp:
        work_dir = Path(tmp)
        concat_list = _write_concat_list(segments, work_dir, cancel_check)
        resolved_start_ts, resolved_end_ts, cut_offset, duration = _clip_window(
            concat_list, options, base_ts, resolved_start_ts, resolved_end_ts, cancel_check
        )
        peak_rel = min(duration, max(0.0, (peak_ts - resolved_start_ts).total_seconds()))

        if copy_for_title and (options.hook or options.peak_cover):
            _report_progress(progress_callback, 20, "正在生成竖屏文案")
            _raise_if_cancelled(cancel_check)
            clip = copy_for_title(clip)
            copy_prepared = True
            options = replace(options, portrait_title=short_title(clip.title or "") or options.portrait_title)
            _raise_if_cancelled(cancel_check)
        srt_path: Path | None = None
        if options.subtitle or render_variants:
            srt_path = _write_subtitles(
                work_dir,
                segments,
                cut_offset,
                duration,
                subtitle_snapshot,
                vertical=options.vertical,
                karaoke=options.karaoke,
            )

        danmaku_path = _write_clip_danmaku(segments, resolved_start_ts, duration, options, work_dir)
        cards = _prepare_cards(candidate_id, work_dir)
        _report_progress(progress_callback, 25, "正在渲染主视频")
        try:
            _run_ffmpeg_clip(
                concat_list,
                out_path,
                cut_offset,
                duration,
                options,
                srt_path,
                danmaku_path=danmaku_path,
                cancel_check=cancel_check,
                cards=cards,
            )
            if cards:
                peak_rel += cards.intro_s
        except ProcessCancelledError:
            out_path.unlink(missing_ok=True)
            raise

        _report_progress(progress_callback, 55, "主视频完成，正在检查媒体")
        try:
            _raise_if_cancelled(cancel_check)
        except ProcessCancelledError:
            out_path.unlink(missing_ok=True)
            raise
        real_duration, width, height = _checked_render(out_path, cards.total(duration) if cards else duration)
        try:
            cover_ready = _grab_cover(
                out_path,
                cover_path,
                peak_rel,
                real_duration,
                width,
                height,
                cancel_check,
                options=options,
                body_duration=duration,
                intro=cards.intro_s if cards else 0,
            )
        except ProcessCancelledError:
            out_path.unlink(missing_ok=True)
            raise
        content_hash = _file_sha1(out_path)

        clip.cover_path = to_storage_relative(cover_path) if cover_ready else None
        clip.duration_s = real_duration
        clip.width = width or (_VERT_W if options.vertical else None)
        clip.height = height or (_VERT_H if options.vertical else None)
        clip.content_hash = content_hash
        _report_progress(progress_callback, 65, "主视频草稿已生成")
        variants: list[ClipVariant] = []
        if render_variants or event is not None:
            variants = _prepare_clip_variants(
                clip,
                start_ts=resolved_start_ts,
                end_ts=resolved_end_ts,
                subtitle_rendered=options.subtitle and srt_path is not None,
                include_subtitle_variant=render_variants,
            )
        if render_variants:
            _render_variants(
                clip,
                options,
                concat_list,
                cut_offset,
                duration,
                srt_path,
                danmaku_path=danmaku_path,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
                variants=variants,
                cards=cards,
            )
            for variant in variants:
                variant.start_ts = resolved_start_ts
                variant.end_ts = resolved_end_ts
        else:
            _report_progress(progress_callback, 90, "审核版本已完成")

    _raise_if_cancelled(cancel_check)
    for variant in variants:
        variant.render_config_hash = version_fingerprint(
            variant, {"source": source_fingerprint, "options": asdict(options), "content": content_hash}
        )
    return ClipDraft(
        clip=clip,
        variants=variants,
        input_fingerprint=source_fingerprint,
        published_fingerprint=published_fingerprint,
        copy_prepared=copy_prepared,
    )


@configured_task
def produce_clip(
    candidate_id: int,
    options: ClipOptions | None = None,
    *,
    start_ts: datetime | None = None,
    end_ts: datetime | None = None,
    output_suffix: str | None = None,
    progress_callback: Callable[[int, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    render_variants: bool = True,
    task_lease: TaskLease | None = None,
) -> FinalClip:
    """为同步调用者准备草稿并在短写事务内发布。"""
    draft = prepare_clip(
        candidate_id,
        options,
        start_ts=start_ts,
        end_ts=end_ts,
        output_suffix=output_suffix,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
        render_variants=render_variants,
        task_lease=task_lease,
    )
    with publication(draft.artifacts), get_session() as db:
        if task_lease is not None:
            from app.pipeline.lease import require_current_lease

            require_current_lease(db, task_lease)
        else:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        _raise_if_cancelled(cancel_check)
        clip = publish_draft(db, draft)
    from app.notify.webhook import notify_clip_complete

    notify_clip_complete(candidate_id, clip.file_path, clip.duration_s)
    return clip


def _resolve_event_id(db, candidate_id: int) -> int:
    """解析真实 HighlightEvent ID。

    :param db: SQLModel session。
    :param candidate_id: HighlightCandidate ID。
    :returns: HighlightEvent ID。
    :raises ValueError: candidate 没有对应 HighlightEvent 时。
    """
    from app.db.entities import HighlightEvent as HE

    event = db.exec(select(HE).where(HE.candidate_id == candidate_id)).first()
    if event is None or event.id is None:
        raise ValueError(f"candidate_id={candidate_id} 没有 HighlightEvent")
    return event.id


def _prepare_clip_variants(
    clip: FinalClip,
    *,
    start_ts: datetime,
    end_ts: datetime,
    subtitle_rendered: bool,
    include_subtitle_variant: bool,
) -> list[ClipVariant]:
    """为已经生成的主文件准备派生引用，暂不发布数据库记录。"""
    with get_session() as db:
        event_id = _resolve_event_id(db, clip.candidate_id)
    kinds = [ClipVariantType.SINGLE]
    if include_subtitle_variant:
        kinds.append(ClipVariantType.SUBTITLED if subtitle_rendered else ClipVariantType.NO_SUBTITLES)
    return [
        ClipVariant(
            event_id=event_id,
            variant_type=kind,
            start_ts=start_ts,
            end_ts=end_ts,
            file_path=clip.file_path,
            duration_s=clip.duration_s,
            resolution=f"{clip.width}x{clip.height}" if clip.width and clip.height else None,
            has_subtitles=subtitle_rendered,
            render_status=RenderStatus.DONE,
            version_number=1,
            created_at=clip.created_at,
        )
        for kind in kinds
    ]


def _run_governed_ffmpeg(
    cmd: list[str],
    *,
    options: ClipOptions,
    encoders: int = 1,
    capture_output: bool = True,
    check: bool = False,
    timeout: float = 600,
    cancel_check: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str]:
    """在主机性能预算（T2.0）下执行 FFmpeg；硬件编码时持有并发槽位门控。"""
    if options.video_encoder != "cpu":
        with acquire_hw_encoder(slots=encoders, cancel_check=cancel_check):
            return run_cancellable(
                cmd,
                capture_output=capture_output,
                check=check,
                timeout=timeout,
                cancel_check=cancel_check,
            )
    return run_cancellable(
        cmd,
        capture_output=capture_output,
        check=check,
        timeout=timeout,
        cancel_check=cancel_check,
    )


def _run_ffmpeg_clip(
    concat_list: Path,
    out_path: Path,
    cut_offset: float,
    duration: float,
    options: ClipOptions,
    srt_path: Path | None,
    *,
    danmaku_path: Path | None = None,
    cancel_check: Callable[[], bool] | None = None,
    cards: _TitleCards | None = None,
) -> None:
    """执行精剪 + 后处理的 FFmpeg 命令。

    参数说明:

    * ``-f concat -safe 0 -i list``:用 concat demuxer 把多个 ts 当作单一输入;
    * ``trim`` / ``atrim``:在滤镜内逐帧精剪，随后归零并烧录本地时间轴字幕;
    * ``-t duration``:截取时长;
    * ``-af`` / ``-vf``:音/视频后处理并把各自首个有效帧的时间戳归零;
    * ``-c:v``:所选 CPU/硬件 H.264 编码器，使用该后端专用质量参数;
    * ``-c:a aac -b:a 160k``:AAC 音频;
    * ``-movflags +faststart``:moov 前置,便于网络边下边播。

    :param concat_list: concat 清单文件。
    :param out_path: 输出 MP4 路径。
    :param cut_offset: 起点偏移(秒)。
    :param duration: 时长(秒)。
    :param options: 切片选项。
    :param srt_path: 字幕文件(可空)。
    :param danmaku_path: 独立于 ASR 字幕的 ASS 弹幕路径(可空)。
    :param cancel_check: 可选的取消检查。
    :raises RuntimeError: FFmpeg 失败时。
    """
    budget = current_budget()
    cmd, has_audio = _single_clip_input(
        concat_list, options, srt_path, cut_offset, duration, danmaku_path, cancel_check, cards, budget
    )
    cmd += [
        *options.video_encoding_args(),
        *ffmpeg_thread_args(budget),
        *(["-c:a", "aac", "-b:a", "160k"] if has_audio else ["-an"]),
        "-movflags",
        "+faststart",
        "-y",
        str(out_path),
    ]

    logger.debug("切片 FFmpeg 命令: {}", " ".join(cmd))
    result = _run_governed_ffmpeg(cmd, options=options, capture_output=True, timeout=600, cancel_check=cancel_check)
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="ignore")
        error_type = classify_ffmpeg_error(result.returncode, stderr)
        raise FfmpegRenderError(
            f"FFmpeg 切片失败 [encoder={options.video_encoder} {error_type.name}]: {stderr}",
            result.returncode,
            error_type,
        )


def _grab_cover(
    video_path: Path,
    cover_path: Path,
    at_s: float,
    duration: float,
    width: int,
    height: int,
    cancel_check: Callable[[], bool] | None,
    *,
    options: ClipOptions | None = None,
    body_duration: float | None = None,
    intro: float = 0,
) -> bool:
    """封面生成失败时保留成片，取消仍由调用方处理。"""
    try:
        if options and options.peak_cover:
            with tempfile.TemporaryDirectory(prefix="blc_peak_") as folder:
                return export_clip_cover(
                    video_path,
                    cover_path,
                    at_s,
                    duration,
                    width,
                    height,
                    cancel_check,
                    peak_first=True,
                    body_start=intro,
                    body_duration=body_duration,
                    title_filter=_portrait_text(options, Path(folder), cover=True),
                )
        return export_clip_cover(video_path, cover_path, at_s, duration, width, height, cancel_check)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.warning("封面抽帧异常(不影响切片): {}", exc)
        return False


@dataclass(frozen=True)
class _VariantSpec:
    """单个派生版本的编码与字幕规格。"""

    out_path: Path
    crf: int
    hardware_quality: int | None
    preset: str
    audio_bitrate: str
    subtitle: bool
    srt_path: Path | None
    variant_type: str


def _media_has_audio_stream(path: Path, cancel_check: Callable[[], bool] | None) -> bool:
    """检测已生成的媒体文件是否包含音轨，供单遍 `-filter_complex` 构建音视频分流图。"""
    if not path.is_file():
        return True
    return probe_concat_media(str(path), cancel_check)[3]


def _clip_input(
    concat_list: Path,
    options: ClipOptions,
    fallback_main_file: Path | None,
    cancel_check: Callable[[], bool] | None,
    *,
    budget: ResourceBudget,
    loglevel: str = "error",
    audio_only: bool = False,
) -> tuple[list[str], bool, str, tuple[int, int] | None]:
    """同构素材走清单，画幅变化时归一化视频，仅混合音轨需要逐段补静音。"""
    cmd = [settings.ffmpeg_path, "-hide_banner", "-loglevel", loglevel, *ffmpeg_filter_args(budget)]
    segment_paths: list[Path] = []
    if concat_list.is_file():
        for raw_line in concat_list.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if line.startswith("file '") and line.endswith("'"):
                unescaped = line[6:-1].replace("'\\''", "'")
                candidate = Path(unescaped)
                if not candidate.is_file():
                    raise ValueError(f"拼接素材缺失，无法继续剪辑第 {len(segment_paths) + 1} 段")
                segment_paths.append(candidate)
    media = [probe_concat_media(str(seg), cancel_check) for seg in segment_paths]
    size = (_VERT_W, _VERT_H) if options.vertical else (media[0][1:3] if media else None)
    audio = {item[3] for item in media}
    if len(audio) <= 1 and (audio_only or len({item[1:3] for item in media}) <= 1):
        cmd += [
            *ffmpeg_thread_args(budget),
            *options.hardware_decode_args(),
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
        ]
        if media:
            return cmd, media[0][3], "", size
        return cmd, fallback_main_file is None or _media_has_audio_stream(fallback_main_file, cancel_check), "", size

    assert size is not None
    w, h = size
    has_audio = True in audio
    chains: list[str] = []
    for i, (path, (seconds, _, _, sound)) in enumerate(zip(segment_paths, media, strict=True)):
        cmd += [
            *ffmpeg_thread_args(budget, streams=len(segment_paths)),
            *options.hardware_decode_args(),
            "-i",
            str(path),
        ]
        layout = (
            portrait_filter(options, f"seg{i}p")
            if options.vertical
            else (f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2")
        )
        chains.append(f"[{i}:v:0]{layout},setsar=1,setpts=PTS-STARTPTS[segv{i}]")
        if not has_audio:
            continue
        source = (
            f"[{i}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS,apad"
            if sound
            else "anullsrc=r=48000:cl=stereo"
        )
        chains.append(f"{source},atrim=duration={seconds:.6f}[sega{i}]")
    streams = "".join(f"[segv{i}][sega{i}]" if has_audio else f"[segv{i}]" for i in range(len(media)))
    chains.append(f"{streams}concat=n={len(media)}:v=1:a={int(has_audio)}[jv]" + ("[ja]" if has_audio else ""))
    return cmd, has_audio, ";".join(chains), size


def _title_timing_args(options: ClipOptions) -> list[str]:
    # 标题卡和正文可使用不同帧率。显式保留展示时间，避免按片头帧率取整。
    args = ["-fps_mode", "vfr"]
    if options.video_encoder == "cpu":
        # 旧版 MP4 封装器在混合帧率和 B 帧重排时可能低估视频轨的尾帧时间。
        args += ["-enc_time_base:v", "1:90000", "-bf:v", "0"]
    return args


def _single_clip_input(
    concat_list: Path,
    options: ClipOptions,
    srt_path: Path | None,
    cut_offset: float,
    duration: float,
    danmaku_path: Path | None,
    cancel_check: Callable[[], bool] | None,
    cards: _TitleCards | None,
    budget: ResourceBudget,
) -> tuple[list[str], bool]:
    cmd, sound, graph, size = _clip_input(concat_list, options, None, cancel_check, budget=budget)
    af, vf = _clip_filters(
        options,
        srt_path,
        cut_offset,
        duration,
        danmaku_path,
        normalized=bool(graph),
        hook_filter=_portrait_text(options, concat_list.parent),
    )
    if cards:
        video, audio = ("[jv]", "[ja]") if graph else ("[0:v:0]", "[0:a:0]")
        body = [graph] if graph else []
        body.append(f"{video}{vf}[v0]")
        if sound:
            body.append(f"{audio}{af}[a0]")
        filters = cards.wrap(";".join(body), size, sound, duration, 1)
        cmd += [
            "-filter_complex",
            filters,
            "-map",
            "[cv0]",
            "-map",
            "[ca0]",
            *_title_timing_args(options),
            "-t",
            f"{cards.total(duration):.6f}",
        ]
        return cmd, True
    cmd += ["-t", f"{duration:.3f}"]
    if graph:
        filters = f"{graph};[jv]{vf}[v]" + (f";[ja]{af}[a]" if sound else "")
        cmd += ["-filter_complex", filters, "-map", "[v]"]
        if sound:
            cmd += ["-map", "[a]"]
    else:
        if sound:
            cmd += ["-af", af]
        cmd += ["-vf", vf]
    return cmd, sound


def _build_single_pass_variants_filtergraph(
    specs: list[_VariantSpec],
    options: ClipOptions,
    cut_offset: float,
    duration: float,
    srt_path: Path | None,
    danmaku_path: Path | None,
    *,
    has_audio: bool,
    input_graph: str = "",
    hook_filter: str = "",
) -> str:
    """构建单遍解码、单遍响度标准化与前处理的多变体 `split`/`asplit` 滤镜图。"""
    n = len(specs)
    bounds = f"start={cut_offset:.6f}:duration={duration:.6f}"
    chains = [input_graph] if input_graph else []
    video, audio = ("[jv]", "[ja]") if input_graph else ("[0:v]", "[0:a]")

    if has_audio:
        audio_chain = f"{audio}asetpts=PTS-STARTPTS,atrim={bounds},{_build_audio_filter(options)}"
        if n > 1:
            audio_chain += f",asplit={n}" + "".join(f"[a{i}]" for i in range(n))
        else:
            audio_chain += "[a0]"
        chains.append(audio_chain)

    v_common: list[str] = [f"{video}setpts=PTS-STARTPTS,trim={bounds},setpts=PTS-STARTPTS"]
    if options.vertical and not input_graph:
        v_common.append(portrait_filter(options))
    if options.danmaku and danmaku_path is not None:
        escaped_ass = _escape_filter_value(danmaku_path.resolve().as_posix())
        v_common.append(f"ass=filename={escaped_ass}")
    if hook_filter:
        v_common.append(hook_filter)

    with_sub = [i for i, spec in enumerate(specs) if spec.subtitle and spec.srt_path is not None]
    without_sub = [i for i, spec in enumerate(specs) if not (spec.subtitle and spec.srt_path is not None)]

    if with_sub and without_sub:
        assert srt_path is not None
        escaped_srt = _escape_filter_value(srt_path.resolve().as_posix())
        chains.append(",".join(v_common) + ",split=2[vpre_sub][vpre_nosub]")

        sub_tail = f"[vpre_sub]subtitles=filename={escaped_srt}:charenc=UTF-8,pad=ceil(iw/2)*2:ceil(ih/2)*2"
        if len(with_sub) > 1:
            sub_tail += f",split={len(with_sub)}"
        sub_tail += "".join(f"[v{i}]" for i in with_sub)
        chains.append(sub_tail)

        nosub_tail = "[vpre_nosub]pad=ceil(iw/2)*2:ceil(ih/2)*2"
        if len(without_sub) > 1:
            nosub_tail += f",split={len(without_sub)}"
        nosub_tail += "".join(f"[v{i}]" for i in without_sub)
        chains.append(nosub_tail)
    elif with_sub:
        assert srt_path is not None
        escaped_srt = _escape_filter_value(srt_path.resolve().as_posix())
        v_common.append(f"subtitles=filename={escaped_srt}:charenc=UTF-8")
        v_common.append("pad=ceil(iw/2)*2:ceil(ih/2)*2")
        full = ",".join(v_common)
        if len(with_sub) > 1:
            full += f",split={len(with_sub)}"
        full += "".join(f"[v{i}]" for i in with_sub)
        chains.append(full)
    else:
        v_common.append("pad=ceil(iw/2)*2:ceil(ih/2)*2")
        full = ",".join(v_common)
        if len(without_sub) > 1:
            full += f",split={len(without_sub)}"
        full += "".join(f"[v{i}]" for i in without_sub)
        chains.append(full)

    return ";".join(chains)


def _encoder_sessions_exhausted(stderr: str) -> bool:
    """只识别编码会话分配失败，普通内存不足和编码器不可用不触发串行重试。"""
    message = stderr.casefold()
    return any(
        marker in message
        for marker in (
            "openencodesessionex failed: out of memory",
            "maximum number of concurrent encoding sessions reached",
            "too many concurrent encode sessions",
            "encoder session limit reached",
            "no free encoding sessions",
        )
    )


def _render_variants_single_pass(
    specs: list[_VariantSpec],
    clip: FinalClip,
    options: ClipOptions,
    concat_list: Path,
    cut_offset: float,
    duration: float,
    srt_path: Path | None,
    *,
    danmaku_path: Path | None,
    cancel_check: Callable[[], bool] | None,
    cards: _TitleCards | None = None,
) -> list[ClipVariant]:
    """在单次 FFmpeg 解码与前处理流水线中同时编码全部派生变体。"""
    main_file = resolve_storage_path(clip.file_path)
    budget = current_budget()
    cmd, has_audio, graph, size = _clip_input(concat_list, options, main_file, cancel_check, budget=budget)
    filtergraph = _build_single_pass_variants_filtergraph(
        specs,
        options,
        cut_offset,
        duration,
        srt_path,
        danmaku_path,
        has_audio=has_audio,
        input_graph=graph,
        hook_filter=_portrait_text(options, concat_list.parent),
    )
    if cards:
        filtergraph = cards.wrap(filtergraph, size, has_audio, duration, len(specs))
    expected = cards.total(duration) if cards else duration
    cmd += ["-filter_complex", filtergraph]
    for idx, spec in enumerate(specs):
        var_opts = replace(
            options,
            crf=spec.crf,
            preset=spec.preset,
            subtitle=spec.subtitle,
            hardware_quality=options.hardware_quality if spec.hardware_quality is None else spec.hardware_quality,
        )
        prefix = "c" if cards else ""
        cmd += ["-map", f"[{prefix}v{idx}]"]
        if cards:
            cmd += _title_timing_args(var_opts)
        if has_audio or cards:
            cmd += ["-map", f"[{prefix}a{idx}]", "-c:a", "aac", "-b:a", spec.audio_bitrate]
        else:
            cmd += ["-an"]
        cmd += [
            "-t",
            f"{expected:.3f}",
            *var_opts.video_encoding_args(),
            *ffmpeg_thread_args(budget, streams=len(specs)),
            "-movflags",
            "+faststart",
            "-y",
            str(spec.out_path),
        ]

    logger.info(
        "单遍分流渲染 {} 个派生变体 candidate={} -> {}",
        len(specs),
        clip.candidate_id,
        [spec.out_path.name for spec in specs],
    )
    try:
        result = _run_governed_ffmpeg(
            cmd, options=options, encoders=len(specs), capture_output=True, timeout=1800, cancel_check=cancel_check
        )
    except ProcessCancelledError:
        for spec in specs:
            spec.out_path.unlink(missing_ok=True)
        raise

    if result.returncode != 0:
        for spec in specs:
            spec.out_path.unlink(missing_ok=True)
        stderr = result.stderr.decode("utf-8", errors="replace")
        error_type = classify_ffmpeg_error(result.returncode, stderr)
        if (
            options.video_encoder != "cpu"
            and len(specs) > 1
            and error_type in {FfmpegErrorType.UNKNOWN, FfmpegErrorType.INVALID_ARGUMENT}
            and _encoder_sessions_exhausted(stderr)
        ):
            raise EncoderCapacityExceeded(
                f"{options.video_encoder} 无法同时分配 {len(specs)} 个编码会话，退出码 {result.returncode}"
            )
        raise FfmpegRenderError(f"单遍派生变体渲染失败 [{error_type.name}]: {stderr}", result.returncode, error_type)

    with get_session() as db:
        event_id = _resolve_event_id(db, clip.candidate_id)

    rendered: list[ClipVariant] = []
    for spec in specs:
        real_dur, width, height = _checked_render(spec.out_path, expected)
        rendered.append(
            ClipVariant(
                event_id=event_id,
                variant_type=spec.variant_type,
                file_path=to_storage_relative(spec.out_path),
                duration_s=real_dur,
                resolution=f"{width}x{height}",
                has_subtitles=spec.subtitle and spec.srt_path is not None,
                render_status=RenderStatus.DONE,
            )
        )
    return rendered


def _render_variants(
    clip: FinalClip,
    options: ClipOptions,
    concat_list: Path,
    cut_offset: float,
    duration: float,
    srt_path: Path | None,
    *,
    variants: list[ClipVariant],
    cards: _TitleCards | None = None,
    progress_callback: Callable[[int, str], None] | None = None,
    danmaku_path: Path | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> None:
    """渲染多版本出片(V0.1.8 P1.1 / T2.2 单遍分流与主机避让)。

    在 balanced/turbo 档位且编码器并发配额允许时，通过单进程 FFmpeg `split`/`asplit`
    一次解码与一次响度标准化同时产出全部派生变体；在 eco 前台避让档位或单路硬件编码限流下，
    自动退化为温和串行渲染以避让游戏/OBS 推流。
    """
    variants_dir = resolve_storage_path(clip.file_path).parent
    stem = Path(clip.file_path).stem

    specs: list[_VariantSpec] = [
        _VariantSpec(
            out_path=variants_dir / f"{stem}_archive.mp4",
            crf=14,
            hardware_quality=14,
            preset="medium",
            audio_bitrate="256k",
            subtitle=options.subtitle,
            srt_path=srt_path,
            variant_type=ClipVariantType.ARCHIVE,
        ),
        _VariantSpec(
            out_path=variants_dir / f"{stem}_compressed.mp4",
            crf=26,
            hardware_quality=26,
            preset="veryfast",
            audio_bitrate="128k",
            subtitle=options.subtitle,
            srt_path=srt_path,
            variant_type=ClipVariantType.COMPRESSED,
        ),
    ]
    if srt_path is not None:
        counterpart_subtitle = not options.subtitle
        specs.append(
            _VariantSpec(
                out_path=variants_dir / (f"{stem}_subtitled.mp4" if counterpart_subtitle else f"{stem}_clean.mp4"),
                crf=options.crf,
                hardware_quality=None,
                preset=options.preset,
                audio_bitrate="160k",
                subtitle=counterpart_subtitle,
                srt_path=srt_path if counterpart_subtitle else None,
                variant_type=ClipVariantType.SUBTITLED if counterpart_subtitle else ClipVariantType.NO_SUBTITLES,
            )
        )

    budget = current_budget()
    can_single_pass = budget.prefer_single_pass_variants and (
        options.video_encoder == "cpu" or budget.hw_encode_concurrency >= len(specs)
    )
    if can_single_pass:
        _report_progress(progress_callback, 70, "正在单遍分流生成派生版本")
        _raise_if_cancelled(cancel_check)
        try:
            rendered = _render_variants_single_pass(
                specs,
                clip,
                options,
                concat_list,
                cut_offset,
                duration,
                srt_path,
                danmaku_path=danmaku_path,
                cancel_check=cancel_check,
                cards=cards,
            )
        except EncoderCapacityExceeded as exc:
            logger.info("硬件编码并发容量不足，改用同一编码器逐个渲染变体，{}", exc)
        else:
            variants.extend(rendered)
            _report_progress(
                progress_callback,
                90,
                "派生版本已完成（本窗口无字幕）" if srt_path is None else "派生版本已完成",
            )
            return

    progress_steps = (
        (70, "正在生成高码率版本"),
        (77, "正在生成压制版本"),
        (84, "正在生成字幕互补版本"),
    )
    for idx, spec in enumerate(specs):
        pct, msg = progress_steps[min(idx, len(progress_steps) - 1)]
        _report_progress(progress_callback, pct, msg)
        _raise_if_cancelled(cancel_check)
        variants.append(
            _render_single_variant(
                concat_list,
                spec.out_path,
                cut_offset,
                duration,
                crf=spec.crf,
                hardware_quality=spec.hardware_quality,
                options=options,
                preset=spec.preset,
                audio_bitrate=spec.audio_bitrate,
                subtitle=spec.subtitle,
                srt_path=spec.srt_path,
                variant_type=spec.variant_type,
                clip=clip,
                cards=cards,
                danmaku_path=danmaku_path,
                cancel_check=cancel_check,
            )
        )
    _report_progress(
        progress_callback,
        90,
        "派生版本已完成（本窗口无字幕）" if srt_path is None else "派生版本已完成",
    )


def _render_single_variant(
    concat_list: Path,
    out_path: Path,
    cut_offset: float,
    duration: float,
    *,
    crf: int,
    preset: str,
    audio_bitrate: str,
    subtitle: bool,
    srt_path: Path | None,
    variant_type: str,
    clip: FinalClip,
    cards: _TitleCards | None = None,
    options: ClipOptions | None = None,
    hardware_quality: int | None = None,
    danmaku_path: Path | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> ClipVariant:
    """执行单个变体的 FFmpeg 渲染并返回未发布元数据。

    :param concat_list: concat 清单文件。
    :param out_path: 输出文件路径。
    :param cut_offset: 裁剪偏移(秒)。
    :param duration: 时长(秒)。
    :param crf: x264 CRF 值。
    :param preset: x264 preset。
    :param audio_bitrate: 音频码率。
    :param subtitle: 是否烧录字幕。
    :param srt_path: SRT 字幕路径(可空)。
    :param danmaku_path: 独立于 ASR 字幕的 ASS 弹幕路径(可空)。
    :param variant_type: 变体类型。
    :param clip: 关联的 FinalClip。
    :param options: 主片的完整渲染配置快照，派生版本沿用设备和后处理开关。
    :param hardware_quality: 归档或压制版本专用的硬件质量值。
    :param cancel_check: 可选的取消检查。
    """
    # 沿用主片快照，仅覆盖当前变体的质量和字幕参数。
    base_options = options or ClipOptions.from_settings()
    var_opts = replace(
        base_options,
        crf=crf,
        preset=preset,
        subtitle=subtitle,
        hardware_quality=base_options.hardware_quality if hardware_quality is None else hardware_quality,
    )

    budget = current_budget()
    cmd, has_audio = _single_clip_input(
        concat_list, var_opts, srt_path, cut_offset, duration, danmaku_path, cancel_check, cards, budget
    )
    cmd += [
        *var_opts.video_encoding_args(),
        *ffmpeg_thread_args(budget),
        *(["-c:a", "aac", "-b:a", audio_bitrate] if has_audio else ["-an"]),
        "-movflags",
        "+faststart",
        "-y",
        str(out_path),
    ]

    logger.info(
        "渲染变体 {} {} -> {} (encoder={} quality={} preset={})",
        variant_type,
        clip.candidate_id,
        out_path.name,
        var_opts.video_encoder,
        var_opts.crf if var_opts.video_encoder == "cpu" else var_opts.hardware_quality,
        var_opts.preset if var_opts.video_encoder == "cpu" else var_opts.hardware_preset,
    )
    try:
        result = _run_governed_ffmpeg(
            cmd, options=var_opts, capture_output=True, timeout=1800, cancel_check=cancel_check
        )
    except ProcessCancelledError:
        out_path.unlink(missing_ok=True)
        raise

    with get_session() as db:
        event_id = _resolve_event_id(db, clip.candidate_id)
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace")
        error_type = classify_ffmpeg_error(result.returncode, stderr)
        raise FfmpegRenderError(
            f"变体 {variant_type} 渲染失败 [{error_type.name}]: {stderr}", result.returncode, error_type
        )
    real_dur, width, height = _checked_render(out_path, cards.total(duration) if cards else duration)
    return ClipVariant(
        event_id=event_id,
        variant_type=variant_type,
        file_path=to_storage_relative(out_path),
        duration_s=real_dur,
        resolution=f"{width}x{height}",
        has_subtitles=subtitle and srt_path is not None,
        render_status=RenderStatus.DONE,
    )


def _report_progress(
    callback: Callable[[int, str], None] | None,
    progress: int,
    message: str,
) -> None:
    """向可选回调报告剪辑进度。"""
    if callback is not None:
        callback(progress, message)


def _raise_if_cancelled(cancel_check: Callable[[], bool] | None) -> None:
    """在剪辑阶段边界响应取消。"""
    if cancel_check is not None and cancel_check():
        raise ProcessCancelledError("用户取消了剪辑渲染")


def _file_sha1(path: Path) -> str:
    """计算文件 SHA1,用于成品查重。

    :param path: 文件路径。
    :returns: 十六进制 SHA1 摘要。
    """
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()
