"""Transcripts."""

from __future__ import annotations

import json
import math
import subprocess
import threading
from datetime import UTC, datetime, timedelta, timezone
from difflib import SequenceMatcher
from functools import lru_cache, partial
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4
from weakref import WeakValueDictionary

from sqlalchemy import func
from sqlmodel import Session, or_, select

from app.analysis.speaker_turns import clip_turns, stored_turns
from app.analysis.transcript_windows import full_text_precision
from app.analysis.transcription.content import auxiliary_fields, refined_transcript_text, transcript_text
from app.analysis.transcription.forced_alignment import Alignment, align_text, alignment_label
from app.analysis.transcription.timing import stored_sentences
from app.analysis.transcription.vocabulary import search_terms
from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.core.runtime_settings import configured_task
from app.core.sanitize import safe_exception_summary, sanitize_diagnostic
from app.db.batches import key_batches
from app.db.entities import (
    AppSetting,
    CandidateStatus,
    ClipVariant,
    Danmaku,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    HighlightTopic,
    HotspotEvent,
    RawSegment,
    RecordingSession,
    ReviewStatus,
    SegmentStatus,
    SegmentTask,
    TaskStatus,
    ThresholdFeedback,
    Topic,
    TopicStatus,
    Transcript,
)
from app.db.session import get_session
from app.models.optional_assets import Stamp, stamp
from app.pipeline.stage_result import make_pipeline_key, make_stage_key, record_queue_entry
from app.recording.registered_media import TranscriptMediaError, transcription_media
from app.recording.registered_media import TranscriptMediaIdentityError as TranscriptMediaIdentityError
from app.recording.registered_media import registered_media as _registered_media


class TranscriptNotFoundError(LookupError):
    """指定的转写或原始片段不存在。"""


class TranscriptRetranscribeConflict(RuntimeError):
    """当前转写关联的人工或成片资产不允许自动覆盖。"""


_SOURCE_EXPORT_LOCKS: WeakValueDictionary[int, threading.Lock] = WeakValueDictionary()
_SOURCE_EXPORT_LOCKS_GUARD = threading.Lock()
_GMT8 = timezone(timedelta(hours=8), name="GMT+8")


def _correction_target(db: Session, transcript_id: int, expected_revision: str | None) -> Transcript:
    transcript = db.get(Transcript, transcript_id)
    if transcript is None:
        raise TranscriptNotFoundError("转写不存在")
    if expected_revision is not None and expected_revision != _editing_revision(transcript):
        raise TranscriptRetranscribeConflict("转写已更新，请核对最新原文后再提交；校正草稿仍保留")
    return transcript


def _alignment_source(db: Session, segment: RawSegment) -> tuple[Path, Stamp] | None:
    try:
        path = transcription_media(db, segment)
        return path, stamp(path)
    except (OSError, ValueError, TranscriptMediaError):
        # 原片已清理或归属不明时仍允许保存人工正文，不推断新的词时间。
        return None


def correct_transcript(
    transcript_id: int,
    corrected_text: str,
    *,
    aliases: dict[str, str] | None = None,
    learn_dictionary: bool = True,
    actor: str = "local-admin",
    source_message_ids: list[int] | None = None,
    scope: Literal["segment", "session", "creator"] | None = None,
    expected_revision: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """保存人工转写并把可信纠错回流到当前直播间词典。"""
    corrected = corrected_text.strip()
    if not corrected:
        raise ValueError("纠正后的转写不能为空")
    if len(corrected) > 200_000:
        raise ValueError("纠正后的转写超过 200000 字符")

    from app.analysis.source_history import append_revision, correction_sources, ensure_history, remember_hint_sources

    if scope is not None and not expected_revision:
        raise ValueError("请先读取当前转写版本后再提交校正")
    source: tuple[int, str] | None = None
    learned: dict[str, str] = {}
    learn = scope in {"session", "creator"} or (scope is None and learn_dictionary)
    align = settings.asr_forced_alignment
    media = None
    alignment = None
    aligned_json = None
    if learn or align:
        # 比较长文本前释放读连接。写入时重新读取，防止覆盖计算期间的并发校正。
        with get_session() as reader:
            snapshot = _correction_target(reader, transcript_id, expected_revision)
            source = snapshot.segment_id, snapshot.final_text
            if expected_revision is None:
                expected_revision = _editing_revision(snapshot)
            if snapshot.final_text == corrected and snapshot.words_json not in (None, "", "[]"):
                align = False
            if align or stored_turns(snapshot.auxiliary_json):
                current = reader.get(RawSegment, snapshot.segment_id)
                if current is not None:
                    media = _alignment_source(reader, current)
        if learn:
            learned = {**derive_aliases_from_correction(source[1], corrected), **(aliases or {})}
            if len(learned) > 500:
                raise ValueError("自动提取和手填别名合计最多 500 对，请分次校正")
        if align:
            with media_reference_scope():
                alignment = align_text(corrected, media[0]) if media else Alignment("unavailable")
                if alignment.parts:
                    aligned_json = json.dumps(alignment.rows(), ensure_ascii=False)

    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        transcript = _correction_target(db, transcript_id, expected_revision)
        if source is not None and source != (transcript.segment_id, transcript.final_text):
            raise TranscriptRetranscribeConflict("转写原文或关联片段已更新，请核对后再提交；校正草稿仍保留")
        segment = db.get(RawSegment, transcript.segment_id)
        if segment is None:
            raise TranscriptNotFoundError("转写对应的原始片段不存在")
        if media is not None and _alignment_source(db, segment) != media:
            raise TranscriptRetranscribeConflict("对齐期间原片已更换，请核对后再提交；校正草稿仍保留")
        from app.db.entities import LiveRoom, RecordingSession

        session = db.get(RecordingSession, segment.session_id)
        room = db.get(LiveRoom, session.room_id) if session is not None else None
        ensure_history(db, transcript)
        roots = correction_sources(db, segment, source_message_ids or [])
        original = transcript.final_text
        if scope is None and room is not None and learned:
            from app.analysis.room_config import learn_room_aliases

            room.room_config_json = json.dumps(learn_room_aliases(room, learned), ensure_ascii=False)
            db.add(room)
            if roots:
                remember_hint_sources(db, room.id, list(learned.values()), roots)

        auxiliary = auxiliary_fields(transcript.auxiliary_json)
        history = auxiliary.setdefault("corrections", [])
        if not isinstance(history, list) or any(not isinstance(row, dict) for row in history):
            raise ValueError("人工校正历史格式无效，无法安全追加")
        previous = auxiliary.get("manual_correction")
        if not history and isinstance(previous, dict):
            history.append({**previous, "corrected_text": original})
        if transcript.base_text is None and transcript.final_text_source != "manual":
            transcript.base_text = original
        correction = {
            "actor": actor,
            "original_text": original,
            "corrected_text": corrected,
            "corrected_at": datetime.now(UTC).isoformat(),
            "learned_aliases": learned,
            "scope": scope or ("room" if learn_dictionary else "segment"),
            "reason": reason,
        }
        if roots:
            correction["source_refs"] = roots
        if "transcript_refinement" in auxiliary:
            correction["refinement"] = auxiliary.pop("transcript_refinement")
        if corrected != original or aligned_json is not None:
            if "asr_timing" in auxiliary:
                correction["previous_timing"] = auxiliary.pop("asr_timing")
            if "forced_alignment" in auxiliary:
                correction["previous_alignment"] = auxiliary.pop("forced_alignment")
            if transcript.words_json:
                correction["previous_words_json"] = transcript.words_json
            transcript.words_json = aligned_json
            # 角色区间来自声音。改字使旧词句失效，但不改变同一原片中的说话人。
            turns = stored_turns(transcript.auxiliary_json)
            if turns or aligned_json is not None:
                end = alignment.duration if alignment and aligned_json is not None else segment.duration_s
                if end is not None and (not math.isfinite(end) or end <= 0):
                    end = None
                turns = clip_turns(turns, 0.0, end if end is not None else math.inf)
                auxiliary["asr_timing"] = {
                    "scope": "full_segment",
                    "coordinate": "source_segment_seconds",
                    "precision": "word" if aligned_json is not None else ("segment" if end else "unknown"),
                    "start": 0.0,
                    "end": end,
                    "sentences": [],
                    **({"speakers": turns} if turns else {}),
                }
        history.append(correction)
        auxiliary["manual_correction"] = {key: correction[key] for key in ("actor", "original_text", "learned_aliases")}
        if roots:
            auxiliary["manual_correction"]["source_refs"] = roots
        transcript.final_text = corrected
        transcript.final_text_source = "manual"
        if alignment is not None:
            auxiliary["forced_alignment"] = alignment.evidence()
        transcript.auxiliary_json = json.dumps(auxiliary, ensure_ascii=False)
        db.add(transcript)
        revision = append_revision(db, transcript, "manual", actor=actor)
        if scope in {"session", "creator"} and learned:
            from app.analysis.knowledge import Statement, VocabularyTerm, create_entry, decide, scope_for
            from app.analysis.knowledge_sources import LocalSource, audio_reference, capture

            owner = scope_for(db, scope, segment.session_id, actor, initialize=True)
            assert revision is not None
            evidence = [audio_reference(db, segment, revision.id)]
            evidence.extend(
                capture(db, LocalSource(kind="chat", session_id=segment.session_id, row_id=mid))
                for mid in dict.fromkeys(source_message_ids or [])
            )
            for variant, term in learned.items():
                word = VocabularyTerm(term=term, variant=variant)
                statement = Statement(
                    topic=word.term, body=f"{word.variant} → {word.term}", form="alias", vocabulary=word
                )
                item = create_entry(db, owner, statement, evidence, actor=actor)
                decide(db, item.entry, item.sequence, "confirm", actor)
        session_id = segment.session_id
        from app.analysis.reanalysis import request_session_reanalysis
        from app.analysis.segment_summary import request_segment_summary

        request_segment_summary(db, session_id)
        reanalysis_requested = request_session_reanalysis(
            session_id,
            reason=f"transcript_manual_correction:{transcript_id}",
            retranscribe=False,
            db=db,
        )
    return {
        "transcript_id": transcript_id,
        "session_id": session_id,
        "learned_aliases": learned,
        "reanalysis": {"session_id": session_id, "requested": reanalysis_requested},
    }


def _editing_revision(transcript: Transcript) -> str:
    from app.analysis.source_history import revision_marker
    from app.analysis.transcription.refinement import transcript_refinement_revision

    return revision_marker(transcript) or transcript_refinement_revision(transcript)


def derive_aliases_from_correction(original: str, corrected: str) -> dict[str, str]:
    """从小范围人工替换中提取适合作为 ASR 房间词典的映射。"""
    aliases: dict[str, str] = {}
    matcher = SequenceMatcher(a=original, b=corrected, autojunk=False)
    if matcher.ratio() < 0.6:
        return aliases
    for operation, i1, i2, j1, j2 in matcher.get_opcodes():
        if operation != "replace":
            continue
        if i2 - i1 <= 1 and j2 - j1 <= 1:
            left = 1 if i1 > 0 and j1 > 0 else 0
            right_context = 1 if i2 < len(original) and j2 < len(corrected) else 0
            wrong = _clean_alias_term(original[i1 - left : i2 + right_context])
            right = _clean_alias_term(corrected[j1 - left : j2 + right_context])
        else:
            wrong = _clean_alias_term(original[i1:i2])
            right = _clean_alias_term(corrected[j1:j2])
        if not wrong or not right or wrong == right:
            continue
        if 2 <= len(wrong) <= 24 and 2 <= len(right) <= 24:
            aliases[wrong] = right
    return aliases


def _clean_alias_term(value: str) -> str:
    """去掉纠错差异两侧的空白和标点。"""
    start = 0
    end = len(value)
    while start < end and not value[start].isalnum():
        start += 1
    while end > start and not value[end - 1].isalnum():
        end -= 1
    return value[start:end]


def _source_file_name(file_path: str | None) -> str | None:
    """从跨平台保存的原始片段路径中提取文件名。"""
    normalized = (file_path or "").strip().replace("\\", "/")
    return normalized.rsplit("/", maxsplit=1)[-1] or None


@configured_task
@media_reference_scope()
def remux_transcript_source(transcript_id: int) -> Path:
    """把转写关联的 TS 无损重封装为首视频帧从 0 秒开始的 MP4。

    MPEG-TS 中 AAC 音频常比首个 H.264/H.265 画面早几十毫秒。常规 ``-c copy``
    会把音频归零，却让视频从一个非零时间戳开始，剪辑软件因而显示一帧黑画面。
    本函数先探测音视频起点差，再用 ``setts`` bitstream filter 仅校正视频包的
    PTS/DTS；视频帧、音频包和编码数据全部保留。输出按源文件大小和修改时间缓存，
    源文件变化后自动生成新路径，避免把陈旧 MP4 当作当前原片。

    :param transcript_id: 转写主键。
    :returns: 可直接剪辑的 MP4 路径。
    :raises TranscriptNotFoundError: 转写或片段不存在。
    :raises TranscriptMediaError: 源文件越界、缺失、探测或 FFmpeg 失败。
    """
    with get_session() as db:
        transcript = db.get(Transcript, transcript_id)
        if transcript is None:
            raise TranscriptNotFoundError("转写不存在")
        segment = db.get(RawSegment, transcript.segment_id)
        if segment is None:
            raise TranscriptNotFoundError("转写对应的原始片段不存在")
        source = _registered_media(db, segment)
    return _segment_media(segment, source, export_ts=True)


@configured_task
@media_reference_scope()
def play_segment_source(session_id: int, segment_id: int) -> Path:
    """按已登记的场次与原片读取，同一文件可由多个时间点共用。"""
    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        if segment is None or segment.session_id != session_id:
            raise TranscriptNotFoundError("此场次没有登记该分段")
        source = _registered_media(db, segment)
    return _segment_media(segment, source, export_ts=False)


def _segment_media(segment: RawSegment, source: Path, *, export_ts: bool) -> Path:
    from app.core.paths import session_clips_dir

    suffix = source.suffix.casefold()
    if not export_ts and suffix in {".mp4", ".webm"}:
        return source
    if export_ts and suffix != ".ts":
        raise TranscriptMediaError("仅支持把 MPEG-TS 原片无损导出为 MP4")
    if suffix not in {".ts", ".mkv", ".mov", ".flv", ".m4s"}:
        raise TranscriptMediaError("原片文件格式不受支持")

    stat = source.stat()
    fingerprint = f"{stat.st_size:x}_{stat.st_mtime_ns:x}"
    session_root = session_clips_dir(segment.session_id)
    export_root = session_root / "source_exports"
    if export_root.resolve() != export_root:
        raise TranscriptMediaError("原片导出目录不能通过链接重定向")
    export_root.mkdir(parents=True, exist_ok=True)
    output = (export_root / f"segment_{segment.seq + 1}_{segment.id}_{fingerprint}.mp4").resolve()
    if output.parent != export_root:
        raise TranscriptMediaError("导出路径越界")
    if output.is_file() and output.stat().st_size > 0:
        return output

    lock = _source_export_lock(int(segment.id))
    with lock:
        if output.is_file() and output.stat().st_size > 0:
            return output
        _render_source_export(
            source, output, int(segment.id), export_root, cache_prefix=f"segment_{segment.seq + 1}_{segment.id}_"
        )
    return output


def _source_export_lock(segment_id: int) -> threading.Lock:
    """返回片段级导出锁，避免并发请求互相替换同一临时文件。"""
    with _SOURCE_EXPORT_LOCKS_GUARD:
        return _SOURCE_EXPORT_LOCKS.setdefault(segment_id, threading.Lock())


def _render_source_export(
    source: Path, output: Path, segment_id: int, export_root: Path, *, cache_prefix: str | None = None
) -> None:
    """执行一次无损重封装并原子发布到导出缓存。"""
    from app.core.config import settings
    from app.core.ffmpeg_errors import classify_ffmpeg_error

    video_start, earliest_start = _probe_stream_start_times(source)
    if video_start is None:
        raise TranscriptMediaError("原始片段没有可导出的视频流")
    video_shift = max(0.0, video_start - (earliest_start if earliest_start is not None else video_start))
    temp_output = output.with_name(f"{output.stem}.{uuid4().hex}.partial.mp4")
    command = [
        settings.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
    ]
    if video_shift > 0.0005:
        shift_expression = f"{video_shift:.9f}/TB"
        command += ["-bsf:v", f"setts=pts=PTS-{shift_expression}:dts=DTS-{shift_expression}"]
    command += ["-movflags", "+faststart", str(temp_output)]
    try:
        result = subprocess.run(command, capture_output=True, timeout=600)
    except subprocess.TimeoutExpired as exc:
        temp_output.unlink(missing_ok=True)
        raise TranscriptMediaError("FFmpeg 无损导出超时") from exc
    except OSError as exc:
        temp_output.unlink(missing_ok=True)
        raise TranscriptMediaError(f"无法启动 FFmpeg: {safe_exception_summary(exc)}") from exc
    if result.returncode != 0:
        temp_output.unlink(missing_ok=True)
        stderr = result.stderr.decode("utf-8", errors="ignore")
        error_type = classify_ffmpeg_error(result.returncode, stderr)
        raise TranscriptMediaError(
            f"FFmpeg 无损导出失败 [{error_type.name}]: {sanitize_diagnostic(stderr, limit=len(stderr))[-1500:]}"
        )
    temp_output.replace(output)
    for stale in export_root.glob(f"{cache_prefix or f'segment_{segment_id}_'}*.mp4"):
        if stale != output:
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                # Windows 下载响应可能仍持有旧缓存句柄；旧文件由下次导出再清理，
                # 不能因为清理失败而让本次已完成的导出报错。
                continue


def _probe_stream_start_times(source: Path) -> tuple[float | None, float | None]:
    """探测首视频流起点和所有音视频流中的最早起点。"""
    from app.core.config import settings
    from app.core.ffmpeg_errors import classify_ffmpeg_error

    command = [
        settings.ffprobe_path,
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,start_time",
        "-of",
        "json",
        str(source),
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, check=True, text=True, encoding="utf-8", errors="replace", timeout=30
        )
        streams = json.loads(result.stdout).get("streams", [])
    except subprocess.TimeoutExpired as exc:
        raise TranscriptMediaError("ffprobe 探测原片超时") from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr or ""
        error_type = classify_ffmpeg_error(exc.returncode, stderr)
        raise TranscriptMediaError(
            f"ffprobe 探测原片失败 [{error_type.name}]: {sanitize_diagnostic(stderr, limit=len(stderr))[-1500:]}"
        ) from exc
    except OSError as exc:
        raise TranscriptMediaError(f"无法启动 ffprobe: {safe_exception_summary(exc)}") from exc
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise TranscriptMediaError("ffprobe 返回了无效的媒体信息") from exc

    video_start: float | None = None
    starts: list[float] = []
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        try:
            start = float(stream["start_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if stream.get("codec_type") in {"video", "audio"}:
            starts.append(start)
        if video_start is None and stream.get("codec_type") == "video":
            video_start = start
    return video_start, min(starts) if starts else None


def list_recording_session_history(
    *,
    limit: int | None = None,
    offset: int = 0,
    kind: Literal["transcripts", "clips"] | None = None,
    q: str = "",
    status: str | None = None,
) -> list[dict[str, Any]]:
    """返回录制场次及其内容数量，供历史选择器和场次分页使用。

    默认返回全部历史；显式 limit/offset 在筛选后分页，保留较早场次入口。

    :returns: 按开录时间倒序排列的场次摘要。
    """
    from app.web.services.clips import clip_session_counts

    selected_counts = (
        transcript_session_counts(q=q)
        if kind == "transcripts"
        else clip_session_counts(q=q, status=status)
        if kind == "clips"
        else None
    )
    unknown_count = selected_counts.get(None, 0) if selected_counts is not None else 0
    known_count = len(selected_counts) - bool(unknown_count) if selected_counts is not None else 0
    include_unknown = bool(unknown_count and offset <= known_count and (limit is None or offset + limit > known_count))
    from app.web.services.danmaku_statistics import evidence_for_sessions
    from app.web.services.source_identity import source_identities_for_sessions, unknown_source_identity

    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        order = (RecordingSession.started_at.desc(), RecordingSession.id.desc())
        if selected_counts is None:
            statement = select(RecordingSession).order_by(*order).offset(offset)
            if limit is not None:
                statement = statement.limit(limit)
            sessions = list(db.exec(statement))
        else:
            # 对匹配的编号按数据库时间顺序统一分页，避免分批后重复计算偏移。
            ordered = select(RecordingSession.id).order_by(*order)
            ids = [sid for sid in db.exec(ordered) if sid is not None and sid in selected_counts]
            page = ids[offset : None if limit is None else offset + limit]
            lookup = {
                row.id: row
                for batch in key_batches(page)
                for row in db.exec(select(RecordingSession).where(RecordingSession.id.in_(batch)))
            }
            sessions = [lookup[sid] for sid in page if sid in lookup]
        session_ids = [session.id for session in sessions if session.id is not None]
        transcript_counts: dict[int, int] = {}
        danmaku_counts: dict[int, int] = {}
        evidence: dict[int, dict[str, object]] = {}
        for batch in key_batches(session_ids):
            transcript_counts.update(
                db.exec(
                    select(RawSegment.session_id, func.count(Transcript.id))
                    .join(Transcript, Transcript.segment_id == RawSegment.id)
                    .where(RawSegment.session_id.in_(batch))
                    .group_by(RawSegment.session_id)
                ).all()
            )
            danmaku_counts.update(
                db.exec(
                    select(Danmaku.session_id, func.count(Danmaku.id))
                    .where(Danmaku.session_id.in_(batch))
                    .group_by(Danmaku.session_id)
                ).all()
            )
            selected = select(RecordingSession.id.label("session_id")).where(RecordingSession.id.in_(batch)).subquery()
            evidence.update(evidence_for_sessions(db, selected))
        sources = source_identities_for_sessions(db, session_ids)

    clip_counts = clip_session_counts()
    result = [
        {
            "session_id": int(session.id),
            "status": session.status,
            "started_at": _iso_utc(session.started_at),
            "ended_at": _iso_utc(session.ended_at),
            "started_at_gmt8": _iso_gmt8(session.started_at),
            "ended_at_gmt8": _iso_gmt8(session.ended_at),
            "transcript_count": transcript_counts.get(int(session.id), 0),
            "danmaku_count": danmaku_counts.get(int(session.id), 0),
            "clip_count": clip_counts.get(int(session.id), 0),
            "matching_count": selected_counts.get(int(session.id), 0) if selected_counts is not None else None,
            "danmaku_evidence": evidence[session.id],
            **sources.get(int(session.id), unknown_source_identity()),
        }
        for session in sessions
        if session.id is not None
    ]
    if include_unknown:
        result.append(
            {
                "session_id": None,
                "session_title": "未关联场次",
                "status": "unknown",
                "started_at": None,
                "transcript_count": unknown_count if kind == "transcripts" else 0,
                "clip_count": unknown_count if kind == "clips" else 0,
                "matching_count": unknown_count,
            }
        )
    return result


def _as_utc(value: datetime) -> datetime:
    """把数据库时间规范化为带 UTC 时区的时间。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso_utc(value: datetime | None) -> str | None:
    """返回带时区的 UTC ISO 时间。"""
    return _as_utc(value).isoformat() if value is not None else None


def _iso_gmt8(value: datetime | None) -> str | None:
    """返回 GMT+8 ISO 时间。"""
    return _as_utc(value).astimezone(_GMT8).isoformat() if value is not None else None


def transcript_session_counts(*, q: str = "") -> dict[int | None, int]:
    """统计实际展示正文匹配的转写，缺少片段或场次时保留未关联分组。"""
    query = q.strip().casefold()
    with get_session() as db:
        if not query:
            statement = (
                select(RecordingSession.id, func.count(Transcript.id))
                .select_from(Transcript)
                .outerjoin(RawSegment, RawSegment.id == Transcript.segment_id)
                .outerjoin(RecordingSession, RecordingSession.id == RawSegment.session_id)
                .group_by(RecordingSession.id)
            )
            return {sid: int(count) for sid, count in db.exec(statement)}
        matches: dict[int | None, int] = {}
        statement = (
            select(Transcript, RecordingSession.id)
            .select_from(Transcript)
            .outerjoin(RawSegment, RawSegment.id == Transcript.segment_id)
            .outerjoin(RecordingSession, RecordingSession.id == RawSegment.session_id)
            .execution_options(yield_per=100)
        )
        terms_for = lru_cache(maxsize=None)(partial(search_terms, db, query=query))
        for transcript, sid in db.exec(statement):
            display = transcript_text(transcript).casefold()
            if any(term in display for term in terms_for(sid)):
                matches[sid] = matches.get(sid, 0) + 1
        return matches


def list_transcripts(
    limit: int = 30,
    session_id: int | None = None,
    *,
    offset: int = 0,
    unknown_session: bool = False,
    q: str = "",
) -> list[dict[str, Any]]:
    """列出最近的转写文本(用于"实时转写"视图)。

    :param limit: 数量上限。
    :param session_id: 仅查询指定录制场次；为空时返回全局最近记录。
    :returns: 转写字典列表(按时间降序)。
    """
    with get_session() as db:
        statement = (
            select(Transcript, RawSegment, RecordingSession.id)
            .select_from(Transcript)
            .outerjoin(RawSegment, RawSegment.id == Transcript.segment_id)
            .outerjoin(RecordingSession, RecordingSession.id == RawSegment.session_id)
        )
        if session_id is not None:
            statement = statement.where(RecordingSession.id == session_id)
        if unknown_session:
            statement = statement.where(RecordingSession.id.is_(None))
        statement = statement.order_by(Transcript.created_at.desc(), Transcript.id.desc())
        query = q.strip().casefold()
        if query:
            rows = []
            matched = 0
            terms_for = lru_cache(maxsize=None)(partial(search_terms, db, query=query))
            for row in db.exec(statement.execution_options(yield_per=100)):
                display = transcript_text(row[0]).casefold()
                if not any(term in display for term in terms_for(row[2])):
                    continue
                if matched >= offset:
                    rows.append(row)
                    if len(rows) >= limit:
                        break
                matched += 1
        else:
            rows = db.exec(statement.offset(offset).limit(limit)).all()
        from app.web.services.source_identity import source_identities_for_sessions, unknown_source_identity

        sources = source_identities_for_sessions(
            db,
            (sid for _, _, sid in rows if sid is not None),
        )
        from app.analysis.segment_summary import segment_summary_views

        by_session = {sid: segment_summary_views(db, sid) for sid in {s for _, _, s in rows if s is not None}}
        summary_views = {
            transcript.id: by_session[sid].get(transcript.segment_id, {})
            for transcript, _, sid in rows
            if sid is not None
        }
        from app.recording.source_location import session_maps

        maps = session_maps(db, by_session)
    result: list[dict[str, Any]] = []
    for transcript, segment, sid in rows:
        source = sources.get(sid, unknown_source_identity())
        refinement: dict[str, Any] = {}
        auxiliary: dict[str, Any] = {}
        if transcript.auxiliary_json:
            try:
                auxiliary = json.loads(transcript.auxiliary_json)
            except (json.JSONDecodeError, TypeError):
                auxiliary = {}
            if not isinstance(auxiliary, dict):
                auxiliary = {}
            if isinstance(auxiliary, dict) and isinstance(auxiliary.get("transcript_refinement"), dict):
                refinement = auxiliary["transcript_refinement"]
        history = auxiliary.get("corrections", [])
        history = [row for row in history if isinstance(row, dict)] if isinstance(history, list) else []
        if not history and isinstance(auxiliary.get("manual_correction"), dict):
            history = [{**auxiliary["manual_correction"], "corrected_text": transcript.final_text}]
        timing = auxiliary.get("asr_timing")
        duration = timing.get("end") if isinstance(timing, dict) and timing.get("scope") == "full_segment" else None
        if type(duration) not in {float, int}:
            duration = segment.duration_s if segment else None
        if duration is None and segment and segment.start_ts and segment.end_ts:
            duration = (_as_utc(segment.end_ts) - _as_utc(segment.start_ts)).total_seconds()
        has_media_time = duration is not None and duration > 0
        sentences = stored_sentences(transcript.auxiliary_json)
        display_text = transcript_text(transcript)
        try:
            precision = full_text_precision(display_text, transcript.words_json, sentences, 0.0, duration)
        except ValueError:
            precision = full_text_precision(display_text, None, sentences, 0.0, duration)
        original_text = transcript.base_text
        if original_text is None and transcript.final_text_source != "manual":
            original_text = transcript.final_text
        clean_text = refinement.get("clean_text")
        if clean_text is None and history:
            clean_text = next(
                (
                    row["refinement"].get("clean_text")
                    for row in reversed(history)
                    if isinstance(row.get("refinement"), dict)
                ),
                None,
            )
        location = maps[sid].transcript(segment) if sid in maps and segment else None
        result.append(
            {
                "id": transcript.id,
                "revision": _editing_revision(transcript),
                "segment_id": transcript.segment_id,
                "source_location": location.model_dump(mode="json") if location else None,
                "language": transcript.language,
                "text": display_text,
                "raw_text": original_text,
                "source_text": transcript.final_text,
                "manual_text": transcript.final_text if transcript.final_text_source == "manual" else None,
                "refined_text": clean_text,
                "corrections": [
                    {
                        key: row.get(key)
                        for key in ("actor", "original_text", "corrected_text", "corrected_at", "reason", "scope")
                    }
                    for row in history
                ],
                "scope": "full_segment",
                "evidence_id": location.evidence_id if location else None,
                "timing_precision": precision,
                "alignment_label": alignment_label(auxiliary.get("forced_alignment")),
                "source_start_s": 0.0 if has_media_time else None,
                "source_end_s": duration if has_media_time else None,
                "summary": summary_views.get(transcript.id, {}).get("context_summary")
                if summary_views.get(transcript.id, {}).get("summary_status", "legacy") != "legacy"
                else str(refinement.get("summary", "")),
                "refinement_summary": str(refinement.get("summary", "")),
                **summary_views.get(transcript.id, {}),
                "llm_refined": refined_transcript_text(transcript) is not None,
                "primary_backend": transcript.primary_backend,
                "result_type": auxiliary.get("result_type", "speech"),
                "audio_evidence": auxiliary.get("audio_evidence"),
                "created_at": transcript.created_at.isoformat() if transcript.created_at else None,
                "session_id": sid,
                "segment_seq": segment.seq if segment else None,
                "source_file_name": _source_file_name(segment.file_path) if segment else None,
                "source_mp4_available": bool(segment and Path(segment.file_path).suffix.lower() == ".ts"),
                **source,
            }
        )
    return result


@media_reference_scope()
def retranscribe_transcript(transcript_id: int) -> dict[str, int]:
    """安全删除污染转写并把原始片段重新放入转写队列。

    仅自动清理尚未人工处理、尚未渲染的分析产物。若任务正在执行，或已存在
    人工审核、主题确认、成片等不可安全覆盖的数据，则拒绝操作并保留全部数据。

    :param transcript_id: 要重新识别的转写 ID。
    :returns: 重新入队的 ``task_id`` 与 ``segment_id``。
    :raises TranscriptNotFoundError: 转写或原始片段不存在。
    :raises TranscriptRetranscribeConflict: 存在活动任务或受保护的下游资产。
    """
    with get_session() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")

        transcript = db.get(Transcript, transcript_id)
        if transcript is None:
            raise TranscriptNotFoundError("转写不存在")
        segment = db.get(RawSegment, transcript.segment_id)
        if segment is None or segment.id is None:
            raise TranscriptNotFoundError("转写对应的原始片段不存在")

        from app.analysis.reanalysis import detach_hotspot_candidate
        from app.analysis.reanalysis_policy import task_is_active

        task = db.exec(select(SegmentTask).where(SegmentTask.segment_id == segment.id)).first()
        if task is not None and (task_is_active(task) or task.claimed_by is not None or task.lease_token is not None):
            raise TranscriptRetranscribeConflict("该片段任务正在执行，请稍后重试")
        if task is not None and (
            task.clip_id is not None
            or task.stage
            in {
                TaskStatus.REVIEWED_WAITING_ACTION,
                TaskStatus.APPROVED,
                TaskStatus.APPROVED_WAITING_RENDER,
                TaskStatus.QUEUED_FOR_RENDER,
                TaskStatus.RENDERED,
                TaskStatus.QUEUED_FOR_PUBLISH,
                TaskStatus.AWAITING_PUBLISH_CONFIRMATION,
            }
        ):
            raise TranscriptRetranscribeConflict("该片段已审核或进入成片流程，不能自动覆盖转写")

        downstream = _discardable_analysis(db, segment, task)

        if task is not None:
            task.candidate_id = None
            task.event_id = None
            task.clip_id = None
            db.add(task)
            db.flush()

        for candidate, event, memberships in downstream:
            for membership in memberships:
                db.delete(membership)
            db.flush()
            db.delete(event)
            db.flush()
            detach_hotspot_candidate(db, candidate.id)
            db.delete(candidate)
            db.flush()

        from app.analysis.source_history import withdraw_transcript

        withdraw_transcript(db, transcript)
        segment.status = SegmentStatus.RECORDED
        db.add(segment)

        if task is None:
            task = SegmentTask(
                segment_id=segment.id,
                session_id=segment.session_id,
                stage=TaskStatus.QUEUED_FOR_TRANS,
                pipeline_key=make_pipeline_key(segment.id),
                stage_key=make_stage_key(segment.id, TaskStatus.QUEUED_FOR_TRANS),
            )
        else:
            _reset_task_for_transcription(task)
        # 旧候选已撤回，仅授权该段重新分析，不沿用旧任务的原位重评或精修标记。
        task.context_json = json.dumps(
            {"reanalysis": {"reason": "manual_retranscribe", "explicit": True, "retranscribe": True}}
        )
        record_queue_entry(task)
        db.add(task)
        db.flush()
        if task.id is None:
            raise RuntimeError("重转写任务创建失败")
        from app.analysis.segment_summary import request_segment_summary

        request_segment_summary(db, segment.session_id)
        return {"task_id": task.id, "segment_id": segment.id}


def _discardable_analysis(
    db: Session, segment: RawSegment, task: SegmentTask | None
) -> list[tuple[HighlightCandidate, HighlightEvent, list[HighlightTopic]]]:
    """先核验整段归属和全部引用，任一冲突都保留原转写及所有候选。"""
    from app.db.job_store import iter_active_jobs_in_session
    from app.jobs.contracts import CANDIDATE_JOBS
    from app.recording.source_location import recorded_segment_end

    events = {e.id: e for e in db.exec(select(HighlightEvent).where(HighlightEvent.segment_id == segment.id))}
    if task is not None:
        if task.session_id != segment.session_id or (task.event_id is None) != (task.candidate_id is None):
            raise TranscriptRetranscribeConflict("任务关联不完整，不能自动重转写")
        if task.event_id is not None:
            linked = db.get(HighlightEvent, task.event_id)
            if linked is None or linked.candidate_id != task.candidate_id:
                raise TranscriptRetranscribeConflict("任务与审核事件关联不一致，不能自动重转写")
            events[linked.id] = linked

    # 与评分时的峰值归属一致。跨段热点只能随峰值所在分段撤回，仍须核验事件和任务引用。
    end = recorded_segment_end(segment)
    if segment.start_ts is not None and end is not None:
        hotspots = (
            select(HotspotEvent, HighlightEvent)
            .outerjoin(HighlightEvent, HighlightEvent.candidate_id == HotspotEvent.candidate_id)
            .where(
                HotspotEvent.session_id == segment.session_id,
                HotspotEvent.start_ts < end,
                HotspotEvent.end_ts > segment.start_ts,
                HotspotEvent.candidate_id.is_not(None),
            )
        )
        for hotspot, linked in db.exec(hotspots):
            if linked is None:
                raise TranscriptRetranscribeConflict("关联热点缺少审核事件，不能自动覆盖转写")
            if not segment.start_ts <= hotspot.peak_ts < end:
                raise TranscriptRetranscribeConflict("跨段热点的峰值不在本段，不能撤回其他分段的候选")
            events[linked.id] = linked

    candidate_ids = {e.candidate_id for e in events.values()}
    for job in iter_active_jobs_in_session(db):
        kind, payload = job["type"], job["payload"]
        event_ids = payload.get("event_ids")
        if (
            (kind in CANDIDATE_JOBS and payload["candidate_id"] in candidate_ids)
            or (kind == "editorial_reanalysis" and payload["session_id"] == segment.session_id)
            or (kind == "collection_render" and isinstance(event_ids, list) and not events.keys().isdisjoint(event_ids))
        ):
            raise TranscriptRetranscribeConflict("关联作业尚未结束，请稍后重试")

    result = []
    for event in events.values():
        candidate = db.get(HighlightCandidate, event.candidate_id)
        if (
            candidate is None
            or event.session_id != segment.session_id
            or candidate.session_id != segment.session_id
            or event.segment_id not in (None, segment.id)
        ):
            raise TranscriptRetranscribeConflict("候选与来源片段关联不一致，不能自动重转写")
        memberships = list(db.exec(select(HighlightTopic).where(HighlightTopic.event_id == event.id)))
        _assert_downstream_is_discardable(db, task, candidate, event, memberships)
        result.append((candidate, event, memberships))
    return result


def _assert_downstream_is_discardable(
    db: Session,
    task: SegmentTask | None,
    candidate: HighlightCandidate,
    event: HighlightEvent,
    memberships: list[HighlightTopic],
) -> None:
    """仅允许清理未经人工操作的待审或重分析自动落选事件。"""
    from app.clipping.approved_sources import has_approval_history
    from app.clipping.narrative import narrative_key
    from app.db.candidate_origin import is_chronicle_key
    from app.web.services.review_workflow import claim_state, decode_features, workflow

    key = candidate.dedup_hash
    # 重分析同步更新候选与事件，只有一侧落选时仍保留整段。
    rebuildable = (candidate.status, event.review_status) in {
        (CandidateStatus.PENDING, ReviewStatus.PENDING),
        (CandidateStatus.REJECTED, ReviewStatus.REJECTED),
    }
    imported = db.get(AppSetting, f"library_rebuild:review:{event.id}")
    try:
        review = workflow(event)
        protected = (
            not rebuildable
            or event.review_by != "auto"
            or event.adjusted_start_ts is not None
            or event.adjusted_end_ts is not None
            or claim_state(event)["active"]
            or review["draft"] is not None
            or review["history"]
            or db.get(AppSetting, narrative_key(candidate.session_id, candidate.id, key)) is not None
            or has_approval_history(db, candidate)
            or (imported is not None and imported.value.strip() != "[]")
            or is_chronicle_key(key)
            or key.startswith("editor:")
            or (key.startswith("library:") and ":editor:" in key)
            or "editor_selection" in decode_features(candidate.features_json)
        )
    except (ValueError, RecursionError) as exc:
        raise TranscriptRetranscribeConflict("审核或候选记录无法校验，不能自动覆盖转写") from exc
    if protected:
        raise TranscriptRetranscribeConflict(
            "候选状态不允许重建，或存在人工审核、草稿、选段或批准记录，不能自动覆盖转写"
        )
    if any(item.is_manual or item.confirmed_by_user for item in memberships):
        raise TranscriptRetranscribeConflict("该片段已有人工确认的主题归类，不能自动覆盖转写")
    topic_ids = {item.topic_id for item in memberships}
    if event.topic_id is not None:
        topic_ids.add(event.topic_id)
    for topic_id in topic_ids:
        topic = db.get(Topic, topic_id)
        if topic is None or topic.status != TopicStatus.AUTO:
            raise TranscriptRetranscribeConflict("该片段关联的主题无法自动重建，不能自动覆盖转写")
        # 人工排序的首章和自动分组的默认顺序均为零，需要检查同一主题内的其他章节。
        edited = select(HighlightTopic.id).where(
            HighlightTopic.topic_id == topic_id,
            or_(HighlightTopic.sort_order != 0, HighlightTopic.chapter_title.is_not(None)),
        )
        if db.exec(edited).first() is not None:
            raise TranscriptRetranscribeConflict("该片段关联的合集已编辑章节或排序，不能自动覆盖转写")
    if db.exec(select(ClipVariant.id).where(ClipVariant.event_id == event.id)).first() is not None:
        raise TranscriptRetranscribeConflict("该片段已经进入渲染流程，不能自动覆盖转写")
    if db.exec(select(FinalClip.id).where(FinalClip.candidate_id == candidate.id)).first() is not None:
        raise TranscriptRetranscribeConflict("该片段已经生成成片，不能自动覆盖转写")
    if db.exec(select(ThresholdFeedback.id).where(ThresholdFeedback.candidate_id == candidate.id)).first() is not None:
        raise TranscriptRetranscribeConflict("该片段已有人工审核反馈，不能自动覆盖转写")
    others = select(SegmentTask.id).where(
        or_(SegmentTask.candidate_id == candidate.id, SegmentTask.event_id == event.id)
    )
    if task is not None:
        others = others.where(SegmentTask.id != task.id)
    if db.exec(others).first() is not None:
        raise TranscriptRetranscribeConflict("候选或高光事件被其他任务引用，不能自动覆盖转写")


def _reset_task_for_transcription(task: SegmentTask) -> None:
    """清除旧阶段状态并重新排队转写，同时保留流程级幂等键。"""
    task.stage = TaskStatus.QUEUED_FOR_TRANS
    task.pipeline_key = make_pipeline_key(task.segment_id)
    task.stage_key = make_stage_key(task.segment_id, TaskStatus.QUEUED_FOR_TRANS)
    task.failed_stage = None
    task.attempts = 0
    task.next_retry_at = None
    task.last_error = None
    task.error_is_permanent = False
    task.claimed_by = None
    task.claimed_at = None
    task.heartbeat_at = None
    task.lease_token = None
    task.started_at = None
    task.completed_at = None
    task.processing_time_ms = None
    task.total_elapsed_ms = None
