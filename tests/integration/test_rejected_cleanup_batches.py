from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Connection, ExecutionContext
from sqlmodel import select

from app.core.cancellation import shutdown_event
from app.core.media_usage import media_reference_scope
from app.core.paths import clips_dir, to_storage_relative
from app.db.entities import (
    AppSetting,
    CandidateStatus,
    ClipStatus,
    ClipVariant,
    ClipVariantType,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    RenderStatus,
    ReviewStatus,
    UploadAttempt,
    UploadTask,
)
from app.db.session import get_session
from app.pipeline import storage_lifecycle
from app.web.services.clips import reject_clip


def _seed(count: int, *, single_candidate: bool = False, covers: bool = False) -> list[Path]:
    now = datetime(2026, 11, 1)
    files: list[Path] = []
    with get_session() as db:
        for index in range(count):
            candidate_id = 1 if single_candidate else index + 1
            if not single_candidate or index == 0:
                db.add(
                    HighlightCandidate(
                        id=candidate_id,
                        session_id=1,
                        start_ts=now,
                        peak_ts=now,
                        end_ts=now,
                        dedup_hash=f"cleanup-{candidate_id}",
                        status=CandidateStatus.REJECTED,
                    )
                )
            path = clips_dir() / f"clip-{index}.mp4"
            path.write_bytes(b"real file")
            cover = path.with_suffix(".jpg") if covers else None
            if cover is not None:
                cover.write_bytes(b"real cover")
            db.add(
                FinalClip(
                    id=index + 1,
                    candidate_id=candidate_id,
                    file_path=str(path),
                    cover_path=str(cover) if cover else None,
                )
            )
            files.append(path)
    return files


def _chronicle_output(*, legacy: bool = False) -> Path:
    (path,) = _seed(1)
    with get_session() as db:
        source = db.get_one(HighlightCandidate, 1)
        source.dedup_hash = "chronicle:job"
        source.status = CandidateStatus.CLIPPED
        clip = db.get_one(FinalClip, 1)
        clip.status = ClipStatus.REJECTED if legacy else ClipStatus.REVIEWING
        db.add(
            HighlightEvent(
                id=1,
                candidate_id=1,
                session_id=1,
                review_status=ReviewStatus.PENDING if legacy else ReviewStatus.IN_COLLECTION,
                review_by="manual",
            )
        )
        db.flush()
        db.add(
            ClipVariant(
                event_id=1,
                variant_type=ClipVariantType.COLLECTION_CHAPTER,
                file_path=to_storage_relative(path),
                render_status=RenderStatus.DONE,
            )
        )
    return path


@pytest.mark.parametrize("legacy", [False, True])
def test_rejected_chronicle_reclaims_only_its_registered_chapter(temp_db: None, legacy: bool) -> None:
    path = _chronicle_output(legacy=legacy)
    if not legacy:
        assert storage_lifecycle.cleanup_rejected_candidates() == 0
        reject_clip(1)
        with get_session() as db:
            assert db.get_one(HighlightCandidate, 1).status == CandidateStatus.REJECTED
            assert db.get_one(HighlightEvent, 1).review_status == ReviewStatus.REJECTED
    assert path.is_file()
    assert storage_lifecycle.cleanup_rejected_candidates() == 1
    assert not path.exists()
    with get_session() as db:
        assert db.get_one(FinalClip, 1).status == ClipStatus.REJECTED
        assert db.get_one(HighlightCandidate, 1).status == CandidateStatus.CLEANED
        assert db.get_one(HighlightEvent, 1).review_status == ReviewStatus.REJECTED
        assert db.exec(select(ClipVariant)).one().render_status == RenderStatus.CLEANED
    assert storage_lifecycle.cleanup_rejected_candidates() == 0


@pytest.mark.parametrize("guard", ["sibling", "shared", "hold", "unregistered", "upload"])
def test_chronicle_rejection_preserves_protected_files(temp_db: None, guard: str) -> None:
    path = _chronicle_output()
    with get_session() as db:
        if guard == "sibling":
            db.add(FinalClip(candidate_id=1, file_path="clips/other.mp4", status=ClipStatus.READY))
        elif guard == "shared":
            db.add(FinalClip(candidate_id=2, file_path=to_storage_relative(path), status=ClipStatus.REVIEWING))
        elif guard == "hold":
            db.get_one(HighlightEvent, 1).review_status = ReviewStatus.HOLD
        elif guard == "unregistered":
            db.exec(select(ClipVariant)).one().file_path = "clips/different.mp4"
    reject_clip(1)
    with get_session() as db:
        if guard == "upload":
            db.add(UploadTask(clip_id=1, uploader="manual", status="queued"))
        if guard in {"sibling", "hold"}:
            assert db.get_one(HighlightCandidate, 1).status == CandidateStatus.CLIPPED
    assert storage_lifecycle.cleanup_rejected_candidates() == 0
    assert path.read_bytes() == b"real file"
    with get_session() as db:
        assert db.exec(select(ClipVariant)).one().render_status == RenderStatus.DONE
        assert db.get(AppSetting, "rejected_cleanup:clip:1") is None


def _rejected_outputs() -> tuple[Path, Path]:
    from app.pipeline.rejection import reject_candidate_and_outputs

    (primary,) = _seed(1, covers=True)
    derivative = primary.with_name(primary.stem + "_compressed.mp4")
    derivative.write_bytes(b"compressed")
    with get_session() as db:
        db.add(HighlightEvent(id=1, candidate_id=1, session_id=1))
        db.flush()
        for kind, path in (("single", primary), ("subtitled", primary), ("compressed", derivative)):
            db.add(
                ClipVariant(event_id=1, variant_type=kind, file_path=to_storage_relative(path), render_status="done")
            )
        reject_candidate_and_outputs(db, 1, rejected_by="reviewer")
    return primary, derivative


def test_rejected_clip_releases_own_variants_without_removing_unregistered_files(temp_db: None) -> None:
    primary, derivative = _rejected_outputs()
    untouched = primary.with_name(primary.stem + "_archive.mp4")
    untouched.write_bytes(b"unregistered")
    assert storage_lifecycle.cleanup_rejected_candidates() == 1
    assert not primary.exists() and not primary.with_suffix(".jpg").exists() and not derivative.exists()
    assert untouched.read_bytes() == b"unregistered"
    with get_session() as db:
        assert db.get_one(HighlightCandidate, 1).status == CandidateStatus.CLEANED
        variants = db.exec(select(ClipVariant)).all()
        assert len(variants) == 3
        assert all(row.file_path is None and row.render_status == "cleaned" for row in variants)
    assert storage_lifecycle.cleanup_rejected_candidates() == 0


@pytest.mark.parametrize("guard", ["foreign", "collection", "queued", "hold", "upload", "shared"])
def test_rejected_variants_keep_live_or_shared_references(temp_db: None, guard: str) -> None:
    primary, derivative = _rejected_outputs()
    with get_session() as db:
        if guard == "hold":
            db.get_one(HighlightEvent, 1).review_status = "hold"
        elif guard == "upload":
            db.add(UploadTask(id=1, clip_id=1, status="failed"))
            db.flush()
            db.add(UploadAttempt(upload_task_id=1, clip_id=1, attempt_token="test", status="remote_result_unknown"))
        elif guard == "shared":
            db.add(FinalClip(candidate_id=2, file_path=str(derivative), status=ClipStatus.REJECTED))
        else:
            if guard == "foreign":
                now = datetime(2026, 11, 1)
                db.add(
                    HighlightCandidate(id=2, session_id=1, dedup_hash="other", peak_ts=now, start_ts=now, end_ts=now)
                )
                db.flush()
                db.add(HighlightEvent(id=2, candidate_id=2, session_id=1))
                db.flush()
            db.add(
                ClipVariant(
                    event_id=2 if guard == "foreign" else 1,
                    variant_type="collection_chapter" if guard == "collection" else "single",
                    file_path=str(primary),
                    render_status="queued" if guard == "queued" else "done",
                )
            )
    assert storage_lifecycle.cleanup_rejected_candidates() == 0
    assert primary.exists() and derivative.exists()
    with get_session() as db:
        assert db.get_one(HighlightCandidate, 1).status == CandidateStatus.REJECTED


def test_invalid_variant_reference_does_not_block_other_rejections(temp_db: None) -> None:
    primary, derivative = _rejected_outputs()
    with get_session() as db:
        db.add(ClipVariant(event_id=1, variant_type="archive", file_path="../bad.mp4", render_status="done"))
        now = datetime(2026, 11, 1)
        db.add(
            HighlightCandidate(
                id=2, session_id=1, start_ts=now, peak_ts=now, end_ts=now, dedup_hash="valid", status="rejected"
            )
        )
        db.flush()
        other = clips_dir() / "other.mp4"
        other.write_bytes(b"other")
        db.add(FinalClip(candidate_id=2, file_path=str(other), status="rejected"))
    assert storage_lifecycle.cleanup_rejected_candidates() == 1
    assert primary.exists() and derivative.exists() and not other.exists()


def test_derivative_failure_retains_variant_identity_and_allows_retry(temp_db: None) -> None:
    primary, derivative = _rejected_outputs()
    derivative.unlink()
    derivative.mkdir()
    storage_lifecycle.cleanup_rejected_candidates()
    with get_session() as db:
        assert db.get_one(HighlightCandidate, 1).status == CandidateStatus.REJECTED
        assert db.get(AppSetting, "rejected_cleanup:clip:1") is None
        assert all(row.file_path for row in db.exec(select(ClipVariant)))
    derivative.rmdir()
    derivative.write_bytes(b"retry")
    for _ in range(2):
        storage_lifecycle.cleanup_rejected_candidates()
    assert not primary.exists() and not derivative.exists()
    with get_session() as db:
        assert db.get_one(HighlightCandidate, 1).status == CandidateStatus.CLEANED


@pytest.mark.parametrize("single_candidate", [False, True])
def test_bounded_batches_finish_large_candidates_without_repeating_successful_files(
    temp_db: None, single_candidate: bool
) -> None:
    files = _seed(70, single_candidate=single_candidate)
    assert storage_lifecycle.cleanup_rejected_candidates() == 32
    assert sum(path.exists() for path in files) == 38
    with get_session() as db:
        if single_candidate:
            assert db.get(HighlightCandidate, 1).status == CandidateStatus.REJECTED
    with media_reference_scope():
        assert storage_lifecycle.cleanup_rejected_candidates() == 0
    assert storage_lifecycle.cleanup_rejected_candidates() == 32
    assert storage_lifecycle.cleanup_rejected_candidates() == 6
    assert not any(path.exists() for path in files)
    with get_session() as db:
        assert all(candidate.status == CandidateStatus.CLEANED for candidate in db.exec(select(HighlightCandidate)))


def test_empty_candidates_share_scan_budget(temp_db: None) -> None:
    now = datetime(2026, 11, 1)
    with get_session() as db:
        db.add_all(
            [
                HighlightCandidate(
                    session_id=1,
                    start_ts=now,
                    peak_ts=now,
                    end_ts=now,
                    dedup_hash=str(index),
                    status=CandidateStatus.REJECTED,
                )
                for index in range(70)
            ]
        )
    assert storage_lifecycle.cleanup_rejected_candidates() == 0
    with get_session() as db:
        assert (
            len(db.exec(select(HighlightCandidate).where(HighlightCandidate.status == CandidateStatus.CLEANED)).all())
            == 32
        )
    storage_lifecycle.cleanup_rejected_candidates()
    storage_lifecycle.cleanup_rejected_candidates()
    with get_session() as db:
        assert not db.exec(
            select(HighlightCandidate).where(HighlightCandidate.status == CandidateStatus.REJECTED)
        ).all()


@pytest.mark.parametrize("protected", [True, False])
def test_protected_or_failed_prefix_does_not_starve_later_files_and_can_be_revisited(
    temp_db: None, monkeypatch: pytest.MonkeyPatch, protected: bool
) -> None:
    files = _seed(35)
    original = Path.unlink
    blocked = True

    def unlink(path: Path, missing_ok: bool = False) -> None:
        if not protected and blocked and path in files[:33]:
            raise PermissionError("external lock")
        original(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    if protected:
        with get_session() as db:
            for clip in db.exec(select(FinalClip).where(FinalClip.id <= 33)):
                clip.status = ClipStatus.READY
                db.add(clip)
    assert storage_lifecycle.cleanup_rejected_candidates() == 0
    assert storage_lifecycle.cleanup_rejected_candidates() == 2
    assert all(path.exists() for path in files[:33]) and not any(path.exists() for path in files[33:])
    blocked = False
    if protected:
        with get_session() as db:
            for clip in db.exec(select(FinalClip).where(FinalClip.id <= 33)):
                clip.status = ClipStatus.REJECTED
                db.add(clip)
    assert storage_lifecycle.cleanup_rejected_candidates() == 0
    assert storage_lifecycle.cleanup_rejected_candidates() == 32
    assert storage_lifecycle.cleanup_rejected_candidates() == 1


@pytest.mark.parametrize("interruption", ["cover_failure", "shutdown"])
def test_partial_clip_deletion_is_retryable_and_never_prematurely_completed(
    temp_db: None, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    files = _seed(2, single_candidate=True, covers=True)
    original = Path.unlink
    interrupted = False

    def unlink(path: Path, missing_ok: bool = False) -> None:
        nonlocal interrupted
        if not interrupted and interruption == "cover_failure" and path == files[0].with_suffix(".jpg"):
            interrupted = True
            raise PermissionError("locked cover")
        original(path, missing_ok=missing_ok)
        if not interrupted and interruption == "shutdown" and path == files[0]:
            interrupted = True
            shutdown_event.set()

    monkeypatch.setattr(Path, "unlink", unlink)
    try:
        assert storage_lifecycle.cleanup_rejected_candidates() == (1 if interruption == "shutdown" else 2)
        assert files[0].with_suffix(".jpg").exists()
        if interruption == "shutdown":
            assert files[1].exists()
        with get_session() as db:
            assert db.get(HighlightCandidate, 1).status == CandidateStatus.REJECTED
    finally:
        shutdown_event.clear()
    for _ in range(3):
        storage_lifecycle.cleanup_rejected_candidates()
    with get_session() as db:
        assert db.get(HighlightCandidate, 1).status == CandidateStatus.CLEANED
    assert all(not path.exists() and not path.with_suffix(".jpg").exists() for path in files)


def test_new_clip_and_changed_cover_between_batches_require_matching_receipts(temp_db: None) -> None:
    files = _seed(33, single_candidate=True)
    assert storage_lifecycle.cleanup_rejected_candidates() == 32
    new_cover = clips_dir() / "new-cover.jpg"
    new_cover.write_bytes(b"new cover")
    new_clip = clips_dir() / "new-clip.mp4"
    new_clip.write_bytes(b"new clip")
    with get_session() as db:
        clip = db.get(FinalClip, 1)
        assert clip is not None
        clip.cover_path = str(new_cover)
        db.add(clip)
        db.add(FinalClip(candidate_id=1, file_path=str(new_clip)))
    assert storage_lifecycle.cleanup_rejected_candidates() == 2
    with get_session() as db:
        assert db.get(HighlightCandidate, 1).status == CandidateStatus.REJECTED
    assert new_cover.exists() and not new_clip.exists() and not files[-1].exists()
    storage_lifecycle.cleanup_rejected_candidates()
    assert storage_lifecycle.cleanup_rejected_candidates() == 1
    with get_session() as db:
        assert db.get(HighlightCandidate, 1).status == CandidateStatus.REJECTED
    assert storage_lifecycle.cleanup_rejected_candidates() == 0
    with get_session() as db:
        assert db.get(HighlightCandidate, 1).status == CandidateStatus.CLEANED
    assert not new_cover.exists()


def test_failed_database_commit_does_not_advance_cursor_or_claim_completion(temp_db: None) -> None:
    from app.db.session import engine

    files = _seed(2)
    fail_commit = False

    def observe(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        nonlocal fail_commit
        if statement.startswith("INSERT INTO app_settings") and "rejected_cleanup:cursor" in str(parameters):
            fail_commit = True

    def commit(connection: Connection) -> None:
        if fail_commit:
            raise RuntimeError("simulated database commit failure")

    event.listen(engine, "after_cursor_execute", observe)
    event.listen(engine, "commit", commit)
    try:
        with pytest.raises(RuntimeError, match="database commit failure"):
            storage_lifecycle.cleanup_rejected_candidates()
    finally:
        event.remove(engine, "after_cursor_execute", observe)
        event.remove(engine, "commit", commit)
    assert not any(path.exists() for path in files)
    with get_session() as db:
        assert db.get(AppSetting, "rejected_cleanup:cursor") is None
        assert all(candidate.status == CandidateStatus.REJECTED for candidate in db.exec(select(HighlightCandidate)))
    assert storage_lifecycle.cleanup_rejected_candidates() == 2
    with get_session() as db:
        assert all(candidate.status == CandidateStatus.CLEANED for candidate in db.exec(select(HighlightCandidate)))


def test_slow_deletion_releases_database_and_batch_releases_media_gate(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _seed(40)
    entered, release, reader_started = Event(), Event(), Event()
    original = Path.unlink

    def unlink(path: Path, missing_ok: bool = False) -> None:
        if path == files[0]:
            entered.set()
            assert release.wait(5)
        original(path, missing_ok=missing_ok)

    def reader() -> None:
        reader_started.set()
        with media_reference_scope():
            assert files[-1].exists()

    monkeypatch.setattr(Path, "unlink", unlink)
    with ThreadPoolExecutor(max_workers=2) as executor:
        cleanup = executor.submit(storage_lifecycle.cleanup_rejected_candidates)
        try:
            assert entered.wait(5)
            with get_session() as db:
                db.add(AppSetting(key="unrelated_write", value="committed during deletion"))
            waiting = executor.submit(reader)
            assert reader_started.wait(5) and not waiting.done()
        finally:
            release.set()
        assert cleanup.result(timeout=5) == 32
        waiting.result(timeout=5)
    assert sum(path.exists() for path in files) == 8
