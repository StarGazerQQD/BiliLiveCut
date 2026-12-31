from __future__ import annotations

import hashlib
import json
import math
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Literal

from pydantic import JsonValue
from sqlmodel import Session, select

from app.analysis._singing import SingingEvidence, Song, mention
from app.analysis.audio import analyze_audio
from app.clipping.core import _checked_render, probe_concat_media, probe_concat_streams
from app.core.config import settings
from app.core.paths import session_clips_dir
from app.core.process_control import run_cancellable
from app.core.resource_governor import current_budget, ffmpeg_filter_args, ffmpeg_thread_args
from app.db.entities import (
    AppSetting,
    Danmaku,
    DanmakuType,
    RawSegment,
    RecordingSession,
    SessionStatus,
    Transcript,
    WebJobRecord,
)
from app.db.session import get_session
from app.jobs._songs import SONG_ARCHIVE, ArchivedSongExport, SongExport, SongTrack
from app.jobs.context import JobContext
from app.jobs.contracts import decode_job
from app.pipeline.collection import _collection_inputs
from app.pipeline.render_checkpoint import file_stamp
from app.recording.imports import _INPUT_FORMATS, _probe_video
from app.recording.registered_media import registered_media
from app.recording.source_location import SegmentCoverage, SessionMedia, SourceSection, message_clocks, session_maps

_CLOCK_GAP_S = 0.001


def _comments(db: Session, media: SessionMedia) -> list[tuple[float, str]]:
    query = select(Danmaku).where(
        Danmaku.session_id == media.session_id,
        Danmaku.msg_type == DanmakuType.DANMAKU,
        Danmaku.content.contains("《") | Danmaku.content.contains("歌名") | Danmaku.content.contains("正在唱"),
    )
    result = []
    for group in db.exec(query.order_by(Danmaku.id)).partitions(400):
        clocks = message_clocks(db, (r.id for r in group if r.id is not None))
        for row in group:
            if row.id is None or not (title := mention(row.content or "")):
                continue
            location = media.comment(row, clocks.get(row.id))
            if location.status == "located" and location.session_start_s is not None:
                result.append((location.session_start_s, title))
    return result


def _sources(db: Session, sid: int) -> SessionMedia:
    session = db.get(RecordingSession, sid)
    if session is None or session.status not in (SessionStatus.STOPPED, SessionStatus.PAUSED, SessionStatus.ERROR):
        raise ValueError("请等待录制结束后再导出歌回")
    media = session_maps(db, [sid])[sid]
    if media.unknown or not media.intervals:
        raise ValueError("场次缺少可核对的原片边界")
    return media


def _text_identity(row: Transcript | None) -> bytes | None:
    if row is None:
        return None
    values = (row.id, row.final_text, row.words_json, row.auxiliary_json)
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).digest()


@dataclass(slots=True)
class _Inputs:
    paths: dict[int, Path] = field(default_factory=dict)
    stamps: dict[int, tuple[int, int, int, int, int]] = field(default_factory=dict)
    texts: dict[int, bytes | None] = field(default_factory=dict)
    durations: dict[int, float] = field(default_factory=dict)

    def verify(self, db: Session, media: SessionMedia, comments: list[tuple[float, str]]) -> None:
        """校验读取快照，缺失的转写补齐后也应重新识别。"""
        current = _sources(db, media.session_id)
        if (
            current.intervals != media.intervals
            or current.origin != media.origin
            or current.reconnect_ids != media.reconnect_ids
            or comments != _comments(db, current)
        ):
            raise ValueError("原片登记或歌名弹幕已变化，请重新导出")
        rows = db.exec(
            select(Transcript)
            .join(RawSegment, RawSegment.id == Transcript.segment_id)
            .where(RawSegment.session_id == media.session_id)
        )
        texts = {row.segment_id: _text_identity(row) for row in rows}
        for key, identity in self.texts.items():
            if texts.get(key) != identity:
                raise ValueError("导出期间转写已变化，请重新导出")
        for key, path in self.paths.items():
            if registered_media(db, current.by_id[key]) != path or file_stamp(str(path)) != self.stamps[key]:
                raise ValueError("导出期间原片发生变化")


def _detect(
    media: SessionMedia, comments: list[tuple[float, str]], context: JobContext, inputs: _Inputs
) -> tuple[list[tuple[Song, SegmentCoverage]], int]:
    groups: list[tuple[SingingEvidence, list[RawSegment]]] = []
    missing = 0
    previous = None
    for i, (lo, hi, seg) in enumerate(media.intervals):
        context.report(3 + i * 38 // len(media.intervals), f"分析歌回分段 {i + 1}/{len(media.intervals)}")
        assert seg.id is not None
        left, right = round(lo - media.origin, 6), round(hi - media.origin, 6)
        with get_session() as db:
            row = db.exec(select(Transcript).where(Transcript.segment_id == seg.id)).first()
            inputs.texts[seg.id] = _text_identity(row)
            if row is None:
                missing += 1
                previous = None
                continue
            path = registered_media(db, seg)
        section = SourceSection(seg, 0, round(hi - lo, 6))
        if previous is None or not previous.can_join(section, max_gap_s=_CLOCK_GAP_S) or seg.id in media.reconnect_ids:
            groups.append((SingingEvidence(left, right), []))
        previous = section
        group, segments = groups[-1]
        segments.append(seg)
        group.last = right
        inputs.paths[seg.id] = path
        inputs.stamps[seg.id] = file_stamp(str(path))
        _probe_video(path, context)
        audio = analyze_audio(str(path), timeline_s=section.end_s)
        inputs.durations[seg.id] = audio.duration_s
        group.add(row, left, right - left, audio)
    songs: list[tuple[Song, SegmentCoverage]] = []
    for group, segments in groups:
        # 保留全场时钟，但仅在产生歌声证据的连续原片内定位留白。
        coverage = SegmentCoverage(media.session_id, segments, datetime.fromtimestamp(media.origin, UTC))
        coverage.reconnect_ids = media.reconnect_ids.intersection(coverage.by_id)
        songs.extend((song, coverage) for song in group.detect(comments))
    if not songs:
        raise ValueError("未找到持续音乐和有效音频证据，请检查完整转写及 SenseVoice 标签")
    return songs, missing


def _render(args: list[str], context: JobContext) -> None:
    run_cancellable(
        [settings.ffmpeg_path, "-v", "error", "-nostdin", "-n", *args],
        check=True,
        timeout=7200,
        capture_output=True,
        cancel_check=context.cancelled,
    )


def _song_sections(media: SegmentCoverage, song: Song) -> list[SourceSection]:
    start = datetime.fromtimestamp(media.origin + song.start, UTC)
    end = datetime.fromtimestamp(media.origin + song.end, UTC)
    location = media.locate("singing", start, end, time_basis="session", allow_media=False)
    # 仅允许两段已定位原片之间的毫秒级舍入差，首尾和来源歧义仍须拒绝。
    for i, span in enumerate(location.spans):
        if span.status == "located" and not (i and span.reconnect):
            continue
        if (
            span.status == "gap"
            and 0 < i < len(location.spans) - 1
            and span.session_start_s is not None
            and span.session_end_s is not None
            and round(span.session_end_s - span.session_start_s, 6) <= _CLOCK_GAP_S
        ):
            continue
        raise ValueError("单曲跨越未登记、重连或重叠的原片")
    return media.sections(location)


def _song_inputs(sections: list[SourceSection], sources: _Inputs, cancel: Callable[[], bool]) -> list[str]:
    if not sections or not all(a.can_join(b, max_gap_s=_CLOCK_GAP_S) for a, b in pairwise(sections)):
        raise ValueError("单曲原片无法连续拼接")
    budget = current_budget()
    args = ffmpeg_filter_args(budget)
    graph = []
    width = height = 0
    tail_gap = 0.0
    for i, section in enumerate(sections):
        assert section.segment.id is not None
        path = str(sources.paths[section.segment.id])
        transition = section.end_s if i + 1 < len(sections) else None
        seconds, w, h, sound, offset = probe_concat_streams(path, cancel, transition_s=transition, container_clock=True)
        if not sound or min(seconds, sources.durations[section.segment.id]) + 0.1 < section.end_s:
            raise ValueError("单曲原片音轨或时长不完整")
        if i > 0 and transition is None and offset is not None and section.end_s <= offset:
            tail_gap = section.end_s - section.start_s
        if i == 0:
            width, height = w, h
        args.extend(
            [
                *ffmpeg_thread_args(budget, streams=len(sections)),
                "-protocol_whitelist",
                "file,pipe",
                "-format_whitelist",
                _INPUT_FORMATS,
                "-i",
                path,
            ]
        )
        bounds = f"start={section.start_s:.6f}:end={section.end_s:.6f}"
        if not tail_gap:
            graph.append(
                f"[{i}:v:0]trim={bounds},setpts=PTS-{section.start_s:.6f}/TB,"
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
                f"setsar=1[v{i}]"
            )
        samples = round((section.end_s - section.start_s) * 48000)
        graph.append(
            f"[{i}:a:0]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,"
            f"atrim={bounds},asetpts=PTS-STARTPTS,apad=whole_len={samples},atrim=end_sample={samples}[a{i}]"
        )
    count = len(sections) - 1 if tail_gap else len(sections)
    pairs = [f"[v{i}][a{i}]" for i in range(count)]
    if tail_gap:
        # 混合帧率拼接后没有固定帧率供 tpad 换算。只将已证实的空窗和音轨接到前一段。
        last = sections[count - 1]
        duration = last.end_s - last.start_s + tail_gap
        graph.append(
            f"[v{count - 1}]tpad=stop_mode=clone:stop_duration={tail_gap:.6f},trim=duration={duration:.6f}[vt]"
        )
        graph.append(f"[a{count - 1}][a{count}]concat=n=2:v=0:a=1[at]")
        pairs[-1] = "[vt][at]"
    graph.append(f"{''.join(pairs)}concat=n={count}:v=1:a=1[vc][ac];[ac]asplit=2[mp4][flac]")
    # 首段可能没有视频帧。只移动拼接后的首帧，其余画面保持原时钟。
    graph.append("[vc]setpts='if(eq(N,0),0,PTS)'[v]")
    return [
        *args,
        "-filter_complex",
        ";".join(graph),
        "-map",
        "[v]",
        "-map",
        "[mp4]",
        "-fps_mode",
        "vfr",
        *ffmpeg_thread_args(budget),
    ]


def _video_output(path: Path) -> list[str]:
    return [
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "256k",
        "-movflags",
        "+faststart",
        str(path),
    ]


def _check_audio(path: Path, expected: float, context: JobContext) -> None:
    probe = run_cancellable(
        [
            settings.ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name,duration,sample_rate,channels,sample_fmt",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
        cancel_check=context.cancelled,
    )
    streams = json.loads(probe.stdout).get("streams", [])
    codec = "flac" if path.suffix == ".flac" else "aac"
    if not streams or streams[0].get("codec_name") != codec:
        raise ValueError("导出音轨编码校验失败")
    if streams[0].get("sample_rate") != "48000" or streams[0].get("channels") != 2:
        raise ValueError("导出音轨采样率或声道数不符")
    if codec == "flac" and streams[0].get("sample_fmt") != "s16":
        raise ValueError("导出 FLAC 采样位深不符")
    actual = float(streams[0].get("duration") or 0)
    if not math.isfinite(actual) or abs(actual - expected) > 0.2:
        raise ValueError("导出音轨时长与曲目不一致")


def _export(
    songs: list[tuple[Song, SegmentCoverage]], inputs: _Inputs, folder: Path, context: JobContext
) -> list[SongTrack]:
    videos = []
    for i, (song, media) in enumerate(songs, 1):
        context.report(42 + (i - 1) * 42 // len(songs), f"导出单曲 {i}/{len(songs)}")
        sections = _song_sections(media, song)
        video = folder / f"{i}.mp4"
        flac = folder / f"{i}.flac"
        args = _song_inputs(sections, inputs, context.cancelled)
        _render(
            [
                *args,
                *_video_output(video),
                "-map",
                "[flac]",
                "-c:a",
                "flac",
                "-sample_fmt",
                "s16",
                *ffmpeg_thread_args(),
                str(flac),
            ],
            context,
        )
        expected = song.end - song.start
        _checked_render(video, expected)
        _check_audio(video, expected, context)
        _check_audio(flac, expected, context)
        videos.append(str(video))
    context.report(85, "生成歌回总集和空降歌单")
    command, starts = _collection_inputs(videos, [], folder, context.cancelled)
    collection = folder / "collection.mp4"
    _render([*command, *_video_output(collection)], context)
    expected = starts[-1] + probe_concat_media(videos[-1], context.cancelled)[0]
    _checked_render(collection, expected)
    _check_audio(collection, expected, context)
    return [
        SongTrack(title=s.title, source=s.source, evidence=s.evidence, start_s=s.start, end_s=s.end, collection_s=t)
        for (s, _), t in zip(songs, starts, strict=True)
    ]


def _playlist_time(offset: float) -> str:
    minutes, seconds = divmod(round(offset), 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours:02}:" if hours else "") + f"{minutes:02}:{seconds:02}"


def run_singing_export(context: JobContext, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """独立目录内计算并验证，在作业代次仍有效时发布整套文件。"""
    sid = payload["session_id"]
    if type(sid) is not int or sid <= 0:
        raise ValueError("歌回场次编号无效")
    with get_session() as db:
        media = _sources(db, sid)
        comments = _comments(db, media)
    inputs = _Inputs()
    songs, missing = _detect(media, comments, context, inputs)
    root = session_clips_dir(sid)
    export_id = context.token.export_id
    target = _directory(sid, export_id)
    with tempfile.TemporaryDirectory(prefix=f".singing-{export_id}-", dir=root) as work:
        stage = Path(work) / "tracks"
        stage.mkdir()
        tracks = _export(songs, inputs, stage, context)
        playlist = "\n".join(f"{_playlist_time(t.collection_s)} 《{t.title}》" for t in tracks)
        (stage / "playlist.txt").write_text(playlist + "\n", encoding="utf-8", newline="\n")
        result = SongExport(
            session_id=sid, export_id=export_id, tracks=tracks, playlist=playlist, missing_transcripts=missing
        ).model_dump(mode="json")
        context.report(98, "复核原片和作业状态")
        moved = False
        complete = False
        try:
            with context.result_transaction() as db:
                inputs.verify(db, media, comments)
                context.check_cancelled()
                if target.exists():
                    raise FileExistsError("本次导出目录已存在")
                stage.rename(target)
                moved = True
                context.complete(db, result)
            complete = True
        finally:
            if moved and not complete:
                target.rename(stage)
    return result


def _directory(sid: int, export_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}-[1-9][0-9]*", export_id):
        raise ValueError("无效歌回导出编号")
    folder = session_clips_dir(sid) / f"singing-{export_id}"
    if folder.resolve() != folder:
        raise ValueError("歌回目录不能重定向")
    return folder


def _lookup_export(sid: int, job_id: str | None) -> tuple[SongExport, Path | None] | None:
    query = select(WebJobRecord).where(
        WebJobRecord.job_type == "singing_stream",
        WebJobRecord.status == "succeeded",
        WebJobRecord.dedup_key == f"singing:{sid}",
    )
    if job_id:
        query = query.where(WebJobRecord.job_id == job_id)
    with get_session() as db:
        record = db.exec(query.order_by(WebJobRecord.updated_at.desc(), WebJobRecord.job_id.desc()).limit(1)).first()
        if record:
            return SongExport.from_job(
                decode_job(record.payload_json), record.job_id, record.attempt, record.dedup_key
            ), None
        prefix = f"{SONG_ARCHIVE}{sid}:"
        if job_id:
            key = prefix + job_id
        else:
            latest = db.get(AppSetting, f"library_rebuild:latest_singing:{sid}")
            if not latest:
                return None
            key = latest.value
        item = db.get(AppSetting, key) if key.startswith(prefix) else None
        if not item:
            return None
        archive = ArchivedSongExport.model_validate_json(item.value)
        if archive.key != key or not archive.clips.is_absolute():
            raise ValueError("歌回归档索引无效")
        folder = archive.clips / f"session_{archive.physical_session}" / f"singing-{archive.export.export_id}"
        return archive.export, folder


def latest_export(sid: int, job_id: str | None = None) -> SongExport | None:
    """优先读取本库成功歌单，旧导出通过重建索引访问。"""
    found = _lookup_export(sid, job_id)
    return found[0] if found else None


def song_file(sid: int, export_id: str, kind: Literal["mp4", "flac", "playlist"], index: int) -> Path:
    """只允许读取当前作业清单中的固定文件。"""
    found = _lookup_export(sid, export_id.split("-")[0])
    if not found:
        raise FileNotFoundError
    export, archive = found
    if export.export_id != export_id or not 0 <= index <= len(export.tracks):
        raise FileNotFoundError
    folder = archive or _directory(sid, export_id)
    if index == 0 and kind == "mp4":
        file = folder / "collection.mp4"
    elif index == 0 and kind == "playlist":
        file = folder / "playlist.txt"
    elif index > 0 and kind in ("mp4", "flac"):
        file = folder / f"{index}.{kind}"
    else:
        raise FileNotFoundError
    if file.resolve() != file or not file.is_file():
        raise FileNotFoundError
    return file
