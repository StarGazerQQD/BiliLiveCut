"""候选时间边界与默认出片敏感度回归测试。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.analysis.highlight import candidate_time_bounds, contiguous_recording_range, contiguous_recording_start
from app.analysis.scoring_config import ScoringConfig
from app.core.config import Settings
from app.db.entities import LiveRoom


def test_candidate_time_bounds_keeps_sixty_seconds_of_available_context() -> None:
    """LLM 建议过晚时仍必须保留可用的 60 秒前文。"""
    base = datetime(2026, 8, 2, tzinfo=UTC)
    segment_start = base + timedelta(seconds=300)

    start, end, peak = candidate_time_bounds(
        segment_start=segment_start,
        available_start=base,
        available_end=base + timedelta(seconds=600),
        peak_offset_s=20,
        minimum_pre_roll_s=60,
        minimum_post_roll_s=30,
        suggested_start_offset_s=10,
        suggested_end_offset_s=80,
        silences=[],
    )

    assert peak == base + timedelta(seconds=320)
    assert start == base + timedelta(seconds=260)
    assert (peak - start).total_seconds() == 60
    assert end == base + timedelta(seconds=380)


def test_candidate_time_bounds_clamps_to_recorded_range() -> None:
    """录像开头不足前文或本段尚无后文时，候选不得越界。"""
    base = datetime(2026, 8, 2, tzinfo=UTC)
    start, end, _ = candidate_time_bounds(
        segment_start=base + timedelta(seconds=300),
        available_start=base + timedelta(seconds=280),
        available_end=base + timedelta(seconds=330),
        peak_offset_s=20,
        minimum_pre_roll_s=60,
        minimum_post_roll_s=30,
        suggested_start_offset_s=None,
        suggested_end_offset_s=None,
        silences=[],
    )

    assert start == base + timedelta(seconds=280)
    assert end == base + timedelta(seconds=330)


def test_candidate_time_bounds_cannot_end_before_analysis_window() -> None:
    """LLM 把事件开始点误填为出点时，不得切掉爆点和配置的后文。"""
    base = datetime(2026, 8, 3, tzinfo=UTC)

    start, end, peak = candidate_time_bounds(
        segment_start=base,
        available_start=base,
        available_end=base + timedelta(seconds=120),
        peak_offset_s=60,
        minimum_pre_roll_s=20,
        minimum_post_roll_s=15,
        suggested_start_offset_s=45,
        suggested_end_offset_s=55,
        silences=[],
    )

    assert start == base + timedelta(seconds=40)
    assert peak == base + timedelta(seconds=60)
    assert end == base + timedelta(seconds=75)


def test_candidate_time_bounds_snaps_only_outward() -> None:
    """自然停顿吸附不得把 LLM 建议的入点推后或把出点提前。"""
    base = datetime(2026, 8, 3, tzinfo=UTC)

    start, end, _ = candidate_time_bounds(
        segment_start=base,
        available_start=base,
        available_end=base + timedelta(seconds=120),
        peak_offset_s=50,
        minimum_pre_roll_s=10,
        minimum_post_roll_s=10,
        suggested_start_offset_s=35,
        suggested_end_offset_s=70,
        silences=[(37, 39), (66, 68)],
    )

    assert start == base + timedelta(seconds=35)
    assert end == base + timedelta(seconds=70)


def test_candidate_time_bounds_may_snap_outward_to_natural_pauses() -> None:
    """候选外侧五秒内存在自然停顿时仍应允许扩展到该停顿。"""
    base = datetime(2026, 8, 3, tzinfo=UTC)

    start, end, _ = candidate_time_bounds(
        segment_start=base,
        available_start=base,
        available_end=base + timedelta(seconds=120),
        peak_offset_s=50,
        minimum_pre_roll_s=10,
        minimum_post_roll_s=10,
        suggested_start_offset_s=None,
        suggested_end_offset_s=None,
        silences=[(35, 37), (63, 65)],
    )

    assert start == base + timedelta(seconds=36)
    assert end == base + timedelta(seconds=64)


def test_candidate_time_bounds_uses_dynamic_minimum_context() -> None:
    """分析窗口仍可很长，但无 LLM 扩展时成片只保留动态最小上下文。"""
    base = datetime(2026, 8, 3, tzinfo=UTC)

    start, end, peak = candidate_time_bounds(
        segment_start=base,
        available_start=base,
        available_end=base + timedelta(seconds=180),
        peak_offset_s=90,
        suggested_start_offset_s=None,
        suggested_end_offset_s=None,
        silences=[],
        minimum_pre_roll_s=20,
        minimum_post_roll_s=12,
    )

    assert start == base + timedelta(seconds=70)
    assert peak == base + timedelta(seconds=90)
    assert end == base + timedelta(seconds=102)


def test_candidate_time_bounds_accepts_mixed_utc_representations() -> None:
    """SQLite 无时区时间与 API 有时区时间混用时仍应生成同一 UTC 边界。"""
    aware = datetime(2026, 8, 3, tzinfo=UTC)
    naive = aware.replace(tzinfo=None)

    start, end, peak = candidate_time_bounds(
        segment_start=naive + timedelta(seconds=60),
        available_start=aware,
        available_end=aware + timedelta(seconds=180),
        peak_offset_s=30,
        suggested_start_offset_s=None,
        suggested_end_offset_s=None,
        silences=[],
        minimum_pre_roll_s=20,
        minimum_post_roll_s=12,
    )

    assert start == naive + timedelta(seconds=70)
    assert peak == naive + timedelta(seconds=90)
    assert end == naive + timedelta(seconds=102)


def test_contiguous_recording_start_stops_at_stream_gap() -> None:
    """前文扩展不得跨越断流缺口。"""
    from app.db.entities import RawSegment

    base = datetime(2026, 8, 2, tzinfo=UTC)
    before_gap = RawSegment(
        id=1,
        session_id=1,
        seq=1,
        file_path="before-gap.ts",
        start_ts=base,
        end_ts=base + timedelta(seconds=300),
    )
    after_gap = RawSegment(
        id=2,
        session_id=1,
        seq=2,
        file_path="after-gap.ts",
        start_ts=base + timedelta(seconds=310),
        end_ts=base + timedelta(seconds=610),
    )
    current = RawSegment(
        id=3,
        session_id=1,
        seq=3,
        file_path="current.ts",
        start_ts=base + timedelta(seconds=610),
        end_ts=base + timedelta(seconds=910),
    )

    assert contiguous_recording_start([before_gap, after_gap, current], current) == after_gap.start_ts


def test_contiguous_recording_range_includes_recorded_following_segments() -> None:
    """已录制的相邻后续分段可作为跨片段候选的尾部。"""
    from app.db.entities import RawSegment

    base = datetime(2026, 8, 2, tzinfo=UTC)
    previous = RawSegment(
        id=1,
        session_id=1,
        seq=0,
        file_path="0.ts",
        start_ts=base,
        end_ts=base + timedelta(seconds=300),
    )
    current = RawSegment(
        id=2,
        session_id=1,
        seq=1,
        file_path="1.ts",
        start_ts=base + timedelta(seconds=300),
        end_ts=base + timedelta(seconds=600),
    )
    following = RawSegment(
        id=3,
        session_id=1,
        seq=2,
        file_path="2.ts",
        start_ts=base + timedelta(seconds=600),
        end_ts=base + timedelta(seconds=900),
    )

    assert contiguous_recording_range([previous, current, following], current) == (
        previous.start_ts,
        following.end_ts,
    )


@pytest.mark.parametrize(
    ("duration", "next_start", "extra_start", "expected_end"),
    [
        (9.5, 10, None, 9.5),
        (10, 10.5, None, 10),
        (11, 10, None, 10),
        (10, 10, 16, 16),
    ],
)
def test_candidate_context_stops_at_the_first_unrenderable_boundary(
    duration: float, next_start: float, extra_start: float | None, expected_end: float
) -> None:
    from app.db.entities import RawSegment

    base = datetime(2026, 8, 2, tzinfo=UTC)
    intervals = [(0.0, 10.0, duration), (next_start, 20.0, 20.0 - next_start)]
    if extra_start is not None:
        intervals.append((extra_start, 30.0, 30.0 - extra_start))
    segments = [
        RawSegment(
            id=index + 1,
            session_id=1,
            seq=index,
            file_path=f"{index}.ts",
            start_ts=base + timedelta(seconds=start),
            end_ts=base + timedelta(seconds=end),
            duration_s=length,
        )
        for index, (start, end, length) in enumerate(intervals)
    ]
    assert contiguous_recording_range(segments, segments[0]) == (base, base + timedelta(seconds=expected_end))


def test_default_thresholds_are_candidate_friendly_without_schema_drift() -> None:
    """推荐阈值来自应用配置，表模型默认值保持兼容已有 Schema 指纹。"""
    settings = Settings(_env_file=None)
    room = LiveRoom(input_url="test")

    assert settings.highlight_init_threshold == pytest.approx(0.28)
    assert settings.highlight_threshold == pytest.approx(0.38)
    assert settings.highlight_review_threshold == pytest.approx(0.32)
    assert settings.highlight_auto_approve_threshold == pytest.approx(0.72)
    assert settings.auto_publish_threshold == pytest.approx(0.80)
    assert room.highlight_threshold == pytest.approx(0.65)
    assert room.review_threshold == pytest.approx(0.50)
    assert room.auto_approve_threshold == pytest.approx(0.82)
    assert ScoringConfig().pre_roll_s == pytest.approx(60)


def test_event_first_asr_priority_defaults_and_order_validation() -> None:
    """局部、近实时和后台 ASR 必须保持严格优先级顺序。"""
    configured = Settings(_env_file=None)

    assert configured.hotspot_asr_priority == 10
    assert configured.near_live_asr_priority == 50
    assert configured.background_asr_priority == 100
    assert configured.hotspot_asr_pre_roll_s == pytest.approx(35)
    assert configured.hotspot_asr_post_roll_s == pytest.approx(55)

    with pytest.raises(ValueError, match="ASR 优先级"):
        Settings(
            _env_file=None,
            hotspot_asr_priority=50,
            near_live_asr_priority=10,
            background_asr_priority=100,
        )
