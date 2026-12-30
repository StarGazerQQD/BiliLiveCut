from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.db.entities import Danmaku, RawSegment, RecordingSession
from app.recording.source_clocks import MessageClock, SourceIdentity, bilibili_clock
from app.recording.source_location import SessionMedia

START = datetime(2026, 1, 1, tzinfo=UTC)


def _at(seconds: float) -> datetime:
    return START + timedelta(seconds=seconds)


def _segment(number: int, first: int, last: int, name: str = "part.ts") -> RawSegment:
    return RawSegment(
        id=number,
        session_id=7,
        seq=number - 1,
        file_path=name,
        start_ts=_at(first),
        end_ts=_at(last),
        duration_s=last - first,
    )


def _map(segments: list[RawSegment], platform: str = "bilibili") -> SessionMedia:
    identity = SourceIdentity(
        namespace="original", origin="recording", attempts=["part000_aaaaaaaaaaaa_", "part001_bbbbbbbbbbbb_"]
    )
    return SessionMedia(RecordingSession(id=7, room_id=22, started_at=START), segments, identity, platform, 2.5)


def test_session_maps_batch_unique_sessions_under_legacy_limit(temp_db: None) -> None:
    import sqlite3

    from app.db.entities import LiveRoom
    from app.db.session import get_session
    from app.recording.source_location import session_maps

    with get_session() as db:
        db.add(LiveRoom(id=1, input_url="1", room_id=1))
        db.flush()
        db.add_all(RecordingSession(id=sid, room_id=1, started_at=START) for sid in range(1, 402))
        db.flush()
        driver = db.connection().connection.driver_connection
        before = driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        try:
            assert not session_maps(db, [])
            results = session_maps(db, iter([1, *range(1, 402), 401, 900]))
            assert set(results) == set(range(1, 402))
        finally:
            driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, before)


def test_reused_candidate_and_transcript_rowids_keep_separate_sources(temp_db: None) -> None:
    from app.db.entities import HighlightCandidate, Transcript
    from app.db.session import get_session

    first, second = _segment(1, 0, 10), _segment(2, 10, 20)
    media = _map([first, second])
    with get_session() as db:
        db.add_all([first, second])
        previous = HighlightCandidate(
            session_id=7, peak_ts=START, start_ts=START, end_ts=_at(10), created_at=START, dedup_hash="previous"
        )
        transcript = Transcript(segment_id=1, final_text="第一段")
        db.add_all([previous, transcript])
        db.flush()
        prior_ids = previous.id, transcript.id
        prior_keys = media.candidate_key(previous), media.transcript(first).evidence_id
        db.delete(previous)
        db.delete(transcript)
        db.flush()
        current = HighlightCandidate(
            session_id=7, peak_ts=START, start_ts=START, end_ts=_at(10), created_at=_at(1), dedup_hash="current"
        )
        replacement = Transcript(segment_id=2, final_text="第二段")
        db.add_all([current, replacement])
        db.flush()
        assert current.id == prior_ids[0]
        assert replacement.id > prior_ids[1]
        assert media.candidate_key(current) != prior_keys[0]
        assert media.transcript(second).evidence_id != prior_keys[1]
        db.delete(replacement)
        db.flush()
        imported = Transcript(id=prior_ids[1], segment_id=second.id, final_text="历史第二段")
        db.add(imported)
        db.flush()
        assert media.transcript(db.get(RawSegment, imported.segment_id)).evidence_id != prior_keys[1]
        regenerated = Transcript(segment_id=first.id, final_text="第一段重算")
        db.add(regenerated)
        db.flush()
        assert regenerated.id != prior_ids[1]
        assert media.transcript(db.get(RawSegment, regenerated.segment_id)).evidence_id == prior_keys[1]


def test_range_records_missing_wall_time_and_seeks_from_the_reconnected_file() -> None:
    media = _map(
        [
            _segment(1, 0, 10),
            _segment(2, 12, 22, r"C:\storage\private\part001_bbbbbbbbbbbb_0000.ts"),
            _segment(3, 22, 32, "part001_bbbbbbbbbbbb_0001.ts"),
        ]
    )
    location = media.locate("candidate", _at(7), _at(25), time_basis="candidate_window")
    assert location.status == "partial"
    assert [(s.status, s.segment_id, s.source_start_s, s.source_end_s, s.reconnect) for s in location.spans] == [
        ("located", 1, 7, 10, False),
        ("gap", None, None, None, False),
        ("located", 2, 0, 10, True),
        ("located", 3, 0, 3, False),
    ]
    assert location.spans[1].session_start_s == 10 and location.spans[1].session_end_s == 12
    assert location.spans[2].file_name == "part001_bbbbbbbbbbbb_0000.ts"
    assert location.spans[2].media_url == "/api/sessions/7/segments/2/source"
    seam = media.locate("point", _at(22), _at(22), time_basis="platform_event", allow_media=False).spans
    assert len(seam) == 1 and seam[0].segment_id == 3 and seam[0].source_start_s == 0
    assert seam[0].media_url is None


def test_overlap_requires_valid_owner_and_duration_limits_coverage() -> None:
    first = _segment(1, 0, 12)
    first.duration_s = 10
    media = _map([first, _segment(2, 5, 15)])
    location = media.locate("event", _at(2), _at(12), time_basis="event_window")
    assert [(s.status, s.session_start_s, s.session_end_s) for s in location.spans] == [
        ("located", 2, 5),
        ("ambiguous", 5, 10),
        ("located", 10, 12),
    ]
    for owner, expected in ((1, 6), (2, 1), (99, None)):
        span = media.locate("event", _at(6), _at(6), time_basis="event_window", owner=owner).spans[0]
        assert span.source_start_s == expected
    assert media.locate("absent", _at(15), _at(15), time_basis="event_window").status == "gap"


def test_unplaced_segment_can_locate_its_own_transcript_but_not_an_external_event() -> None:
    local = RawSegment(id=2, session_id=7, seq=2, file_path="part.mkv", duration_s=20)
    media = _map([local, _segment(1, 0, 10)])
    assert media.locate("event", _at(12), _at(12), time_basis="event_window").status == "unknown"
    transcript = media.transcript(local)
    assert transcript.evidence_id == "original:raw_segments:2:full_transcript" and transcript.status == "located"
    assert transcript.session_start_s is None and transcript.session_end_s is None
    assert transcript.spans[0].source_start_s == 0 and transcript.spans[0].source_end_s == 20


@pytest.mark.parametrize("platform", ["bilibili", "local", "unknown", "external"])
def test_comment_metadata_preserves_clocks_and_original_keys(platform: str) -> None:
    row = Danmaku(id=23, session_id=7, room_id=22, ts=_at(9).replace(tzinfo=None), msg_type="superchat")
    media = _map([_segment(1, 0, 10)], platform)
    for clock in (None, MessageClock(occurred_at=_at(3), collected_at=_at(10), archive_record="journal:origin:135")):
        metadata = media.comment_metadata(row, clock)
        original = media.comment(row, clock)
        assert (metadata.evidence_id, metadata.occurred_at, metadata.collected_at) == (
            original.evidence_id,
            original.occurred_at,
            original.collected_at,
        )


def test_sc_preserves_platform_clock_receipt_and_historical_lag_estimate() -> None:
    row = Danmaku(id=23, session_id=7, room_id=22, ts=_at(9).replace(tzinfo=None), msg_type="superchat")
    segments = [_segment(1, 0, 10)]
    clock = bilibili_clock({"cmd": "SUPER_CHAT_MESSAGE", "data": {"start_time": _at(3).timestamp()}})
    assert clock is not None
    clock.archive_record = "journal:origin:135"
    observed = _map(segments).comment(row, clock)
    assert observed.evidence_id == "original:danmaku:journal:origin:135"
    assert (observed.time_basis, observed.occurred_at, observed.collected_at, observed.session_start_s) == (
        "platform_event",
        _at(3),
        _at(9),
        3,
    )
    for invalid in (None, float("inf"), "unknown", -1):
        assert bilibili_clock({"cmd": "SUPER_CHAT_MESSAGE", "data": {"start_time": invalid}}) is None
    estimated = _map(segments).comment(row, None)
    assert (estimated.time_basis, estimated.occurred_at, estimated.collected_at, estimated.session_start_s) == (
        "estimated_from_receipt",
        None,
        _at(9),
        6.5,
    )
    imported = _map(segments, "local").comment(row, None)
    assert (
        imported.time_basis == "import_media_offset" and imported.occurred_at is None and imported.collected_at is None
    )
    external = _map(segments, "external").comment(row, MessageClock(collected_at=_at(13)))
    assert (external.occurred_at, external.collected_at, external.session_start_s) == (_at(9), _at(13), 9)


def test_segment_playback_accepts_only_registered_session_media(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import settings
    from app.db.session import get_session
    from app.web.services.transcripts import TranscriptMediaError, TranscriptNotFoundError, play_segment_source

    storage = tmp_path / "storage"
    media = storage / "raw/session_7/part.mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"controlled")
    monkeypatch.setattr(settings, "storage_root", str(storage))
    with get_session() as db:
        for number, path in (
            (1, media),
            (2, storage / "raw/session_8/another.mp4"),
            (3, media.with_name("missing.mp4")),
        ):
            db.add(RawSegment(id=number, session_id=7, seq=number, file_path=str(path)))
    assert play_segment_source(7, 1) == media
    with pytest.raises(TranscriptNotFoundError):
        play_segment_source(8, 1)
    with pytest.raises(TranscriptMediaError, match="受控"):
        play_segment_source(7, 2)
    with pytest.raises(TranscriptMediaError, match="不存在"):
        play_segment_source(7, 3)
