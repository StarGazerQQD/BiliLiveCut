# ruff: noqa: D100
from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, TypedDict

from app.analysis.speaker_turns import clip_turns
from app.analysis.timeline import datetime_epoch
from app.analysis.transcript_windows import full_text_precision

if TYPE_CHECKING:
    from app.analysis.transcription.models import ASRTranscriptResult
    from app.db.entities import RawSegment


class SentenceSpan(TypedDict):
    """引擎直接定位的语句，时间相对于源分段文件起点。"""

    text: str
    start: float
    end: float


def segment_clock_duration(segment: RawSegment) -> float | None:
    """计算登记时钟的微秒级时长，供转写任务恢复窗口边界。"""
    if segment.start_ts is None or segment.end_ts is None:
        return None
    origin = datetime.fromtimestamp(datetime_epoch(segment.start_ts), UTC)
    limit = datetime.fromtimestamp(datetime_epoch(segment.end_ts), UTC)
    return (limit - origin).total_seconds()


def full_segment_timing(
    result: ASRTranscriptResult, duration: float | None, text: str
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """两种整段转写入口共享同一套源文件时间与精度判定。"""
    duration = next((d for d in (result.audio_duration, duration) if d and math.isfinite(d) and d > 0), None)
    return asr_timing(result, "full_segment", 0.0, duration, text=text)


def asr_timing(
    result: ASRTranscriptResult,
    scope: Literal["full_segment", "hotspot_window"],
    start: float,
    end: float | None,
    *,
    text: str | None = None,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """将本次解码输入的时间映射到源文件。估算的整块范围只提供段级证据。"""
    duration = end - start if end is not None else None
    words = []
    sentences: list[SentenceSpan] = []
    for segment in result.segments:
        for word in segment.words:
            if (
                word.word.strip()
                and 0 <= word.start <= word.end
                and math.isfinite(word.end)
                and (duration is None or word.end <= duration)
            ):
                words.append({"w": word.word, "start": start + word.start, "end": start + word.end})
        if (
            segment.metadata.get("timestamp_source") == "provider"
            and segment.text.strip()
            and 0 <= segment.start < segment.end
            and math.isfinite(segment.end)
            and (duration is None or segment.end <= duration)
        ):
            sentences.append({"text": segment.text.strip(), "start": start + segment.start, "end": start + segment.end})
    current_text = text if text is not None else result.final_text or result.text
    if result.aligned_words and not words:
        if "".join(w.word for w in result.aligned_words) == current_text and all(
            0 <= w.start < w.end
            and math.isfinite(w.end)
            and start + w.start < start + w.end
            and (duration is None or w.end <= duration + 1e-6)
            and (end is None or start + w.start < end)
            for w in result.aligned_words
        ):
            # 容差仅用于判断。浮点相加可能略超窗口右端，后续按整词裁剪时不能丢掉末字。
            words = [
                {
                    "w": w.word,
                    "start": start + w.start,
                    "end": min(end, start + w.end) if end is not None else start + w.end,
                }
                for w in result.aligned_words
            ]
        else:
            result.metadata["forced_alignment"] = {"status": "changed"}
    precision = full_text_precision(
        current_text,
        None,
        sentences,
        start,
        end,
        decoded_words=words,
    )
    turns = clip_turns(result.metadata.get("speakers"), start, end if end is not None else math.inf, start)
    return {
        **({"speakers": turns} if turns else {}),
        "scope": scope,
        "coordinate": "source_segment_seconds",
        "start": start,
        "end": end,
        "precision": precision,
        "sentences": sentences,
    }, words


def stored_sentences(auxiliary_json: str | None) -> list[SentenceSpan]:
    """旧转写缺少句级来源时仅使用原有词级或段级证据。"""
    if not auxiliary_json:
        return []
    try:
        payload = json.loads(auxiliary_json)
    except (TypeError, ValueError):
        return []
    return sentences_from_payload(payload)


def sentences_from_payload(payload: object) -> list[SentenceSpan]:
    """仅接受整段且使用来源秒数坐标的句时间。"""
    timing = payload.get("asr_timing") if isinstance(payload, dict) else None
    if not isinstance(timing, dict) or timing.get("scope") != "full_segment":
        return []
    spans = timing.get("sentences")
    if timing.get("coordinate") != "source_segment_seconds" or not isinstance(spans, list):
        return []
    result: list[SentenceSpan] = []
    for span in spans:
        if not isinstance(span, dict):
            continue
        text, start, end = span.get("text"), span.get("start"), span.get("end")
        if (
            isinstance(text, str)
            and text.strip()
            and type(start) in {int, float}
            and type(end) in {int, float}
            and 0 <= start < end
            and math.isfinite(end)
        ):
            result.append({"text": text, "start": float(start), "end": float(end)})
    return result
