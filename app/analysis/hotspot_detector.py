"""Event-first 热点信号分桶、滚动基线与无 LLM 检测器。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from array import array
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast

import numpy as np
from loguru import logger
from sqlmodel import Session, select

from app.accelerators.dispatcher import (
    audio_bucket_indices,
    bucket_audio_features,
    bucket_danmaku_features,
    detect_hotspot_ticks_soa,
    get_backend,
    robust_relative_uplift,
    text_novelty,
)
from app.analysis.keywords import match_keywords
from app.analysis.room_config import apply_aliases, load_room_config
from app.analysis.timeline import datetime_epoch
from app.analysis.transcript_windows import _join_word_tokens, extract_transcript_window
from app.analysis.transcription.quality import assess_transcript_quality
from app.analysis.transcription.timing import sentences_from_payload
from app.analysis.visual import Change, scan
from app.core.config import settings
from app.db.entities import Danmaku, DanmakuType, LiveRoom, RawSegment, RecordingSession, Transcript
from app.db.session import get_session
from app.trends.store import SegmentTrends

if TYPE_CHECKING:
    from app.analysis.audio import AudioFeatures


_DETECTOR_VERSION = "hotspot-detector-v1"
_HIGH_EMOTION_TOKENS = (
    "卧槽",
    "绝了",
    "离谱",
    "破防",
    "高能",
    "泪目",
    "笑死",
    "无敌",
    "666",
    "??",
    "牛逼",
    "天秀",
)
_HEAT_WEIGHTS: dict[str, float] = {
    "danmaku": 0.38,
    "audio": 0.32,
    "sensevoice": 0.15,
    "asr": 0.10,
    "trend": 0.05,
}
_CLIP_WEIGHTS: dict[str, float] = {
    "danmaku": 0.25,
    "audio": 0.20,
    "sensevoice": 0.15,
    "asr": 0.30,
    "trend": 0.10,
}


@dataclass(frozen=True, slots=True)
class HotspotDetectorConfig:
    """热点检测时间尺度与触发阈值的集中配置。"""

    bucket_s: float = 10.0
    baseline_window_s: float = 90.0
    detector_tick_s: float = 20.0
    min_baseline_buckets: int = 3
    detection_threshold: float = 0.55

    def __post_init__(self) -> None:
        """拒绝无法形成稳定整数窗口的配置。"""
        if not 5.0 <= self.bucket_s <= 10.0:
            raise ValueError("bucket_s 必须在 5~10 秒之间")
        if not 60.0 <= self.baseline_window_s <= 120.0:
            raise ValueError("baseline_window_s 必须在 60~120 秒之间")
        if not 15.0 <= self.detector_tick_s <= 30.0:
            raise ValueError("detector_tick_s 必须在 15~30 秒之间")
        baseline_ratio = self.baseline_window_s / self.bucket_s
        tick_ratio = self.detector_tick_s / self.bucket_s
        if not baseline_ratio.is_integer() or not tick_ratio.is_integer():
            raise ValueError("baseline_window_s 和 detector_tick_s 必须是 bucket_s 的整数倍")
        if not 2 <= self.min_baseline_buckets < int(baseline_ratio):
            raise ValueError("min_baseline_buckets 必须小于滚动基线 bucket 数")
        if not 0.0 <= self.detection_threshold <= 1.0:
            raise ValueError("detection_threshold 必须在 0~1 之间")

    @classmethod
    def from_settings(cls) -> HotspotDetectorConfig:
        """从全局设置构造检测配置。"""
        return cls(
            bucket_s=settings.hotspot_bucket_s,
            baseline_window_s=settings.hotspot_baseline_window_s,
            detector_tick_s=settings.hotspot_detector_tick_s,
            min_baseline_buckets=settings.hotspot_min_baseline_buckets,
            detection_threshold=settings.hotspot_detection_threshold,
        )


@dataclass(frozen=True, slots=True)
class SignalBucket:
    """一个短时间桶内的原始可用信号；``None`` 表示该模态不可用。"""

    start_ts: datetime
    end_ts: datetime
    danmaku_count: int | None = None
    danmaku_unique_users: int | None = None
    danmaku_repetition: float | None = None
    danmaku_intensity: float | None = None
    danmaku_high_emotion: float | None = None
    representative_messages: tuple[str, ...] = ()
    audio_rms_mean: float | None = None
    audio_rms_peak: float | None = None
    audio_energy_change: float | None = None
    audio_silence_ratio: float | None = None
    audio_local_peak: float | None = None
    audio_peak_offset_s: float | None = None
    sensevoice_intensity: float | None = None
    sensevoice_events: tuple[str, ...] = ()
    asr_text: str | None = None
    asr_keyword_score: float | None = None
    asr_speech_rate: float | None = None
    trend_score: float | None = None
    trend_terms: tuple[str, ...] = ()
    visual: Change | None = None
    visual_offset_s: float | None = None


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """可扩展的热点证据，视觉变化只提供数值，不推断事件内容。"""

    type: str
    start_ts: datetime
    end_ts: datetime
    metrics: Mapping[str, float | int | str]
    excerpts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """转换为可稳定 JSON 序列化的证据对象。"""
        return {
            "type": self.type,
            "start_ts": self.start_ts.isoformat(),
            "end_ts": self.end_ts.isoformat(),
            "metrics": dict(self.metrics),
            "excerpts": list(self.excerpts),
        }


@dataclass(frozen=True, slots=True)
class HotspotDraft:
    """HotspotDetector 的纯计算产物。"""

    event_key: str
    session_id: int
    start_ts: datetime
    peak_ts: datetime
    end_ts: datetime
    heat_score: float
    clip_score: float
    semantic_confidence: float
    evidence_coverage: float
    features: Mapping[str, object]
    evidence: tuple[EvidenceItem, ...]
    transcript_text: str | None

    def to_payload(self) -> dict[str, object]:
        """转换为跨 compute/commit 边界使用的无 ORM 载荷。"""
        return {
            "event_key": self.event_key,
            "session_id": self.session_id,
            "start_ts": self.start_ts,
            "peak_ts": self.peak_ts,
            "end_ts": self.end_ts,
            "heat_score": self.heat_score,
            "clip_score": self.clip_score,
            "semantic_confidence": self.semantic_confidence,
            "evidence_coverage": self.evidence_coverage,
            "features_json": json.dumps(self.features, ensure_ascii=False, allow_nan=False),
            "evidence_json": json.dumps(
                {"version": 1, "items": [item.to_dict() for item in self.evidence]},
                ensure_ascii=False,
                allow_nan=False,
            ),
            "transcript_text": self.transcript_text,
        }


@dataclass(frozen=True, slots=True)
class _TickDetection:
    """一个 detector tick 的内部检测结果。"""

    start_ts: datetime
    peak_ts: datetime
    end_ts: datetime
    heat_score: float
    clip_score: float
    semantic_confidence: float
    evidence_coverage: float
    features: Mapping[str, object]
    evidence: tuple[EvidenceItem, ...]
    transcript_text: str | None


def dynamic_weighted_score(
    scores: Mapping[str, float | None],
    weights: Mapping[str, float],
) -> tuple[float, float]:
    """只按可用模态重归一化，并返回分数与证据覆盖率。"""
    total_weight = sum(max(0.0, value) for value in weights.values())
    available = {
        name: (_clamp(score), max(0.0, weights.get(name, 0.0)))
        for name, score in scores.items()
        if score is not None and math.isfinite(score) and weights.get(name, 0.0) > 0.0
    }
    available_weight = sum(weight for _score, weight in available.values())
    if total_weight <= 0.0 or available_weight <= 0.0:
        return 0.0, 0.0
    value = sum(score * weight for score, weight in available.values()) / available_weight
    return _clamp(value), _clamp(available_weight / total_weight)


_BIT_DM_COUNT = 1 << 0
_BIT_DM_USERS = 1 << 1
_BIT_DM_REP = 1 << 2
_BIT_DM_INT = 1 << 3
_BIT_DM_EMO = 1 << 4
_BIT_AUD_MEAN = 1 << 5
_BIT_AUD_PEAK = 1 << 6
_BIT_AUD_CHG = 1 << 7
_BIT_AUD_SIL = 1 << 8
_BIT_AUD_LOC = 1 << 9
_BIT_SV_INT = 1 << 10
_BIT_ASR_TEXT = 1 << 11
_BIT_ASR_KW = 1 << 12
_BIT_ASR_RATE = 1 << 13
_BIT_TREND = 1 << 14


def _pack_signal_buckets_soa(
    buckets: Sequence[SignalBucket],
) -> tuple[
    list[int],
    array[float],
    array[float],
    array[float],
    array[float],
    array[float],
    list[list[int]],
    int,
    array[float],
    array[float],
    array[float],
    array[float],
    array[float],
    array[float],
    list[str | None],
    array[float],
    array[float],
    array[float],
]:
    """将 ``SignalBucket`` 序列打包为面向过程 SoA 连续列与紧凑整数消息 ID。"""
    n = len(buckets)
    valid_mask = [0] * n
    dm_count, dm_users, dm_rep, dm_int, dm_emo = (array("d", [0.0]) * n for _ in range(5))
    rep_msg_ids: list[list[int]] = [[] for _ in range(n)]
    msg_intern: dict[str, int] = {}
    aud_mean, aud_peak, aud_chg, aud_sil, aud_loc, sv_int = (array("d", [0.0]) * n for _ in range(6))
    asr_texts: list[str | None] = [None] * n
    asr_kw, asr_rate, trend = (array("d", [0.0]) * n for _ in range(3))

    for idx, b in enumerate(buckets):
        mask = 0
        if b.danmaku_count is not None:
            mask |= _BIT_DM_COUNT
            dm_count[idx] = b.danmaku_count
            if b.representative_messages:
                ids: list[int] = []
                for msg in b.representative_messages:
                    mid = msg_intern.get(msg)
                    if mid is None:
                        mid = len(msg_intern)
                        msg_intern[msg] = mid
                    ids.append(mid)
                rep_msg_ids[idx] = ids
        if b.danmaku_unique_users is not None:
            mask |= _BIT_DM_USERS
            dm_users[idx] = b.danmaku_unique_users
        if b.danmaku_repetition is not None:
            mask |= _BIT_DM_REP
            dm_rep[idx] = b.danmaku_repetition
        if b.danmaku_intensity is not None:
            mask |= _BIT_DM_INT
            dm_int[idx] = b.danmaku_intensity
        if b.danmaku_high_emotion is not None:
            mask |= _BIT_DM_EMO
            dm_emo[idx] = b.danmaku_high_emotion
        if b.audio_rms_mean is not None:
            mask |= _BIT_AUD_MEAN
            aud_mean[idx] = b.audio_rms_mean
        if b.audio_rms_peak is not None:
            mask |= _BIT_AUD_PEAK
            aud_peak[idx] = b.audio_rms_peak
        if b.audio_energy_change is not None:
            mask |= _BIT_AUD_CHG
            aud_chg[idx] = b.audio_energy_change
        if b.audio_silence_ratio is not None:
            mask |= _BIT_AUD_SIL
            aud_sil[idx] = b.audio_silence_ratio
        if b.audio_local_peak is not None:
            mask |= _BIT_AUD_LOC
            aud_loc[idx] = b.audio_local_peak
        if b.sensevoice_intensity is not None:
            mask |= _BIT_SV_INT
            sv_int[idx] = b.sensevoice_intensity
        if b.asr_text is not None:
            mask |= _BIT_ASR_TEXT
            asr_texts[idx] = b.asr_text
        if b.asr_keyword_score is not None:
            mask |= _BIT_ASR_KW
            asr_kw[idx] = b.asr_keyword_score
        if b.asr_speech_rate is not None:
            mask |= _BIT_ASR_RATE
            asr_rate[idx] = b.asr_speech_rate
        if b.trend_score is not None:
            mask |= _BIT_TREND
            trend[idx] = b.trend_score
        valid_mask[idx] = mask

    return (
        valid_mask,
        dm_count,
        dm_users,
        dm_rep,
        dm_int,
        dm_emo,
        rep_msg_ids,
        len(msg_intern),
        aud_mean,
        aud_peak,
        aud_chg,
        aud_sil,
        aud_loc,
        sv_int,
        asr_texts,
        asr_kw,
        asr_rate,
        trend,
    )


class HotspotDetector:
    """使用短桶和滚动基线生成高召回 provisional 热点。"""

    def __init__(self, config: HotspotDetectorConfig | None = None) -> None:
        self.config = config or HotspotDetectorConfig.from_settings()

    def detect(self, session_id: int, buckets: Sequence[SignalBucket]) -> list[HotspotDraft]:
        """检测按时间升序排列的信号桶并合并连续触发 tick（面向过程 SoA 列式计算核）。"""
        _validate_buckets(buckets)
        if len(buckets) <= self.config.min_baseline_buckets:
            return []
        baseline_count = int(self.config.baseline_window_s / self.config.bucket_s)
        tick_count = int(self.config.detector_tick_s / self.config.bucket_s)
        soa_columns = _pack_signal_buckets_soa(buckets)
        triggered_rows = detect_hotspot_ticks_soa(
            *soa_columns,
            baseline_count,
            tick_count,
            self.config.min_baseline_buckets,
            self.config.detection_threshold,
            visual=[b.visual.score if b.visual else None for b in buckets],
        )
        if not triggered_rows:
            return []
        detections: list[_TickDetection] = []
        for (
            (start_idx, end_idx),
            (dm_score, audio_score, sv_score, asr_score, trend_score),
            (heat_score, clip_score, semantic_confidence, evidence_coverage, trigger_score),
            novelty_triplet,
        ) in triggered_rows:
            current = buckets[start_idx:end_idx]
            baseline = buckets[max(0, start_idx - baseline_count) : start_idx]
            modality_scores: dict[str, float | None] = {
                "danmaku": dm_score,
                "audio": audio_score,
                "sensevoice": sv_score,
                "asr": asr_score,
                "trend": trend_score,
            }
            if visual := _visual_peak(current):
                modality_scores["visual"] = visual.score
            transcript_text = _join_bucket_text(current)
            text_features = (transcript_text, novelty_triplet)
            peak_bucket = max(current, key=_bucket_peak_strength)
            evidence = _build_tick_evidence(
                current,
                baseline,
                modality_scores,
                text_features=text_features,
            )
            features: dict[str, object] = {
                "detector_version": _DETECTOR_VERSION,
                "bucket_s": self.config.bucket_s,
                "baseline_window_s": self.config.baseline_window_s,
                "detector_tick_s": self.config.detector_tick_s,
                "baseline_bucket_count": len(baseline),
                "modality_scores": modality_scores,
                "trigger_score": trigger_score,
            }
            detections.append(
                _TickDetection(
                    start_ts=current[0].start_ts,
                    peak_ts=_bucket_midpoint(peak_bucket),
                    end_ts=current[-1].end_ts,
                    heat_score=heat_score,
                    clip_score=clip_score,
                    semantic_confidence=semantic_confidence,
                    evidence_coverage=evidence_coverage,
                    features=features,
                    evidence=evidence,
                    transcript_text=transcript_text or None,
                )
            )
        return self._merge_detections(session_id, detections)

    def _detect_tick(
        self,
        current: Sequence[SignalBucket],
        baseline: Sequence[SignalBucket],
        *,
        text_features: tuple[str, tuple[float, float, float]] | None = None,
    ) -> _TickDetection | None:
        if text_features is None:
            text_features = _tick_text_features(current, baseline)
        modality_scores: dict[str, float | None] = {
            "danmaku": _danmaku_modality_score(current, baseline, self.config.min_baseline_buckets),
            "audio": _audio_modality_score(current, baseline),
            "sensevoice": _sensevoice_modality_score(current),
            "asr": _asr_modality_score(current, baseline, text_features=text_features),
            "trend": _trend_modality_score(current),
        }
        heat_weights, clip_weights = _HEAT_WEIGHTS, _CLIP_WEIGHTS
        if visual := _visual_peak(current):
            modality_scores["visual"] = visual.score
            heat_weights, clip_weights = {**heat_weights, "visual": 0.30}, {**clip_weights, "visual": 0.20}
        heat_score, evidence_coverage = dynamic_weighted_score(modality_scores, heat_weights)
        clip_score, _ = dynamic_weighted_score(modality_scores, clip_weights)
        semantic_scores: dict[str, float | None] = {
            "asr": modality_scores["asr"],
            "trend": modality_scores["trend"],
            "danmaku": _danmaku_semantic_score(current),
        }
        semantic_confidence, _semantic_coverage = dynamic_weighted_score(
            semantic_scores,
            {"asr": 0.70, "trend": 0.15, "danmaku": 0.15},
        )
        strongest_modality = max((score for score in modality_scores.values() if score is not None), default=0.0)
        trigger_score = max(heat_score, clip_score, strongest_modality * 0.70)
        if trigger_score < self.config.detection_threshold:
            return None

        start_ts = current[0].start_ts
        end_ts = current[-1].end_ts
        peak_bucket = max(current, key=_bucket_peak_strength)
        evidence = _build_tick_evidence(current, baseline, modality_scores, text_features=text_features)
        transcript_text = text_features[0]
        features: dict[str, object] = {
            "detector_version": _DETECTOR_VERSION,
            "bucket_s": self.config.bucket_s,
            "baseline_window_s": self.config.baseline_window_s,
            "detector_tick_s": self.config.detector_tick_s,
            "baseline_bucket_count": len(baseline),
            "modality_scores": modality_scores,
            "trigger_score": trigger_score,
        }
        return _TickDetection(
            start_ts=start_ts,
            peak_ts=_bucket_midpoint(peak_bucket),
            end_ts=end_ts,
            heat_score=heat_score,
            clip_score=clip_score,
            semantic_confidence=semantic_confidence,
            evidence_coverage=evidence_coverage,
            features=features,
            evidence=evidence,
            transcript_text=transcript_text or None,
        )

    def _merge_detections(
        self,
        session_id: int,
        detections: Sequence[_TickDetection],
    ) -> list[HotspotDraft]:
        if not detections:
            return []
        groups: list[list[_TickDetection]] = []
        for detection in detections:
            if groups and datetime_epoch(detection.start_ts) <= datetime_epoch(groups[-1][-1].end_ts) + 1e-6:
                groups[-1].append(detection)
            else:
                groups.append([detection])

        drafts: list[HotspotDraft] = []
        for group in groups:
            peak = max(group, key=lambda item: max(item.heat_score, item.clip_score))
            peak_slot = int(datetime_epoch(peak.peak_ts) // self.config.detector_tick_s)
            key_source = f"{_DETECTOR_VERSION}:{session_id}:{peak_slot}"
            event_key = f"hotspot:{hashlib.sha256(key_source.encode()).hexdigest()}"
            feature_ticks = [dict(item.features) for item in group]
            evidence = tuple(item for detection in group for item in detection.evidence)
            transcript = " ".join(text for text in (item.transcript_text for item in group) if text).strip()
            drafts.append(
                HotspotDraft(
                    event_key=event_key,
                    session_id=session_id,
                    start_ts=group[0].start_ts,
                    peak_ts=peak.peak_ts,
                    end_ts=group[-1].end_ts,
                    heat_score=max(item.heat_score for item in group),
                    clip_score=max(item.clip_score for item in group),
                    semantic_confidence=peak.semantic_confidence,
                    evidence_coverage=peak.evidence_coverage,
                    features={"detector_version": _DETECTOR_VERSION, "ticks": feature_ticks},
                    evidence=evidence,
                    transcript_text=transcript or None,
                )
            )
        return drafts


def detect_segment_hotspots(
    segment_id: int,
    *,
    audio_features: AudioFeatures | None = None,
    config: HotspotDetectorConfig | None = None,
) -> list[HotspotDraft]:
    """从一个录制分段构建真实信号桶并生成 provisional 草稿。"""
    buckets, session_id, segment_seq = _segment_signal_buckets(
        segment_id,
        audio_features=audio_features,
        config=config,
    )
    return [
        replace(draft, features={**draft.features, "peak_segment_seq": segment_seq})
        for draft in HotspotDetector(config).detect(session_id, buckets)
    ]


def build_segment_signal_buckets(
    segment_id: int,
    *,
    audio_features: AudioFeatures | None = None,
    config: HotspotDetectorConfig | None = None,
) -> tuple[list[SignalBucket], int]:
    """把弹幕、音频、SenseVoice、ASR 与缓存趋势对齐为短时间桶。"""
    buckets, session_id, _ = _segment_signal_buckets(segment_id, audio_features=audio_features, config=config)
    return buckets, session_id


def _segment_signal_buckets(
    segment_id: int, *, audio_features: AudioFeatures | None, config: HotspotDetectorConfig | None
) -> tuple[list[SignalBucket], int, int]:
    cfg = config or HotspotDetectorConfig.from_settings()
    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        if segment is None:
            raise ValueError(f"片段不存在: id={segment_id}")
        if segment.start_ts is None or segment.end_ts is None:
            return [], segment.session_id, segment.seq
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == segment_id)).first()
        recording = db.get(RecordingSession, segment.session_id)
        room = db.get(LiveRoom, recording.room_id) if recording is not None else None
        room_config = load_room_config(room)
        keywords = cast(list[str], room_config["highlight_keywords"])
        aliases = cast(dict[str, str], room_config["aliases"])
        from app.analysis.source_policy import load_danmaku_coverage

        coverage = load_danmaku_coverage(db, segment.session_id)
        lag_s = coverage.lag_s
        lag = timedelta(seconds=lag_s)
        query_start = _database_datetime(segment.start_ts + lag)
        query_end = _database_datetime(segment.end_ts + lag)
        danmaku_rows = db.exec(
            select(Danmaku).where(
                Danmaku.session_id == segment.session_id,
                Danmaku.msg_type == DanmakuType.DANMAKU,
                Danmaku.ts >= query_start,
                Danmaku.ts < query_end,
            )
        ).all()
        start_ts = segment.start_ts
        end_ts = segment.end_ts
        session_id = segment.session_id
        segment_seq = segment.seq

    duration_s = max(0.0, datetime_epoch(end_ts) - datetime_epoch(start_ts))
    bucket_count = max(1, math.ceil(duration_s / cfg.bucket_s))
    builders = [_BucketBuilder() for _ in range(bucket_count)]
    changes: dict[int, Change] = {}
    for change in scan(segment, duration_s):
        if change.score <= 0:
            continue
        idx = _bucket_index(change.offset, duration_s, cfg.bucket_s, bucket_count)
        if idx is not None and (idx not in changes or change.score > changes[idx].score):
            changes[idx] = change
    _fill_danmaku(builders, danmaku_rows, start_ts, duration_s, cfg.bucket_s, lag_s=lag_s)
    _fill_audio(builders, audio_features, duration_s, cfg.bucket_s)
    auxiliary = _transcript_auxiliary(transcript)
    _fill_transcript(builders, transcript, duration_s, cfg.bucket_s, auxiliary)
    _fill_sensevoice(builders, auxiliary, duration_s, cfg.bucket_s)
    trends = SegmentTrends(settings.trend_match_days) if settings.trend_enabled else None

    buckets: list[SignalBucket] = []
    previous_audio_mean: float | None = None
    for index, builder in enumerate(builders):
        bucket_start = start_ts + timedelta(seconds=index * cfg.bucket_s)
        bucket_end = min(end_ts, bucket_start + timedelta(seconds=cfg.bucket_s))
        builder.danmaku_available = coverage.contains(bucket_start + lag, bucket_end + lag)
        bucket = builder.freeze(
            start_ts=bucket_start,
            end_ts=bucket_end,
            previous_audio_mean=previous_audio_mean,
            keywords=keywords,
            aliases=aliases,
            trends=trends,
        )
        if change := changes.get(index):
            bucket = replace(bucket, visual=change, visual_offset_s=change.offset - index * cfg.bucket_s)
        previous_audio_mean = bucket.audio_rms_mean
        buckets.append(bucket)
    return buckets, session_id, segment_seq


def persist_provisional_hotspots(
    db: Session,
    drafts: Sequence[HotspotDraft | Mapping[str, object]],
    *,
    expected_session_id: int,
    observed_through: datetime | None = None,
) -> list[int]:
    """在调用方事务内协调 provisional 热点并返回最终主事件 ID。"""
    from app.analysis.hotspot_lifecycle import reconcile_hotspot_events

    payloads = [raw.to_payload() if isinstance(raw, HotspotDraft) else dict(raw) for raw in drafts]
    return reconcile_hotspot_events(
        db,
        payloads,
        expected_session_id=expected_session_id,
        observed_through=observed_through,
    )


class _BucketBuilder:
    """构建 ``SignalBucket`` 的可变内部缓冲。"""

    def __init__(self) -> None:
        self.danmaku_available = False
        self.danmaku_features: tuple[int, int, float, float, float, tuple[str, ...]] = (0, 0, 0.0, 0.0, 0.0, ())
        self.audio_features: tuple[float, float, float, float, float] | None = None
        self.asr_tokens: list[dict[str, object]] = []
        self.speech_units = 0.0
        self.sensevoice_available = False
        self.sensevoice: list[tuple[str, float]] = []

    def freeze(
        self,
        *,
        start_ts: datetime,
        end_ts: datetime,
        previous_audio_mean: float | None,
        aliases: dict[str, str] | None = None,
        keywords: Sequence[str] = (),
        trends: SegmentTrends | None = None,
    ) -> SignalBucket:
        """冻结为只读信号桶并计算桶内派生特征。"""
        count, users, repetition, intensity, high_emotion, messages = self.danmaku_features
        audio_mean, audio_peak, peak_offset_s, silence_ratio, local_peak = self.audio_features or (None,) * 5
        energy_change = (
            abs(audio_mean - previous_audio_mean)
            if audio_mean is not None and previous_audio_mean is not None
            else (0.0 if audio_mean is not None else None)
        )
        self.asr_tokens.sort(key=lambda token: float(token["start"]))
        asr_text = apply_aliases(_join_word_tokens(self.asr_tokens), aliases or {}) if self.asr_tokens else None
        keyword_score = match_keywords(asr_text, keywords)[0] if asr_text else None
        duration_s = max(1e-6, datetime_epoch(end_ts) - datetime_epoch(start_ts))
        speech_rate = self.speech_units / duration_s if self.speech_units else None
        sensevoice_intensity = (
            max((score for _event, score in self.sensevoice), default=0.0) if self.sensevoice_available else None
        )
        trend_score: float | None = None
        trend_terms: tuple[str, ...] = ()
        if settings.trend_enabled and asr_text:
            from app.analysis.highlight import _trend_score

            trend_score, matched = _trend_score(asr_text, trends.score if trends else None)
            trend_terms = tuple(matched)
        return SignalBucket(
            start_ts=start_ts,
            end_ts=end_ts,
            danmaku_count=count if self.danmaku_available else None,
            danmaku_unique_users=users if self.danmaku_available else None,
            danmaku_repetition=repetition if self.danmaku_available else None,
            danmaku_intensity=intensity if self.danmaku_available else None,
            danmaku_high_emotion=high_emotion if self.danmaku_available else None,
            representative_messages=messages if self.danmaku_available else (),
            audio_rms_mean=audio_mean,
            audio_rms_peak=audio_peak,
            audio_energy_change=energy_change,
            audio_silence_ratio=silence_ratio,
            audio_local_peak=local_peak,
            audio_peak_offset_s=peak_offset_s,
            sensevoice_intensity=sensevoice_intensity,
            sensevoice_events=tuple(event for event, _score in self.sensevoice),
            asr_text=asr_text,
            asr_keyword_score=keyword_score,
            asr_speech_rate=speech_rate,
            trend_score=trend_score,
            trend_terms=trend_terms,
        )


def _fill_danmaku(
    builders: Sequence[_BucketBuilder],
    rows: Sequence[Danmaku],
    start_ts: datetime,
    duration_s: float,
    bucket_s: float,
    *,
    lag_s: float | None = None,
) -> None:
    lag_s = settings.danmaku_event_lag_s if lag_s is None else lag_s
    start_epoch = datetime_epoch(start_ts)
    if not rows:
        return
    inputs = [(datetime_epoch(row.ts) - lag_s - start_epoch, row.user or "", row.content or "") for row in rows]
    stats = bucket_danmaku_features(inputs, _HIGH_EMOTION_TOKENS, duration_s, bucket_s, len(builders))
    for builder, features in zip(builders, stats, strict=True):
        builder.danmaku_features = features


def _fill_audio(
    builders: Sequence[_BucketBuilder],
    features: AudioFeatures | None,
    duration_s: float,
    bucket_s: float,
) -> None:
    if features is None or features.rms.size == 0 or features.times.size == 0:
        return
    stats = bucket_audio_features(features.times, features.rms, duration_s, bucket_s, len(builders))
    for builder, row in zip(builders, stats, strict=True):
        builder.audio_features = row


def _fill_transcript(
    builders: Sequence[_BucketBuilder],
    transcript: Transcript | None,
    duration_s: float,
    bucket_s: float,
    auxiliary: dict[str, object],
) -> None:
    if transcript is None or not _transcript_semantic_usable(transcript, auxiliary) or duration_s <= 0:
        return
    sentences = sentences_from_payload(auxiliary)
    try:
        window = extract_transcript_window(
            transcript.final_text or "",
            transcript.words_json,
            start_s=0,
            end_s=duration_s,
            duration_s=duration_s,
            sentences=sentences,
            whole_words_only=True,
        )
    except (ValueError, OverflowError) as exc:
        logger.warning(
            "热点词时间戳无效，仅使用有效句段 segment={} error={}", transcript.segment_id, type(exc).__name__
        )
        words = []
    else:
        words, sentences = window.words, window.sentences
    _fill_words(builders, words, duration_s, bucket_s, include_terminal=True)

    for sentence in sentences:
        start, end = sentence["start"], sentence["end"]
        if end > duration_s:
            continue
        index = _bucket_index((start + end) / 2, duration_s, bucket_s, len(builders))
        if index is None:
            continue
        # 整句只贡献一次语义，估计语速按交叠时长分配，不推测单词位置。
        text = sentence["text"].strip()
        builders[index].asr_tokens.append({"w": text, "start": start, "end": end})
        units = len(re.findall(r"[a-zA-Z0-9]+|[^\W_]", text))
        for i in range(int(start // bucket_s), min(len(builders), math.ceil(end / bucket_s))):
            overlap = min(end, (i + 1) * bucket_s) - max(start, i * bucket_s)
            builders[i].speech_units += units * max(0.0, overlap) / (end - start)


def _fill_words(
    builders: Sequence[_BucketBuilder],
    words: list[dict[str, object]],
    duration_s: float,
    bucket_s: float,
    *,
    include_terminal: bool = False,
) -> None:
    def center(word: dict[str, object]) -> float:
        start, end = float(word["start"]), float(word["end"])
        if include_terminal and start == end == duration_s:
            # 仅调整分桶坐标，证据中的原始词时间不变。
            return math.nextafter(duration_s, 0.0)
        return (start + end) / 2

    if len(words) >= max(128, len(builders)) and get_backend() == "Rust":
        centers = [center(w) if str(w["w"]).strip() else -1.0 for w in words]
        groups = audio_bucket_indices(centers, duration_s, bucket_s, len(builders))
        for builder, indices in zip(builders, groups, strict=True):
            builder.asr_tokens.extend(words[i] for i in indices)
            builder.speech_units += len(indices)
        return
    for word in words:
        if not str(word["w"]).strip():
            continue
        middle = center(word)
        index = _bucket_index(middle, duration_s, bucket_s, len(builders))
        if index is not None:
            builders[index].asr_tokens.append(word)
            builders[index].speech_units += 1


def _transcript_auxiliary(transcript: Transcript | None) -> dict[str, object]:
    if transcript is None or not transcript.auxiliary_json:
        return {}
    try:
        payload = json.loads(transcript.auxiliary_json)
    except (ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _transcript_semantic_usable(transcript: Transcript, auxiliary: dict[str, object]) -> bool:
    """只把通过质量分类的正文作为热点语义证据。"""
    quality = auxiliary.get("asr_quality")
    if isinstance(quality, dict):
        state = quality.get("state")
        if state == "available":
            return True
        if state in ("degraded", "unavailable"):
            return False
    return assess_transcript_quality(transcript.final_text or "").usable


def _fill_sensevoice(
    builders: Sequence[_BucketBuilder],
    payload: dict[str, object],
    duration_s: float,
    bucket_s: float,
) -> None:
    if not isinstance(payload.get("emotions"), list):
        return
    if payload.get("sensevoice_status") in ("disabled", "unavailable"):
        return
    for builder in builders:
        builder.sensevoice_available = True
    for raw in payload["emotions"]:
        if not isinstance(raw, dict):
            continue
        event_type = str(raw.get("type", "")).strip()
        try:
            start_s = float(raw.get("start", 0.0))
            end_s = float(raw.get("end", start_s))
            score = _sensevoice_event_weight(event_type)
            if raw.get("confidence") is not None:
                score *= _clamp(float(raw["confidence"]))
        except (TypeError, ValueError):
            continue
        index = _bucket_index((start_s + end_s) / 2.0, duration_s, bucket_s, len(builders))
        if index is not None and event_type:
            builders[index].sensevoice.append((event_type, score))


def _danmaku_velocity(current: Sequence[SignalBucket], baseline: Sequence[SignalBucket]) -> dict[str, float]:
    previous = baseline[-len(current) :]
    if len(previous) != len(current) or any(b.danmaku_count is None for b in (*previous, *current)):
        return {}
    prior = sum(b.danmaku_count for b in previous if b.danmaku_count is not None)
    delta = sum(b.danmaku_count for b in current if b.danmaku_count is not None) - prior
    return {"count_velocity": delta, "relative_velocity": max(0.0, delta) / max(prior, 1)}


def _danmaku_modality_score(
    current: Sequence[SignalBucket],
    baseline: Sequence[SignalBucket],
    minimum: int = 3,
) -> float | None:
    observed = [b for b in current if b.danmaku_count is not None]
    scale = len(observed)
    if not scale:
        return None
    history = [b for b in baseline if b.danmaku_count is not None]
    count_history = [float(b.danmaku_count * scale) for b in history if b.danmaku_count is not None]
    users = [b.danmaku_unique_users for b in observed if b.danmaku_unique_users is not None]
    user_history = [float(b.danmaku_unique_users * len(users)) for b in history if b.danmaku_unique_users is not None]
    burst = 0.0
    if len(history) >= minimum:
        current_count = sum(b.danmaku_count for b in observed if b.danmaku_count is not None)
        velocity = _danmaku_velocity(current, baseline)
        burst = max(
            robust_relative_uplift(float(current_count), count_history),
            robust_relative_uplift(float(sum(users)), user_history) if users and len(user_history) >= minimum else 0.0,
            _clamp(velocity["relative_velocity"] / 2.0) if velocity else 0.0,
        )
    repetition = _weighted_bucket_average(observed, "danmaku_repetition", "danmaku_count")
    intensity = _weighted_bucket_average(observed, "danmaku_intensity", "danmaku_count")
    high_emotion = _weighted_bucket_average(observed, "danmaku_high_emotion", "danmaku_count")
    intrinsic = (repetition + intensity + high_emotion) / 3.0
    return _clamp(burst * 0.70 + intrinsic * 0.30)


def _audio_modality_score(
    current: Sequence[SignalBucket],
    baseline: Sequence[SignalBucket],
) -> float | None:
    means = [bucket.audio_rms_mean for bucket in current if bucket.audio_rms_mean is not None]
    if not means:
        return None
    current_mean = float(np.mean(means))
    current_peak = max(bucket.audio_rms_peak or 0.0 for bucket in current)
    current_change = max(bucket.audio_energy_change or 0.0 for bucket in current)
    current_local = max(bucket.audio_local_peak or 0.0 for bucket in current)
    baseline_means = [bucket.audio_rms_mean for bucket in baseline if bucket.audio_rms_mean is not None]
    baseline_peaks = [bucket.audio_rms_peak for bucket in baseline if bucket.audio_rms_peak is not None]
    baseline_changes = [bucket.audio_energy_change for bucket in baseline if bucket.audio_energy_change is not None]
    baseline_local = [bucket.audio_local_peak for bucket in baseline if bucket.audio_local_peak is not None]
    if not baseline_means:
        return 0.0
    silence_values = [bucket.audio_silence_ratio for bucket in current if bucket.audio_silence_ratio is not None]
    baseline_silence = [bucket.audio_silence_ratio for bucket in baseline if bucket.audio_silence_ratio is not None]
    silence_change = 0.0
    if silence_values and baseline_silence:
        silence_change = _clamp(abs(float(np.mean(silence_values)) - float(np.median(baseline_silence))) * 2.0)
    return _clamp(
        robust_relative_uplift(current_mean, baseline_means) * 0.25
        + robust_relative_uplift(current_peak, baseline_peaks) * 0.30
        + robust_relative_uplift(current_change, baseline_changes) * 0.20
        + robust_relative_uplift(current_local, baseline_local) * 0.15
        + silence_change * 0.10
    )


def _sensevoice_modality_score(current: Sequence[SignalBucket]) -> float | None:
    values = [v for bucket in current if (v := bucket.sensevoice_intensity) is not None and math.isfinite(v)]
    return max(values) if values else None


def _tick_text_features(
    current: Sequence[SignalBucket], baseline: Sequence[SignalBucket]
) -> tuple[str, tuple[float, float, float]]:
    text = _join_bucket_text(current)
    if not any(bucket.asr_text is not None for bucket in current):
        return text, (0.0, 0.0, 0.0)
    novelty, change, entities = text_novelty(text, _join_bucket_text(baseline))
    assert entities is not None
    return text, (novelty, change, entities)


def _asr_modality_score(
    current: Sequence[SignalBucket],
    baseline: Sequence[SignalBucket],
    *,
    text_features: tuple[str, tuple[float, float, float]] | None = None,
) -> float | None:
    if not any(bucket.asr_text is not None for bucket in current):
        return None
    current_text, (semantic_novelty, topic_change, entity_change) = (
        _tick_text_features(current, baseline) if text_features is None else text_features
    )
    if not current_text:
        return 0.0
    keyword_score = max(bucket.asr_keyword_score or 0.0 for bucket in current)
    speech_rate = float(np.mean([bucket.asr_speech_rate or 0.0 for bucket in current]))
    baseline_rates = [bucket.asr_speech_rate for bucket in baseline if bucket.asr_speech_rate is not None]
    speech_rate_change = robust_relative_uplift(speech_rate, baseline_rates)
    return _clamp(
        semantic_novelty * 0.25
        + keyword_score * 0.25
        + entity_change * 0.15
        + topic_change * 0.20
        + speech_rate_change * 0.15
    )


def _trend_modality_score(current: Sequence[SignalBucket]) -> float | None:
    values = [v for bucket in current if (v := bucket.trend_score) is not None and math.isfinite(v)]
    return max(values) if values else None


def _danmaku_semantic_score(current: Sequence[SignalBucket]) -> float | None:
    current = [b for b in current if b.danmaku_count is not None]
    messages = [message for bucket in current for message in bucket.representative_messages]
    if not messages:
        return None
    unique_ratio = len(set(messages)) / len(messages)
    intensity = _weighted_bucket_average(current, "danmaku_intensity", "danmaku_count")
    return _clamp(unique_ratio * 0.40 + intensity * 0.60)


def _build_tick_evidence(
    current: Sequence[SignalBucket],
    baseline: Sequence[SignalBucket],
    scores: Mapping[str, float | None],
    *,
    text_features: tuple[str, tuple[float, float, float]] | None = None,
) -> tuple[EvidenceItem, ...]:
    start_ts = current[0].start_ts
    end_ts = current[-1].end_ts
    evidence: list[EvidenceItem] = []
    if visual := _visual_peak(current):
        evidence.append(
            EvidenceItem(
                type="visual",
                start_ts=start_ts,
                end_ts=end_ts,
                metrics={
                    "score": visual.score,
                    "cut": visual.cut,
                    "motion": visual.motion,
                    "light": visual.light,
                    "source_seconds": visual.offset,
                },
            )
        )
    danmaku_score = scores.get("danmaku")
    if danmaku_score is not None:
        observed = [b for b in current if b.danmaku_count is not None]
        current_count = sum(b.danmaku_count for b in observed if b.danmaku_count is not None)
        evidence.append(
            EvidenceItem(
                type="danmaku",
                start_ts=start_ts,
                end_ts=end_ts,
                metrics={
                    "score": danmaku_score,
                    "count": current_count,
                    "unique_users": sum(bucket.danmaku_unique_users or 0 for bucket in observed),
                    **_danmaku_velocity(current, baseline),
                    "repetition": _weighted_bucket_average(
                        observed,
                        "danmaku_repetition",
                        "danmaku_count",
                    ),
                    "intensity": _weighted_bucket_average(
                        observed,
                        "danmaku_intensity",
                        "danmaku_count",
                    ),
                    "high_emotion": _weighted_bucket_average(
                        observed,
                        "danmaku_high_emotion",
                        "danmaku_count",
                    ),
                },
                excerpts=tuple(
                    dict.fromkeys(message for bucket in observed for message in bucket.representative_messages)
                )[:3],
            )
        )
    audio_score = scores.get("audio")
    if audio_score is not None:
        peak_bucket = max(current, key=lambda bucket: bucket.audio_rms_peak or 0.0)
        evidence.append(
            EvidenceItem(
                type="audio",
                start_ts=start_ts,
                end_ts=end_ts,
                metrics={
                    "score": audio_score,
                    "rms_mean": float(
                        np.mean([bucket.audio_rms_mean for bucket in current if bucket.audio_rms_mean is not None])
                    ),
                    "rms_peak": max(bucket.audio_rms_peak or 0.0 for bucket in current),
                    "energy_change": max(bucket.audio_energy_change or 0.0 for bucket in current),
                    "silence_ratio": float(
                        np.mean(
                            [bucket.audio_silence_ratio for bucket in current if bucket.audio_silence_ratio is not None]
                        )
                    ),
                    "local_peak": max(bucket.audio_local_peak or 0.0 for bucket in current),
                    "local_peak_offset_s": peak_bucket.audio_peak_offset_s or 0.0,
                },
            )
        )
    sensevoice_score = scores.get("sensevoice")
    if sensevoice_score is not None:
        evidence.append(
            EvidenceItem(
                type="sensevoice",
                start_ts=start_ts,
                end_ts=end_ts,
                metrics={"score": sensevoice_score},
                excerpts=tuple(dict.fromkeys(event for bucket in current for event in bucket.sensevoice_events)),
            )
        )
    asr_score = scores.get("asr")
    if asr_score is not None:
        current_text, (semantic_novelty, topic_change, _) = (
            _tick_text_features(current, baseline) if text_features is None else text_features
        )
        evidence.append(
            EvidenceItem(
                type="asr",
                start_ts=start_ts,
                end_ts=end_ts,
                metrics={
                    "score": asr_score,
                    "semantic_novelty": semantic_novelty,
                    "topic_change": topic_change,
                    "keyword_score": max(bucket.asr_keyword_score or 0.0 for bucket in current),
                    "speech_rate": float(np.mean([bucket.asr_speech_rate or 0.0 for bucket in current])),
                },
                excerpts=(current_text,) if current_text else (),
            )
        )
    trend_score = scores.get("trend")
    if trend_score is not None:
        evidence.append(
            EvidenceItem(
                type="trend",
                start_ts=start_ts,
                end_ts=end_ts,
                metrics={"score": trend_score},
                excerpts=tuple(dict.fromkeys(term for bucket in current for term in bucket.trend_terms)),
            )
        )
    return tuple(evidence)


def _validate_buckets(buckets: Sequence[SignalBucket]) -> None:
    previous_end: datetime | None = None
    for bucket in buckets:
        if datetime_epoch(bucket.start_ts) >= datetime_epoch(bucket.end_ts):
            raise ValueError("SignalBucket 必须满足 start_ts < end_ts")
        if previous_end is not None:
            gap = datetime_epoch(bucket.start_ts) - datetime_epoch(previous_end)
            if abs(gap) > 1e-6:
                raise ValueError("SignalBucket 必须按时间升序且连续")
        previous_end = bucket.end_ts


def _sensevoice_event_weight(event_type: str) -> float:
    lowered = event_type.lower()
    if "surprise" in lowered:
        return 1.0
    if "applause" in lowered:
        return 0.95
    if "laughter" in lowered or "laugh" in lowered:
        return 0.90
    if "angry" in lowered or "happy" in lowered or "emotion" in lowered:
        return 0.75
    if "music" in lowered:
        return 0.35
    return 0.60


def _weighted_bucket_average(
    buckets: Sequence[SignalBucket],
    value_name: str,
    weight_name: str,
) -> float:
    weighted = 0.0
    total = 0.0
    for bucket in buckets:
        value = getattr(bucket, value_name)
        weight = getattr(bucket, weight_name)
        if value is None:
            continue
        numeric_weight = max(1.0, float(weight or 0.0))
        weighted += float(value) * numeric_weight
        total += numeric_weight
    return weighted / total if total else 0.0


def _visual_peak(buckets: Sequence[SignalBucket]) -> Change | None:
    return max((b.visual for b in buckets if b.visual and b.visual.score > 0), key=lambda c: c.score, default=None)


def _bucket_peak_strength(bucket: SignalBucket) -> float:
    return max(
        bucket.visual.score if bucket.visual else 0.0,
        bucket.audio_rms_peak or 0.0,
        bucket.sensevoice_intensity or 0.0,
        bucket.danmaku_intensity or 0.0,
        bucket.danmaku_high_emotion or 0.0,
    )


def _bucket_midpoint(bucket: SignalBucket) -> datetime:
    duration_s = datetime_epoch(bucket.end_ts) - datetime_epoch(bucket.start_ts)
    if (
        bucket.visual
        and bucket.visual.score > 0
        and bucket.visual.score >= _bucket_peak_strength(bucket)
        and bucket.visual_offset_s is not None
        and 0 <= bucket.visual_offset_s < duration_s
    ):
        return bucket.start_ts + timedelta(seconds=bucket.visual_offset_s)
    return bucket.start_ts + timedelta(seconds=duration_s / 2.0)


def _join_bucket_text(buckets: Sequence[SignalBucket]) -> str:
    return " ".join(
        bucket.asr_text.strip() for bucket in buckets if bucket.asr_text is not None and bucket.asr_text.strip()
    )


def _bucket_index(offset_s: float, duration_s: float, bucket_s: float, count: int) -> int | None:
    if offset_s < 0.0 or offset_s >= duration_s or count <= 0:
        return None
    return min(int(offset_s // bucket_s), count - 1)


def _database_datetime(value: datetime) -> datetime:
    return value.replace(tzinfo=None) if value.tzinfo is not None else value


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def log_hotspot_detection(segment_id: int, drafts: Sequence[HotspotDraft]) -> None:
    """记录一次检测摘要，不输出弹幕或转写正文。"""
    logger.info(
        "hotspot_detection_complete: segment_id={} provisional_count={}",
        segment_id,
        len(drafts),
    )
