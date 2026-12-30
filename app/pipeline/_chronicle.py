from __future__ import annotations

import hashlib
import json
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from pydantic import JsonValue
from sqlmodel import Session, select

from app.analysis.editorial_samples import split_for
from app.clipping._editor_formats import MediaInfo, inspect_media
from app.clipping.core import _checked_render, _escape_filter_value, _font_option, _resolve_font, probe_concat_media
from app.clipping.drafts import publication, register_variant, version_fingerprint
from app.clipping.narrative import (
    FPS,
    CutRange,
    NarrativeError,
    NarrativeView,
    TimelinePiece,
    compile_timeline,
    read_draft,
)
from app.clipping.narrative_project import validate_sources
from app.clipping.subtitles import default_template, styled_subtitles
from app.core.config import settings
from app.core.paths import session_clips_dir, to_storage_relative
from app.core.process_control import run_cancellable
from app.core.resource_governor import current_budget, ffmpeg_filter_args, ffmpeg_thread_args
from app.db.batches import key_batches
from app.db.entities import (
    CandidateStatus,
    ClipStatus,
    ClipVariant,
    ClipVariantType,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    LiveRoom,
    RecordingSession,
    RenderStatus,
    ReviewStatus,
    SubtitleTemplate,
)
from app.db.session import get_session
from app.jobs.context import JobContext
from app.jobs.contracts import validate_payload
from app.pipeline.collection import CHAPTER_CARD_SECONDS
from app.pipeline.render_checkpoint import file_stamp
from app.recording.imports import _INPUT_FORMATS


def _load(
    db: Session, sid: int, candidate: int | None, revision: int
) -> tuple[NarrativeView, dict[int, Path], str, SubtitleTemplate]:
    draft = read_draft(db, sid, candidate)
    if draft.revision != revision or revision <= 0:
        raise NarrativeError("请重新打开并核对已保存的草稿修订")
    view, paths = compile_timeline(db, sid, candidate, draft, include_markers=False)
    validate_sources(view, paths)
    sources = {sid, *(r.session_id for r in draft.ranges)}
    if len(sources) == 1 and split_for(db, sid) == "holdout":
        raise NarrativeError("留出评测场次不能用于渲染编年史")
    authorized = {
        source
        for batch in key_batches(sources)
        for source in db.exec(
            select(RecordingSession.id)
            .join(LiveRoom, LiveRoom.id == RecordingSession.room_id)
            .where(RecordingSession.id.in_(batch), LiveRoom.authorized.is_(True))
        )
    }
    if authorized != sources:
        raise NarrativeError("编年史来源中仍有未确认录制授权的场次")
    digest = hashlib.sha256()
    digest.update(draft.model_dump_json().encode())
    template = default_template(db)
    style = template.model_copy() if template else SubtitleTemplate(name="Default")
    if any(cue.kind == "subtitle" for cue in view.cues):
        ignored = {
            "id",
            "name",
            "description",
            "created_at",
            "updated_at",
            "is_default",
            "raw_style_line",
            "raw_format_line",
        }
        digest.update(style.model_dump_json(exclude=ignored).encode())
    for piece in view.pieces:
        digest.update(piece.model_dump_json(exclude={"media_url"}).encode())
    for cue in view.cues:
        if cue.kind == "subtitle":
            digest.update(cue.model_dump_json().encode())
    for key, path in sorted(paths.items()):
        digest.update(json.dumps([key, str(path), file_stamp(str(path))]).encode())
    return view, paths, digest.hexdigest(), style


def chronicle_identity(sid: int, candidate: int | None, revision: int) -> str:
    """将排队请求绑定到实际素材、字幕和已保存的来源顺序。"""
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        return _load(db, sid, candidate, revision)[2]


def _date(item: CutRange) -> datetime:
    if item.origin_us is None:
        raise NarrativeError("原始场次时钟未知，请重新保存草稿")
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=item.origin_us + item.start_us)


def _run(ctx: JobContext, args: list[str]) -> None:
    run_cancellable(
        [settings.ffmpeg_path, "-nostdin", "-n", "-v", "error", *args],
        timeout=7200,
        check=True,
        capture_output=True,
        cancel_check=ctx.cancelled,
    )


def _piece(
    ctx: JobContext,
    view: NarrativeView,
    p: TimelinePiece,
    source: MediaInfo,
    output: Path,
    width: int,
    height: int,
    card: int,
    style: SubtitleTemplate,
) -> None:
    item = view.draft.ranges[p.item]
    day = _date(item).astimezone().date().isoformat()
    frames = p.sequence_out - p.sequence_in
    duration = frames / FPS
    # 无索引的 TS 从源头按展示时钟解码。烧录字幕前再把选区归零。
    offset = p.source_in if source.transport_stream else 0
    font = _font_option("Noto Sans SC")
    vf = [
        f"setpts=PTS-STARTPTS,fps={FPS},trim=start_frame={offset}:end_frame={offset + frames},setpts=PTS-STARTPTS",
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1",
        f"drawtext={font}:text={day}:fontsize={max(10, height // 28)}:"
        "fontcolor=white:x=w-tw-8:y=8:box=1:boxcolor=black@0.6",
    ]
    rows = [
        ((c.start - p.sequence_in) / FPS, (c.end - p.sequence_in) / FPS, c.text)
        for c in view.cues
        if c.kind == "subtitle" and p.sequence_in <= c.start < p.sequence_out
    ]
    if rows:
        family, _ = _resolve_font(style.font_name)
        text = styled_subtitles(style, rows, duration, family)
        if text:
            track = output.with_suffix(".ass")
            track.write_text(text, encoding="utf-8")
            vf.append(f"ass=filename={_escape_filter_value(track.as_posix())}")
    if card:
        title = output.with_suffix(".txt")
        label = " ".join(item.label.split())[:54]
        title.write_text(day + "\n" + "\n".join(label[i : i + 18] for i in range(0, len(label), 18)), encoding="utf-8")
        vf.extend(
            [
                f"tpad=start={card * FPS}:color=0x111827",
                f"drawtext={font}:expansion=none:textfile={_escape_filter_value(title.as_posix())}:"
                f"fontsize={max(10, min(width // 21, height // 8))}:fontcolor=white:"
                f"x=(w-tw)/2:y=(h-th)/2:enable='lt(n,{card * FPS})'",
            ]
        )
    args = [
        *ffmpeg_filter_args(current_budget()),
        *ffmpeg_thread_args(),
        *([] if source.transport_stream else ["-ss", f"{p.source_in / FPS:.9f}"]),
        "-t",
        f"{(offset + frames) / FPS + (1 if source.transport_stream else 0):.9f}",
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        _INPUT_FORMATS,
        "-i",
        str(source.path),
    ]
    if not source.audio:
        args.extend(["-f", "lavfi", "-t", f"{duration:.9f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])
    first_sample = offset * 48000 // FPS if source.audio else 0
    stop_sample = first_sample + frames * 48000 // FPS
    af = (
        f"aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,apad=whole_len={stop_sample},"
        f"atrim=start_sample={first_sample}:end_sample={stop_sample},asetpts=N/SR/TB"
    )
    if card:
        af += f",adelay={card * 1000}:all=1"
    # FFmpeg 8.0.1 分开调度音视频时，补齐短音轨再延迟章节卡可能停滞。
    # 在同一滤镜图内处理两路，保留精确帧数、补静音和章节卡时长。
    audio_input = 0 if source.audio else 1
    _run(
        ctx,
        [
            *args,
            "-filter_complex",
            f"[0:v:0]{','.join(vf)}[v];[{audio_input}:a:0]{af}[a]",
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-bf",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "pcm_s16le",
            *ffmpeg_thread_args(),
            str(output),
        ],
    )
    _checked_render(output, duration + card)


def _encode(
    ctx: JobContext, view: NarrativeView, sources: dict[int, MediaInfo], output: Path, style: SubtitleTemplate
) -> tuple[float, int, int]:
    first = sources[view.pieces[0].segment_id]
    width, height = first.width + first.width % 2, first.height + first.height % 2
    with tempfile.TemporaryDirectory(prefix=f".chronicle-{ctx.token.export_id}-", dir=output.parent) as work:
        root = Path(work)
        entries = []
        previous = None
        for i, piece in enumerate(view.pieces):
            ctx.report(5 + 80 * i // len(view.pieces), f"渲染编年史片段 {i + 1}/{len(view.pieces)}")
            part = root / f"part{i}.mkv"
            card = CHAPTER_CARD_SECONDS if previous != piece.item else 0
            previous = piece.item
            _piece(ctx, view, piece, sources[piece.segment_id], part, width, height, card, style)
            entries.extend(
                [f"file {part.name}", f"duration {(piece.sequence_out - piece.sequence_in) / FPS + card:.9f}"]
            )
        ctx.report(86, "拼接编年史并核验时长")
        listing = root / "parts.ffconcat"
        listing.write_text("\n".join(entries) + "\n", encoding="ascii", newline="\n")
        _run(
            ctx,
            [
                "-protocol_whitelist",
                "file",
                "-f",
                "concat",
                "-safe",
                "1",
                "-i",
                str(listing),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(output),
            ],
        )
    expected = view.frames / FPS + CHAPTER_CARD_SECONDS * len(view.draft.ranges)
    duration, w, h = _checked_render(output, expected)
    if abs(duration - expected) > 0.1 or not probe_concat_media(str(output), ctx.cancelled)[3]:
        raise NarrativeError("编年史成片音轨或时长不符合预览")
    return duration, w, h


def _save(
    db: Session, ctx: JobContext, sid: int, view: NarrativeView, file: Path, sha: str, info: tuple[float, int, int]
) -> dict[str, JsonValue]:
    # 独立记录用户手选的首段和全序列来源，防止合集占用原审核候选的成片位置。
    first = view.draft.ranges[0]
    start = _date(first)
    end = start + timedelta(microseconds=first.end_us - first.start_us)
    details = {
        "revision": view.draft.revision,
        "ranges": [r.model_dump(exclude={"owner"}) for r in view.draft.ranges],
    }
    source = HighlightCandidate(
        session_id=sid,
        start_ts=start,
        end_ts=end,
        peak_ts=start,
        status=CandidateStatus.CLIPPED,
        dedup_hash=f"chronicle:{ctx.job_id}",
        reason="编年史手选首段",
        features_json=json.dumps({"chronicle": details}, ensure_ascii=False),
    )
    db.add(source)
    db.flush()
    event = HighlightEvent(
        candidate_id=source.id,
        session_id=sid,
        segment_id=view.pieces[0].segment_id if first.session_id == sid else None,
        review_status=ReviewStatus.IN_COLLECTION,
        raw_start_ts=start,
        raw_end_ts=end,
        review_by="manual",
        reason=source.reason,
    )
    db.add(event)
    db.flush()
    duration, width, height = info
    path = to_storage_relative(file)
    variant = ClipVariant(
        event_id=event.id,
        variant_type=ClipVariantType.COLLECTION_CHAPTER,
        has_subtitles=any(c.kind == "subtitle" for c in view.cues),
        resolution=f"{width}x{height}",
        file_path=path,
        file_hash=sha[:16],
        duration_s=duration,
        render_status=RenderStatus.DONE,
    )
    variant.render_config_hash = version_fingerprint(variant, {"sha256": sha, "revision": view.draft.revision})
    register_variant(db, variant)
    clip = FinalClip(
        candidate_id=source.id,
        file_path=path,
        title=f"编年史 · {first.label[:64]}",
        description="\n".join(f"{_date(r).astimezone().date()} {r.label}" for r in view.draft.ranges),
        content_hash=sha[:16],
        duration_s=duration,
        width=width,
        height=height,
        status=ClipStatus.REVIEWING,
    )
    db.add(clip)
    db.flush()
    return {
        "clip_id": clip.id,
        "variant_id": variant.id,
        "revision": view.draft.revision,
        "duration_s": duration,
        "sources": [r.session_id for r in view.draft.ranges],
    }


def render_chronicle(ctx: JobContext, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """按保存顺序逐段编码，正式成片等待人工复核和投稿。"""
    validate_payload("chronicle_render", payload)
    sid, cid, revision = payload["session_id"], payload["candidate"], payload["revision"]
    assert isinstance(sid, int) and isinstance(revision, int) and (cid is None or isinstance(cid, int))
    ctx.report(2, "复核草稿、场次授权和原片")
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        view, paths, identity, style = _load(db, sid, cid, revision)
    if identity != payload["identity"]:
        raise NarrativeError("编年史来源已变化，请重新确认")
    media = inspect_media(view, paths)
    root = session_clips_dir(sid)
    output = root / f"chronicle_{uuid4().hex}.mp4"
    with publication((output,)):
        info = _encode(ctx, view, media, output, style)
        ctx.report(95, "检查成片并登记审核版本")
        digest = hashlib.sha256()
        with output.open("rb") as stream:
            while data := stream.read(1024 * 1024):
                ctx.check_cancelled()
                digest.update(data)
        with ctx.result_transaction() as db:
            if _load(db, sid, cid, revision)[2] != identity:
                raise NarrativeError("编年史来源已变化，请重新确认")
            ctx.check_cancelled()
            result = _save(db, ctx, sid, view, output, digest.hexdigest(), info)
            ctx.complete(db, result)
    return result
