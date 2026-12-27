# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
import re
import sys
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlmodel import Session, select

from app.analysis.editorial_contracts import (
    CONTEXT_SECONDS,
    EVIDENCE_MAX_BYTES,
    EVIDENCE_MAX_CHARS,
    EXCERPT_MAX_CHARS,
    EXPANDED_CONTEXT_SECONDS,
    ContextDirection,
    EditorialEvidence,
    EditorialReviewInputV1,
    EditorialTarget,
    EvidenceDetail,
    EvidenceState,
    EvidenceType,
    SpeakerTurn,
    TimeRange,
)
from app.analysis.speaker_turns import clip_turns, stored_turns
from app.analysis.timeline import datetime_epoch
from app.analysis.transcript_windows import TranscriptWindowCache, extract_transcript_window
from app.analysis.transcription.content import refined_transcript_text
from app.analysis.transcription.quality import assess_transcript_quality
from app.analysis.transcription.timing import stored_sentences
from app.db.entities import HighlightEvent, HotspotEvent, RawSegment, RecordingSession, Transcript
from app.recording.source_location import SegmentCoverage, SourceLocation

EVIDENCE_POLICY_VERSION = "bounded-evidence-v8-source-context"
AUDIENCE_PROFILE = "面向不了解该场次前后经过的普通观众，证据不足时保留人工复核。"
PREFERENCE_VERSION = "general-audience-v1"
_TYPES = {"asr", "context_asr", "danmaku", "audio", "sensevoice", "trend", "visual"}
_STATES = {"available", "degraded", "missing", "disabled", "error", "pending"}


class EvidenceContextUnavailable(ValueError):
    """记录中没有覆盖峰值的连续录制范围，不能生成虚假输入窗口。"""


def _text(value: object, limit: int) -> str:
    return re.sub(r"\s+", " ", value).strip()[:limit] if isinstance(value, str) else ""


def _object(raw: str | None) -> dict[str, object]:
    value = json.loads(raw or "{}")
    if not isinstance(value, dict):
        raise ValueError("持久化证据必须是 JSON 对象")
    return value


def _identity(value: object, prefix: str) -> str:
    text = _text(value, 257)
    if text and len(text) <= 256 and not re.search(r"[\s\x00-\x1f\x7f]", text):
        return text
    return f"{prefix}:{hashlib.sha256(str(value).encode()).hexdigest()[:24]}"


def _detail(raw: Mapping[str, object]) -> EvidenceDetail:
    detail = raw.get("detail")
    detail = detail if isinstance(detail, Mapping) else {}
    metrics = raw.get("metrics")
    metrics = metrics if isinstance(metrics, Mapping) else {}
    selected: dict[str, float] = {}
    for key, value in metrics.items():
        if len(selected) >= 24:
            break
        if (
            isinstance(key, str)
            and 0 < len(key) <= 64
            and type(value) in {int, float}
            and -sys.float_info.max <= value <= sys.float_info.max
        ):
            selected[key] = float(value)
    quality = detail.get("quality")
    state = quality.get("state") if isinstance(quality, Mapping) else None
    segment_id = detail.get("segment_id")
    return EvidenceDetail(
        segment_id=segment_id if type(segment_id) is int and segment_id > 0 else None,
        backend=_text(detail.get("backend"), 128) or None,
        model=_text(detail.get("model_id"), 256) or None,
        quality=_text(state, 240) or None,
        metrics=selected,
    )


def _role(start: float, end: float, bounds: TimeRange) -> str:
    if end <= bounds.start_s:
        return "before"
    if start >= bounds.end_s:
        return "after"
    if start >= bounds.start_s and end <= bounds.end_s:
        return "event"
    return "mixed"


def _timing(raw: Mapping[str, object], origin: float, window: TimeRange, bounds: TimeRange) -> dict[str, object] | None:
    start, end = raw.get("start_ts"), raw.get("end_ts")
    if start is None and end is None:
        return dict(start_s=None, end_s=None, timing_precision="unknown", context_role="unknown")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    try:
        lower = datetime_epoch(datetime.fromisoformat(start)) - origin
        upper = datetime_epoch(datetime.fromisoformat(end)) - origin
    except ValueError:
        return None
    # 已有文本没有内部时间定位，不能截取时间却保留范围外正文。
    if lower < window.start_s or upper > window.end_s or upper < lower:
        return None
    return dict(start_s=lower, end_s=upper, timing_precision="event", context_role=_role(lower, upper, bounds))


def _speaker_turns(raw: object, lower: float, upper: float, zero: float) -> list[SpeakerTurn]:
    return [
        SpeakerTurn(speaker=t["speaker"], start_s=t["start"], end_s=t["end"])
        for t in clip_turns(raw, lower, upper, zero)[:64]
    ]


def _window_words(
    raw: dict[str, object], origin: float, window: TimeRange, bounds: TimeRange
) -> tuple[str, dict[str, object], list[SpeakerTurn]] | None:
    """将局部识别的实际词时间转换为场次秒，只引用完整位于输入范围内的词。"""
    detail = raw.get("detail")
    if raw.get("type") != "asr" or not isinstance(detail, dict):
        return None
    timing = detail.get("asr_timing")
    if not isinstance(timing, dict) or timing.get("scope") != "hotspot_window":
        return None
    if (
        timing.get("coordinate") != "source_segment_seconds"
        or timing.get("precision") != "word"
        or not timing.get("words")
    ):
        return None
    offset, end, utc_start = detail.get("start_offset_s"), detail.get("end_offset_s"), raw.get("start_ts")
    if not isinstance(utc_start, str) or type(offset) not in {float, int} or type(end) not in {float, int}:
        return None
    try:
        zero = datetime_epoch(datetime.fromisoformat(utc_start)) - origin - offset
        selected = extract_transcript_window(
            "",
            None,
            decoded_words=timing["words"],
            start_s=max(offset, window.start_s - zero),
            end_s=min(end, window.end_s - zero),
            duration_s=end,
            whole_words_only=True,
        )
    except ValueError:
        return None
    if not selected.words or not selected.text:
        return None
    lower = zero + min(float(word["start"]) for word in selected.words)
    upper = zero + max(float(word["end"]) for word in selected.words)
    return (
        selected.text,
        dict(start_s=lower, end_s=upper, timing_precision="word", context_role=_role(lower, upper, bounds)),
        _speaker_turns(timing.get("speakers"), lower, upper, zero),
    )


def hotspot_source_segment(db: Session, event: HotspotEvent) -> int | None:
    """读取该热点候选实际登记的原片；候选生成前可能尚未指定。"""
    if event.candidate_id is None:
        return None
    return db.exec(
        select(HighlightEvent.segment_id).where(
            HighlightEvent.session_id == event.session_id, HighlightEvent.candidate_id == event.candidate_id
        )
    ).first()


def _source_window(media: SegmentCoverage, origin: float, window: TimeRange, owner: int | None) -> SourceLocation:
    return media.locate(
        "editorial",
        datetime.fromtimestamp(origin + window.start_s, UTC),
        datetime.fromtimestamp(origin + window.end_s, UTC),
        owner=owner,
        time_basis="editorial_window",
        allow_media=False,
    )


def asr_source_matches(
    media: SegmentCoverage, origin: float, lower: float, upper: float, owner: int | None, segment_id: int | None
) -> bool:
    """历史摘录仅在归属明确时复用；未登记来源的摘录不能跨过同时间的重叠录像。"""
    location = media.locate(
        "asr",
        datetime.fromtimestamp(origin + lower, UTC),
        datetime.fromtimestamp(origin + upper, UTC),
        owner=owner if segment_id is not None else None,
        time_basis="editorial_window",
        allow_media=False,
    )
    return location.status == "located" and all(
        segment_id is None or span.segment_id == segment_id for span in location.spans
    )


def _recording_ranges(media: SegmentCoverage, origin: float) -> list[TimeRange]:
    merged: list[tuple[float, float]] = []
    for begin, limit, _ in media.intervals:
        start, end = begin - origin, limit - origin
        if start < 0 or end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return [TimeRange(start_s=start, end_s=end) for start, end in merged]


def _context_window(
    db: Session,
    media: SegmentCoverage,
    origin: float,
    window: TimeRange,
    bounds: TimeRange,
    limit: int,
    *,
    owner: int | None,
) -> tuple[list[EditorialEvidence], bool]:
    result: list[EditorialEvidence] = []
    location = _source_window(media, origin, window, owner)
    truncated = location.status != "located"
    sections = media.sections(location)
    counts = Counter(section.segment.id for section in sections)
    word_cache = TranscriptWindowCache()
    for section in sections:
        segment = section.segment
        assert segment.start_ts is not None
        if len(result) >= 128:
            truncated = True
            break
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == segment.id)).first()
        if transcript is None:
            continue
        # 先在原片的微秒时钟上加偏移，再换算成与窗口相同的场次秒。
        lower = max(window.start_s, datetime_epoch(segment.start_ts + timedelta(seconds=section.start_s)) - origin)
        upper = min(window.end_s, datetime_epoch(segment.start_ts + timedelta(seconds=section.end_s)) - origin)
        identity = f"transcript:{transcript.id or segment.id}"
        if counts[segment.id] > 1:
            identity += f":{section.start_s:.6f}-{section.end_s:.6f}"
        timing: dict[str, object] = dict(start_s=None, end_s=None, timing_precision="unknown", context_role="unknown")
        problem = None
        try:
            selected = extract_transcript_window(
                transcript.final_text,
                transcript.words_json,
                start_s=section.start_s,
                end_s=section.end_s,
                duration_s=section.file_duration,
                word_cache=word_cache if counts[segment.id] > 1 else None,
                whole_words_only=True,
                sentences=stored_sentences(transcript.auxiliary_json),
            )
        except ValueError:
            selected = None
            problem = "词级时间数据无效，未采用比例裁剪文本"
        text = ""
        if selected is not None and (selected.words or selected.sentences):
            ranges = [(float(word["start"]), float(word["end"])) for word in selected.words]
            ranges.extend((sentence["start"], sentence["end"]) for sentence in selected.sentences)
            first, last = min(a for a, _ in ranges), max(b for _, b in ranges)
            if section.start_s <= first <= last <= section.end_s:
                word_start = max(lower, datetime_epoch(segment.start_ts + timedelta(seconds=first)) - origin)
                word_end = min(upper, datetime_epoch(segment.start_ts + timedelta(seconds=last)) - origin)
                text = (
                    selected.text if selected.words else "\n".join(sentence["text"] for sentence in selected.sentences)
                )
                timing = dict(
                    start_s=word_start,
                    end_s=word_end,
                    timing_precision="sentence" if selected.sentences else "word",
                    context_role=_role(word_start, word_end, bounds),
                )
            else:
                problem = "词条跨越输入窗口边界，无法精确定位窗口内全文"
        elif (
            selected is not None
            and not selected.precise
            and section.start_s == 0
            and section.end_s == round(section.file_duration, 6)
        ):
            text = refined_transcript_text(transcript) or transcript.final_text or ""
            timing = dict(
                start_s=lower, end_s=upper, timing_precision="segment", context_role=_role(lower, upper, bounds)
            )
        elif problem is None:
            problem = "缺少词级时间，无法定位局部窗口文本"
        speakers = []
        if (
            text
            and len(text) <= limit
            and isinstance(timing["start_s"], (int, float))
            and isinstance(timing["end_s"], (int, float))
        ):
            speakers = _speaker_turns(
                stored_turns(transcript.auxiliary_json),
                timing["start_s"],
                timing["end_s"],
                datetime_epoch(segment.start_ts) - origin,
            )
        truncated = truncated or len(text) > limit
        text = _text(text, limit)
        quality = assess_transcript_quality(text) if text else None
        result.append(
            EditorialEvidence(
                evidence_id=identity,
                type="context_asr",
                state=("available" if quality.usable else "degraded") if quality is not None else "missing",
                excerpts=[text] if text else [],
                detail=EvidenceDetail(
                    segment_id=segment.id,
                    speaker_turns=speakers if text else [],
                    quality=problem or ("可用转写" if quality and quality.usable else "转写质量较低"),
                ),
                **timing,
            )
        )
    return result, truncated


def fixed_clip_transcripts(
    db: Session, media: SegmentCoverage, origin: float, bounds: TimeRange, owner: int | None
) -> tuple[list[EditorialEvidence], bool]:
    """重新读取成片范围内的转写，仅保留实际可定位的摘录。"""
    items, truncated = _context_window(db, media, origin, bounds, bounds, EXCERPT_MAX_CHARS, owner=owner)
    return [item for item in items if item.excerpts and item.start_s is not None and item.end_s is not None], truncated


def _context(
    db: Session,
    media: SegmentCoverage,
    origin: float,
    window: TimeRange,
    bounds: TimeRange,
    limit: int,
    owner: int | None,
) -> tuple[list[EditorialEvidence], bool]:
    """保留完整上下文，同时提供能精确定位的片内、前文和后文摘录。"""
    result, truncated = _context_window(db, media, origin, window, bounds, limit, owner=owner)
    for item in list(result):
        if item.timing_precision not in {"sentence", "word"} or item.context_role != "mixed":
            continue
        if item.start_s is None or item.end_s is None:
            continue
        for role, lower, upper in (
            ("before", window.start_s, min(window.end_s, bounds.start_s)),
            ("event", max(window.start_s, bounds.start_s), min(window.end_s, bounds.end_s)),
            ("after", max(window.start_s, bounds.end_s), window.end_s),
        ):
            lower, upper = max(lower, item.start_s), min(upper, item.end_s)
            if upper <= lower:
                continue
            parts, limited = _context_window(
                db, media, origin, TimeRange(start_s=lower, end_s=upper), bounds, limit, owner=owner
            )
            truncated = truncated or limited
            result.extend(
                part.model_copy(update={"evidence_id": f"{item.evidence_id}:{role}"})
                for part in parts
                if part.detail.segment_id == item.detail.segment_id
                and part.timing_precision in {"sentence", "word"}
                and part.excerpts
            )
    return result, truncated


def build_event_input(
    db: Session,
    event: HotspotEvent,
    *,
    context_s: float,
    max_evidence_chars: int,
    max_excerpt_chars: int,
    context_direction: ContextDirection | None = None,
) -> EditorialReviewInputV1:
    """从现有录制元数据和证据构造有界输入，保留缺失时间和录制缺口。"""
    session = db.get(RecordingSession, event.session_id)
    if session is None or event.id is None:
        raise EvidenceContextUnavailable("事件缺少有效录制场次")
    segments = list(
        db.exec(select(RawSegment).where(RawSegment.session_id == event.session_id).order_by(RawSegment.seq)).all()
    )
    # 回放或缓存流的媒体可能早于应用启动；显式保留真实时间原点，不移动业务记录。
    origin = min(
        [
            datetime_epoch(session.started_at),
            *(datetime_epoch(item.start_ts) for item in segments if item.start_ts is not None),
        ]
    )
    raw_start = datetime_epoch(event.start_ts) - origin
    end = datetime_epoch(event.end_ts) - origin
    peak = datetime_epoch(event.peak_ts) - origin
    if peak < 0 or end <= 0:
        raise EvidenceContextUnavailable("事件峰值不在已记录的场次时间内")
    bounds = TimeRange(start_s=max(0.0, raw_start), end_s=end)
    media = SegmentCoverage(event.session_id, segments, session.started_at)
    owner = hotspot_source_segment(db, event)
    ranges = _recording_ranges(media, origin)
    block = next((item for item in ranges if item.start_s <= peak < item.end_s), None)
    if block is None:
        raise EvidenceContextUnavailable("峰值不在任何已记录的连续录制范围")
    window = TimeRange(
        start_s=max(block.start_s, bounds.start_s - (CONTEXT_SECONDS if context_direction == "after" else context_s)),
        end_s=min(block.end_s, bounds.end_s + (CONTEXT_SECONDS if context_direction == "before" else context_s)),
    )
    evidence: list[EditorialEvidence] = []
    complete_event = raw_start >= 0 and window.contains(bounds)
    truncated = not complete_event
    raw_items = _object(event.evidence_json).get("items", [])
    if not isinstance(raw_items, list):
        raise ValueError("事件证据 items 必须为数组")
    truncated = truncated or len(raw_items) > 128
    for index, raw in enumerate(raw_items[:128]):
        if not isinstance(raw, dict) or raw.get("type") not in _TYPES:
            continue
        aligned = _window_words(raw, origin, window, bounds)
        timing = aligned[1] if aligned is not None else _timing(raw, origin, window, bounds)
        if timing is None:
            truncated = True
            continue
        if not complete_event and timing["timing_precision"] == "unknown":
            # 聚合证据不能定位到连续块内部，保留它会把缺口外内容混入输入。
            continue
        detail = _detail(raw)
        if raw["type"] in {"asr", "context_asr"}:
            lower, upper = timing["start_s"], timing["end_s"]
            if not asr_source_matches(
                media,
                origin,
                lower if isinstance(lower, (float, int)) else bounds.start_s,
                upper if isinstance(upper, (float, int)) else bounds.end_s,
                owner,
                detail.segment_id,
            ):
                continue
        state = detail.quality or raw.get("state") or "available"
        score = raw.get("score", detail.metrics.get("score"))
        if not detail.quality and not raw.get("state") and raw["type"] in {"asr", "context_asr"}:
            if type(score) in {int, float} and score < 0.5:
                state = "missing" if score <= 0 else "degraded"
        state = "missing" if state == "unavailable" else state
        if state not in _STATES:
            state = "degraded"
        values = [aligned[0]] if aligned is not None else raw.get("excerpts", [])
        if isinstance(values, list):
            truncated = (
                truncated
                or len(values) > 8
                or any(isinstance(item, str) and len(item) > max_excerpt_chars for item in values[:8])
            )
        texts = (
            [_text(item, min(max_excerpt_chars, EXCERPT_MAX_CHARS)) for item in values[:8]]
            if isinstance(values, list)
            else []
        )
        texts = [item for item in texts if item][:8] if state in {"available", "degraded"} else []
        if aligned and texts and len(aligned[0]) <= min(max_excerpt_chars, EXCERPT_MAX_CHARS):
            detail = detail.model_copy(update={"speaker_turns": aligned[2]})
        if not texts and not detail.metrics and state in {"available", "degraded"}:
            state = "missing"
        evidence.append(
            EditorialEvidence(
                evidence_id=_identity(raw.get("id"), f"hotspot:{event.id}:{index}"),
                type=cast("EvidenceType", raw["type"]),
                state=cast("EvidenceState", state),
                excerpts=texts,
                detail=detail,
                **timing,
            )
        )
    existing = {text.casefold() for item in evidence for text in item.excerpts}
    # 已保存来源的正文沿用其状态和时间过滤结果，不能重新降为 unknown 绕过边界。
    existing.update(
        _text(text, min(max_excerpt_chars, EXCERPT_MAX_CHARS)).casefold()
        for raw in raw_items
        if isinstance(raw, dict) and raw.get("type") in {"asr", "context_asr"} and isinstance(raw.get("excerpts"), list)
        for text in raw["excerpts"]
        if isinstance(text, str)
    )
    event_text = _text(event.transcript_text, min(max_excerpt_chars, EXCERPT_MAX_CHARS))
    truncated = truncated or bool(event.transcript_text and len(event.transcript_text) > max_excerpt_chars)
    if (
        complete_event
        and event_text
        and event_text.casefold() not in existing
        and asr_source_matches(media, origin, bounds.start_s, bounds.end_s, owner, None)
    ):
        quality = assess_transcript_quality(event_text)
        evidence.append(
            EditorialEvidence(
                evidence_id=f"hotspot:{event.id}:event_asr",
                type="asr",
                state="available" if quality.usable else "degraded",
                start_s=None,
                end_s=None,
                timing_precision="unknown",
                context_role="unknown",
                excerpts=[event_text],
            )
        )
    context, context_truncated = _context(db, media, origin, window, bounds, max_excerpt_chars, owner)
    evidence.extend(context)
    truncated = truncated or context_truncated
    representatives = json.loads(event.representative_danmaku_json or "[]")
    if not isinstance(representatives, list):
        raise ValueError("代表弹幕必须为数组")
    truncated = truncated or len(representatives) > 128
    for index, raw in enumerate(representatives[:128] if complete_event else []):
        if not isinstance(raw, dict) or not (text := _text(raw.get("text"), min(max_excerpt_chars, EXCERPT_MAX_CHARS))):
            continue
        count = raw.get("count")
        truncated = truncated or len(raw["text"]) > max_excerpt_chars
        evidence.append(
            EditorialEvidence(
                evidence_id=f"hotspot:{event.id}:danmaku:{index}",
                type="danmaku",
                state="available",
                start_s=None,
                end_s=None,
                timing_precision="unknown",
                context_role="unknown",
                excerpts=[text],
                detail=EvidenceDetail(
                    count=count if type(count) is int and count >= 0 else None, role=_text(raw.get("role"), 64) or None
                ),
            )
        )
    # 优先保留实际文字和事件证据；完整序列化大小包含全部详情与时间字段。
    evidence.sort(
        key=lambda item: (not bool(item.excerpts), item.context_role != "event", item.context_role != "mixed")
    )
    selected: list[EditorialEvidence] = []
    used: set[str] = set()
    remaining = max_evidence_chars
    base = dict(
        time_origin_epoch_s=origin,
        target=EditorialTarget(
            kind="hotspot",
            session_id=event.session_id,
            target_id=event.id,
            target_key=_identity(event.event_key, "event"),
            bounds=bounds,
            peak_s=peak,
        ),
        window=window,
        recording_ranges=[window],
        truncated=truncated,
        audience_profile=AUDIENCE_PROFILE,
        preference_version=PREFERENCE_VERSION,
    )
    serialized_base = EditorialReviewInputV1(**base, evidence=[]).model_dump(mode="json")
    for item in evidence:
        if item.evidence_id in used:
            continue
        used.add(item.evidence_id)
        length = sum(map(len, item.excerpts))
        tentative = dict(
            serialized_base, truncated=True, evidence=[part.model_dump(mode="json") for part in [*selected, item]]
        )
        if (
            len(selected) >= 128
            or length > remaining
            or len(json.dumps(tentative, ensure_ascii=False).encode()) > EVIDENCE_MAX_BYTES
        ):
            base["truncated"] = True
            continue
        remaining -= length
        selected.append(item)
    from app.analysis.cloud_evidence import bind_source

    return bind_source(db, EditorialReviewInputV1(**base, evidence=selected))


def build_segment_input(
    db: Session,
    segment_id: int,
    *,
    start_ts: datetime,
    end_ts: datetime,
    peak_ts: datetime,
    metrics: Mapping[str, float],
    danmaku: list[dict[str, object]],
    context_direction: ContextDirection | None = None,
) -> EditorialReviewInputV1:
    """旧分段使用真实连续录制和精确文本，复用统一证据契约。"""
    segment = db.get(RawSegment, segment_id)
    session = db.get(RecordingSession, segment.session_id) if segment is not None else None
    if segment is None or session is None:
        raise EvidenceContextUnavailable("分段或场次不存在")
    segments = list(db.exec(select(RawSegment).where(RawSegment.session_id == session.id)).all())
    origin = min(
        [
            datetime_epoch(session.started_at),
            *(datetime_epoch(item.start_ts) for item in segments if item.start_ts is not None),
        ]
    )
    bounds = TimeRange(start_s=datetime_epoch(start_ts) - origin, end_s=datetime_epoch(end_ts) - origin)
    peak = datetime_epoch(peak_ts) - origin
    media = SegmentCoverage(session.id, segments, session.started_at)
    block = next((item for item in _recording_ranges(media, origin) if item.start_s <= peak < item.end_s), None)
    if block is None:
        raise EvidenceContextUnavailable("分段峰值没有连续录制范围")
    window = TimeRange(
        start_s=max(
            block.start_s,
            bounds.start_s - (EXPANDED_CONTEXT_SECONDS if context_direction in {"before", "both"} else CONTEXT_SECONDS),
        ),
        end_s=min(
            block.end_s,
            bounds.end_s + (EXPANDED_CONTEXT_SECONDS if context_direction in {"after", "both"} else CONTEXT_SECONDS),
        ),
    )
    evidence, truncated = _context(db, media, origin, window, bounds, EXCERPT_MAX_CHARS, segment_id)
    for kind, names in (("audio", {"volume"}), ("danmaku", {"danmaku", "danmaku_sentiment"})):
        selected = {name: float(value) for name, value in metrics.items() if name in names}
        if selected:
            evidence.append(
                EditorialEvidence(
                    evidence_id=f"segment:{segment_id}:{kind}",
                    type=kind,
                    state="available",
                    start_s=None,
                    end_s=None,
                    timing_precision="unknown",
                    context_role="unknown",
                    excerpts=[],
                    detail=EvidenceDetail(metrics=selected),
                )
            )
    for index, item in enumerate(danmaku[:32] if window.contains(bounds) else []):
        if not (text := _text(item.get("text"), EXCERPT_MAX_CHARS)):
            continue
        evidence.append(
            EditorialEvidence(
                evidence_id=f"segment:{segment_id}:danmaku:{index}",
                type="danmaku",
                state="available",
                start_s=None,
                end_s=None,
                timing_precision="unknown",
                context_role="unknown",
                excerpts=[text],
            )
        )
    source = EditorialReviewInputV1(
        time_origin_epoch_s=origin,
        target=EditorialTarget(
            kind="segment",
            session_id=session.id,
            target_id=segment_id,
            target_key=f"segment:{segment_id}:{peak:.6f}",
            bounds=bounds,
            peak_s=peak,
        ),
        window=window,
        recording_ranges=[window],
        truncated=truncated or not window.contains(bounds),
        audience_profile=AUDIENCE_PROFILE,
        preference_version=PREFERENCE_VERSION,
        evidence=[],
    )
    selected_evidence: list[EditorialEvidence] = []
    remaining = EVIDENCE_MAX_CHARS
    for item in evidence:
        length = sum(map(len, item.excerpts))
        if len(selected_evidence) >= 128 or length > remaining:
            source = source.model_copy(update={"truncated": True})
            continue
        serialized = dict(
            source.model_dump(mode="json"),
            evidence=[part.model_dump(mode="json") for part in [*selected_evidence, item]],
        )
        if len(json.dumps(serialized, ensure_ascii=False).encode()) > EVIDENCE_MAX_BYTES:
            source = source.model_copy(update={"truncated": True})
            continue
        selected_evidence.append(item)
        remaining -= length
    from app.analysis.cloud_evidence import bind_source

    return bind_source(db, EditorialReviewInputV1.model_validate(dict(source.model_dump(), evidence=selected_evidence)))
