from __future__ import annotations

import json
from datetime import datetime, timedelta

import numpy as np
import pytest

from app.analysis.audio import AudioFeatures
from app.analysis.room_config import merge_room_config
from app.core.config import settings
from app.db.entities import Danmaku, LiveRoom, RawSegment, RecordingSession, Transcript
from app.db.session import get_session
from app.pipeline.highlight_plugins import build_highlight_scoring_request
from tests.source_fixtures import add_danmaku_evidence


def test_host_builds_complete_highlight_request_without_exposing_orm(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "danmaku_event_lag_s", 7.5)
    started_at = datetime(2026, 1, 2, 12, 0, 0)
    with get_session() as db:
        room = LiveRoom(input_url="https://live.bilibili.com/123", room_id=123)
        room.room_config_json = json.dumps(merge_room_config(room, {"highlight_scorer_mode": "shadow"}))
        db.add(room)
        db.flush()
        assert room.id is not None
        recording = RecordingSession(room_id=room.id, started_at=started_at)
        db.add(recording)
        db.flush()
        assert recording.id is not None
        add_danmaku_evidence(db, recording.id, started_at, started_at + timedelta(seconds=120))
        segment = RawSegment(
            session_id=recording.id,
            seq=0,
            file_path="segment.mp4",
            start_ts=started_at + timedelta(seconds=60),
            end_ts=started_at + timedelta(seconds=90),
            duration_s=30.0,
        )
        db.add(segment)
        db.flush()
        assert segment.id is not None
        db.add(
            Transcript(
                segment_id=segment.id,
                final_text="高光测试",
                words_json=json.dumps(
                    [
                        {"w": "高光", "start": 0.0, "end": 0.8},
                    ]
                ),
                avg_logprob=-0.2,
                review_risk_score=0.1,
                auxiliary_json=json.dumps({"emotions": [{"type": "laughter"}]}),
            )
        )
        db.add(
            Danmaku(
                session_id=recording.id,
                room_id=123,
                ts=started_at + timedelta(seconds=40),
                content="基线",
                user="a",
            )
        )
        db.add(
            Danmaku(
                session_id=recording.id,
                room_id=123,
                ts=started_at + timedelta(seconds=70),
                content="爆了！",
                user="b",
            )
        )
        db.commit()
        segment_id = segment.id

    audio = AudioFeatures(
        sample_rate=16000,
        hop_s=0.1,
        times=np.asarray([0.0, 0.1]),
        rms=np.asarray([0.2, 1.0]),
        duration_s=30.0,
        silences=[(0.0, 3.0)],
    )
    from sqlalchemy import event

    from app.db.session import engine

    checkouts: list[int] = []

    def checked_out(connection: object, _record: object, _proxy: object) -> None:
        checkouts.append(id(connection))

    event.listen(engine, "checkout", checked_out)
    try:
        request = build_highlight_scoring_request(segment_id, audio_features=audio, rule_score=0.42)
    finally:
        event.remove(engine, "checkout", checked_out)
    assert len(checkouts) == 1

    assert request.segment_id == segment_id
    assert request.room_mode == "shadow"
    assert request.rule_score == 0.42
    assert request.transcript_text == "高光测试"
    assert request.words is not None
    assert [word.text for word in request.words] == ["高光"]
    assert [item.content for item in request.baseline_danmaku] == ["基线"]
    assert [item.content for item in request.window_danmaku] == ["爆了！"]
    assert request.window_danmaku[0].ts == started_at + timedelta(seconds=62.5)
    assert request.danmaku_available is True
    assert request.audio is not None
    assert request.audio.rms_peak == 1.0
    assert request.audio.silence_ratio == 0.1


def test_host_rejects_non_current_word_timestamp_fields(temp_db: None) -> None:
    """ASR 词时间戳只接受 w/start/end，不读取旧 word 字段。"""
    started_at = datetime(2026, 1, 2, 12, 0, 0)
    with get_session() as db:
        room = LiveRoom(input_url="https://live.bilibili.com/456", room_id=456)
        db.add(room)
        db.flush()
        recording = RecordingSession(room_id=room.id, started_at=started_at)
        db.add(recording)
        db.flush()
        segment = RawSegment(
            session_id=recording.id,
            seq=0,
            file_path="segment.mp4",
            start_ts=started_at,
            end_ts=started_at + timedelta(seconds=30),
            duration_s=30.0,
        )
        db.add(segment)
        db.flush()
        db.add(
            Transcript(
                segment_id=segment.id,
                final_text="旧字段",
                words_json=json.dumps([{"word": "旧字段", "start": 0.0, "end": 1.0}]),
            )
        )
        db.flush()
        segment_id = segment.id
    assert segment_id is not None
    audio = AudioFeatures(
        sample_rate=16000,
        hop_s=0.1,
        times=np.asarray([0.0]),
        rms=np.asarray([0.2]),
        duration_s=30.0,
        silences=[],
    )

    with pytest.raises(ValueError, match="w/start/end"):
        build_highlight_scoring_request(segment_id, audio_features=audio, rule_score=0.1)


def test_room_config_rejects_invalid_highlight_scorer_mode(temp_db: None) -> None:
    room = LiveRoom(input_url="https://live.bilibili.com/123")

    with pytest.raises(ValueError, match="inherit/off/shadow/champion"):
        merge_room_config(room, {"highlight_scorer_mode": "invalid"})
