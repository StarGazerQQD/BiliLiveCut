from __future__ import annotations

import asyncio
import csv
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import Session, select

from app.core.paths import resolve_storage_path, session_raw_dir
from app.db.entities import AppSetting, LiveRoom, RawSegment, RecordingSchedule, RecordingSession
from app.db.session import get_session
from app.recording import intents
from app.recording.recorder import Recorder
from app.recording.recovery import recover_pending_recordings
from app.recording.segments import register_segment
from app.recording.source_location import SegmentCoverage
from app.recording.writer_ownership import SessionWriter
from app.sources.rooms import register_room, room_source
from app.web.services import rooms
from tests.integration.test_recording_progress import video as video
from tests.integration.test_source_runtime import RuntimeSource
from tests.integration.test_source_runtime import runtime as runtime


async def seed_execution() -> tuple[int, int, str, SessionWriter]:
    room = await register_room("123", True, "external")
    with get_session() as db:
        intent = intents.accept(db, room.id, room_source(room), pipeline=False, produce=False, origin="manual")
        session = RecordingSession(room_id=room.id, status="recording")
        db.add(session)
        db.flush()
        writer = SessionWriter.create(session_raw_dir(session.id))
        intents.bind_session(db, session.id, room.id, intent.generation, writer.identity)
        return room.id, session.id, intent.generation, writer


async def test_live_segments_use_csv_clock_across_rescan_and_reconnect(runtime: RuntimeSource, video: Path) -> None:
    room_id, session_id, _, writer = await seed_execution()
    directory = session_raw_dir(session_id)
    with get_session() as db:
        recorder = Recorder(room_source(db.get(LiveRoom, room_id)), room_id)
    recorder._session_id = session_id
    prefix = "part000_0123456789ab_"
    listing = directory / f"{prefix}segments.csv"
    first = datetime(2026, 1, 1, tzinfo=UTC)
    try:
        for index, mtime in enumerate((1, 9, 12)):
            path = directory / f"{prefix}{index:05d}.ts"
            path.write_bytes(video.read_bytes())
            os.utime(path, (first.timestamp() + mtime,) * 2)
            with listing.open("a", encoding="utf-8", newline="") as stream:
                offset = 0.000001 if index < 2 else 0.5
                csv.writer(stream).writerow([path.name, index + offset, index + 1 + offset])
            await recorder._scan_orphan_segments(listing, directory, prefix=prefix)
        reconnect = directory / "part003_abcdef123456_00000.ts"
        reconnect.write_bytes(video.read_bytes())
        os.utime(reconnect, (first.timestamp() + 30,) * 2)
        await recorder._register_segment(f"{reconnect.name},0,1", directory)
        with get_session() as db:
            rows = db.exec(select(RawSegment).order_by(RawSegment.seq)).all()
            assert len(rows) == 4
            assert rows[0].end_ts == rows[1].start_ts
            assert rows[2].start_ts - rows[1].end_ts == timedelta(microseconds=499999)
            assert rows[3].start_ts.replace(tzinfo=UTC) == first + timedelta(seconds=29)
            window = SegmentCoverage(session_id, rows, first).renderable_range(rows[1])
            assert window == (rows[0].start_ts, rows[1].end_ts)
    finally:
        writer.close()


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("delay", [-5, 20])
async def test_unlisted_tail_respects_committed_end_and_real_gaps(
    runtime: RuntimeSource, video: Path, recover: bool, delay: int
) -> None:
    room_id, sid, _, writer = await seed_execution()
    directory = session_raw_dir(sid)
    prefix = "part000_0123456789ab_"
    first, tail = [directory / f"{prefix}{index:05d}.ts" for index in range(2)]
    end = datetime(2026, 1, 1, tzinfo=UTC)
    listing = directory / f"{prefix}segments.csv"
    try:
        for path, offset in ((first, 0), (tail, delay)):
            path.write_bytes(video.read_bytes())
            os.utime(path, (end.timestamp() + offset,) * 2)
        listing.write_text(f"{first.name},0,1\n", encoding="utf-8")
        with get_session() as db:
            intents.adopt_attempt(db, sid, directory, prefix, listing)
            recorder = Recorder(room_source(db.get(LiveRoom, room_id)), room_id)
        if not recover:
            recorder._session_id = sid
            await recorder._scan_orphan_segments(listing, directory, prefix=prefix)
            await recorder._scan_orphan_segments(listing, directory, prefix=prefix)
    finally:
        writer.close()
    if recover:
        assert recover_pending_recordings(rooms.finalize_recording_requests) == [sid]
    with get_session() as db:
        rows = db.exec(select(RawSegment).order_by(RawSegment.seq)).all()
        assert len(rows) == 2
        if delay < 0:
            assert rows[1].start_ts == rows[0].end_ts
            assert SegmentCoverage(sid, rows, end).renderable_range(rows[0]) == (rows[0].start_ts, rows[1].end_ts)
        else:
            assert rows[1].start_ts > rows[0].end_ts
            assert rows[1].end_ts - rows[0].end_ts == timedelta(seconds=delay)


async def test_settlement_requires_last_writer_exit_and_preserves_only_adopted_media(
    runtime: RuntimeSource,
    video: Path,
) -> None:
    room_id, session_id, generation, writer = await seed_execution()
    directory = session_raw_dir(session_id)
    prefix = "part000_0123456789ab_"
    good, tail = [directory / f"{prefix}{index:05d}.ts" for index in range(2)]
    for path in (good, tail, directory / "part000_abcdef123456_00000.ts"):
        path.write_bytes(video.read_bytes())
    damaged = directory / f"{prefix}00002.ts"
    damaged.write_bytes(b"not valid media")
    listing = directory / f"{prefix}segments.csv"
    with listing.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerow([good.name, 0, 1])
        handle.write(f'"{tail.name},0,')
    with get_session() as db:
        intents.adopt_attempt(db, session_id, directory, prefix, listing)
    try:
        with pytest.raises(OSError):
            recover_pending_recordings(rooms.finalize_recording_requests)
        with get_session() as db:
            assert not db.exec(select(RawSegment)).all()
            assert db.get(RecordingSession, session_id).status == "recording"
    finally:
        writer.close()
    assert recover_pending_recordings(rooms.finalize_recording_requests) == [session_id]
    with get_session() as db:
        segments = db.exec(select(RawSegment).order_by(RawSegment.seq)).all()
        assert [resolve_storage_path(segment.file_path) for segment in segments] == [good, tail]
        assert [segment.seq for segment in segments] == [0, 1]
        assert all(segment.duration_s > 0 for segment in segments)
        assert db.get(RecordingSession, session_id).status == "interrupted"
        execution = intents.load_execution(db, session_id)
        assert execution.settled and len(execution.recovery_errors) == 2
        requests = {row.key: row.value for row in db.exec(select(AppSetting)).all()}
        assert intents.load_intent(db, room_id).generation == generation
    assert recover_pending_recordings(rooms.finalize_recording_requests) == []
    with get_session() as db:
        assert {row.key: row.value for row in db.exec(select(AppSetting)).all()} == requests
        assert len(db.exec(select(RawSegment)).all()) == 2
    assert damaged.is_file()


async def test_pending_winner_survives_rollback_and_clears_after_settlement(runtime: RuntimeSource) -> None:
    _, session_id, _, writer = await seed_execution()
    prefix = "part000_0123456789ab_"
    path = resolve_storage_path(writer.identity.path)
    with writer, pytest.raises(OSError, match="写入中断"), writer.staging_winner(prefix):
        raise OSError("写入中断")

    def interrupted(db: Session, sid: int) -> None:
        rooms.finalize_recording_requests(db, sid)
        raise OSError("提交中断")

    with pytest.raises(OSError, match="提交中断"):
        recover_pending_recordings(interrupted)
    assert path.read_bytes() == prefix.encode("ascii")
    assert recover_pending_recordings(rooms.finalize_recording_requests) == [session_id]
    assert path.stat().st_size == 0
    with get_session() as db:
        execution = intents.load_execution(db, session_id)
        assert execution.settled and [attempt.prefix for attempt in execution.attempts] == [prefix]


async def test_settlement_probes_only_unregistered_tail(
    runtime: RuntimeSource,
    video: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session_id, _, writer = await seed_execution()
    directory = session_raw_dir(session_id)
    prefix = "part000_0123456789ab_"
    good, tail = [directory / f"{prefix}{index:05d}.ts" for index in range(2)]
    try:
        for path in (good, tail):
            path.write_bytes(video.read_bytes())
        listing = directory / f"{prefix}segments.csv"
        with listing.open("w", encoding="utf-8", newline="") as handle:
            csv.writer(handle).writerow([good.name, 0, 1])
        with get_session() as db:
            intents.adopt_attempt(db, session_id, directory, prefix, listing)
            segment, created = register_segment(
                db,
                session_id,
                good,
                duration=1,
                ended_at=datetime.now(UTC),
                size=good.stat().st_size,
            )
            assert created
            registered_id = segment.id
        with get_session() as db:
            original = db.get(RawSegment, registered_id).model_dump()
    finally:
        writer.close()

    calls: list[Path] = []
    run = subprocess.run

    def traced_probe(
        command: list[str], *, capture_output: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append(Path(command[-1]).resolve())
        return run(command, capture_output=capture_output, check=check, timeout=timeout)

    monkeypatch.setattr("app.clipping.core.subprocess.run", traced_probe)
    assert recover_pending_recordings(rooms.finalize_recording_requests) == [session_id]
    assert calls == [tail.resolve()]
    with get_session() as db:
        assert db.get(RawSegment, registered_id).model_dump() == original
        segments = db.exec(select(RawSegment).where(RawSegment.session_id == session_id)).all()
        assert sorted((segment.seq, resolve_storage_path(segment.file_path)) for segment in segments) == [
            (0, good.resolve()),
            (1, tail.resolve()),
        ]
        assert all(segment.duration_s > 0 and segment.size_bytes > 0 for segment in segments)
    assert recover_pending_recordings(rooms.finalize_recording_requests) == []
    assert calls == [tail.resolve()]


async def test_recovery_budget_survives_restarts_and_explicit_start_resets_it(runtime: RuntimeSource) -> None:
    room_id, session_id, generation, writer = await seed_execution()
    writer.close()
    recover_pending_recordings(rooms.finalize_recording_requests)
    for attempt in range(1, intents.MAX_CRASH_RECOVERIES + 2):
        with get_session() as db:
            intent = intents.prepare_restarts(db)[0]
            assert intent.crashes == attempt
            assert intents.prepare_restarts(db)[0].crashes == attempt
            if attempt <= intents.MAX_CRASH_RECOVERIES:
                assert intent.state == "cooldown"
                intents.accept(
                    db,
                    room_id,
                    intent.source,
                    pipeline=False,
                    produce=False,
                    origin="manual",
                    previous_generation=intent.generation,
                )
            else:
                assert intent.state == "blocked"
                fresh = intents.accept(db, room_id, intent.source, pipeline=False, produce=False, origin="manual")
                assert fresh.crashes == 0 and fresh.generation != generation


async def test_manual_stop_before_session_creation_revokes_accepted_request(
    runtime: RuntimeSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    room = await register_room("123", True, "external")
    manager = rooms.RecorderManager()
    monkeypatch.setattr(rooms, "recorder_manager", manager)
    await manager.start(room.id, pipeline=False)
    with get_session() as db:
        accepted = intents.load_intent(db, room.id)
        assert accepted.state == "accepted" and accepted.session_id is None
    await manager.stop(room.id)
    with get_session() as db:
        assert intents.load_intent(db, room.id).state == "stopped"
        assert not intents.prepare_restarts(db)
    assert await rooms.auto_recover_interrupted_sessions() == []
    assert runtime.stream_calls == 0


async def test_old_finalizer_cannot_overwrite_later_manual_intent(runtime: RuntimeSource) -> None:
    room_id, session_id, generation, writer = await seed_execution()
    writer.close()
    with get_session() as db:
        old = intents.load_intent(db, room_id)
        intents.stop_intent(db, room_id, "用户停止")
        current = intents.accept(db, room_id, old.source, pipeline=False, produce=False, origin="manual")
        intents.finish(
            db, session_id, reason="old failure", blocked=True, cooldown=False, shutdown=False, cooldown_seconds=1
        )
        assert intents.load_intent(db, room_id) == current
        assert current.generation != generation


async def test_real_recorder_process_crash_leaves_recoverable_ffmpeg_tail(
    runtime: RuntimeSource, tmp_path: Path
) -> None:
    room = await register_room("123", True, "external")
    root = Path(__file__).resolve().parents[2]
    actor = Path(__file__).with_name("recording_crash_actor.py")
    log = tmp_path / "crash.log"
    with log.open("wb") as output:
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, str(actor), str(room.id)],
            cwd=root,
            env={**os.environ, "PYTHONPATH": str(root)},
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=30,
        )
    assert result.returncode == 31, log.read_text(encoding="utf-8", errors="replace")
    with get_session() as db:
        execution = intents.pending_executions(db)[0]
        assert execution.attempts and not execution.finalized
    # 实际父死亡清理异步完成；未确认 writer 退出时绝不进入清算。
    deadline = time.monotonic() + 10
    while True:
        try:
            with SessionWriter.recover(execution.writer):
                break
        except OSError:
            assert time.monotonic() < deadline, "所属 FFmpeg 未随宿主退出"
            await asyncio.sleep(0.05)
    recover_pending_recordings(rooms.finalize_recording_requests)
    with get_session() as db:
        segments = db.exec(select(RawSegment).where(RawSegment.session_id == execution.session_id)).all()
        assert segments and all(segment.duration_s > 0 and segment.size_bytes > 0 for segment in segments)
        assert intents.load_execution(db, execution.session_id).settled
        assert db.get(RecordingSession, execution.session_id).ended_at is not None
        before = len(segments)
    assert not recover_pending_recordings(rooms.finalize_recording_requests)
    with get_session() as db:
        assert len(db.exec(select(RawSegment)).all()) == before


async def test_accepted_request_is_blocked_when_writer_directory_cannot_be_created(
    runtime: RuntimeSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.paths import storage_root
    from app.pipeline.live_monitor import LiveMonitor

    room = await register_room("123", True, "external")
    with get_session() as db:
        saved = db.get(LiveRoom, room.id)
        saved.auto_record = True
        db.add(saved)
    obstacle = storage_root() / ".recording_writers"
    obstacle.write_bytes(b"controlled filesystem obstacle")
    manager = rooms.RecorderManager()
    monkeypatch.setattr(rooms, "recorder_manager", manager)
    assert await manager.start(room.id, pipeline=False)
    task = manager.recording_token(room.id)
    assert isinstance(task, asyncio.Task)
    await task
    with get_session() as db:
        intent = intents.load_intent(db, room.id)
        assert intent.state == "blocked" and intent.session_id is None
        assert "FileExistsError" in intent.reason
        generation = intent.generation
        saved = db.get(LiveRoom, room.id)
    monitor = LiveMonitor()
    try:
        await monitor._check_room(saved)
    finally:
        await monitor.stop()
    with get_session() as db:
        assert intents.load_intent(db, room.id).generation == generation
        assert not db.exec(select(RecordingSession)).all()
    assert manager.status(room.id)["state"] == "error" and runtime.stream_calls == 0
    assert obstacle.read_bytes() == b"controlled filesystem obstacle"


async def test_unexpected_database_failure_has_one_error_terminal_before_end_callback(runtime: RuntimeSource) -> None:
    from sqlalchemy import event
    from sqlalchemy.exc import SQLAlchemyError

    from app.db import session as db_module
    from app.recording.recorder import Recorder

    room = await register_room("123", True, "external")
    failed = False
    observed: list[tuple[str, str]] = []

    def fail_selection(
        _connection: object,
        _cursor: object,
        statement: str,
        parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        nonlocal failed
        if (
            not failed
            and statement.startswith("INSERT INTO app_settings")
            and isinstance(parameters, tuple)
            and any(isinstance(value, str) and value.startswith("session_stream:") for value in parameters)
        ):
            failed = True
            raise SQLAlchemyError("controlled recording selection write failure")

    async def ended(session_id: int) -> None:
        await rooms._on_session_end(session_id)
        with get_session() as db:
            observed.append((db.get(RecordingSession, session_id).status, intents.load_intent(db, room.id).state))

    recorder = Recorder(room_source(room), room.id, on_end=ended, metadata_prepared=True)
    event.listen(db_module.engine, "before_cursor_execute", fail_selection)
    try:
        with pytest.raises(SQLAlchemyError, match="selection write failure"):
            await recorder.run()
    finally:
        event.remove(db_module.engine, "before_cursor_execute", fail_selection)
    assert failed and observed == [("error", "blocked")]
    with get_session() as db:
        assert intents.load_execution(db, recorder.session_id).settled
        assert intents.load_intent(db, room.id).state == "blocked"


async def test_cancelling_stop_preserves_running_recorder_until_it_exits(
    runtime: RuntimeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    room = await register_room("123", True, "external")
    runtime.stream_gate = asyncio.Event()
    manager = rooms.RecorderManager()
    monkeypatch.setattr(rooms, "recorder_manager", manager)
    assert await manager.start(room.id, pipeline=False)
    try:
        async with asyncio.timeout(5):
            while not runtime.stream_calls:
                await asyncio.sleep(0.01)
            original = manager.recording_token(room.id)
            closing = asyncio.create_task(manager.stop(room.id, preserve_intent=True))
            while manager.status(room.id)["state"] != "stopping":
                await asyncio.sleep(0.01)
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            assert manager.recording_token(room.id) is original
            assert manager.is_running(room.id)
            assert manager.status(room.id)["state"] == "stopping"
    finally:
        runtime.stream_gate.set()
        await manager.stop_all()
    assert not manager.is_running(room.id)


@pytest.mark.parametrize("permanent_error", [False, True])
async def test_service_shutdown_preserves_request_or_confirmed_error(
    runtime: RuntimeSource,
    monkeypatch: pytest.MonkeyPatch,
    permanent_error: bool,
) -> None:
    from app.plugins.live_source import SourceAuthenticationError

    room = await register_room("123", True, "external")
    runtime.stream_gate = asyncio.Event()
    if permanent_error:
        runtime.stream_failure = SourceAuthenticationError("controlled expired credential")
    manager = rooms.RecorderManager()
    monkeypatch.setattr(rooms, "recorder_manager", manager)
    assert await manager.start(room.id, pipeline=False)
    while not runtime.stream_calls:
        await asyncio.sleep(0.01)
    closing = asyncio.create_task(manager.stop_all())
    try:
        await asyncio.sleep(0)
        runtime.stream_gate.set()
        await asyncio.wait_for(closing, 5)
    finally:
        runtime.stream_gate.set()
        await manager.stop_all()
    with get_session() as db:
        intent = intents.load_intent(db, room.id)
        assert intent.state == ("blocked" if permanent_error else "cooldown")
        assert intent.resume_requested is not permanent_error
        assert db.get(RecordingSession, intent.session_id).status == ("error" if permanent_error else "stopped")
        assert intent.crashes == 0
    assert manager.status(room.id)["state"] == ("error" if permanent_error else "stopped")


async def test_schedule_acceptance_commits_intent_and_one_successor_together(
    runtime: RuntimeSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.recording.schedules import complete_schedule_occurrence

    room = await register_room("123", True, "external")
    with get_session() as db:
        saved = db.get(LiveRoom, room.id)
        saved.schedule_enabled = True
        db.add(saved)
        schedule = RecordingSchedule(
            room_id=room.id, scheduled_at=datetime.now(UTC) - timedelta(seconds=1), recurrent="daily"
        )
        db.add(schedule)
        db.flush()
        schedule_id = schedule.id
    manager = rooms.RecorderManager()
    monkeypatch.setattr(rooms, "recorder_manager", manager)
    try:
        assert await manager.start(room.id, pipeline=False, schedule_id=schedule_id)
        with get_session() as db:
            intent = intents.load_intent(db, room.id)
            assert intent.origin == "schedule" and intent.schedule_id == schedule_id
            assert intent.state == "accepted" and intent.session_id is None
            assert db.get(RecordingSchedule, schedule_id).triggered
            assert len(db.exec(select(RecordingSchedule)).all()) == 2
        complete_schedule_occurrence(schedule_id)
        with get_session() as db:
            assert len(db.exec(select(RecordingSchedule)).all()) == 2
    finally:
        await manager.stop(room.id)
    assert runtime.stream_calls == 0


async def test_schedule_respects_protection_and_requires_a_live_signal(
    runtime: RuntimeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.room_config import load_room_config
    from app.plugins.live_source import LiveStatus
    from app.recording.schedule_runner import ScheduleRunner

    room = await register_room("123", True, "external")
    with get_session() as db:
        saved = db.get(LiveRoom, room.id)
        saved.auto_record = False
        saved.schedule_enabled = True
        db.add(saved)
        db.add(RecordingSchedule(room_id=room.id, scheduled_at=datetime.now(UTC) - timedelta(seconds=1)))
    manager = rooms.RecorderManager()
    notices: list[str] = []
    runner = ScheduleRunner(manager, notices.append)
    calls = runtime.info_calls
    try:
        manager._set_recording_flags(room.id, paused=True)
        await runner.run_due()
        assert manager.is_paused(room.id)
        manager._set_recording_flags(room.id, paused=False, suppress_auto_restart=True)
        await runner.run_due()
        assert runtime.info_calls == calls
        with get_session() as db:
            assert load_room_config(db.get(LiveRoom, room.id))["recording_auto_restart_suppressed"]
        manager._set_recording_flags(room.id, suppress_auto_restart=False, wait_for_next_live=True)
        for status, waiting in (
            (LiveStatus.UNKNOWN, True),
            (LiveStatus.LIVE, True),
            (LiveStatus.OFFLINE, False),
            (LiveStatus.OFFLINE, False),
            (LiveStatus.UNKNOWN, False),
        ):
            runtime.status = status
            if status == LiveStatus.OFFLINE:
                monkeypatch.setattr(runtime, "title", None)
            await runner.run_due()
            with get_session() as db:
                assert not db.exec(select(RecordingSchedule)).one().triggered
                assert not db.exec(select(RecordingSession)).all()
                assert intents.load_intent(db, room.id) is None
                assert load_room_config(db.get(LiveRoom, room.id))["recording_wait_for_next_live"] == waiting
        assert not notices and not runtime.stream_calls
        runtime.status = LiveStatus.LIVE
        await runner.run_due()
        assert len(notices) == 1
        with get_session() as db:
            assert db.exec(select(RecordingSchedule)).one().triggered
            assert intents.load_intent(db, room.id).origin == "schedule"
    finally:
        await manager.stop_all()


@pytest.mark.parametrize("shutdown", [True, False])
async def test_schedule_preserved_when_shutdown_or_pause_during_probe(runtime: RuntimeSource, shutdown: bool) -> None:
    from app.core.cancellation import shutdown_event
    from app.recording.schedule_runner import ScheduleRunner

    room = await register_room("123", True, "external")
    with get_session() as db:
        saved = db.get(LiveRoom, room.id)
        saved.schedule_enabled = True
        db.add(saved)
        db.add(RecordingSchedule(room_id=room.id, scheduled_at=datetime.now(UTC) - timedelta(seconds=1)))
    runtime.requested.clear()
    runtime.info_gate = asyncio.Event()
    manager = rooms.RecorderManager()
    notices: list[str] = []
    task = asyncio.create_task(ScheduleRunner(manager, notices.append).run_due())
    try:
        await asyncio.wait_for(runtime.requested.wait(), 3)
        if shutdown:
            shutdown_event.set()
        else:
            manager._set_recording_flags(room.id, paused=True)
        runtime.info_gate.set()
        await asyncio.wait_for(task, 5)
        assert not notices and not manager.is_running(room.id)
        with get_session() as db:
            assert not db.exec(select(RecordingSchedule)).one().triggered
            assert intents.load_intent(db, room.id) is None
    finally:
        shutdown_event.clear()
        runtime.info_gate.set()
        await manager.stop_all()


@pytest.mark.parametrize("failure", ["invalid_input", "authentication", "rate_limited"])
@pytest.mark.parametrize("recurrence", ["", "daily"])
async def test_schedule_records_source_failure_without_losing_backoff(
    runtime: RuntimeSource, failure: str, recurrence: str
) -> None:
    from app.db.entities import SystemLog
    from app.plugins.live_source import SourceAuthenticationError, SourceInvalidInput, SourceRateLimited
    from app.recording.metadata import RoomMetadata, read_metadata
    from app.recording.schedule_runner import ScheduleRunner

    room = await register_room("123", True, "external")
    with get_session() as db:
        saved = db.get_one(LiveRoom, room.id)
        saved.schedule_enabled = True
        db.add(saved)
        db.add(
            RecordingSchedule(
                room_id=room.id, scheduled_at=datetime.now(UTC) - timedelta(seconds=1), recurrent=recurrence
            )
        )
    runtime.failure = {
        "invalid_input": SourceInvalidInput(),
        "authentication": SourceAuthenticationError(),
        "rate_limited": SourceRateLimited(retry_after=120),
    }[failure]
    notices: list[str] = []
    runner = ScheduleRunner(rooms.RecorderManager(), notices.append)
    calls = runtime.info_calls
    await runner.run_due()
    await runner.run_due()
    assert runtime.info_calls == calls + 1 and not notices
    with get_session() as db:
        metadata = read_metadata(db, f"room_metadata:{room.id}", RoomMetadata)
        assert metadata and metadata.next_retry_at and metadata.failure_kind == f"source_room_info:{failure}"
        schedules = db.exec(select(RecordingSchedule).order_by(RecordingSchedule.id)).all()
        terminal = failure != "rate_limited"
        assert [row.triggered for row in schedules] == ([True, False] if terminal and recurrence else [terminal])
        assert db.exec(select(SystemLog.level).where(SystemLog.module == "schedule")).all() == (
            ["ERROR"] if terminal else []
        )
        assert not db.exec(select(RecordingSession)).all()


async def test_schedule_expiry_and_temporary_source_failure(
    runtime: RuntimeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.db.entities import SystemLog
    from app.plugins.live_source import SourceRateLimited
    from app.recording.schedule_runner import ScheduleRunner
    from app.recording.schedules import get_due_schedules

    room = await register_room("123", True, "external")
    with get_session() as db:
        saved = db.get(LiveRoom, room.id)
        saved.schedule_enabled = True
        db.add(saved)
        for recurrence, hours in (("", 24), ("daily", 25), ("weekly", 48), ("", 23)):
            db.add(
                RecordingSchedule(
                    room_id=room.id, scheduled_at=datetime.now(UTC) - timedelta(hours=hours), recurrent=recurrence
                )
            )
    assert sorted(item["recurrent"] for item in get_due_schedules()) == ["", "daily", "weekly"]
    manager = rooms.RecorderManager()

    async def unavailable(*args: object, **kwargs: object) -> None:
        raise SourceRateLimited(retry_after=2)

    monkeypatch.setattr(manager, "start", unavailable)
    notices: list[str] = []
    await ScheduleRunner(manager, notices.append).run_due()
    assert not notices
    with get_session() as db:
        rows = db.exec(select(RecordingSchedule).order_by(RecordingSchedule.id)).all()
        assert [row.enabled for row in rows] == [False, True, True, True]
        assert not any(row.triggered for row in rows)
        assert "过期" in db.exec(select(SystemLog).where(SystemLog.module == "schedule")).one().message


@pytest.mark.parametrize("change", ["disable", "delete", "expire"])
async def test_schedule_revoked_during_metadata_does_not_start_or_notify(
    runtime: RuntimeSource,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    from app.recording.schedule_runner import ScheduleRunner

    room = await register_room("123", True, "external")
    with get_session() as db:
        saved = db.get(LiveRoom, room.id)
        saved.schedule_enabled = True
        db.add(saved)
        schedule = RecordingSchedule(room_id=room.id, scheduled_at=datetime.now(UTC) - timedelta(seconds=1))
        db.add(schedule)
        db.flush()
        schedule_id = schedule.id
    runtime.requested.clear()
    runtime.info_gate = asyncio.Event()
    manager = rooms.RecorderManager()
    monkeypatch.setattr(rooms, "recorder_manager", manager)
    notices: list[str] = []
    runner = ScheduleRunner(manager, notices.append)
    pending = asyncio.create_task(runner.run_due())
    try:
        await asyncio.wait_for(runtime.requested.wait(), 3)
        with get_session() as db:
            schedule = db.get(RecordingSchedule, schedule_id)
            if change == "delete":
                db.delete(schedule)
            elif change == "expire":
                schedule.scheduled_at = datetime.now(UTC) - timedelta(days=1)
                db.add(schedule)
            else:
                schedule.enabled = False
                db.add(schedule)
        runtime.info_gate.set()
        await asyncio.wait_for(pending, 5)
        assert not notices and not manager.is_running(room.id)
        with get_session() as db:
            assert intents.load_intent(db, room.id) is None
            if change != "delete":
                assert not db.get(RecordingSchedule, schedule_id).triggered
    finally:
        runtime.info_gate.set()
        await manager.stop_all()


async def test_unknown_live_status_keeps_manual_crash_recovery_delay_across_restarts(
    runtime: RuntimeSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.pipeline import live_monitor as module
    from app.plugins.live_source import LiveStatus

    room_id, session_id, generation, writer = await seed_execution()
    writer.close()
    recover_pending_recordings(rooms.finalize_recording_requests)
    runtime.status = LiveStatus.UNKNOWN
    manager = rooms.RecorderManager()
    monitor = module.LiveMonitor()
    monkeypatch.setattr(rooms, "recorder_manager", manager)
    monkeypatch.setattr(module, "live_monitor", monitor)
    try:
        assert not await rooms.auto_recover_interrupted_sessions()
        with get_session() as db:
            waiting = intents.load_intent(db, room_id)
            assert waiting.state == "cooldown" and waiting.resume_requested and waiting.crashes == 1
            assert waiting.ready_at > datetime.now(UTC)
        assert not await rooms.auto_recover_interrupted_sessions()
        with get_session() as db:
            assert intents.load_intent(db, room_id) == waiting
    finally:
        await monitor.stop()
        await manager.stop_all()
    assert runtime.stream_calls == 0


async def test_backend_becomes_ready_only_after_old_writer_exits_and_session_is_settled(
    runtime: RuntimeSource,
    tmp_path: Path,
) -> None:
    import socket
    from urllib.error import URLError
    from urllib.request import ProxyHandler, build_opener

    room_id, session_id, _generation, writer = await seed_execution()
    with get_session() as db:
        intents.stop_intent(db, room_id, "用户停止后进程异常中断")
    root = Path(__file__).resolve().parents[2]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "PYTHONPATH": str(root),
        "PYTHONIOENCODING": "utf-8",
        "ADMIN_PASSWORD": "",
        "DOCKER_AUTH_ENABLED": "false",
        "BILIBILI_COOKIE": "",
        "ASR_NO_MODEL_DOWNLOAD": "1",
        "ASR_PRELOAD_ON_START": "false",
        "TREND_ENABLED": "false",
        "TREND_SCHEDULE_ENABLED": "false",
        "_BLC_PARENT_STDIN": "0",
    }
    command = [sys.executable, "-m", "app.cli", "backend", "--port", str(port)]
    try:
        failed = await asyncio.to_thread(
            subprocess.run,
            command,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert failed.returncode != 0
        assert "Web 后台已启动" not in failed.stdout + failed.stderr
        with get_session() as db:
            assert not intents.load_execution(db, session_id).settled
            assert db.get(RecordingSession, session_id).ended_at is None
    finally:
        writer.close()
    opener = build_opener(ProxyHandler({}))
    with (tmp_path / "recovered-backend.log").open("w+", encoding="utf-8") as output:
        process = subprocess.Popen(
            command,
            cwd=tmp_path,
            env={**env, "_BLC_PARENT_STDIN": "1"},
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=output,
        )
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    with opener.open(f"http://127.0.0.1:{port}/auth/status", timeout=1) as response:
                        assert response.status == 200
                        break
                except (OSError, URLError):
                    if process.poll() is not None or time.monotonic() >= deadline:
                        output.seek(0)
                        pytest.fail(output.read())
                    await asyncio.sleep(0.1)
            with get_session() as db:
                assert intents.load_execution(db, session_id).settled
                session = db.get(RecordingSession, session_id)
                assert session.status == "stopped" and session.ended_at is not None
            process.stdin.close()
            assert await asyncio.to_thread(process.wait, timeout=20) == 0
        finally:
            if process.poll() is None:
                process.stdin.close()
                process.terminate()
                await asyncio.to_thread(process.wait, timeout=5)
