from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.core.config import settings
from app.core.recording_storage import RecordingStorage
from app.core.resource_budget import ResourceBudget, asr_slot_limit, background_task_cost
from app.core.runtime_settings import capture_configuration, effective_settings
from app.db.entities import AppSetting, RecordingSession, SegmentTask, SessionStatus, TaskStatus
from app.db.session import get_session
from app.pipeline.claiming import pop_and_claim
from app.pipeline.stage_result import enqueue_next, queue_wait_seconds
from app.pipeline.storage_lifecycle import RecordingPressure, recording_pressure
from app.recording.session_storage import LOCATION_PREFIX

if TYPE_CHECKING:
    from pytest import MonkeyPatch


def test_priority_prefers_current_recording_and_preserves_fifo_within_class(temp_db: None) -> None:
    with get_session() as db:
        for segment, session, priority in ((1, 3, 1), (2, 6, 200), (3, 6, 100)):
            db.add(
                SegmentTask(
                    segment_id=segment, session_id=session, priority=priority, stage=TaskStatus.QUEUED_FOR_TRANS
                )
            )
    for segment in (3, 2):
        claim = pop_and_claim(TaskStatus.QUEUED_FOR_TRANS, recording_sessions=(6,), recording_only=True)
        assert claim is not None and claim.segment_id == segment and claim.attempts == 1
    assert pop_and_claim(TaskStatus.QUEUED_FOR_TRANS, recording_sessions=(6,), recording_only=True) is None
    history = pop_and_claim(TaskStatus.QUEUED_FOR_TRANS, recording_sessions=(6,))
    assert history is not None and history.segment_id == 1


def test_queue_wait_tracks_each_entry_and_legacy_origin_remains_unknown(monkeypatch: MonkeyPatch) -> None:
    from app.pipeline import stage_result

    task = SegmentTask(segment_id=1, session_id=1, stage=TaskStatus.RECORDED)
    start = datetime.now(UTC)
    monkeypatch.setattr(stage_result, "_now", lambda: start)
    assert queue_wait_seconds(task, TaskStatus.QUEUED_FOR_TRANS, start) is None
    enqueue_next(task, TaskStatus.QUEUED_FOR_TRANS)
    duration = queue_wait_seconds(task, TaskStatus.QUEUED_FOR_TRANS, start + timedelta(seconds=5))
    assert duration == 5
    assert queue_wait_seconds(task, TaskStatus.QUEUED_FOR_ANALYSIS, start) is None
    assert queue_wait_seconds(task, TaskStatus.QUEUED_FOR_TRANS, start - timedelta(days=1)) is None


def test_recording_quota_is_reserved_and_hardware_render_uses_gpu(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "worker_cpu_slots", 2)
    monkeypatch.setattr(settings, "worker_gpu_slots", 0)
    config = effective_settings()
    budget = ResourceBudget()
    cpu = background_task_cost("asr", config.model_copy(update={"asr_primary_device": "cpu", "asr_sensevoice": False}))
    assert budget.acquire(**cpu, recording=True)
    assert not budget.acquire(**cpu, recording=True)
    assert budget.available(recording=True)["cpu"] == 0
    budget.release(**cpu)
    assert budget.available()["cpu"] == 2
    for encoder in ("intel", "amd", "nvidia"):
        assert not budget.acquire(
            **background_task_cost("render", config.model_copy(update={"clip_video_encoder": encoder}))
        )
    assert budget.acquire(**background_task_cost("render", config.model_copy(update={"clip_video_encoder": "cpu"})))
    cuda = config.model_copy(
        update={"asr_sensevoice": True, "asr_sensevoice_enabled": True, "asr_auxiliary_device": "cuda:0"}
    )
    assert asr_slot_limit(cuda, config) == 0
    remote = cuda.model_copy(update={"asr_primary": "openai_compatible"})
    assert asr_slot_limit(remote, config) > 0


def test_recording_disk_checks_pinned_locations_and_ignores_ended_rooms(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from shutil import disk_usage

    from app.pipeline import storage_lifecycle

    raw, chat = tmp_path / "raw-a", tmp_path / "danmaku-b"
    raw.mkdir()
    with get_session() as db:
        session = RecordingSession(room_id=1, status=SessionStatus.RECONNECTING)
        db.add(session)
        db.flush()
        key = session.id
        db.add(
            AppSetting(
                key=f"{LOCATION_PREFIX}{key}", value=RecordingStorage(raw=str(raw), danmaku=str(chat)).model_dump_json()
            )
        )
    assert recording_pressure() == RecordingPressure((key,), True, "unavailable")
    assert not chat.exists()
    chat.mkdir()

    def low_chat(path: Path) -> tuple[int, int, int]:
        usage = disk_usage(path)
        return usage._replace(free=0 if path == chat else 100 * 1024**3)

    monkeypatch.setattr(storage_lifecycle.shutil, "disk_usage", low_chat)
    assert recording_pressure() == RecordingPressure((key,), True, "low")
    with get_session() as db:
        location = db.get(AppSetting, f"{LOCATION_PREFIX}{key}")
        assert location is not None
        location.value = "{"
        db.add(location)
    assert recording_pressure() == RecordingPressure((key,), True, "unavailable", key)
    with get_session() as db:
        session = db.get(RecordingSession, key)
        assert session is not None
        session.ended_at = datetime.now(UTC)
        db.add(session)
    assert recording_pressure() == RecordingPressure()


async def test_denied_asr_stays_queued_and_submit_failure_returns_claim(
    temp_db: None, monkeypatch: MonkeyPatch
) -> None:
    from app.core import resource_budget
    from app.pipeline import task_worker

    worker = task_worker.TaskWorker()
    worker._running = True
    worker._pressure = RecordingPressure((2,), True)
    task_worker.shutdown_event.clear()
    budget = ResourceBudget()
    monkeypatch.setattr(resource_budget, "_budget", budget)
    monkeypatch.setattr(settings, "worker_cpu_slots", 1)
    with get_session() as db:
        task = SegmentTask(segment_id=1, session_id=1, stage=TaskStatus.QUEUED_FOR_TRANS)
        db.add(task)
        db.flush()
        key = task.id
    await worker._dispatch(TaskStatus.QUEUED_FOR_TRANS, worker._transcribing, 1)
    assert not worker._transcribing

    def unavailable(*args: object) -> None:
        raise RuntimeError("executor unavailable")

    monkeypatch.setattr(task_worker, "start_thread", unavailable)
    worker._pressure = RecordingPressure()
    with pytest.raises(RuntimeError, match="executor unavailable"):
        await worker._dispatch(TaskStatus.QUEUED_FOR_TRANS, worker._transcribing, 1)
    with get_session() as db:
        task = db.get(SegmentTask, key)
        assert task is not None and task.stage == TaskStatus.QUEUED_FOR_TRANS
        assert task.attempts == 0 and task.lease_token is None
    assert budget.available()["cpu"] == 1


def test_resource_scope_uses_admitted_model_after_device_change(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.core.runtime_settings import configured_execution

    monkeypatch.setattr(settings, "asr_primary_device", "cpu")
    snapshot = capture_configuration()
    monkeypatch.setattr(settings, "asr_primary_device", "cuda")
    with configured_execution(snapshot=snapshot):
        assert effective_settings().asr_primary_device == "cpu"
    assert effective_settings().asr_primary_device == "cuda"
