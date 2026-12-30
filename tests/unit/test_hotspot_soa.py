"""面向过程 SoA 热点检测核与高光中心加权弹幕速率核等价性及边界测试（T2.4）。"""

from __future__ import annotations

import math
import random
import sys
from array import array
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import numpy as np
import pytest

from app.accelerators import dispatcher
from app.accelerators.python_fallback import speedups_round2 as reference
from app.analysis import highlight
from app.analysis.hotspot_detector import (
    HotspotDetector,
    HotspotDetectorConfig,
    SignalBucket,
    _pack_signal_buckets_soa,
)

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


def _build_mixed_buckets(count: int, seed: int = 20260420) -> list[SignalBucket]:
    rng = random.Random(seed)
    start = datetime(2026, 9, 1, 18, 0, 0)
    buckets: list[SignalBucket] = []
    vocab = ("卧槽高能", "绝了666", "操作天秀", "日常聊天", "新Boss阶段", "剧情反转ABC_123", "笑死破防")
    for idx in range(count):
        b_start = start + timedelta(seconds=idx * 10)
        b_end = b_start + timedelta(seconds=10)
        is_burst = idx % 47 in (20, 21, 22)
        has_dm = idx % 19 != 5
        has_audio = idx % 23 != 7
        has_asr = idx % 13 != 3
        has_sv = idx % 17 == 0 or is_burst
        has_tr = idx % 29 == 0

        dm_count = (rng.randint(60, 140) if is_burst else rng.randint(0, 18)) if has_dm else None
        dm_users = (max(0, int((dm_count or 0) * 0.75)) if idx % 31 != 0 else None) if has_dm else None
        rep_msgs = tuple(rng.sample(vocab, k=rng.randint(1, 3))) if has_dm and (dm_count or 0) > 0 else ()
        asr_text: str | None = None
        if has_asr:
            if idx % 11 == 0:
                asr_text = "   "
            else:
                words = rng.sample(vocab, k=2)
                extra = f" stage{idx % 9} " if is_burst else " normal "
                asr_text = "".join(words) + extra

        buckets.append(
            SignalBucket(
                start_ts=b_start,
                end_ts=b_end,
                danmaku_count=dm_count,
                danmaku_unique_users=dm_users,
                danmaku_repetition=round(rng.uniform(0.05, 0.8), 4) if has_dm else None,
                danmaku_intensity=round(0.85 if is_burst else rng.uniform(0.0, 0.3), 4) if has_dm else None,
                danmaku_high_emotion=round(0.80 if is_burst else rng.uniform(0.0, 0.2), 4) if has_dm else None,
                representative_messages=rep_msgs,
                audio_rms_mean=round(0.75 if is_burst else rng.uniform(0.05, 0.2), 4) if has_audio else None,
                audio_rms_peak=round(0.98 if is_burst else rng.uniform(0.1, 0.3), 4) if has_audio else None,
                audio_energy_change=round(0.65 if is_burst else rng.uniform(0.0, 0.1), 4) if has_audio else None,
                audio_silence_ratio=round(0.02 if is_burst else rng.uniform(0.1, 0.6), 4) if has_audio else None,
                audio_local_peak=round(0.60 if is_burst else rng.uniform(0.01, 0.15), 4) if has_audio else None,
                audio_peak_offset_s=float(idx * 10 + 4.5) if has_audio else None,
                sensevoice_intensity=round(0.92 if is_burst else 0.25, 4) if has_sv else None,
                sensevoice_events=("surprise", "laughter") if (has_sv and is_burst) else (),
                asr_text=asr_text,
                asr_keyword_score=round(0.9 if is_burst else rng.uniform(0.0, 0.3), 4) if has_asr else None,
                asr_speech_rate=round(5.5 if is_burst else rng.uniform(1.0, 2.5), 4) if has_asr else None,
                trend_score=round(rng.uniform(0.2, 0.9), 4) if has_tr else None,
                trend_terms=("新Boss",) if has_tr else (),
            )
        )
    return buckets


def _oop_reference_detect(detector: HotspotDetector, session_id: int, buckets: list[SignalBucket]):
    """直接调用单 tick OOP 参考路径 ``_detect_tick`` + ``_merge_detections`` 进行交叉校对。"""
    baseline_count = int(detector.config.baseline_window_s / detector.config.bucket_s)
    tick_count = int(detector.config.detector_tick_s / detector.config.bucket_s)
    detections = []
    for index in range(detector.config.min_baseline_buckets, len(buckets), tick_count):
        current = buckets[index : index + tick_count]
        if not current:
            break
        baseline = buckets[max(0, index - baseline_count) : index]
        if len(baseline) < detector.config.min_baseline_buckets:
            continue
        det = detector._detect_tick(current, baseline)
        if det is not None:
            detections.append(det)
    return detector._merge_detections(session_id, detections)


@pytest.mark.parametrize(("values", "expected"), [((np.nan, 0.9), 0.9), ((0.9, np.nan), 0.9), ((np.inf, np.nan), None)])
def test_modality_maximum_uses_only_finite_observations(values: tuple[float, float], expected: float | None) -> None:
    from app.analysis.hotspot_detector import _sensevoice_modality_score, _trend_modality_score

    start = datetime(2026, 9, 1)
    buckets = [
        SignalBucket(
            start_ts=start + timedelta(seconds=10 * i),
            end_ts=start + timedelta(seconds=10 * (i + 1)),
            sensevoice_intensity=value,
            trend_score=value,
            audio_rms_mean=float(i),
        )
        for i, value in enumerate([None, None, None, *values])
    ]
    assert _sensevoice_modality_score(buckets) == _trend_modality_score(buckets) == expected
    args = (*_pack_signal_buckets_soa(buckets), 3, 2, 3, 0.0)
    for kernel in (dispatcher.detect_hotspot_ticks_soa, reference.detect_hotspot_ticks_soa):
        (row,) = kernel(*args)
        assert row[1][2] == row[1][4] == expected


@pytest.mark.parametrize(
    ("baseline", "current", "error"), [(-1.0, 1.0, ValueError), (-0.001, 1.0, ZeroDivisionError), (-1.0, -0.5, None)]
)
def test_negative_baseline_uses_reference_domain_checks(
    baseline: float, current: float, error: type[Exception] | None
) -> None:
    start = datetime(2026, 9, 1)
    buckets = [
        SignalBucket(
            start_ts=start + timedelta(seconds=10 * i),
            end_ts=start + timedelta(seconds=10 * (i + 1)),
            audio_rms_mean=value,
        )
        for i, value in enumerate([baseline] * 3 + [current] * 2)
    ]
    args = (*_pack_signal_buckets_soa(buckets), 3, 2, 3, 0.0)
    if error is None:
        assert dispatcher.detect_hotspot_ticks_soa(*args) == reference.detect_hotspot_ticks_soa(*args)
    else:
        for kernel in (dispatcher.detect_hotspot_ticks_soa, reference.detect_hotspot_ticks_soa):
            with pytest.raises(error):
                kernel(*args)


@pytest.mark.parametrize(
    ("column", "bit"),
    [(1, 0), (2, 1), (3, 2), (4, 3), (5, 4), (8, 5), (9, 6), (10, 7), (11, 8), (12, 9), (15, 12), (16, 13)],
)
def test_nonfinite_subfeatures_are_missing_not_zero(column: int, bit: int) -> None:
    cols = _pack_signal_buckets_soa(_build_mixed_buckets(20))
    for i, value in ((1, np.inf), (3, np.nan), (4, -np.inf)):
        cols[0][i] |= 1 << bit
        cols[column][i] = value
    masks = list(cols[0])
    expected_masks = masks.copy()
    for i in (1, 3, 4):
        expected_masks[i] &= ~(1 << bit)
    expected = reference.detect_hotspot_ticks_soa(expected_masks, *cols[1:], 9, 2, 3, 0.0)
    assert expected
    for kernel in (dispatcher.detect_hotspot_ticks_soa, reference.detect_hotspot_ticks_soa):
        actual = kernel(*cols, 9, 2, 3, 0.0)
        assert list(cols[0]) == masks
        assert len(actual) == len(expected)
        for row, target in zip(actual, expected, strict=True):
            assert row[0] == target[0]
            for values, wanted in zip(row[1:], target[1:], strict=True):
                assert all(v is None or np.isfinite(v) for v in values)
                assert values == pytest.approx(wanted)


def test_float_columns_support_lists_and_strided_big_endian_views() -> None:
    cols = _pack_signal_buckets_soa(_build_mixed_buckets(81))
    assert isinstance(cols[1], array) and cols[1].typecode == "d"
    expected = dispatcher.detect_hotspot_ticks_soa(*cols, 9, 2, 3, 0.45)
    for values in [list(cols[1]), np.asarray(cols[1][::-1], dtype=">f8")[::-1]]:
        assert dispatcher.detect_hotspot_ticks_soa(cols[0], values, *cols[2:], 9, 2, 3, 0.45) == expected


def test_soa_hotspot_kernel_matches_python_fallback_and_oop_reference() -> None:
    cfg = HotspotDetectorConfig(
        bucket_s=10.0,
        baseline_window_s=90.0,
        detector_tick_s=20.0,
        min_baseline_buckets=3,
        detection_threshold=0.45,
    )
    buckets = _build_mixed_buckets(360, seed=42)
    soa_cols = _pack_signal_buckets_soa(buckets)

    rust_rows = dispatcher.detect_hotspot_ticks_soa(*soa_cols, 9, 2, 3, 0.45)
    py_rows = reference.detect_hotspot_ticks_soa(*soa_cols, 9, 2, 3, 0.45)

    assert len(rust_rows) == len(py_rows)
    assert len(rust_rows) > 5
    for r_row, p_row in zip(rust_rows, py_rows, strict=True):
        assert r_row[0] == p_row[0]
        for rs, ps in zip(r_row[1], p_row[1], strict=True):
            if ps is None:
                assert rs is None
            else:
                assert rs == pytest.approx(ps, abs=1e-12)
        for rv, pv in zip(r_row[2], p_row[2], strict=True):
            assert rv == pytest.approx(pv, abs=1e-12)
        for rn, pn in zip(r_row[3], p_row[3], strict=True):
            assert rn == pytest.approx(pn, abs=1e-12)

    detector = HotspotDetector(cfg)
    soa_drafts = detector.detect(99, buckets)
    oop_drafts = _oop_reference_detect(detector, 99, buckets)

    assert len(soa_drafts) == len(oop_drafts)
    for d_soa, d_oop in zip(soa_drafts, oop_drafts, strict=True):
        assert d_soa.event_key == d_oop.event_key
        assert d_soa.start_ts == d_oop.start_ts
        assert d_soa.peak_ts == d_oop.peak_ts
        assert d_soa.end_ts == d_oop.end_ts
        assert d_soa.heat_score == pytest.approx(d_oop.heat_score, abs=1e-12)
        assert d_soa.clip_score == pytest.approx(d_oop.clip_score, abs=1e-12)
        assert d_soa.semantic_confidence == pytest.approx(d_oop.semantic_confidence, abs=1e-12)
        assert d_soa.evidence_coverage == pytest.approx(d_oop.evidence_coverage, abs=1e-12)
        assert d_soa.transcript_text == d_oop.transcript_text
        assert len(d_soa.evidence) == len(d_oop.evidence)


@pytest.mark.parametrize("vocab_size", [0, 1, sys.maxsize])
@pytest.mark.parametrize("window", [2, sys.maxsize])
def test_soa_sparse_message_ids_use_observed_values_only(vocab_size: int, window: int) -> None:
    buckets = _build_mixed_buckets(36, seed=42)
    columns = _pack_signal_buckets_soa(buckets)
    ids = [[2**32 - 1, i % 2, 2**32 - 1] for i in range(len(buckets))]
    args = (*columns[:6], ids, vocab_size, *columns[8:], sys.maxsize, window, 3, 0.0)
    expected = reference.detect_hotspot_ticks_soa(*args)
    actual = dispatcher.detect_hotspot_ticks_soa(*args)
    assert expected
    for row, reference_row in zip(actual, expected, strict=True):
        assert row[0] == reference_row[0]
        assert row[2] == pytest.approx(reference_row[2], abs=1e-12)


def test_soa_hotspot_kernel_handles_lone_surrogates_and_validation() -> None:
    start = datetime(2026, 9, 1, 0, 0, 0)
    buckets = [
        SignalBucket(
            start_ts=start + timedelta(seconds=i * 10),
            end_ts=start + timedelta(seconds=(i + 1) * 10),
            asr_text=f"正常文本\ud800词项{i}",
            asr_keyword_score=0.9,
            asr_speech_rate=4.0,
        )
        for i in range(8)
    ]
    cfg = HotspotDetectorConfig(detection_threshold=0.1)
    detector = HotspotDetector(cfg)
    assert len(detector.detect(1, buckets)) == len(_oop_reference_detect(detector, 1, buckets))

    cols = _pack_signal_buckets_soa(buckets)
    args = (*cols, 4, 2, 3, 0.0)
    visual = [None] * 5 + [1.0, None, 0.5]
    expected = reference.detect_hotspot_ticks_soa(*args, visual=visual)
    assert expected and expected != reference.detect_hotspot_ticks_soa(*args)
    actual = dispatcher.detect_hotspot_ticks_soa(*args, visual=visual)
    for row, ref in zip(actual, expected, strict=True):
        assert row[0] == ref[0]
        assert row[2] == pytest.approx(ref[2], abs=1e-12)
    with pytest.raises(ValueError, match="tick_count"):
        dispatcher.detect_hotspot_ticks_soa(*cols, 9, 0, 3, 0.5)


def test_danmaku_center_weighted_rate_parity_and_edge_cases() -> None:
    rng = random.Random(2026)
    offsets = array("d", [rng.uniform(0.0, 90.0) for _ in range(250)])
    values = array("d", [rng.choice([1.0, 1.5, 2.0, 5.0]) for _ in range(250)])

    rust_rate = dispatcher.danmaku_center_weighted_rate(offsets, values, 45.0, 90.0, 30.0, 3.0)
    py_rate = reference.danmaku_center_weighted_rate(offsets, values, 45.0, 90.0, 30.0, 3.0)
    np_rate = dispatcher.danmaku_center_weighted_rate(
        np.asarray(offsets, dtype=np.float64),
        np.asarray(values, dtype=np.float64),
        45.0,
        90.0,
        30.0,
        3.0,
    )
    assert rust_rate == pytest.approx(py_rate, abs=1e-12)
    assert np_rate == pytest.approx(py_rate, abs=1e-12)
    assert dispatcher.danmaku_center_weighted_rate([], [], 10.0, 20.0) == 0.0
    assert dispatcher.danmaku_center_weighted_rate([1.0], [1.0], 10.0, 0.0) == 0.0
    assert dispatcher.danmaku_center_weighted_rate([1.0], [1.0], 10.0, math.nan) == 0.0


def test_danmaku_score_explain_reuses_baseline_without_duplicate_queries(
    temp_db: None,
    monkeypatch: MonkeyPatch,
) -> None:
    from app.db.entities import Danmaku
    from app.db.session import get_session

    base_ts = datetime(2026, 9, 1, 20, 0, 0)
    with get_session() as db:
        for i in range(30):
            db.add(Danmaku(session_id=88, room_id=1, ts=base_ts + timedelta(seconds=i * 15), content="基线"))
        for i in range(20):
            db.add(
                Danmaku(
                    session_id=88,
                    room_id=1,
                    ts=base_ts + timedelta(seconds=600 + i * 2),
                    content="爆发",
                )
            )

    baseline_calls = 0
    real_baseline = highlight._danmaku_baseline

    def counted_baseline(*args, **kwargs):
        nonlocal baseline_calls
        baseline_calls += 1
        return real_baseline(*args, **kwargs)

    monkeypatch.setattr(highlight, "_danmaku_baseline", counted_baseline)
    win_start = base_ts + timedelta(seconds=590)
    win_end = base_ts + timedelta(seconds=650)
    explained = highlight.danmaku_score_explain(88, win_start, win_end)
    assert baseline_calls == 1

    direct_score = highlight._danmaku_score(88, win_start, win_end)
    assert explained["score"] == pytest.approx(round(direct_score, 4))
    assert explained["window_danmaku_count"] == 20
