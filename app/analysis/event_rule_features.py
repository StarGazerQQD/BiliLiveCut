# ruff: noqa: D100
from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime

from app.analysis.highlight import laughter_score, speech_rate_score
from app.analysis.timeline import datetime_epoch
from app.analysis.transcript_windows import extract_transcript_window

_SIGNALS = {"audio": "volume", "danmaku": "danmaku", "sensevoice": "audio_events", "trend": "trend"}


def normalized_score(value: object) -> float | None:
    """接受真实零值，缺测、布尔和越界值不参与归一化。"""
    if type(value) in (float, int) and 0 <= value <= 1:
        return float(value)
    return None


def event_wide_score(values: Sequence[float]) -> float | None:
    """按热点检测的平均值与峰值比例聚合时窗分数。"""
    if not values:
        return None
    return min(1.0, sum(values) / len(values) * 0.70 + max(values) * 0.30)


def _times(item: Mapping[str, object]) -> tuple[float, float] | None:
    start, end = item.get("start_ts"), item.get("end_ts")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    try:
        lower = datetime_epoch(datetime.fromisoformat(start))
        upper = datetime_epoch(datetime.fromisoformat(end))
    except (ValueError, OSError, OverflowError):
        return None
    return (lower, upper) if lower < upper else None


def _words(
    detail: Mapping[str, object], span: tuple[float, float], start: float, end: float
) -> list[tuple[float, float, str]]:
    timing = detail.get("asr_timing")
    offset, stop = detail.get("start_offset_s"), detail.get("end_offset_s")
    if (
        not isinstance(timing, dict)
        or timing.get("scope") != "hotspot_window"
        or timing.get("coordinate") != "source_segment_seconds"
        or timing.get("precision") != "word"
        or not isinstance(timing.get("words"), list)
        or type(offset) not in (float, int)
        or type(stop) not in (float, int)
        or not 0 <= offset < stop < math.inf
        or abs((stop - offset) - (span[1] - span[0])) > 0.001
    ):
        return []
    zero = span[0] - offset
    try:
        window = extract_transcript_window(
            "",
            None,
            decoded_words=timing["words"],
            start_s=max(offset, start - zero),
            end_s=min(stop, end - zero),
            duration_s=stop,
            whole_words_only=True,
        )
    except (ValueError, OverflowError):
        # 历史词表损坏只影响依赖精确词时钟的维度。
        return []
    return [(zero + word["start"], zero + word["end"], word["w"]) for word in window.words if word["w"].strip()]


def window_terms(evidence_json: str | None, start_ts: datetime, end_ts: datetime) -> tuple[list[str], str]:
    """仅使用窗口内的热词和有时间依据的转写词。"""
    start, end = datetime_epoch(start_ts), datetime_epoch(end_ts)
    try:
        evidence = json.loads(evidence_json or "{}")
    except ValueError:
        return [], ""
    items = evidence.get("items") if isinstance(evidence, dict) else None
    trends: list[str] = []
    words: set[tuple[float, float, str]] = set()
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict) or (span := _times(item)) is None or span[0] >= end or span[1] <= start:
            continue
        detail = item.get("detail")
        if item.get("type") == "asr" and isinstance(detail, dict) and detail.get("state") != "unavailable":
            words.update(_words(detail, span, start, end))
        excerpts = item.get("excerpts")
        if item.get("type") == "trend" and span[0] >= start and span[1] <= end and isinstance(excerpts, list):
            trends.extend(t.strip() for t in excerpts if isinstance(t, str) and t.strip())
    return trends, "".join(word for _, _, word in sorted(words))


def event_rule_features(
    signals: Mapping[str, object], evidence_json: str | None, start_ts: datetime, end_ts: datetime
) -> dict[str, float]:
    """按候选时间窗提取可实测的规则维度，不使用综合评分或 ASR 可用性代替缺失特征。"""
    start, end = datetime_epoch(start_ts), datetime_epoch(end_ts)
    if end <= start:
        return {}
    try:
        evidence = json.loads(evidence_json or "{}")
    except json.JSONDecodeError:
        evidence = {}
    items = evidence.get("items") if isinstance(evidence, dict) else None
    measured: dict[str, list[float]] = defaultdict(list)
    dated: set[str] = set()
    words: set[tuple[float, float, str]] = set()
    coverage: set[tuple[float, float]] = set()
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict) or not isinstance(kind := item.get("type"), str):
            continue
        detail = item.get("detail")
        span = _times(item)
        if item.get("start_ts") is not None or item.get("end_ts") is not None:
            dated.add(kind)
            if span is None or span[0] >= end or span[1] <= start:
                continue
        if kind == "asr" and isinstance(detail, dict):
            if detail.get("state") == "unavailable":
                continue
            if span is not None and (selected := _words(detail, span, start, end)):
                coverage.add(span)
                words.update(selected)
        # 已聚合的窗口指标和整句摘录不能再拆分，避免引入候选范围外的片段。
        if span is not None and (span[0] < start or span[1] > end):
            continue
        metrics = item.get("metrics")
        if not isinstance(metrics, dict):
            metrics = {}
        if kind in _SIGNALS and (score := normalized_score(metrics.get("score"))) is not None:
            measured[_SIGNALS[kind]].append(score)
        if kind == "danmaku":
            emotion = [normalized_score(metrics.get(k)) for k in ("repetition", "intensity", "high_emotion")]
            count = metrics.get("count")
            if None not in emotion and type(count) is int and count > 0:
                measured["danmaku_sentiment"].append(sum(v for v in emotion if v is not None) / 3)
        if kind == "asr":
            if (score := normalized_score(metrics.get("keyword_score"))) is not None:
                measured["keywords"].append(score)
            excerpts = item.get("excerpts")
            if isinstance(excerpts, list):
                measured["laughter"].extend(laughter_score(t) for t in excerpts if isinstance(t, str) and t.strip())
    for kind, dimension in _SIGNALS.items():
        if kind not in dated and (score := normalized_score(signals.get(kind))) is not None:
            measured[dimension] = [score]
    if words:
        measured["laughter"] = [laughter_score("".join(w for _, _, w in sorted(words)))]
    # 仅在词时间窗连续覆盖候选时计算平均词速，避免把未识别的区间当成静音。
    covered = start
    for lower, upper in sorted(coverage):
        if lower > covered:
            break
        covered = max(covered, upper)
    if len(words) >= 2 and covered >= end:
        measured["speech_rate"] = [speech_rate_score([{"start": t - start} for t, _, _ in words], end - start)]
    return {k: score for k, values in measured.items() if (score := event_wide_score(values)) is not None}
