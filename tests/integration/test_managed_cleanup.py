from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.core.paths import to_storage_relative
from app.db.entities import FinalClip
from app.db.session import get_session
from app.pipeline.storage_lifecycle import run_disk_maintenance
from app.web.routers.review_router import _ensure_review_preview, _review_preview_path


def _expire(path: Path) -> None:
    old = time.time() - (settings.raw_retention_days + 1) * 86400
    os.utime(path, (old, old))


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


def test_older_generation_needs_checkpoint_digest_and_no_live_references(temp_db: None, tmp_path: Path) -> None:
    from sqlmodel import select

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
    with get_session() as db:
        assert intents.load_execution(db, 1) == ready
