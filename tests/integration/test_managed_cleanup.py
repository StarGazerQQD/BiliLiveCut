from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.core.paths import to_storage_relative
from app.db.cleanup_index import cleanup_batch, enqueue_cleanup, finish_cleanup
from app.db.entities import FinalClip
from app.db.session import get_session
from app.pipeline.storage_lifecycle import run_disk_maintenance
from app.web.routers.review_router import _ensure_review_preview, _review_preview_path

if TYPE_CHECKING:
    from pytest import MonkeyPatch


def _expire(path: Path) -> None:
    old = time.time() - (settings.raw_retention_days + 1) * 86400
    os.utime(path, (old, old))


def test_directory_size_ignores_disappeared_files_only(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from app.pipeline.storage_lifecycle import get_directory_size

    item = tmp_path / "remaining"
    with item.open("wb") as stream:
        stream.truncate(12 * 1024**2)
    original = Path.rglob

    def entries(root: Path, pattern: str) -> list[Path]:
        return [root / "removed.part", *original(root, pattern)]

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rglob", entries)
        assert get_directory_size(tmp_path) == 0.01

    def denied(_entry: Path) -> os.stat_result:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "lstat", denied)
    with pytest.raises(PermissionError):
        get_directory_size(tmp_path)


def test_maintenance_reclaims_only_expired_unused_preview_cache(temp_db: None) -> None:
    start = datetime(2026, 11, 1, tzinfo=UTC)
    end = start + timedelta(minutes=1)
    expired, viewed, shared, fresh = (_review_preview_path(i, start, end) for i in range(1, 5))
    root = expired.parent
    root.mkdir()
    partial = root / ("a" * 32 + ".partial.mp4")
    cover = partial.with_suffix(".jpg")
    unknown = root / (expired.name + ".copy.mp4")
    for path in (expired, viewed, shared, fresh, partial, cover, unknown):
        path.write_bytes(b"cache")
        if path != fresh:
            _expire(path)
    with get_session() as db:
        db.add(FinalClip(candidate_id=3, file_path=to_storage_relative(shared)))
    assert _ensure_review_preview(2, start, end) == viewed
    run_disk_maintenance(cleanup=False)
    with media_reference_scope():
        run_disk_maintenance()
    assert all(path.exists() for path in (expired, partial, cover))
    report = run_disk_maintenance()
    assert not any(path.exists() for path in (expired, partial, cover))
    assert all(path.exists() for path in (viewed, shared, fresh, unknown))
    assert report["cleaned_previews"] == 3
    assert run_disk_maintenance()["cleaned_previews"] == 0


def _record_interrupted_export(kind: str) -> None:
    import json

    from app.db.entities import AppSetting
    from tests.integration.test_job_transactions import _job

    job = _job(job_type=kind)
    job["payload"] = {"session_id": 1}
    if kind == "chronicle_render":
        job["payload"].update(revision=1, candidate=None, identity="a" * 64)
    at = datetime.now(UTC) - timedelta(days=settings.raw_retention_days + 1)
    start = (at - timedelta(minutes=5)).isoformat()
    end = (at + timedelta(minutes=5)).isoformat()
    job.update(created_at=start, started_at=start, updated_at=end, finished_at=end, status="failed")
    with get_session() as db:
        db.add(AppSetting(key="web_job:" + job["id"], value=json.dumps(job)))


@pytest.mark.parametrize(
    ("kind", "job_type", "file"),
    [
        ("singing", "singing_stream", "tracks/1.flac"),
        ("chronicle", "chronicle_render", "part0.mkv"),
        ("chronicle", "chronicle_render", "part0.mov"),
        ("collection", "collection_render", "result.mp4"),
    ],
)
@pytest.mark.parametrize("restart", [True, False])
def test_export_retry_preserves_only_the_previous_attempt_window(
    temp_db: None, monkeypatch: MonkeyPatch, kind: str, job_type: str, file: str, restart: bool
) -> None:
    from app.core.paths import session_clips_dir
    from app.db import job_store
    from app.db.entities import RecordingSession
    from app.jobs.contracts import JobAttempt
    from app.pipeline.managed_cleanup import cleanup_export_files
    from tests.integration.test_job_transactions import _job

    with get_session() as db:
        db.add(RecordingSession(id=1, room_id=1))
    root = session_clips_dir(1)
    now = datetime.now(UTC) - timedelta(days=settings.raw_retention_days + 2)
    monkeypatch.setattr(job_store, "now_iso", lambda: now.isoformat())
    job = _job(job_type=job_type)
    job.update(created_at=now.isoformat(), payload={"session_id": 1})
    if kind == "chronicle":
        job["payload"].update(revision=1, candidate=None, identity="a" * 64)
    if kind == "collection":
        job["payload"].update(topic_id=2, event_ids=[3, 4], chapter_titles=None, include_chapter_cards=True)
    first = JobAttempt(job_store.register(job)["id"], 1)
    job_store.claim(first)
    label = f"{first.job_id}-1"
    legacy = root / f".{kind}-legacy01" / file
    interrupted = root / f".{kind}-{label}-staging1" / file
    unknown = root / f".{kind}-{'f' * 32}-1-staging1" / file
    between = root / f".{kind}-backup01" / file
    for path, seconds in ((legacy, 1), (interrupted, 3), (unknown, 1), (between, 10)):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"media")
        stamp = now.timestamp() + seconds
        os.utime(path, (stamp, stamp))
    now += timedelta(seconds=2)
    job_store.report(first, 20, "处理中")
    now += timedelta(seconds=3)
    if restart:
        queued = job_store.recover(first)
    else:
        job_store.fail(first, "失败")
        now += timedelta(hours=1)
        queued = job_store.retry(first.job_id, "alice")
    assert queued["attempt"] == 2
    assert cleanup_export_files(None) == 0
    now = datetime.now(UTC)
    second = JobAttempt(first.job_id, 2)
    job_store.claim(second)
    job_store.fail(second, "结束")
    if kind == "collection":
        assert cleanup_export_files(None) == 1
        assert legacy.is_file() and not interrupted.exists()
    else:
        assert cleanup_export_files(None) == 2
        assert not legacy.exists() and not interrupted.exists()
    assert unknown.is_file() and between.is_file()
    saved = job_store.get_job(first.job_id)
    assert saved and saved["attempt"] == 2 and saved["status"] == "failed"
    assert cleanup_export_files(None) == 0


def test_legacy_collection_job_cannot_authorize_cleanup_without_session() -> None:
    from app.jobs.contracts import ExportWindow, validate_job
    from tests.integration.test_job_transactions import _job

    job = _job(job_type="collection_render")
    job["payload"] = {"topic_id": 2, "event_ids": [3, 4], "chapter_titles": None, "include_chapter_cards": True}
    validate_job(job)
    assert ExportWindow.from_job(job) is None
    job["payload"]["session_id"] = True
    with pytest.raises(ValueError, match="场次编号"):
        validate_job(job)


def test_maintenance_reclaims_only_owned_idle_export_scratch(temp_db: None) -> None:
    from app.core.paths import session_clips_dir
    from app.db.entities import RecordingSession

    with get_session() as db:
        db.add(RecordingSession(id=1, room_id=1))
    root = session_clips_dir(1)
    song = root / ".singing-abc123_4"
    chapter = root / ".chronicle-12345678"
    shared = root / ".chronicle-abcdefgh"
    mixed = root / ".singing-aaaaaaaa" / "tracks"
    stale = [song / "tracks/1.flac", song / "tracks/playlist.txt", chapter / "part0.ass", chapter / "parts.ffconcat"]
    stale.append(chapter / "result.mp4")
    keep = [
        root / "chronicle_backup.mp4",
        root / ("singing-" + "a" * 32 + "-1") / "collection.mp4",
        root / ".singing-backup" / "tracks/1.mp4",
        root / ".chronicle-aaaabbbb" / "part0.mkv",
        shared / "part0.mkv",
        shared / "part0.txt",
        mixed / "notes.txt",
        mixed / "1.mp4",
        session_clips_dir(2) / ".chronicle-12345678" / "part0.mkv",
    ]
    for path in stale + keep:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")
        if path != keep[3]:
            _expire(path)
    with get_session() as db:
        db.add(FinalClip(candidate_id=3, file_path=to_storage_relative(shared / "part0.mkv")))
    assert run_disk_maintenance()["cleaned_export_files"] == 0
    _record_interrupted_export("singing_stream")
    _record_interrupted_export("chronicle_render")
    backup = root / ".chronicle-20261119" / "part0.mkv"
    backup.parent.mkdir()
    backup.write_bytes(b"saved")
    earlier = time.time() - (settings.raw_retention_days + 2) * 86400
    os.utime(backup, (earlier, earlier))
    assert run_disk_maintenance(cleanup=False)["cleaned_export_files"] == 0
    with media_reference_scope():
        assert run_disk_maintenance()["cleaned_export_files"] == 0
    assert run_disk_maintenance()["cleaned_export_files"] == 5
    assert not chapter.exists() and not song.exists()
    assert backup.read_bytes() == b"saved"
    assert all(path.is_file() for path in keep)
    assert run_disk_maintenance()["cleaned_export_files"] == 0


def test_export_cleanup_preserves_rebuilt_source_even_when_another_session_reuses_its_number(temp_db: None) -> None:
    from app.core.paths import clips_dir, session_clips_dir
    from app.core.recording_storage import RecordingStorage
    from app.db.entities import AppSetting, RecordingSession
    from app.recording.session_storage import LOCATION_PREFIX

    with get_session() as db:
        db.add(RecordingSession(id=1, room_id=1))
        db.add(RecordingSession(id=2, room_id=2))
        layout = RecordingStorage(source_session_id=1, source_clips=str(clips_dir()))
        db.add(AppSetting(key=f"{LOCATION_PREFIX}2", value=layout.model_dump_json()))
    source = session_clips_dir(1) / ".singing-1234abcd" / "tracks" / "1.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    _expire(source)
    _record_interrupted_export("singing_stream")
    assert run_disk_maintenance()["cleaned_export_files"] == 0
    assert source.read_bytes() == b"source"


def test_export_cleanup_skips_hardlinks_and_finishes_large_directories_next_round(temp_db: None) -> None:
    from app.core.paths import session_clips_dir
    from app.db.entities import RecordingSession

    with get_session() as db:
        db.add(RecordingSession(id=1, room_id=1))
    root = session_clips_dir(1)
    folder = root / ".chronicle-01234567"
    folder.mkdir()
    for index in range(101):
        path = folder / f"part{index}.mkv"
        path.touch()
        _expire(path)
    link = root / "original.mkv"
    link.hardlink_to(path)
    _record_interrupted_export("chronicle_render")
    assert run_disk_maintenance()["cleaned_export_files"] == 0
    link.unlink()
    assert run_disk_maintenance()["cleaned_export_files"] == 100
    assert run_disk_maintenance()["cleaned_export_files"] == 1
    assert not folder.exists()


def test_cleanup_pages_history_once_and_respects_concurrent_refresh(temp_db: None) -> None:
    from app.db.entities import AppSetting

    prefix = "recording_execution:v1:"
    keys = [f"{prefix}{number:03d}" for number in range(130)]
    with get_session() as db:
        db.add_all([AppSetting(key=key) for key in keys])
    cutoff = time.time() + 60
    first, tokens = cleanup_batch(prefix, cutoff)
    assert {row.key for row in first} == set(keys[:128])
    second, rest = cleanup_batch(prefix, cutoff)
    assert {row.key for row in second} == set(keys[128:])
    with get_session() as db:
        enqueue_cleanup(db, keys[0])
    finish_cleanup(tokens | rest)
    refreshed, new_tokens = cleanup_batch(prefix, cutoff)
    assert [row.key for row in refreshed] == [keys[0]]
    assert new_tokens[keys[0]] != tokens[keys[0]]
    finish_cleanup(new_tokens)
    assert cleanup_batch(prefix, cutoff) == ([], {})
    with get_session() as db:
        assert len(db.exec(select(AppSetting.key).where(AppSetting.key_prefix(prefix))).all()) == len(keys)


def test_older_generation_needs_checkpoint_digest_and_no_live_references(temp_db: None, tmp_path: Path) -> None:
    from app.clipping.paths import build_generation_clip_path
    from app.db.entities import AppSetting, ClipVariant
    from app.pipeline.render_checkpoint import save_checkpoint, verify_media
    from tests.unit.pipeline.test_render_commit import seed_render

    lease, result = seed_render(tmp_path)
    video = Path(build_generation_clip_path(result["formal_path"], 1, 1, lease.lease_token))
    cover = video.with_suffix(".jpg")
    Path(result["temp_path"]).replace(video)
    Path(result["cover_path"]).replace(cover)
    proof, cover_proof = verify_media(str(video)), verify_media(str(cover), cover=True)
    with get_session() as db:
        variant = ClipVariant(
            id=1,
            event_id=result["event_id"],
            render_config_hash=result["render_config_hash"],
            file_path=to_storage_relative(video),
            cover_path=to_storage_relative(cover),
            file_hash=proof.facts.sha256,
            duration_s=proof.facts.duration,
            render_status="done",
        )
        db.add(variant)
        checkpoint = save_checkpoint(db, lease, variant, result["candidate_id"], proof, cover_proof)
    _expire(video)
    _expire(cover)
    with get_session() as db:
        db.get_one(AppSetting, checkpoint.key).updated_at = datetime.now(UTC) - timedelta(days=95)
    run_disk_maintenance()
    assert video.exists() and cover.exists()
    with get_session() as db:
        variant = db.get_one(ClipVariant, 1)
        variant.generation += 1
        variant.file_path = build_generation_clip_path(result["formal_path"], 1, 2, lease.lease_token)
        variant.cover_path = None
        db.add(FinalClip(candidate_id=result["candidate_id"], file_path=str(video)))
    original = cover.read_bytes()
    cover.write_bytes(b"x" * len(original))
    _expire(cover)
    run_disk_maintenance()
    assert video.exists() and cover.exists()
    with get_session() as db:
        db.delete(db.exec(select(FinalClip).where(FinalClip.file_path == str(video))).one())
    with media_reference_scope():
        run_disk_maintenance()
    assert video.exists()
    run_disk_maintenance()
    assert not video.exists() and cover.exists()
    cover.write_bytes(original)
    _expire(cover)
    assert run_disk_maintenance()["cleaned_generations"] == 1
    assert not cover.exists()
    assert run_disk_maintenance()["cleaned_generations"] == 0
    assert cleanup_batch("render_checkpoint:v1:", time.time()) == ([], {})
    with get_session() as db:
        assert db.get_one(AppSetting, checkpoint.key).value == checkpoint.model_dump_json()


def test_writer_cleanup_requires_settlement_original_identity_and_exclusive_lock(temp_db: None) -> None:
    from app.core.paths import resolve_storage_path, storage_root
    from app.db.entities import AppSetting, LiveRoom, RecordingSession
    from app.recording import intents
    from app.recording.writer_ownership import SessionWriter

    root = storage_root() / ".recording_writers"
    old = datetime.now(UTC) - timedelta(days=95)
    paths: dict[int, Path] = {}
    with get_session() as db:
        db.add(LiveRoom(id=1, input_url="writer", room_id=12))
        for sid in range(1, 5):
            db.add(RecordingSession(id=sid, room_id=1, started_at=old, ended_at=old, status="stopped"))
            with SessionWriter.create(root) as writer:
                record = intents.RecordingExecution(
                    session_id=sid,
                    room_id=1,
                    generation=None,
                    writer=writer.identity,
                    finalized=True,
                    settled=sid != 2,
                )
                intents.save(db, record)
                paths[sid] = resolve_storage_path(writer.identity.path)
            _expire(paths[sid])
            db.flush()
            if sid != 4:
                db.get_one(AppSetting, f"{intents.SESSION_PREFIX}{sid}").updated_at = old
    paths[3].rename(root / "original.lock")
    paths[3].touch()
    _expire(paths[3])
    with get_session() as db:
        ready = intents.load_execution(db, 1)
        assert ready is not None
    with SessionWriter.recover(ready.writer):
        run_disk_maintenance()
    assert all(path.exists() for path in paths.values())
    run_disk_maintenance()
    assert not paths[1].exists()
    assert all(paths[sid].exists() for sid in (2, 3, 4))
    assert run_disk_maintenance()["cleaned_writer_locks"] == 0
    _, pending = cleanup_batch(intents.SESSION_PREFIX, time.time())
    assert f"{intents.SESSION_PREFIX}1" not in pending
    assert f"{intents.SESSION_PREFIX}3" in pending
    with get_session() as db:
        assert intents.load_execution(db, 1) == ready


def test_import_maintenance_rechecks_busy_uploads_and_published_copies(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from threading import Event

    from app.db.entities import AppSetting, Danmaku, RawSegment, RecordingSession, SegmentTask, TaskStatus
    from app.jobs.context import JobContext
    from app.recording.imports import get_import, import_lock, prepare_import, upload_path
    from tests.integration.test_recording_imports import _ready_import

    monkeypatch.setattr(settings, "storage_danmaku_dir", str(tmp_path / "comments"))
    import_id = _ready_import(monkeypatch)
    record = get_import(import_id)
    video = upload_path(record, "video")
    comments = upload_path(record, "comments")
    assert video.parent != comments.parent
    partial = comments.with_suffix(".xml.part")
    unknown = video.parent / "user.mp4.part"
    for file in (partial, unknown):
        file.write_bytes(b"old")
        _expire(file)
    with get_session() as db:
        db.get_one(AppSetting, f"recording_import:{import_id}").updated_at = datetime.now(UTC) - timedelta(days=95)
    run_disk_maintenance()
    assert partial.exists() and video.exists()
    prepare_import(JobContext(import_id, Event()), import_id)
    record = get_import(import_id)
    assert record.session_id and not video.exists()
    video.write_bytes(b"interrupted after registration")
    _expire(video)
    with get_session() as db:
        db.get_one(AppSetting, f"recording_import:{import_id}").updated_at = datetime.now(UTC) - timedelta(days=95)
    with import_lock(import_id):
        run_disk_maintenance()
    assert partial.exists() and video.exists()
    run_disk_maintenance()
    assert not partial.exists() and not video.exists()
    assert comments.exists() and unknown.exists() and list((video.parent / "segments").glob("*.mkv"))
    assert run_disk_maintenance()["cleaned_import_files"] == 0
    segments = list((video.parent / "segments").iterdir())
    for path in [comments, *segments]:
        _expire(path)
    old = datetime.now(UTC) - timedelta(days=95)
    with get_session() as db:
        session = db.get_one(RecordingSession, record.session_id)
        session.started_at = old - timedelta(hours=1)
        session.ended_at = old
        for task in db.exec(select(SegmentTask)):
            task.stage = TaskStatus.COMPLETED
            task.completed_at = old
    report = run_disk_maintenance()
    assert report["cleaned_import_files"] == 1 and report["cleaned_raw"] == 0
    assert not comments.exists() and all(path.is_file() for path in segments)
    assert get_import(import_id) == record
    with get_session() as db:
        assert len(db.exec(select(Danmaku)).all()) == record.comment_count == 2
        assert len(db.exec(select(RawSegment)).all()) == record.segment_count == 3


@pytest.mark.parametrize("error", ["分段失败", None])
async def test_expired_import_reopens_only_missing_upload_then_retries_original_job(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch, error: str | None
) -> None:
    import httpx

    from app.db import job_store
    from app.db.entities import AppSetting, RecordingSession
    from app.jobs.contracts import JobAttempt
    from app.recording.imports import get_import, save_import, upload_path
    from app.web.main import _rate_buckets, app
    from app.web.routers import jobs, recording_imports
    from app.web.services.background_jobs import WebJobManager
    from tests.integration.test_background_jobs import _wait_for_status
    from tests.integration.test_recording_imports import _ready_import

    import_id = _ready_import(monkeypatch)
    record = get_import(import_id)
    video = upload_path(record, "video")
    comments = upload_path(record, "comments")
    original = tmp_path / "original.mp4"
    original.write_bytes(video.read_bytes())
    directory = video.parent / "segments"
    directory.mkdir()
    part = directory / "part_000001.mkv"
    manifest = directory / "segments.csv"
    unrelated = directory / "part_personal.mkv"
    for path in (part, manifest, unrelated):
        path.write_bytes(b"old")
        _expire(path)
    _expire(video)
    _expire(original)
    old = datetime.now(UTC) - timedelta(days=95)
    with get_session() as db:
        record.job_id = import_id
        save_import(db, record)
        db.get_one(AppSetting, f"recording_import:{import_id}").updated_at = old
    job_store.fail(JobAttempt(import_id, 1), error)
    assert run_disk_maintenance()["cleaned_import_files"] == 0
    assert video.exists() and part.exists()
    with monkeypatch.context() as clock:
        clock.setattr(job_store, "now_iso", old.isoformat)
        job_store.retry(import_id, record.owner)
        job_store.claim(JobAttempt(import_id, 2))
        job_store.fail(JobAttempt(import_id, 2), error)
    assert run_disk_maintenance()["cleaned_import_files"] == 3
    assert not video.exists() and not part.exists() and not manifest.exists()
    assert unrelated.exists() and original.exists() and comments.exists()
    manager = WebJobManager()
    monkeypatch.setattr(jobs, "web_job_manager", manager)
    monkeypatch.setattr(recording_imports, "web_job_manager", manager)
    _rate_buckets.clear()
    endpoint = f"/api/recording-imports/{import_id}"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            listing = await client.get("/api/recording-imports")
            assert listing.status_code == 200
            item = listing.json()["imports"][0]
            assert not item["sealed"] and not item["video_uploaded"] and item["comments_uploaded"]
            assert item["job"]["id"] == import_id
            assert item["job"]["status"] == ("failed" if error else "cancelled")
            retry = await client.post(f"/api/jobs/{import_id}/retry")
            assert retry.status_code == 409 and "继续上传" in retry.text
            assert (await client.post(endpoint + "/start")).status_code == 409
            assert (await client.put(endpoint + "/files/video", content=original.read_bytes())).status_code == 200
            result = await client.post(endpoint + "/start")
            assert result.status_code == 202 and result.json()["job"]["id"] == import_id
            done = await _wait_for_status(import_id, {"succeeded"}, timeout_s=20)
            assert done["attempt"] == 3 and done["result"]["session_id"] == get_import(import_id).session_id
            assert (await client.post(endpoint + "/start")).json()["job"]["attempt"] == 3
    finally:
        await manager.stop()
    with get_session() as db:
        assert len(db.exec(select(RecordingSession)).all()) == 1
    assert original.is_file() and unrelated.is_file()


async def test_abandoned_uploads_protect_active_transfers_shared_media_and_external_sources(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.core.media_usage import media_upload_scope
    from app.db.entities import AppSetting, RawSegment
    from app.recording.imports import ImportRequest, create_import, get_import, save_import, upload_path

    monkeypatch.setattr(settings, "storage_raw_dir", str(tmp_path / "other-volume"))
    request = ImportRequest(title="尚未开始", video_name="video.mp4", comments_name="comments.xml")
    record = create_import(request, "local-admin")
    external = create_import(request, "local-admin")
    external.locations = external.locations.model_copy(update={"source_session_id": 17, "detached_import": True})
    video = upload_path(record, "video")
    partial = video.with_suffix(".mp4.part")
    shared = upload_path(record, "comments")
    source = upload_path(external, "video")
    for path in (video, partial, shared, source):
        path.write_bytes(b"old")
        _expire(path)
    assert run_disk_maintenance()["cleaned_import_files"] == 0
    with get_session() as db:
        db.add(RawSegment(session_id=37, seq=0, file_path=to_storage_relative(shared)))
        for item in (record, external):
            item.video_uploaded = item.comments_uploaded = True
            save_import(db, item)
            db.get_one(AppSetting, f"recording_import:{item.id}").updated_at = datetime.now(UTC) - timedelta(days=95)
    async with media_upload_scope():
        assert run_disk_maintenance()["cleaned_import_files"] == 0
    assert all(path.exists() for path in (video, partial, shared, source))
    assert run_disk_maintenance()["cleaned_import_files"] == 2
    assert not video.exists() and not partial.exists()
    assert shared.is_file() and source.is_file()
    assert not get_import(record.id).video_uploaded and get_import(record.id).comments_uploaded
    assert get_import(external.id).video_uploaded
    assert run_disk_maintenance()["cleaned_import_files"] == 0


def test_crashed_import_drains_in_batches_and_reopens_missing_copy(temp_db: None) -> None:
    from app.db.entities import AppSetting
    from app.recording.imports import ImportRequest, create_import, get_import, save_import, upload_path

    record = create_import(ImportRequest(title="中断", video_name="original.mkv"), "local-admin")
    directory = upload_path(record, "video").parent / "segments"
    directory.mkdir()
    for index in range(103):
        path = directory / f"part_{index:06d}.mkv"
        path.write_bytes(b"unfinished")
        _expire(path)
    record.sealed = record.video_uploaded = True
    with get_session() as db:
        save_import(db, record)
        db.get_one(AppSetting, f"recording_import:{record.id}").updated_at = datetime.now(UTC) - timedelta(days=95)
    assert run_disk_maintenance(cleanup=False)["cleaned_import_files"] == 0
    assert run_disk_maintenance()["cleaned_import_files"] == 100
    assert not get_import(record.id).sealed and not get_import(record.id).video_uploaded
    assert run_disk_maintenance()["cleaned_import_files"] == 3
    assert not list(directory.iterdir())
