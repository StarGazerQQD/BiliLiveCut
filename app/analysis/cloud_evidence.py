# ruff: noqa: D100
from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlmodel import Session, select

from app.analysis.editorial_contracts import (
    CloudEvidenceReceipt,
    CloudFrame,
    CloudKnowledgeVersion,
    EditorialReviewInputV1,
)
from app.analysis.knowledge import scope_for
from app.analysis.knowledge_search import search
from app.analysis.timeline import datetime_epoch
from app.core.cancellation import OperationCancelledError, OperationShutdownError, cancellation_requested
from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.core.process_control import ProcessCancelledError, ProcessShutdownError, run_cancellable
from app.core.runtime_settings import process_settings
from app.db.entities import HotspotEvent, RawSegment
from app.db.session import get_session
from app.models.contracts import DEEPSEEK_SEARCH_BASE_URLS
from app.recording.registered_media import TranscriptMediaError, registered_media
from app.recording.source_location import SegmentCoverage, recorded_segment_end

if TYPE_CHECKING:
    from app.analysis.llm_providers import LLMProvider


DEEPSEEK_VISION_MODELS = frozenset({"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"})


def can_receive_frames(provider: LLMProvider) -> bool:
    """识别官方视觉型号，其他兼容服务按管理员确认的路由能力处理。"""
    if provider.base_url.rstrip("/").casefold() in DEEPSEEK_SEARCH_BASE_URLS:
        return provider.model in DEEPSEEK_VISION_MODELS
    return provider.supports_image_input


@dataclass(frozen=True, slots=True)
class CloudCandidate:
    """候选范围使用同一场次时间原点；固定成片禁止带入历史背景。"""

    session: int
    origin: float
    start: float
    end: float
    point: float
    segment: int | None
    event: int | None
    transcript_and_chat: str = field(repr=False)
    allow_knowledge: bool = True
    allow_feedback: bool = False

    @classmethod
    def from_source(
        cls, source: EditorialReviewInputV1, *, fixed: bool = False, feedback: bool = True
    ) -> CloudCandidate | None:
        """把判断范围与当前证据窗口相交，优先选取其中的峰值。"""
        if source.time_origin_epoch_s is None:
            return None
        bounds = source.target.bounds
        start, end = max(bounds.start_s, source.window.start_s), min(bounds.end_s, source.window.end_s)
        if end <= start:
            return None
        point = source.target.peak_s if start <= source.target.peak_s < end else (start + end) / 2
        text = "\n".join(
            part for e in source.evidence if e.type in {"asr", "context_asr", "danmaku"} for part in e.excerpts
        )
        return cls(
            source.target.session_id,
            source.time_origin_epoch_s,
            start,
            end,
            point,
            source.target.target_id if source.target.kind == "segment" else None,
            source.target.target_id if source.target.kind == "hotspot" else None,
            text,
            not fixed,
            feedback and not fixed,
        )


@dataclass(frozen=True, slots=True)
class AttachedEvidence:
    """请求发送前的临时内容；回执只保存身份与用量。"""

    receipt: CloudEvidenceReceipt
    knowledge: list[dict[str, object]] = field(default_factory=list, repr=False)
    image: str | None = field(default=None, repr=False)
    media_identity: tuple[Path, int, int, int, int] | None = field(default=None, repr=False)


def _media_identity(path: Path) -> tuple[Path, int, int, int, int]:
    stat = path.stat()
    return path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _knowledge(db: Session, item: CloudCandidate, at: datetime) -> list[dict[str, object]]:
    from app.analysis._review_preferences import examples

    # 解释和判断使用同一组来源版本。解释排除编辑偏好后不额外补入未绑定的知识。
    preferences = examples(db, item.session, at)
    max_knowledge = 4 - len(preferences)
    if not item.allow_feedback:
        preferences = []
    try:
        scope = scope_for(db, "creator", item.session, "")
    except ValueError:
        return preferences
    matches = search(
        db,
        "",
        scope=scope,
        category="knowledge",
        decision="confirmed",
        effective_at=at,
        known_at=at,
        mentioned_in=item.transcript_and_chat,
        limit=max_knowledge,
    )
    return preferences + [
        {"entry": row.entry, "sequence": row.sequence, "topic": row.statement.topic, "background": row.statement.body}
        for row in matches.items
    ]


def _locate(db: Session, item: CloudCandidate, at: datetime) -> tuple[int, Path, float, float] | None:
    from app.analysis.editorial_evidence import hotspot_source_segment

    owner = item.segment
    if item.event is not None:
        event = db.get(HotspotEvent, item.event)
        if event is None or event.session_id != item.session:
            return None
        owner = hotspot_source_segment(db, event)
    instant = at.replace(tzinfo=None)
    query = select(RawSegment).where(RawSegment.session_id == item.session, RawSegment.start_ts <= instant)
    if owner is not None:
        query = query.where(RawSegment.id == owner)
    else:
        query = query.where((RawSegment.end_ts.is_(None)) | (RawSegment.end_ts > instant))
    rows = db.exec(query).all()
    coverage = SegmentCoverage(item.session, rows, datetime.fromtimestamp(item.origin, UTC))
    location = coverage.locate("cloud-frame", at, at, time_basis="recording", owner=owner)
    if location.status != "located" or len(location.spans) != 1:
        return None
    span = location.spans[0]
    if span.segment_id is None or span.source_start_s is None or (owner is not None and owner != span.segment_id):
        return None
    segment = coverage.by_id[span.segment_id]
    end = recorded_segment_end(segment)
    if segment.start_ts is None or end is None or datetime_epoch(at) >= datetime_epoch(end):
        return None
    return span.segment_id, registered_media(db, segment), span.source_start_s, datetime_epoch(segment.start_ts)


def source_identity(db: Session, candidate: CloudCandidate | None) -> str | None:
    """按当前候选绑定知识修订和登记媒体身份，复核过程不解码画面。"""
    if candidate is None or not (settings.editorial_cloud_frames_enabled or settings.editorial_cloud_knowledge_enabled):
        return None
    at = datetime.fromtimestamp(candidate.origin + candidate.point, UTC)
    identity: dict[str, object] = {}
    if candidate.allow_knowledge and settings.editorial_cloud_knowledge_enabled:
        identity["knowledge"] = [(row["entry"], row["sequence"]) for row in _knowledge(db, candidate, at)]
    if settings.editorial_cloud_frames_enabled:
        from app.analysis.editorial_review_sources import media_file_identity

        try:
            located = _locate(db, candidate, at)
        except (OSError, TranscriptMediaError):
            located = None
        identity["media"] = None
        if located is not None:
            identifier, _, offset, origin = located
            row = db.get(RawSegment, identifier)
            if row is not None:
                identity["media"] = [
                    identifier,
                    row.file_path,
                    offset,
                    origin,
                    str(recorded_segment_end(row)),
                    media_file_identity(row),
                ]
    return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def bind_source(db: Session, source: EditorialReviewInputV1) -> EditorialReviewInputV1:
    """只在启用附加材料时将本地身份写入编辑快照。"""
    digest = source_identity(db, CloudCandidate.from_source(source))
    return source.model_copy(update={"cloud_source_sha256": digest}) if digest is not None else source


def sample_frame(path: Path, offset: float) -> tuple[bytes, float] | None:
    """读取首个符合定位的实际视频帧，从同一解码过程取得其展示时间。"""
    container = {
        ".mp4": "mov",
        ".mov": "mov",
        ".m4s": "mov",
        ".ts": "mpegts",
        ".flv": "flv",
        ".mkv": "matroska",
        ".webm": "matroska",
    }.get(path.suffix.casefold())
    if container is None:
        return None
    before = path.stat()
    result = run_cancellable(
        [
            settings.ffmpeg_path,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "info",
            "-ss",
            f"{offset:.6f}",
            "-copyts",
            "-start_at_zero",
            "-protocol_whitelist",
            "file,pipe",
            "-f",
            container,
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-vf",
            "scale=480:360:force_original_aspect_ratio=decrease,showinfo",
            "-frames:v",
            "1",
            "-c:v",
            "mjpeg",
            "-q:v",
            "5",
            "-f",
            "image2pipe",
            "pipe:1",
        ],
        capture_output=True,
        timeout=10,
        cancel_check=cancellation_requested,
    )
    after = path.stat()
    if result.returncode or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        return None
    match = re.search(rb"\[Parsed_showinfo_\d+[^\]]*\]\s+n:\s*0\s+pts:\s*-?\d+\s+pts_time:([-+\d.eE]+)", result.stderr)
    jpeg = result.stdout
    if not match or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9") or len(jpeg) > 262144:
        return None
    timestamp = float(match[1])
    return (jpeg, timestamp) if math.isfinite(timestamp) and timestamp >= 0 else None


def prepare(candidate: CloudCandidate | None, provider: LLMProvider) -> AttachedEvidence | None:
    """每个实际路由独立选材，纯文本或关闭时不会抽帧。"""
    if candidate is None or not (settings.editorial_cloud_frames_enabled or settings.editorial_cloud_knowledge_enabled):
        return None
    current = process_settings()
    frames_enabled = settings.editorial_cloud_frames_enabled and current.editorial_cloud_frames_enabled
    knowledge_enabled = (
        candidate.allow_knowledge
        and settings.editorial_cloud_knowledge_enabled
        and current.editorial_cloud_knowledge_enabled
    )
    at = datetime.fromtimestamp(candidate.origin + candidate.point, UTC)
    knowledge: list[dict[str, object]] = []
    if knowledge_enabled:
        with get_session() as db:
            knowledge = _knowledge(db, candidate, at)
    receipt = CloudEvidenceReceipt(
        frame_status="disabled",
        knowledge=[CloudKnowledgeVersion(entry=k["entry"], sequence=k["sequence"]) for k in knowledge],
        knowledge_token_upper_bound=len(json.dumps(knowledge, ensure_ascii=False, separators=(",", ":")).encode())
        if knowledge
        else 0,
    )
    if not frames_enabled:
        return AttachedEvidence(receipt, knowledge)
    if not can_receive_frames(provider):
        return AttachedEvidence(receipt.model_copy(update={"frame_status": "unsupported"}), knowledge)
    with media_reference_scope():
        try:
            with get_session() as db:
                location = _locate(db, candidate, at)
            if location is None:
                return AttachedEvidence(receipt.model_copy(update={"frame_status": "missing"}), knowledge)
            segment, path, offset, segment_origin = location
            identity = _media_identity(path)
            frame = sample_frame(path, offset)
            if frame is not None:
                actual = datetime.fromtimestamp(segment_origin + frame[1], UTC)
                with get_session() as db:
                    verified = _locate(db, candidate, actual)
                if verified is None or verified[:2] != (segment, path) or verified[3] != segment_origin:
                    return AttachedEvidence(receipt.model_copy(update={"frame_status": "out_of_range"}), knowledge)
        except ProcessShutdownError as exc:
            raise OperationShutdownError("服务关闭，中止候选画面定位") from exc
        except ProcessCancelledError as exc:
            raise OperationCancelledError("候选画面定位已取消") from exc
        except subprocess.TimeoutExpired:
            return AttachedEvidence(receipt.model_copy(update={"frame_status": "timeout"}), knowledge)
        except (TranscriptMediaError, FileNotFoundError):
            return AttachedEvidence(receipt.model_copy(update={"frame_status": "missing"}), knowledge)
        except OSError:
            return AttachedEvidence(receipt.model_copy(update={"frame_status": "decode_failed"}), knowledge)
    if frame is None:
        return AttachedEvidence(receipt.model_copy(update={"frame_status": "decode_failed"}), knowledge)
    jpeg, file_time = frame
    session_time = segment_origin - candidate.origin + file_time
    if not candidate.start <= session_time < candidate.end:
        return AttachedEvidence(receipt.model_copy(update={"frame_status": "out_of_range"}), knowledge)
    metadata = CloudFrame(
        session_id=candidate.session,
        segment_id=segment,
        file_seconds=file_time,
        session_seconds=session_time,
        sha256=hashlib.sha256(jpeg).hexdigest(),
    )
    return AttachedEvidence(
        receipt.model_copy(update={"frame_status": "attached", "frame": metadata}),
        knowledge,
        "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii"),
        identity,
    )


def permitted(attachment: AttachedEvidence, candidate: CloudCandidate) -> bool:
    """抽帧期间可能撤销授权或修订知识，发出请求前再次核对。"""
    current = process_settings()
    if attachment.image:
        frame = attachment.receipt.frame
        if not current.editorial_cloud_frames_enabled or frame is None:
            return False
        try:
            at = datetime.fromtimestamp(candidate.origin + frame.session_seconds, UTC)
            with get_session() as db:
                verified = _locate(db, candidate, at)
            if verified is None:
                return False
            segment, path, _, segment_origin = verified
            if (
                segment != frame.segment_id
                or segment_origin - candidate.origin + frame.file_seconds != frame.session_seconds
                or _media_identity(path) != attachment.media_identity
            ):
                return False
        except (OSError, TranscriptMediaError):
            return False
    if not attachment.knowledge:
        return True
    if not current.editorial_cloud_knowledge_enabled:
        return False
    at = datetime.fromtimestamp(candidate.origin + candidate.point, UTC)
    with get_session() as db:
        return _knowledge(db, candidate, at) == attachment.knowledge
