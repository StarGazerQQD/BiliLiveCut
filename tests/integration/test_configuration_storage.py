"""存储策略通过实际数据库引用保护活动和已发布文件。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.core.config import settings
from app.core.configuration import ConfigurationChange, save_configuration

if TYPE_CHECKING:
    from pytest import MonkeyPatch


@pytest.mark.parametrize(
    "protection",
    [
        "recording",
        "pending_task",
        "review",
        "shared_clip",
        "web_job",
        "reanalysis",
        "unknown_status",
        "none",
        "chronicle_pending",
        "chronicle_clipped",
    ],
)
def test_raw_cleanup_preserves_live_references_and_unknown_files(temp_db: None, protection: str) -> None:
    from app.core.paths import raw_dir
    from app.db.entities import (
        AppSetting,
        FinalClip,
        HighlightCandidate,
        LiveRoom,
        RawSegment,
        RecordingSession,
        SegmentTask,
    )
    from app.db.session import get_session
    from app.pipeline.storage_lifecycle import cleanup_old_raw_files

    old = datetime.now(UTC) - timedelta(days=30)
    media = raw_dir() / "known.ts"
    media.write_bytes(b"recorded video")
    unknown = raw_dir() / "unregistered.ts"
    unknown.write_bytes(b"user owned")
    with get_session() as db:
        room = LiveRoom(input_url="retention", room_id=12)
        db.add(room)
        db.flush()
        recording = RecordingSession(
            room_id=room.id,
            started_at=old,
            ended_at=None if protection == "recording" else old,
            status="recording"
            if protection == "recording"
            else "unrecognized"
            if protection == "unknown_status"
            else "stopped",
        )
        db.add(recording)
        db.flush()
        segment = RawSegment(
            session_id=recording.id, seq=0, file_path=str(media), start_ts=old, end_ts=old + timedelta(seconds=10)
        )
        db.add(segment)
        db.flush()
        if protection == "pending_task":
            db.add(
                SegmentTask(
                    segment_id=segment.id,
                    session_id=recording.id,
                    stage="queued_for_transcription",
                    pipeline_key=f"keep:{segment.id}",
                )
            )
        synthetic = protection.startswith("chronicle_")
        if protection in {"review", "shared_clip"} or synthetic:
            candidate = HighlightCandidate(
                session_id=recording.id,
                peak_ts=old,
                start_ts=old,
                end_ts=old + timedelta(seconds=10),
                highlight_score=0.8,
                dedup_hash="library:1:chronicle:archived" if synthetic else f"retention-{protection}",
                status="pending" if protection in {"review", "chronicle_pending"} else "clipped",
            )
            db.add(candidate)
            db.flush()
            if protection == "shared_clip":
                db.add(FinalClip(candidate_id=candidate.id, file_path=str(media), status="published"))
            if synthetic:
                from app.db.entities import HighlightEvent, ReviewStatus

                db.add(
                    HighlightEvent(
                        candidate_id=candidate.id,
                        session_id=recording.id,
                        segment_id=segment.id,
                        review_status=ReviewStatus.IN_COLLECTION,
                    )
                )
        if protection == "web_job":
            db.add(AppSetting(key="web_job:active", value='{"status":"running"}'))
        if protection == "reanalysis":
            db.add(AppSetting(key=f"session_reanalysis:{recording.id}", value="{}"))
    expired = protection == "none" or synthetic
    assert cleanup_old_raw_files() == int(expired)
    assert media.exists() is not expired
    assert unknown.read_bytes() == b"user owned"


def test_interrupted_cleanup_requires_ended_settled_and_expired_session(temp_db: None, tmp_path: Path) -> None:
    from app.core.paths import raw_dir
    from app.db.entities import LiveRoom, RawSegment, RecordingSession, SessionStatus
    from app.db.session import get_session
    from app.pipeline.storage_lifecycle import cleanup_old_raw_files
    from app.recording import intents
    from app.recording.writer_ownership import SessionWriter

    old = datetime.now(UTC) - timedelta(days=10)
    media = raw_dir() / "interrupted.ts"
    media.write_bytes(b"interrupted")
    with SessionWriter.create(tmp_path) as writer, get_session() as db:
        db.add(LiveRoom(id=1, input_url="interrupted", room_id=12))
        db.add(RecordingSession(id=1, room_id=1, started_at=old, status=SessionStatus.INTERRUPTED))
        db.add(
            RawSegment(id=1, session_id=1, seq=0, file_path=str(media), start_ts=old, end_ts=old + timedelta(seconds=5))
        )
        execution = intents.RecordingExecution(session_id=1, room_id=1, writer=writer.identity, generation=None)
        intents.save(db, execution)
    assert cleanup_old_raw_files(7) == 0
    with get_session() as db:
        db.get_one(RecordingSession, 1).ended_at = old + timedelta(hours=1)
    assert cleanup_old_raw_files(7) == 0
    with get_session() as db:
        execution.finalized = execution.settled = True
        intents.save(db, execution)
    assert cleanup_old_raw_files(12) == 0
    assert media.is_file()
    assert cleanup_old_raw_files(7) == 1
    assert not media.exists()
    assert cleanup_old_raw_files(7) == 0


def test_disk_settings_reach_running_recording_guard(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.core.runtime_settings import settings_scope
    from app.pipeline import storage_lifecycle

    monkeypatch.setattr(storage_lifecycle, "get_disk_usage", lambda: {"free_gb": 7.0})
    with settings_scope():
        assert settings.critical_disk_threshold_gb == 5
        assert storage_lifecycle.should_stop_recording() is False
        save_configuration(ConfigurationChange(values={"critical_disk_threshold_gb": 8}))
        assert settings.critical_disk_threshold_gb == 8
        assert storage_lifecycle.should_stop_recording() is True


@pytest.mark.parametrize("draft_state", ["saved", "damaged"])
def test_raw_cleanup_checks_cross_session_draft_ranges(temp_db: None, draft_state: str) -> None:
    from app.clipping.narrative import CutRange, NarrativeDraft, narrative_key, save_draft
    from app.core.paths import raw_dir
    from app.db.entities import AppSetting, LiveRoom, RawSegment, RecordingSession
    from app.db.session import get_session
    from app.pipeline.storage_lifecycle import cleanup_old_raw_files

    start = datetime.now(UTC) - timedelta(days=30)
    files = [raw_dir() / f"part{i}.ts" for i in range(3)]
    with get_session() as db:
        db.add(LiveRoom(id=1, room_id=12, input_url="draft"))
        for sid in (1, 2):
            db.add(RecordingSession(id=sid, room_id=1, started_at=start, ended_at=start, status="stopped"))
        for i, path in enumerate(files):
            path.write_bytes(b"source")
            db.add(
                RawSegment(
                    session_id=2,
                    seq=i,
                    file_path=str(path),
                    start_ts=start + timedelta(seconds=10 * i),
                    end_ts=start + timedelta(seconds=10 * (i + 1)),
                )
            )
        db.flush()
        if draft_state == "damaged":
            db.add(AppSetting(key=narrative_key(1), value="{"))
        else:
            item = CutRange(session_id=2, start_us=10_000_000, end_us=21_000_000, label="跨段")
            save_draft(db, 1, None, NarrativeDraft(revision=0, ranges=[item]))
    assert cleanup_old_raw_files() == int(draft_state == "saved")
    assert [p.exists() for p in files] == [draft_state == "damaged", True, True]


@pytest.mark.parametrize("trimmed", [False, True])
def test_early_cleanup_checks_persisted_render_interval(temp_db: None, trimmed: bool) -> None:
    from sqlmodel import select

    from app.clipping.core import ClipOptions, produce_clip
    from app.core.paths import raw_dir
    from app.db.entities import (
        ClipVariant,
        FinalClip,
        HighlightCandidate,
        HighlightEvent,
        LiveRoom,
        RawSegment,
        RecordingSession,
        SegmentTask,
    )
    from app.db.session import get_session
    from app.pipeline.storage_lifecycle import cleanup_old_raw_files
    from tests.integration.test_cross_module_matrix_t3_5 import _synthesize_video

    source = raw_dir() / "original.ts"
    _synthesize_video(source, width=160, height=120, duration_s=6, with_audio=True)
    overlap = raw_dir() / "other.ts"
    _synthesize_video(overlap, width=160, height=120, duration_s=1, with_audio=False)
    start = (datetime.now(UTC) - timedelta(hours=30)).replace(tzinfo=None)
    end = start + timedelta(seconds=6)
    chosen = start + timedelta(seconds=3) if trimmed else end
    with get_session() as db:
        db.add(LiveRoom(id=1, room_id=101, input_url="test"))
        db.add(RecordingSession(id=1, room_id=1, started_at=start, ended_at=end, status="stopped"))
        db.add(RawSegment(id=1, session_id=1, seq=0, file_path=str(source), start_ts=start, end_ts=end, duration_s=6))
        db.add(
            RawSegment(
                id=2,
                session_id=1,
                seq=1,
                file_path=str(overlap),
                start_ts=start + timedelta(seconds=1),
                end_ts=start + timedelta(seconds=2),
                duration_s=1,
            )
        )
        db.add(
            HighlightCandidate(
                id=1, session_id=1, start_ts=start, end_ts=end, peak_ts=start, dedup_hash="scope", status="approved"
            )
        )
        db.flush()
        db.add(
            HighlightEvent(candidate_id=1, session_id=1, segment_id=1, adjusted_start_ts=start, adjusted_end_ts=chosen)
        )
    clip = produce_clip(1, ClipOptions(loudnorm=False), render_variants=False)
    with get_session() as db:
        variant = db.exec(select(ClipVariant)).one()
        assert (variant.start_ts, variant.end_ts) == (start, chosen)
        current = db.get_one(FinalClip, clip.id)
        current.created_at = start
        db.add(current)
        db.add(SegmentTask(segment_id=1, session_id=1, stage="completed", completed_at=end, pipeline_key="finished:1"))
        db.add(SegmentTask(segment_id=2, session_id=1, stage="completed", completed_at=end, pipeline_key="finished:2"))
    save_configuration(ConfigurationChange(values={"clip_cleanup_delay_hours": 24}))
    assert cleanup_old_raw_files() == int(not trimmed)
    assert source.exists() == trimmed
    assert overlap.exists()


@pytest.mark.parametrize(
    "output_state",
    [
        "usable",
        "missing",
        "rejected",
        "partial",
        "short",
        "empty",
        "legacy",
        "shared",
        "replaced",
        "hold",
        "end_too_early",
        "subtitle_error",
        "expanded_left",
        "expanded_right",
    ],
)
def test_completed_clip_delay_changes_raw_retention(temp_db: None, tmp_path: Path, output_state: str) -> None:
    import hashlib

    from app.core.paths import raw_dir
    from app.db.entities import (
        ClipVariant,
        FinalClip,
        HighlightCandidate,
        HighlightEvent,
        LiveRoom,
        RawSegment,
        RecordingSession,
        SegmentTask,
    )
    from app.db.session import get_session
    from app.pipeline.storage_lifecycle import cleanup_old_raw_files
    from tests.integration.test_cross_module_matrix_t3_5 import _synthesize_video

    old = datetime.now(UTC) - timedelta(hours=30)
    media = raw_dir() / "completed.ts"
    media.write_bytes(b"video")
    with get_session() as db:
        room = LiveRoom(input_url="delay", room_id=13)
        db.add(room)
        db.flush()
        recording = RecordingSession(room_id=room.id, started_at=old, ended_at=old, status="stopped")
        db.add(recording)
        db.flush()
        segment = RawSegment(
            session_id=recording.id, seq=0, file_path=str(media), start_ts=old, end_ts=old + timedelta(seconds=10)
        )
        candidate = HighlightCandidate(
            session_id=recording.id,
            start_ts=old,
            end_ts=old + timedelta(seconds=10),
            peak_ts=old,
            highlight_score=0.9,
            dedup_hash="completed-retention",
            status="clipped",
        )
        db.add(segment)
        if output_state == "partial":
            candidate.end_ts = old + timedelta(seconds=5)
        db.add(candidate)
        db.flush()
        db.add(
            SegmentTask(
                segment_id=segment.id,
                session_id=recording.id,
                stage="completed",
                completed_at=old,
                pipeline_key=f"finished:{segment.id}",
            )
        )
        clip_path = tmp_path / "final.mp4"
        duration = 5 if output_state == "short" else 10
        _synthesize_video(clip_path, width=160, height=120, duration_s=duration, with_audio=True)
        digest = hashlib.sha1(clip_path.read_bytes()).hexdigest()
        event = HighlightEvent(candidate_id=candidate.id, session_id=recording.id, segment_id=segment.id)
        if output_state in {"hold", "end_too_early", "subtitle_error"}:
            event.review_status = output_state
        if output_state == "expanded_left":
            event.adjusted_start_ts = old - timedelta(seconds=1)
        if output_state == "expanded_right":
            event.adjusted_end_ts = candidate.end_ts + timedelta(seconds=1)
        db.add(event)
        db.flush()
        if output_state != "legacy":
            db.add(
                ClipVariant(
                    event_id=event.id,
                    file_path=str(clip_path),
                    variant_type="single",
                    start_ts=old,
                    end_ts=candidate.end_ts,
                    render_status="done",
                    created_at=old,
                )
            )
        if output_state == "shared":
            db.add(
                RawSegment(
                    session_id=recording.id,
                    seq=1,
                    file_path=str(media),
                    start_ts=old + timedelta(seconds=10),
                    end_ts=old + timedelta(seconds=20),
                )
            )
        db.add(
            FinalClip(
                candidate_id=candidate.id,
                file_path=str(clip_path),
                content_hash=digest,
                duration_s=duration,
                status="rejected" if output_state == "rejected" else "published",
                created_at=old,
            )
        )
    if output_state == "missing":
        clip_path.unlink()
    elif output_state == "empty":
        clip_path.write_bytes(b"")
    elif output_state == "replaced":
        _synthesize_video(clip_path, width=160, height=120, duration_s=10, with_audio=False)
    before = clip_path.read_bytes() if clip_path.exists() else None
    save_configuration(ConfigurationChange(values={"clip_cleanup_delay_hours": 48}))
    assert cleanup_old_raw_files() == 0
    save_configuration(ConfigurationChange(values={"clip_cleanup_delay_hours": 24}))
    assert cleanup_old_raw_files() == (1 if output_state == "usable" else 0)
    assert media.exists() == (output_state != "usable")
    if output_state != "missing":
        assert clip_path.read_bytes() == before


def test_media_use_lock_blocks_cleanup_and_releases_after_failure(temp_db: None) -> None:
    from app.core.media_usage import media_in_use, media_operation
    from app.pipeline.storage_lifecycle import cleanup_old_raw_files

    with pytest.raises(RuntimeError, match="failed operation"):
        with media_operation():
            assert media_in_use() is True
            assert cleanup_old_raw_files() == 0
            raise RuntimeError("failed operation")
    assert media_in_use() is False


def test_alert_threshold_controls_notification_independently(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from types import SimpleNamespace

    from app.notify import webhook
    from app.pipeline import storage_lifecycle

    notifications: list[tuple[object, ...]] = []
    usage = SimpleNamespace(free=15 * 1024**3, total=100 * 1024**3, used=85 * 1024**3)

    def enqueue(*args: object) -> bool:
        notifications.append(args)
        return True

    monkeypatch.setattr(storage_lifecycle.shutil, "disk_usage", lambda _path: usage)
    monkeypatch.setattr(webhook, "notify_disk_alert", enqueue)
    monkeypatch.setattr(storage_lifecycle, "_disk_alert", None)
    save_configuration(ConfigurationChange(values={"disk_alert_threshold_gb": 20}))
    assert storage_lifecycle.run_disk_maintenance(cleanup=False)["safe"]
    storage_lifecycle.run_disk_maintenance(cleanup=False)
    assert len(notifications) == 1
    assert notifications[0][:2] == (15.0, 20)
    usage.free = 2 * 1024**3
    usage.used = 98 * 1024**3
    monkeypatch.setattr(webhook, "notify_disk_alert", lambda *_args: False)
    assert storage_lifecycle.run_disk_maintenance(cleanup=False)["disk_level"] == "critical"
    monkeypatch.setattr(webhook, "notify_disk_alert", enqueue)
    storage_lifecycle.run_disk_maintenance(cleanup=False)
    storage_lifecycle.run_disk_maintenance(cleanup=False)
    assert len(notifications) == 2
    assert notifications[-1][:2] == (2.0, settings.critical_disk_threshold_gb)


def test_dashboard_reads_only_background_directory_samples(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from collections import deque

    from fastapi.testclient import TestClient

    from app.core import metrics
    from app.notify import webhook
    from app.pipeline import storage_lifecycle
    from app.web.main import app

    scans: list[Path] = []
    measure = storage_lifecycle.get_directory_size

    def record_scan(path: Path) -> float:
        scans.append(path)
        return measure(path)

    monkeypatch.setattr(metrics, "_history", deque(maxlen=60))
    monkeypatch.setattr(metrics, "_disk_sample_key", None)
    monkeypatch.setattr(storage_lifecycle, "get_directory_size", record_scan)
    monkeypatch.setattr(webhook, "notify_disk_alert", lambda *_args: pytest.fail("页面读取触发告警"))
    client = TestClient(app)
    clips = Path(settings.storage_root) / "clips"
    assert not clips.exists()
    assert client.get("/api/monitor").json()["raw_size_gb"] is None
    assert client.get("/api/metrics").json()["current"]["disk"]["clips_gb"] is None
    assert not clips.exists() and not scans
    metrics.snapshot()
    assert len(scans) == 2
    dashboard = client.get("/api/monitor").json()
    assert dashboard["raw_size_gb"] == dashboard["clips_size_gb"] == 0.0
    assert "free_gb" in dashboard["disk"]
    assert client.get("/api/metrics").json()["current"]["disk"]["raw_gb"] == 0.0
    save_configuration(ConfigurationChange(values={"storage_raw_dir": "other-raw"}))
    assert client.get("/api/monitor").json()["raw_size_gb"] is None
    assert len(scans) == 2 and len(metrics.get_history()) == 1


def test_disk_alert_survives_unreadable_raw_directory(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from collections import deque
    from threading import Event
    from types import SimpleNamespace

    from app.core import metrics, paths
    from app.notify import delivery
    from app.pipeline import storage_lifecycle

    sent = Event()
    bodies: list[str] = []

    def unavailable() -> Path:
        raise PermissionError("raw")

    def enqueue(_title: str, body: str, *, rule: str) -> bool:
        bodies.append(body)
        sent.set()
        return True

    usage = SimpleNamespace(free=2 * 1024**3, total=100 * 1024**3, used=98 * 1024**3)
    monkeypatch.setattr(storage_lifecycle.shutil, "disk_usage", lambda _path: usage)
    monkeypatch.setattr(storage_lifecycle, "_disk_alert", None)
    monkeypatch.setattr(metrics, "_history", deque(maxlen=60))
    monkeypatch.setattr(metrics, "_disk_sample_key", None)
    monkeypatch.setattr(metrics, "_disk_error", None)
    monkeypatch.setattr(paths, "raw_dir", unavailable)
    monkeypatch.setattr(delivery, "publish_notification", enqueue)
    metrics.start_metrics_collector()
    try:
        assert sent.wait(5)
    finally:
        metrics.stop_metrics_collector()
    sample = metrics.snapshot(record_history=False)
    assert sample.disk_error and "PermissionError" in sample.disk_error
    assert sample.disk_free_gb == 2 and sample.disk_raw_gb is None and sample.disk_clips_gb == 0
    assert "原始录像: 未知" in bodies[0] and "成品切片: 0.0GB" in bodies[0]
