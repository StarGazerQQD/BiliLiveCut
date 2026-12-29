from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.analysis.event_rule_features import event_rule_features

START = datetime(2026, 8, 31, tzinfo=UTC)
END = START + timedelta(seconds=20)


def test_window_measures_eight_dimensions_without_using_outside_peaks() -> None:
    timing = {
        "scope": "hotspot_window",
        "coordinate": "source_segment_seconds",
        "precision": "word",
        "words": [
            {"w": "哈", "start": 10, "end": 10.1},
            {"w": "哈", "start": 11, "end": 11.1},
            {"w": "哈哈哈", "start": 30, "end": 31},
        ],
    }
    window = {
        "type": "asr",
        "start_ts": START.isoformat(),
        "end_ts": (END + timedelta(seconds=1)).isoformat(),
        "detail": {"asr_timing": timing, "start_offset_s": 10, "end_offset_s": 31, "state": "available"},
    }
    evidence = [
        window,
        window,
        {"type": "asr", "metrics": {"keyword_score": 0.5, "speech_rate": 18}},
        {"type": "audio", "start_ts": START.isoformat(), "end_ts": END.isoformat(), "metrics": {"score": 0.2}},
        {
            "type": "audio",
            "start_ts": END.isoformat(),
            "end_ts": (END + timedelta(seconds=1)).isoformat(),
            "metrics": {"score": 1},
        },
        {"type": "danmaku", "metrics": {"count": 8, "repetition": 0.1, "intensity": 0.4, "high_emotion": 0.1}},
    ]
    signals = {"audio": 0.99, "asr": 0.97, "sensevoice": 0.6, "danmaku": 0, "trend": 0.4}
    scores = event_rule_features(signals, json.dumps({"items": evidence}), START, END)
    assert scores == pytest.approx(
        dict(
            volume=0.2,
            danmaku=0,
            keywords=0.5,
            speech_rate=1,
            laughter=0.4,
            trend=0.4,
            danmaku_sentiment=0.2,
            audio_events=0.6,
        )
    )

    # 跨段候选只转写了其中一段，重复窗口不能扩大已知覆盖范围。
    partial = event_rule_features(signals, json.dumps({"items": [window, window]}), START, END + timedelta(seconds=5))
    assert "speech_rate" not in partial
    assert partial["laughter"] == 1


@pytest.mark.parametrize("count", [None, -1, 0, True, "10"])
def test_unavailable_asr_and_invalid_values_never_fill_missing_dimensions(count: object) -> None:
    signals = {"audio": True, "danmaku": 1.2, "sensevoice": -0.1, "asr": 0.8, "trend": float("nan")}
    evidence = [
        {"type": "asr", "score": 1.0, "detail": {"state": "unavailable"}, "excerpts": ["哈哈"]},
        {"type": "asr", "metrics": {"speech_rate": 5, "keyword_score": False}},
        {"type": "trend", "start_ts": "?", "metrics": {"score": 1}},
        {"type": "audio", "metrics": {"score": "1"}},
        {"type": "danmaku", "metrics": {"count": count, "repetition": 0.9, "intensity": 1, "high_emotion": 1}},
    ]
    assert event_rule_features(signals, json.dumps({"items": evidence}), START, END) == {}
    assert event_rule_features({"audio": 0}, None, START, END) == {"volume": 0}
    assert event_rule_features({"audio": 0.9}, None, START, START) == {}
