from __future__ import annotations

import asyncio
import csv
import os
import signal
import sqlite3
import sys
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Connection, ExecutionContext
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from app.analysis.reanalysis import process_pending_session_reanalyses, queue_session_reanalysis
from app.analysis.session_summary import _session_ready
from app.core.config import settings
from app.core.paths import resolve_storage_path, session_raw_dir
from app.db.entities import AppSetting, Danmaku, LiveRoom, RawSegment, RecordingSession
from app.db.session import get_session
from app.plugins.live_source import SourceUnavailable
from app.recording import intents
from app.recording import settlement as settlement_module
from app.recording.danmaku import CaptureInterval, DanmakuCapture, DanmakuEvidence, read_evidence
from app.recording.danmaku_journal import DanmakuJournal, journal_path
from app.recording.recorder import Recorder
from app.recording.settlement import RecordingSettlement
from app.recording.writer_ownership import SessionWriter
from app.sources.registry import source_registry
from app.sources.rooms import room_source
from app.web.services import rooms
from tests.integration.test_recording_persistence import seed_execution
from tests.integration.test_recording_progress import video as video
from tests.integration.test_source_runtime import RuntimeSource
from tests.integration.test_source_runtime import runtime as runtime


def mark_finalized(session_id: int, *, error: str = "original recording fault") -> None:
    with get_session() as db:
        execution = intents.load_execution(db, session_id)
        execution.finalized = True
        intents.save(db, execution)
        recording = db.get(RecordingSession, session_id)
        recording.status = "error"
        recording.error_message = error
        recording.ended_at = datetime.now(UTC)
        db.add(recording)


@pytest.mark.parametrize("with_callback", [True, False])
async def test_failed_end_transaction_is_retried_without_restart_or_changing_new_generation(
    runtime: RuntimeSource,
    monkeypatch: pytest.MonkeyPatch,
    with_callback: bool,
) -> None:
    from app.db.session import engine

    monkeypatch.setattr(settlement_module, "_POLL_S", 0.01)
    opened: list[str] = []
    monkeypatch.setattr(rooms, "open_path", lambda path: opened.append(path))
    service = RecordingSettlement(rooms.finalize_recording_requests)
    await service.start()
    room_id, session_id, _, writer = await seed_execution()
    later_writer: SessionWriter | None = None
    faults = 0

    def fail_once(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        nonlocal faults
        if context.isinsert and f"session_reanalysis:{session_id}" in str(parameters) and faults == 0:
            faults += 1
            raise OperationalError(statement, parameters, sqlite3.OperationalError("database is locked"))

    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        room.auto_analyze = True
        db.add(room)
        db.add(RawSegment(session_id=session_id, seq=0, file_path="isolated.ts", duration_s=10))
        identity = room_source(room)
    recorder = Recorder(identity, room_id, on_end=rooms._on_session_end if with_callback else None)
    recorder._session_id = session_id
    if with_callback:
        recorder._recording_error = "original recording fault"
    event.listen(engine, "before_cursor_execute", fail_once)
    try:
        await recorder._finalize_session()
        assert faults == 1
        with get_session() as db:
            assert not intents.load_execution(db, session_id).settled
            assert db.get(AppSetting, f"session_reanalysis:{session_id}") is None
            assert db.get(AppSetting, f"session_timeline_summary_request:{session_id}") is None
            current = intents.accept(db, room_id, identity, pipeline=False, produce=False, origin="manual")
            later = RecordingSession(room_id=room_id, status="recording")
            db.add(later)
            db.flush()
            later_writer = SessionWriter.create(session_raw_dir(later.id))
            intents.bind_session(db, later.id, room_id, current.generation, later_writer.identity)
            room = db.get(LiveRoom, room_id)
            room.enabled = True
            db.add(room)
            generation = current.generation
        writer.close()
        async with asyncio.timeout(5):
            while True:
                with get_session() as db:
                    if intents.load_execution(db, session_id).settled:
                        break
                await asyncio.sleep(0.01)
        await service.stop()
        with get_session() as db:
            recording = db.get(RecordingSession, session_id)
            if with_callback:
                assert recording.status == "error" and recording.error_message == "original recording fault"
            else:
                assert recording.status == "stopped" and not recording.error_message
            assert db.get(AppSetting, f"session_reanalysis:{session_id}") is not None
            assert db.get(LiveRoom, room_id).enabled
            assert intents.load_intent(db, room_id).generation == generation
            snapshot = {row.key: row.value for row in db.exec(select(AppSetting)).all()}
        assert RecordingSettlement(rooms.finalize_recording_requests).scan() == []
        with get_session() as db:
            assert {row.key: row.value for row in db.exec(select(AppSetting)).all()} == snapshot
        assert opened == []
    finally:
        event.remove(engine, "before_cursor_execute", fail_once)
        writer.close()
        if later_writer is not None:
            later_writer.close()
        await service.stop()


async def test_periodic_pages_skip_live_and_broken_writer_without_starving_later_session(
    runtime: RuntimeSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settlement_module, "_PAGE_SIZE", 2)
    records = [await seed_execution() for _ in range(3)]
    for _, session_id, _, _ in records:
        mark_finalized(session_id)
    records[1][3].close()
    resolve_storage_path(records[1][3].identity.path).unlink()
    records[2][3].close()
    service = RecordingSettlement(rooms.finalize_recording_requests)
    try:
        assert service.scan() == []
        assert service.scan() == [records[2][1]]
        with get_session() as db:
            assert not intents.load_execution(db, records[0][1]).settled
            assert not intents.load_execution(db, records[1][1]).settled
            assert intents.load_execution(db, records[2][1]).settled
    finally:
        for *_, writer in records:
            writer.close()


async def test_final_analysis_waits_for_all_journal_batches_and_preserves_normal_end(runtime: RuntimeSource) -> None:
    room_id, session_id, _, writer = await seed_execution()
    writer.close()
    mark_finalized(session_id)
    now = datetime.now(UTC)
    journal = DanmakuJournal(session_id)
    journal.append_observation(DanmakuEvidence(status="available", intervals=[CaptureInterval(start=now)]))
    journal.append_messages(
        [Danmaku(session_id=session_id, room_id=room_id, ts=now, content=str(i)) for i in range(205)]
    )
    journal.append_observation(
        DanmakuEvidence(
            status="available",
            intervals=[CaptureInterval(start=now, end=now)],
            confirmed_until=now,
            ended_at=now,
        )
    )
    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        room.auto_analyze = True
        db.add(room)
        db.add(RawSegment(session_id=session_id, seq=0, file_path="isolated.ts", duration_s=10))
    service = RecordingSettlement(rooms.finalize_recording_requests)
    for expected in (100, 200):
        assert service.scan() == []
        with get_session() as db:
            assert len(db.exec(select(Danmaku)).all()) == expected
            assert not intents.load_execution(db, session_id).settled
            assert not _session_ready(db, session_id)
            assert db.get(AppSetting, f"session_reanalysis:{session_id}") is None
        assert process_pending_session_reanalyses() == []
        assert queue_session_reanalysis(session_id, reason="explicit-test").skipped_active == 1
    assert service.scan() == [session_id]
    with get_session() as db:
        assert len(db.exec(select(Danmaku)).all()) == 205
        assert intents.load_execution(db, session_id).settled
        assert db.get(AppSetting, f"session_reanalysis:{session_id}") is not None
        assert read_evidence(db, session_id).ended_at == now
        assert not read_evidence(db, session_id).interrupted


async def test_cli_waits_for_session_work_only_until_review_or_timeout(temp_db: None) -> None:
    from app.analysis.reanalysis import session_pipeline_pending
    from app.commands.record import _drain_pipeline
    from app.db.entities import SegmentTask, TaskStatus

    with get_session() as db:
        db.add(SegmentTask(id=70, segment_id=70, session_id=7, stage=TaskStatus.TRANSCRIBED))
        db.add(SegmentTask(id=80, segment_id=80, session_id=8, stage=TaskStatus.RENDERING))
    assert not await _drain_pipeline(7, 0)
    for stage in (
        TaskStatus.TRANSCRIBED,
        TaskStatus.CANDIDATE_CREATED,
        TaskStatus.APPROVED,
        TaskStatus.QUEUED_FOR_RENDER,
        TaskStatus.RENDERING,
        TaskStatus.QUEUED_FOR_PUBLISH,
        TaskStatus.PUBLISHING,
    ):
        with get_session() as db:
            db.get_one(SegmentTask, 70).stage = stage
        assert session_pipeline_pending(7)
    with get_session() as db:
        db.get_one(SegmentTask, 70).stage = TaskStatus.AWAITING_REVIEW
    assert await _drain_pipeline(7, 0)
    with get_session() as db:
        db.get_one(SegmentTask, 70).stage = TaskStatus.AWAITING_PUBLISH_CONFIRMATION
    assert await _drain_pipeline(7, 0)
    with get_session() as db:
        db.add(AppSetting(key="session_reanalysis:7", value="{}"))
    assert session_pipeline_pending(7)


async def test_cli_settles_multiple_batches_after_writer_exits(runtime: RuntimeSource) -> None:
    from click import ClickException

    from app.commands.record import _settle_session

    room_id, sid, _, writer = await seed_execution()
    try:
        with pytest.raises(ClickException, match="收尾超时"):
            await _settle_session(sid, 0)
        with get_session() as db:
            assert not intents.load_execution(db, sid).settled
    finally:
        writer.close()
    mark_finalized(sid)
    now = datetime.now(UTC)
    journal = DanmakuJournal(sid)
    journal.append_messages([Danmaku(session_id=sid, room_id=room_id, ts=now, content=str(i)) for i in range(205)])
    journal.append_observation(
        DanmakuEvidence(
            status="available", intervals=[CaptureInterval(start=now, end=now)], confirmed_until=now, ended_at=now
        )
    )
    await _settle_session(sid, 10)
    await _settle_session(sid, 10)
    with get_session() as db:
        assert intents.load_execution(db, sid).settled
        assert len(db.exec(select(Danmaku)).all()) == 205


@pytest.mark.parametrize("legacy_task", [False, True])
async def test_periodic_settlement_respects_persisted_no_pipeline_policy(
    runtime: RuntimeSource, legacy_task: bool
) -> None:
    from app.analysis.reanalysis import request_session_reanalysis
    from app.analysis.session_summary import compensate_session_summaries
    from app.db.entities import SegmentTask, TaskStatus
    from app.pipeline.claiming import pop_and_claim
    from app.pipeline.lease import TaskLease
    from app.pipeline.scheduler import advance_recorded, advance_transcribed
    from app.pipeline.stale_recovery import recover_orphans
    from app.pipeline.workers.transcribe import commit_transcript

    room_id, session_id, _, writer = await seed_execution()
    writer.close()
    mark_finalized(session_id)
    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        room.auto_analyze = True
        db.add(room)
        record = intents.load_execution(db, session_id)
        record.final_analysis = False
        intents.save(db, record)
        db.add(RawSegment(session_id=session_id, seq=0, file_path="isolated.ts", duration_s=10))
    assert RecordingSettlement(rooms.finalize_recording_requests).scan() == [session_id]
    if legacy_task:
        with get_session() as db:
            segment = db.exec(select(RawSegment)).one()
            db.add(SegmentTask(segment_id=segment.id, session_id=session_id, stage=TaskStatus.RECORDED))
    recover_orphans()
    advance_recorded()
    assert compensate_session_summaries() == (0, 0)
    assert not request_session_reanalysis(session_id, reason="automatic")
    with get_session() as db:
        assert intents.load_execution(db, session_id).settled
        assert db.get(AppSetting, f"session_reanalysis:{session_id}") is None
        assert db.get(AppSetting, f"session_timeline_summary_request:{session_id}") is None
        assert db.exec(select(SegmentTask.stage)).all() == ([TaskStatus.RECORDED] if legacy_task else [])
    assert request_session_reanalysis(session_id, reason="manual", explicit=True)
    assert process_pending_session_reanalyses()[0].queued == 1
    with get_session() as db:
        assert db.exec(select(SegmentTask.stage)).one() == TaskStatus.QUEUED_FOR_TRANS
        assert db.get(AppSetting, f"session_timeline_summary_request:{session_id}") is not None
    claim = pop_and_claim(TaskStatus.QUEUED_FOR_TRANS)
    assert claim is not None
    lease = TaskLease(claim.id, claim.claimed_by, claim.lease_token, TaskStatus.TRANSCRIBING)
    commit_transcript(lease, {"segment_id": claim.segment_id, "final_text": "本次手动分析"}, 1)
    advance_transcribed()
    with get_session() as db:
        assert db.get(SegmentTask, claim.id).stage == TaskStatus.QUEUED_FOR_ANALYSIS
        assert intents.pipeline_disabled(db, session_id)
    assert not request_session_reanalysis(session_id, reason="session_finalized")


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("pure_recording", [False, True])
async def test_retranscribe_authorizes_only_selected_segment_with_automation_off(
    runtime: RuntimeSource, existing: bool, pure_recording: bool
) -> None:
    from fastapi.testclient import TestClient

    from app.db.entities import SegmentTask, TaskStatus, Transcript
    from app.pipeline.claiming import pop_and_claim
    from app.pipeline.lease import TaskLease
    from app.pipeline.scheduler import advance_transcribed
    from app.pipeline.task_context import load_task_context
    from app.pipeline.workers.transcribe import commit_transcript
    from app.web.main import app

    room_id, sid, _, writer = await seed_execution()
    writer.close()
    mark_finalized(sid)
    with get_session() as db:
        room = db.get_one(LiveRoom, room_id)
        room.auto_analyze = pure_recording
        execution = intents.load_execution(db, sid)
        execution.final_analysis = not pure_recording
        execution.cli_produce = None
        intents.save(db, execution)
        sibling = RawSegment(session_id=sid, seq=0, file_path="0.ts")
        selected = RawSegment(session_id=sid, seq=1, file_path="1.ts")
        db.add_all([sibling, selected])
        db.flush()
        db.add(SegmentTask(segment_id=sibling.id, session_id=sid, stage=TaskStatus.TRANSCRIBED))
        if existing:
            db.add(
                SegmentTask(
                    segment_id=selected.id,
                    session_id=sid,
                    stage=TaskStatus.COMPLETED,
                    context_json='{"reanalysis":{"preserve_identity":true,"refinement_only":true}}',
                )
            )
        old = Transcript(segment_id=selected.id, final_text="旧内容")
        db.add(old)
        db.flush()
        transcript_id, selected_id, sibling_id = old.id, selected.id, sibling.id
    response = TestClient(app).post(f"/api/transcripts/{transcript_id}/retranscribe")
    assert response.status_code == 200
    claim = pop_and_claim(TaskStatus.QUEUED_FOR_TRANS)
    assert claim and claim.segment_id == selected_id and claim.id == response.json()["task_id"]
    lease = TaskLease(claim.id, claim.claimed_by, claim.lease_token, TaskStatus.TRANSCRIBING)
    commit_transcript(lease, {"segment_id": selected_id, "final_text": "新内容"}, 1)
    advance_transcribed()
    with get_session() as db:
        task = db.get_one(SegmentTask, claim.id)
        assert task.stage == TaskStatus.QUEUED_FOR_ANALYSIS
        authorization = load_task_context(task.context_json)["reanalysis"]
        assert authorization == {"reason": "manual_retranscribe", "explicit": True, "retranscribe": True}
        sibling_stage = db.exec(select(SegmentTask.stage).where(SegmentTask.segment_id == sibling_id)).one()
        assert sibling_stage == TaskStatus.TRANSCRIBED
        assert db.get(AppSetting, f"session_reanalysis:{sid}") is None
        room = db.get_one(LiveRoom, room_id)
        assert room.auto_analyze is pure_recording
        assert intents.pipeline_disabled(db, sid) is pure_recording
        assert not intents.session_automation(db, sid, room)[0]


async def test_danmaku_journal_failure_does_not_block_video_finalization(
    runtime: RuntimeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    room_id, session_id, _, writer = await seed_execution()
    try:
        with get_session() as db:
            identity = room_source(db.get(LiveRoom, room_id))
        recorder = Recorder(identity, room_id)
        recorder._session_id = session_id
        capture = DanmakuCapture(runtime, identity, room_id, session_id)
        recorder._danmaku = capture
        await capture.start()
        journal = journal_path(session_id)
        original = Path.open

        def fail_append(path: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
            if path == journal and mode == "a+b":
                raise OSError("journal unavailable")
            return original(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", fail_append)
        await recorder._finalize_session()
        assert capture.evidence.interrupted and recorder._danmaku is None
        assert journal.is_file()
        with get_session() as db:
            recording = db.get(RecordingSession, session_id)
            assert recording is not None and recording.status == "stopped" and recording.ended_at is not None
            assert intents.load_execution(db, session_id).finalized
            assert intents.load_intent(db, room_id).state == "stopped"
    finally:
        writer.close()
    assert RecordingSettlement(rooms.finalize_recording_requests).scan() == [session_id]
    with get_session() as db:
        assert intents.load_execution(db, session_id).settled
        assert db.get(RecordingSession, session_id).status == "stopped"


async def test_terminal_database_outage_is_recovered_after_writer_exit(runtime: RuntimeSource) -> None:
    from app.db.session import engine

    room_id, session_id, _, writer = await seed_execution()
    with get_session() as db:
        identity = room_source(db.get(LiveRoom, room_id))
    recorder = Recorder(identity, room_id, on_end=rooms._on_session_end)
    recorder._session_id = session_id

    def fail_terminal(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        if context.isupdate and "recording_sessions" in statement:
            raise OperationalError(statement, parameters, sqlite3.OperationalError("database is locked"))

    event.listen(engine, "before_cursor_execute", fail_terminal)
    try:
        with pytest.raises(OperationalError):
            await recorder._finalize_session()
    finally:
        event.remove(engine, "before_cursor_execute", fail_terminal)
        writer.close()
    with get_session() as db:
        assert not intents.load_execution(db, session_id).finalized
        assert intents.load_intent(db, room_id).state == "running"
    assert RecordingSettlement(rooms.finalize_recording_requests).scan() == [session_id]
    with get_session() as db:
        assert intents.load_execution(db, session_id).settled
        assert db.get(RecordingSession, session_id).status == "interrupted"
        assert intents.load_intent(db, room_id).state == "blocked"
        assert intents.prepare_restarts(db)[0].crashes == 0
        room = db.get(LiveRoom, room_id)
        room.auto_record = True
        db.add(room)
    manager = rooms.RecorderManager()
    assert not await manager.start(room_id, automatic=True)
    assert not manager.is_running(room_id)
    runtime.stream_failure = SourceUnavailable("测试外部来源停止提供媒体")
    assert await manager.start(room_id, automatic=False, pipeline=False)
    await manager.stop(room_id)
    with get_session() as db:
        assert intents.load_intent(db, room_id).state != "blocked"


@pytest.mark.parametrize(
    ("automatic", "cli", "expected"), [(True, None, True), (False, None, False), (False, False, True)]
)
async def test_settlement_fills_only_missing_recorded_tasks_for_this_session(
    runtime: RuntimeSource, video: Path, automatic: bool, cli: bool | None, expected: bool
) -> None:
    from app.db.entities import SegmentStatus, SegmentTask, TaskStatus
    from app.pipeline.stage_result import make_pipeline_key, make_stage_key
    from app.pipeline.stale_recovery import recover_orphans
    from app.recording.recovery import recover_pending_recordings

    room_id, sid, _, writer = await seed_execution()
    directory = session_raw_dir(sid)
    prefix = "part000_0123456789ab_"
    path = directory / f"{prefix}00000.ts"
    try:
        path.write_bytes(video.read_bytes())
        with get_session() as db:
            db.get_one(LiveRoom, room_id).auto_analyze = automatic
            execution = intents.load_execution(db, sid)
            assert execution is not None
            execution.cli_produce = cli
            intents.save(db, execution)
            db.flush()
            intents.adopt_attempt(db, sid, directory, prefix, directory / f"{prefix}segments.csv")
            db.add_all(
                [
                    RawSegment(id=21, session_id=sid, seq=0, file_path="previous.ts"),
                    RawSegment(id=22, session_id=sid, seq=1, file_path="callback-cancelled.ts"),
                    RawSegment(id=23, session_id=sid, seq=2, file_path="scored.ts", status=SegmentStatus.SCORED),
                    RawSegment(id=24, session_id=sid + 1, seq=0, file_path="other.ts"),
                    SegmentTask(segment_id=21, session_id=sid, stage=TaskStatus.FAILED, attempts=4),
                ]
            )
    finally:
        writer.close()
    assert recover_pending_recordings(rooms.finalize_recording_requests) == [sid]
    assert rooms.queue_recording_end(sid) == (False, False)
    with get_session() as db:
        tail = db.exec(select(RawSegment).where(RawSegment.session_id == sid, RawSegment.seq == 3)).one()
        tasks = {item.segment_id: item for item in db.exec(select(SegmentTask))}
        assert set(tasks) == ({21, 22, tail.id} if expected else {21})
        assert tasks[21].stage == TaskStatus.FAILED and tasks[21].attempts == 4
        for identity in set(tasks) - {21}:
            task = tasks[identity]
            assert task.stage == TaskStatus.RECORDED and task.session_id == sid
            assert task.pipeline_key == make_pipeline_key(identity)
            assert task.stage_key == make_stage_key(identity, TaskStatus.RECORDED)
        if not expected:
            assert db.get(AppSetting, f"session_reanalysis:{sid}") is None
    recover_orphans()
    recover_orphans()
    with get_session() as db:
        assert set(db.exec(select(SegmentTask.segment_id).where(SegmentTask.session_id == sid))) == set(tasks)


@pytest.mark.parametrize("finalized", [False, True])
async def test_tail_registration_is_bounded_and_required_even_after_terminal_status(
    runtime: RuntimeSource,
    video: Path,
    finalized: bool,
) -> None:
    from app.db.entities import SegmentTask

    room_id, session_id, _, writer = await seed_execution()
    directory = session_raw_dir(session_id)
    prefix = "part000_0123456789ab_"
    listing = directory / f"{prefix}segments.csv"
    media = video.read_bytes()
    with listing.open("w", encoding="utf-8", newline="") as stream:
        rows = csv.writer(stream)
        for index in range(21):
            path = directory / f"{prefix}{index:05d}.ts"
            path.write_bytes(media)
            rows.writerow([path.name, index, index + 1])
    with get_session() as db:
        db.get_one(LiveRoom, room_id).auto_analyze = True
        intents.adopt_attempt(db, session_id, directory, prefix, listing)
    writer.close()
    if finalized:
        mark_finalized(session_id)
    service = RecordingSettlement(rooms.finalize_recording_requests)
    assert service.scan() == []
    with get_session() as db:
        assert len(db.exec(select(RawSegment)).all()) == 20
        assert not intents.load_execution(db, session_id).settled
        assert intents.load_execution(db, session_id).recovery_after.endswith("00019.ts")
    assert service.scan() == [session_id]
    with get_session() as db:
        segments = db.exec(select(RawSegment).order_by(RawSegment.seq)).all()
        assert len(segments) == 21
        assert set(db.exec(select(SegmentTask.segment_id))) == {s.id for s in segments}
        assert all(previous.end_ts == following.start_ts for previous, following in pairwise(segments))
        assert intents.load_execution(db, session_id).settled
        assert intents.load_execution(db, session_id).recovery_after == ""


def finished_media_boundary(
    monkeypatch: pytest.MonkeyPatch,
    runtime: RuntimeSource,
    video: Path,
    room_id: int,
    old_session_id: int | None = None,
    *,
    expected_enabled: bool = True,
) -> list[asyncio.subprocess.Process]:
    original = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []

    async def launch(*args: str, **options: object) -> asyncio.subprocess.Process:
        with get_session() as db:
            assert db.get(LiveRoom, room_id).enabled is expected_enabled
            if old_session_id is not None:
                assert intents.load_execution(db, old_session_id).settled
        command = [
            sys.executable,
            "-c",
            "import shutil,sys; shutil.copyfile(sys.argv[1], sys.argv[2].replace('%05d','00000'))",
            str(video),
            args[-1],
        ]
        if os.name != "nt":
            command = [*args[:7], sys.executable, *command]
        process = await original(*command, **options)
        processes.append(process)
        runtime.stream_failure = SourceUnavailable("测试外部来源已结束")
        return process

    monkeypatch.setattr(settings, "recording_stream_race_parallel", 1)
    monkeypatch.setattr(settings, "reconnect_max_backoff_s", 0.01)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    return processes


def test_cli_cannot_initialize_database_while_service_owns_it(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from app import cli
    from app.db.service_ownership import ServiceOwnership
    from app.db.session import engine

    opened: list[Connection] = []
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    owner = ServiceOwnership(tmp_path / "other-root", engine)
    observe = opened.append
    event.listen(engine, "engine_connect", observe)
    try:
        result = CliRunner().invoke(cli.app, ["record", "1", "--pipeline"])
        assert result.exit_code == 1 and "已有实例" in result.output
        assert not opened
    finally:
        event.remove(engine, "engine_connect", observe)
        owner.release()
    ServiceOwnership(tmp_path, engine).release()


@pytest.mark.parametrize("enabled", [False, True])
def test_cli_record_preserves_room_switch_during_and_after_recording(
    runtime: RuntimeSource, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, video: Path, enabled: bool
) -> None:
    from click.testing import CliRunner

    from app import cli
    from app.db.service_ownership import ServiceOwnership
    from app.db.session import engine
    from app.plugins.manager import PluginManager
    from app.sources.rooms import register_room

    room = asyncio.run(register_room("123", True, "external"))
    with get_session() as db:
        saved = db.get(LiveRoom, room.id)
        saved.enabled = enabled
        db.add(saved)
    manager = PluginManager(tmp_path / "plugins", registry=source_registry)
    monkeypatch.setattr("app.plugins.runtime.plugin_manager", manager)
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr("app.core.osutil.open_path", lambda path: None)
    processes = finished_media_boundary(monkeypatch, runtime, video, room.id, expected_enabled=enabled)
    result = CliRunner().invoke(cli.app, ["record", str(room.id), "--no-pipeline"])
    assert result.exit_code == 0, result.output
    assert len(processes) == 1 and processes[0].returncode == 0
    with get_session() as db:
        assert db.get(LiveRoom, room.id).enabled is enabled
        assert len(db.exec(select(RawSegment)).all()) == 1
    ServiceOwnership(tmp_path, engine).release()


@pytest.mark.parametrize("pipeline", [True, False])
def test_cli_only_runs_worker_for_pipeline_and_drains_it_on_exit(
    runtime: RuntimeSource, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, video: Path, pipeline: bool
) -> None:
    from click.testing import CliRunner

    from app import cli
    from app.db.entities import SegmentTask, TaskStatus
    from app.db.service_ownership import ServiceOwnership
    from app.db.session import engine
    from app.pipeline.task_worker import get_worker
    from app.plugins.manager import PluginManager
    from app.sources.rooms import register_room
    from tests.integration.test_recording_progress import _ACTOR

    room = asyncio.run(register_room("123", True, "external"))
    manager = PluginManager(tmp_path / "plugins", registry=source_registry)
    monkeypatch.setattr("app.plugins.runtime.plugin_manager", manager)
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr("app.core.osutil.open_path", lambda path: None)
    monkeypatch.setattr(settings, "recording_stream_race_parallel", 1)
    monkeypatch.setattr(settings, "reconnect_max_backoff_s", 1)
    # 通过真实磁盘保护让任务留在排队状态，不启动推理。
    monkeypatch.setattr(settings, "low_disk_threshold_gb", 100_000_000.0)
    worker = get_worker()
    spawn = asyncio.create_subprocess_exec
    observations: list[tuple[bool, str | None]] = []
    monitors: list[asyncio.Task[None]] = []

    def read_state() -> tuple[bool, str | None]:
        with get_session() as db:
            return db.exec(select(RawSegment.id)).first() is not None, db.exec(select(SegmentTask.stage)).first()

    previous = signal.getsignal(signal.SIGINT)

    def unsupported_signal_handler(*_args: object) -> None:
        raise NotImplementedError

    async def stop_source_after_progress(process: asyncio.subprocess.Process) -> None:
        try:
            async with asyncio.timeout(15):
                while True:
                    registered, stage = await asyncio.to_thread(read_state)
                    if registered and (not pipeline or stage == TaskStatus.QUEUED_FOR_ANALYSIS):
                        observations.append((worker._running, stage))
                        return
                    await asyncio.sleep(0.05)
        finally:
            if pipeline:
                handler = signal.getsignal(signal.SIGINT)
                assert callable(handler) and handler is not previous
                handler(signal.SIGINT, None)
            else:
                assert process.stdin is not None
                process.stdin.write(b"q\n")
                await process.stdin.drain()

    async def launch(*args: str, **options: object) -> asyncio.subprocess.Process:
        listing = args[args.index("-segment_list") + 1]
        command = [sys.executable, "-c", _ACTOR, "stable", "2", listing, args[-1], str(video)]
        if os.name != "nt":
            command = [*args[:7], sys.executable, *command]
        process = await spawn(*command, **options)
        runtime.stream_failure = SourceUnavailable("测试外部来源已结束")
        monitors.append(asyncio.create_task(stop_source_after_progress(process)))
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    if pipeline:
        monkeypatch.setattr(asyncio.BaseEventLoop, "add_signal_handler", unsupported_signal_handler)
        if os.name != "nt":
            monkeypatch.setattr(asyncio.SelectorEventLoop, "add_signal_handler", unsupported_signal_handler)
    options = ["--pipeline", "--produce"] if pipeline else ["--no-pipeline"]
    result = CliRunner().invoke(cli.app, ["record", str(room.id), *options])
    assert result.exit_code == 0, result.output
    assert signal.getsignal(signal.SIGINT) is previous
    if pipeline:
        assert "磁盘保护" in result.output
        with get_session() as db:
            from app.pipeline.scheduler import room_cfg_from_task

            assert db.exec(select(RecordingSession)).one().status == "stopped"
            saved = db.get_one(LiveRoom, room.id)
            assert not saved.auto_analyze and not saved.auto_render
            config = room_cfg_from_task(db.exec(select(SegmentTask)).one(), db)
            assert config["auto_analyze"] and config["auto_render"]
            assert config["auto_upload"] == saved.auto_upload and config["auto_approve"] == saved.auto_approve
            other = RecordingSession(room_id=room.id)
            db.add(other)
            db.flush()
            assert intents.session_automation(db, other.id, saved) == (False, False)
    assert len(monitors) == 1
    monitors[0].result()
    assert observations == [(pipeline, TaskStatus.QUEUED_FOR_ANALYSIS if pipeline else None)]
    assert not worker._running and all(task.done() for task in worker._executions())
    ServiceOwnership(tmp_path, engine).release()


def test_cli_restores_old_session_before_activating_new_recording(
    runtime: RuntimeSource,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    video: Path,
) -> None:
    from click.testing import CliRunner

    from app import cli
    from app.plugins.manager import PluginManager

    room_id, session_id, _, writer = asyncio.run(seed_execution())
    writer.close()
    manager = PluginManager(tmp_path / "plugins", registry=source_registry)
    monkeypatch.setattr("app.plugins.runtime.plugin_manager", manager)
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    monkeypatch.setattr("app.core.osutil.open_path", lambda path: None)
    processes = finished_media_boundary(monkeypatch, runtime, video, room_id, session_id, expected_enabled=False)
    result = CliRunner().invoke(cli.app, ["record", str(room_id), "--no-pipeline"])
    assert result.exit_code == 0, result.output
    assert len(processes) == 1 and all(process.returncode is not None for process in processes)
    with get_session() as db:
        sessions = db.exec(select(RecordingSession).order_by(RecordingSession.id)).all()
        assert len(sessions) == 2
        current = sessions[-1]
        assert intents.load_execution(db, current.id).settled
        assert not intents.load_execution(db, current.id).final_analysis
        assert len(db.exec(select(RawSegment).where(RawSegment.session_id == current.id)).all()) == 1
        assert db.get(AppSetting, f"session_reanalysis:{current.id}") is None
        assert not db.get(LiveRoom, room_id).enabled


@pytest.mark.parametrize("stage", ["adoption", "metadata"])
async def test_race_winner_survives_database_failure_before_supervision(
    runtime: RuntimeSource, monkeypatch: pytest.MonkeyPatch, video: Path, stage: str
) -> None:
    from app.db.session import engine
    from app.plugins.live_source import SourceRoom, StreamPreference, StreamSpec
    from app.recording.recovery import recover_pending_recordings
    from app.sources.rooms import register_room
    from tests.process_fixtures import ExternalProcess, install_process_boundary

    room = await register_room("123", True, "external")
    recorder = Recorder(room_source(room), room.id, metadata_prepared=True)
    media: list[Path] = []
    stopped: list[int] = []

    class Process(ExternalProcess):
        def __init__(self, index: int) -> None:
            self.index = index
            self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
            if index == 1:
                self.stdout.feed_data(
                    b"frame=1\nout_time_us=0\nprogress=continue\nframe=20\nout_time_us=1000000\nprogress=continue\n"
                )

        def kill(self) -> None:
            stopped.append(self.index)
            self.returncode = -9
            self.stdout.feed_eof()
            self.stderr.feed_eof()

    async def streams(room: SourceRoom, preference: StreamPreference) -> list[StreamSpec]:
        return [
            StreamSpec(url=f"https://{name}.invalid/live", transport="flv", container="flv", quality_label=name)
            for name in ("slow", "winner")
        ]

    async def spawn(*args: str, **options: object) -> Process:
        output = Path(args[-1].replace("%05d", "00000"))
        output.write_bytes(video.read_bytes())
        Path(args[args.index("-segment_list") + 1]).write_text(f"{output.name},0,1\n", encoding="utf-8")
        media.append(output)
        return Process(len(media) - 1)

    def fail_write(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        if not context.isupdate or len(media) != 2:
            return
        if stage == "adoption" and media[1].name.removesuffix("00000.ts") in str(parameters):
            assert not stopped
        elif stage == "metadata" and "session_stream:" in str(parameters) and "winner" in str(parameters):
            assert stopped == [0]
        else:
            return
        raise OperationalError(statement, parameters, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(runtime, "get_streams", streams)
    monkeypatch.setattr(settings, "recording_stream_race_parallel", 2)
    install_process_boundary(monkeypatch, spawn)
    event.listen(engine, "before_cursor_execute", fail_write)
    try:
        with pytest.raises(OperationalError, match="database is locked"):
            await asyncio.wait_for(recorder.run(), 15)
    finally:
        event.remove(engine, "before_cursor_execute", fail_write)
    assert sorted(stopped) == [0, 1]
    assert not media[0].exists() and media[1].is_file()
    assert recorder._tail_registration_pending
    with get_session() as db:
        execution = intents.load_execution(db, recorder.session_id)
        assert execution.finalized and not execution.settled
        assert len(execution.attempts) == (0 if stage == "adoption" else 1)
        assert not db.exec(select(RawSegment)).all()
    if stage == "adoption":
        assert recover_pending_recordings(rooms.finalize_recording_requests) == [recorder.session_id]
    else:
        assert RecordingSettlement(rooms.finalize_recording_requests).scan() == [recorder.session_id]
    assert recover_pending_recordings(rooms.finalize_recording_requests) == []
    with get_session() as db:
        execution = intents.load_execution(db, recorder.session_id)
        assert execution.settled and len(execution.attempts) == 1
        [segment] = db.exec(select(RawSegment)).all()
        assert resolve_storage_path(segment.file_path) == media[1]


async def test_orphan_registration_sql_failure_defers_final_analysis_until_recovered(
    runtime: RuntimeSource,
    monkeypatch: pytest.MonkeyPatch,
    video: Path,
) -> None:
    from app.db.session import engine
    from app.sources.rooms import register_room

    room = await register_room("123", True, "external")
    with get_session() as db:
        saved = db.get(LiveRoom, room.id)
        saved.enabled = saved.auto_analyze = True
        db.add(saved)
    processes = finished_media_boundary(monkeypatch, runtime, video, room.id)

    def fail_segment(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        if context.isinsert and "raw_segments" in statement:
            raise OperationalError(statement, parameters, sqlite3.OperationalError("database is locked"))

    recorder = Recorder(room_source(room), room.id, on_end=rooms._on_session_end)
    event.listen(engine, "before_cursor_execute", fail_segment)
    try:
        with pytest.raises(OperationalError):
            await asyncio.wait_for(recorder.run(), 15)
    finally:
        event.remove(engine, "before_cursor_execute", fail_segment)
    assert len(processes) == 1 and all(process.returncode is not None for process in processes)
    with get_session() as db:
        assert recorder._tail_registration_pending
        assert intents.load_execution(db, recorder.session_id).finalized
        assert not intents.load_execution(db, recorder.session_id).settled
        assert not db.exec(select(RawSegment)).all()
        assert db.get(AppSetting, f"session_reanalysis:{recorder.session_id}") is None
        before = db.get(RecordingSession, recorder.session_id).model_dump()
    assert RecordingSettlement(rooms.finalize_recording_requests).scan() == [recorder.session_id]
    with get_session() as db:
        assert intents.load_execution(db, recorder.session_id).settled
        assert len(db.exec(select(RawSegment)).all()) == 1
        assert db.get(AppSetting, f"session_reanalysis:{recorder.session_id}") is not None
        current = db.get(RecordingSession, recorder.session_id)
        assert current.status == before["status"] and current.error_message == before["error_message"]
