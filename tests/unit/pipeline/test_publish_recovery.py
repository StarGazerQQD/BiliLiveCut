"""publish_recovery 模块和 journal 回填的单元测试。"""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlmodel import select

from app.db.entities import FinalClip, SegmentTask, TaskStatus, UploadAttempt, UploadStatus, UploadTask
from app.db.session import get_session
from app.pipeline.publish_recovery import recover_publish_results
from app.pipeline.stale_recovery import recover_stale_upload_attempts, sync_segment_task_from_attempt
from app.publishing.journal import mark_replayed, read_pending_entries, write_remote_success
from app.publishing.uploader import classify_upload_error


def _make_final_clip(clip_id: int, candidate_id: int = 1, title: str = "t") -> FinalClip:
    """Create a minimal FinalClip for tests."""
    return FinalClip(
        id=clip_id,
        candidate_id=candidate_id,
        file_path=f"/tmp/test_{clip_id}.mp4",
        title=title,
        file_size=1024,
    )


class TestJournalWriteRead:
    """Journal 写入和读取的基础测试。"""

    def test_write_then_read(self):
        journal_dir = Path(tempfile.mkdtemp())
        with patch("app.publishing.journal._JOURNAL_DIR", journal_dir):
            assert write_remote_success("test-token-abc", 3, 1, 10, "BV_test123")

            entries = read_pending_entries()
            found = [e for e in entries if e["attempt_token"] == "test-token-abc"]
            assert len(found) == 1
            assert found[0]["remote_id"] == "BV_test123"
            assert found[0]["publish_generation"] == 3

    def test_mark_replayed_removes_entry(self):
        journal_dir = Path(tempfile.mkdtemp())
        with patch("app.publishing.journal._JOURNAL_DIR", journal_dir):
            write_remote_success("replay-token", 1, 2, 20, "BV_replay")
            assert len(read_pending_entries()) >= 1

            mark_replayed("replay-token", 1)
            entries = read_pending_entries()
            found = [e for e in entries if e["attempt_token"] == "replay-token"]
            assert len(found) == 0

    def test_read_pending_handles_corrupt_lines(self):
        journal_dir = Path(tempfile.mkdtemp())
        path = journal_dir / "publish_journal_20200101.jsonl"
        path.write_text('{"invalid json\n', encoding="utf-8")
        with patch("app.publishing.journal._JOURNAL_DIR", journal_dir):
            write_remote_success("good", 1, 1, 1, "BV")
            entries = read_pending_entries()
            assert any(e["attempt_token"] == "good" for e in entries)


class TestPublishRecovery:
    """恢复器从 Journal 回填数据到 DB。"""

    def test_recover_empty_journal(self, temp_db):
        with patch("app.pipeline.publish_recovery.read_pending_entries") as mock_read:
            mock_read.return_value = []
            result = recover_publish_results()
            assert result == 0

    def test_recover_updates_attempt_and_task(
        self, temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        # 创建 FinalClip
        with get_session() as db:
            clip = _make_final_clip(100, candidate_id=100)
            db.add(clip)
            db.commit()

        # 创建 UploadTask
        with get_session() as db:
            task = UploadTask(
                id=200, clip_id=100, status=UploadStatus.UPLOADING, uploader="manual", publish_generation=5
            )
            db.add(task)
            db.commit()

        # 创建 UploadAttempt (非 SUCCESS 状态)
        with get_session() as db:
            attempt = UploadAttempt(
                upload_task_id=200,
                publish_generation=5,
                attempt_token="recover-123",
                platform="bilibili",
                clip_id=100,
                status="in_progress",
                started_at=datetime.now(UTC),
            )
            db.add(attempt)
            db.commit()

        monkeypatch.setattr("app.publishing.journal._JOURNAL_DIR", tmp_path)
        assert write_remote_success("recover-123", 5, 200, 100, "BV_recovered")
        assert recover_publish_results() == 1
        assert not read_pending_entries()

        with get_session() as db:
            attempt = db.exec(select(UploadAttempt).where(UploadAttempt.attempt_token == "recover-123")).first()
            assert attempt is not None
            assert attempt.status == UploadStatus.SUCCESS
            assert attempt.remote_id == "BV_recovered"

            ut = db.get(UploadTask, 200)
            assert ut is not None
            assert ut.status == UploadStatus.SUCCESS

    def test_preserves_conflicting_success_receipt(
        self, temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        with get_session() as db:
            clip = _make_final_clip(101, candidate_id=101)
            db.add(clip)
            db.flush()  # ensure FinalClip exists before UploadTask
            task = UploadTask(id=201, clip_id=101, status=UploadStatus.SUCCESS, uploader="manual")
            db.add(task)
            db.flush()  # ensure UploadTask exists before UploadAttempt
            attempt = UploadAttempt(
                upload_task_id=201,
                publish_generation=2,
                attempt_token="already-ok",
                platform="bilibili",
                clip_id=101,
                status="success",
                remote_id="BV_existing",
            )
            db.add(attempt)
            db.commit()

        monkeypatch.setattr("app.publishing.journal._JOURNAL_DIR", tmp_path)
        assert write_remote_success("already-ok", 2, 201, 101, "BV_journal")
        assert recover_publish_results() == 0
        assert len(read_pending_entries()) == 1
        with get_session() as db:
            attempt = db.exec(select(UploadAttempt).where(UploadAttempt.attempt_token == "already-ok")).one()
            assert attempt.status == UploadStatus.SUCCESS and attempt.remote_id == "BV_existing"


class TestStaleUploadAttemptRecovery:
    """stale_recovery 中 UploadAttempt 超时恢复测试。"""

    def test_in_progress_too_old_becomes_reconciliation(self, temp_db):

        # 创建关联实体
        stale_start = datetime.now(UTC) - timedelta(seconds=9999)
        with get_session() as db:
            clip = _make_final_clip(200, candidate_id=200)
            db.add(clip)
            db.commit()

        with get_session() as db:
            task = UploadTask(id=300, clip_id=200, uploader="manual", status=UploadStatus.UPLOADING)
            db.add(task)
            db.flush()  # ensure UploadTask exists before UploadAttempt
            attempt = UploadAttempt(
                upload_task_id=300,
                publish_generation=1,
                attempt_token="stale-test",
                platform="bilibili",
                clip_id=200,
                status="in_progress",
                started_at=stale_start,
            )
            db.add(attempt)
            db.commit()

        recovered = recover_stale_upload_attempts()
        assert recovered == 1

        with get_session() as db:
            attempt = db.exec(select(UploadAttempt).where(UploadAttempt.attempt_token == "stale-test")).first()
            assert attempt is not None
            assert attempt.status == UploadStatus.RECONCILIATION_REQUIRED


@pytest.mark.parametrize("status", ["prepared", "in_progress"])
def test_web_upload_survives_delayed_heartbeat_only_while_owner_runs(temp_db: None, status: str) -> None:
    from app.publishing.execution import active_upload

    with get_session() as db:
        db.add(_make_final_clip(200))
        db.flush()
        db.add(
            UploadTask(
                id=300, clip_id=200, uploader="biliup", claimed_by="upload-current", status=UploadStatus.UPLOADING
            )
        )
        db.flush()
        db.add(
            UploadAttempt(
                upload_task_id=300,
                clip_id=200,
                attempt_token="original",
                created_by_worker="upload-current",
                started_at=datetime.now(UTC) - timedelta(days=1),
                status=status,
            )
        )
    with active_upload("upload-next"):
        with active_upload("upload-current"):
            assert recover_stale_upload_attempts() == sync_segment_task_from_attempt() == 0
            with get_session() as db:
                assert db.exec(select(UploadAttempt)).one().status == status
        assert recover_stale_upload_attempts() == 1


@pytest.mark.parametrize("status", ["in_progress", "reconciliation_required", "failed_permanent", "success"])
def test_active_publisher_survives_stale_heartbeat_and_receipt_sync(temp_db: None, status: str) -> None:
    from app.pipeline.lifecycle import _WORKER_ID, finish_execution, register_execution

    stale = datetime.now(UTC) - timedelta(days=1)
    with get_session() as db:
        db.add(_make_final_clip(200))
        db.flush()
        db.add(UploadTask(id=300, clip_id=200, uploader="biliup", claimed_by="upload", status=UploadStatus.UPLOADING))
        db.add(
            SegmentTask(
                id=400,
                segment_id=1,
                session_id=1,
                clip_id=200,
                stage=TaskStatus.PUBLISHING,
                claimed_by=_WORKER_ID,
                lease_token="current",
                heartbeat_at=stale,
            )
        )
        db.flush()
        db.add(
            UploadAttempt(
                upload_task_id=300,
                clip_id=200,
                attempt_token="original",
                started_at=stale,
                status=status,
                remote_id="BV12345678901" if status == "success" else None,
            )
        )
    register_execution(400, "current")
    try:
        assert recover_stale_upload_attempts() == sync_segment_task_from_attempt() == 0
        with get_session() as db:
            assert db.get_one(SegmentTask, 400).lease_token == "current"
            assert db.get_one(UploadTask, 300).claimed_by == "upload"
            assert db.exec(select(UploadAttempt)).one().status == status
            assert db.get_one(FinalClip, 200).status != "published"
    finally:
        finish_execution(400, "current")
    assert recover_stale_upload_attempts() == int(status == "in_progress")
    assert sync_segment_task_from_attempt() == 1
    assert sync_segment_task_from_attempt() == 0
    with get_session() as db:
        assert db.get_one(SegmentTask, 400).lease_token is None
        assert db.get_one(UploadTask, 300).claimed_by is None


def test_latest_success_wins_when_receipts_have_equal_timestamps(temp_db: None) -> None:
    when = datetime.now(UTC)
    with get_session() as db:
        db.add(_make_final_clip(730, candidate_id=730))
        db.flush()
        db.add(UploadTask(id=731, clip_id=730, publish_generation=2, status=UploadStatus.UPLOADING))
        db.flush()
        for generation in (1, 2):
            db.add(
                UploadAttempt(
                    upload_task_id=731,
                    clip_id=730,
                    publish_generation=generation,
                    attempt_token=f"receipt-{generation}",
                    status=UploadStatus.SUCCESS,
                    remote_id=f"video-{generation}",
                    created_at=when,
                )
            )
        db.commit()
    sync_segment_task_from_attempt()
    with get_session() as db:
        upload = db.get(UploadTask, 731)
        assert upload is not None and upload.status == UploadStatus.SUCCESS and upload.remote_id == "video-2"


def test_task_counts_group_by_stage(temp_db: None) -> None:
    from app.pipeline.task_worker import task_counts

    assert task_counts() == {}
    with get_session() as db:
        for index, stage in enumerate([TaskStatus.RENDERED, TaskStatus.PUBLISHING, TaskStatus.RENDERED], 1):
            db.add(SegmentTask(segment_id=index, session_id=0, stage=stage))
        db.commit()
    assert task_counts() == {TaskStatus.RENDERED: 2, TaskStatus.PUBLISHING: 1}


@pytest.mark.parametrize("status", ["success", "failed_permanent", "reconciliation_required", "manual"])
def test_publish_receipt_never_changes_unrelated_task(temp_db: None, status: str) -> None:
    from app.web.routers.clips import confirm_manual_upload

    stage = "failed" if status in {"success", "manual"} else "publishing"
    with get_session() as db:
        db.add(_make_final_clip(500, candidate_id=1))
        db.flush()
        db.add(
            SegmentTask(
                id=1000,
                segment_id=1,
                session_id=1,
                candidate_id=2,
                stage=stage,
                failed_stage="publishing" if stage == "failed" else None,
                clip_id=500,
            )
        )
        if status != "manual":
            db.add(UploadTask(id=400, clip_id=500, uploader="manual", status=status))
            db.flush()
            db.add(UploadAttempt(upload_task_id=400, attempt_token="sync-test", clip_id=500, status=status))
    if status == "manual":
        confirm_manual_upload(500)
    else:
        assert sync_segment_task_from_attempt() == 0
    with get_session() as db:
        task = db.get_one(SegmentTask, 1000)
        assert task.stage == stage and task.candidate_id == 2


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("event_session", [1, 2])
def test_merged_event_can_settle_another_segment_only_in_same_session(
    temp_db: None, manual: bool, event_session: int
) -> None:
    from app.db.entities import HighlightCandidate, HighlightEvent, RawSegment
    from app.web.routers.clips import confirm_manual_upload

    now = datetime.now(UTC)
    waiting = TaskStatus.AWAITING_PUBLISH_CONFIRMATION
    with get_session() as db:
        db.add(RawSegment(id=1, session_id=1, seq=1, file_path="a.ts"))
        db.add(RawSegment(id=2, session_id=event_session, seq=2, file_path="b.ts"))
        db.add(HighlightCandidate(id=1, session_id=1, dedup_hash="merged", peak_ts=now, start_ts=now, end_ts=now))
        db.flush()
        db.add(HighlightEvent(id=3, session_id=1, candidate_id=1, segment_id=2))
        db.add(_make_final_clip(500))
        db.flush()
        db.add(
            SegmentTask(
                id=1000,
                segment_id=1,
                session_id=1,
                candidate_id=1,
                event_id=3,
                clip_id=500,
                stage=waiting,
            )
        )
        if not manual:
            db.add(UploadTask(id=400, clip_id=500, status="success"))
            db.flush()
            db.add(UploadAttempt(upload_task_id=400, attempt_token="merged", clip_id=500, status="success"))
    if manual:
        confirm_manual_upload(500)
    else:
        sync_segment_task_from_attempt()
    with get_session() as db:
        assert db.get_one(SegmentTask, 1000).stage == (TaskStatus.COMPLETED if event_session == 1 else waiting)


@pytest.mark.parametrize("path", ["journal", "timeout", "commit", "wrong_result"])
def test_mismatched_clip_is_quarantined_before_publish_mutation(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    from app.pipeline.workers.publish import commit_publish_result

    monkeypatch.setattr("app.publishing.journal._JOURNAL_DIR", tmp_path)
    with get_session() as db:
        db.add_all([_make_final_clip(100, 1), _make_final_clip(101, 2)])
        db.flush()
        db.add(
            UploadTask(
                id=200,
                clip_id=100 if path == "wrong_result" else 101,
                status=UploadStatus.UPLOADING,
                claimed_by="original",
                publish_generation=5,
            )
        )
        db.flush()
        db.add(
            UploadAttempt(
                id=300,
                upload_task_id=200,
                publish_generation=5,
                attempt_token="mixed",
                clip_id=100,
                status="in_progress",
                started_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
    if path == "journal":
        assert write_remote_success("mixed", 5, 200, 100, "BV_test")
        assert recover_publish_results() == 0
        assert len(list(read_pending_entries())) == 1
    elif path == "timeout":
        assert recover_stale_upload_attempts() == 0
    else:
        commit_publish_result(
            "mixed",
            5,
            {
                "clip_id": 101 if path == "wrong_result" else 100,
                "upload_task_id": 200,
                "remote_id": "BV_test",
                "outcome": "success",
            },
        )
    with get_session() as db:
        task = db.get_one(UploadTask, 200)
        assert task.status == UploadStatus.UPLOADING and task.claimed_by == "original"
        assert db.get_one(UploadAttempt, 300).status == "in_progress"
        assert all(clip.status != "published" for clip in db.exec(select(FinalClip)))


class TestSyncSegmentTaskFromAttempt:
    """根据 UploadAttempt 状态同步 SegmentTask。"""

    def test_success_attempt_syncs_task(self, temp_db):

        with get_session() as db:
            clip = _make_final_clip(500, candidate_id=500)
            db.add(clip)
            db.flush()  # ensure FinalClip exists
            task = SegmentTask(
                id=1000,
                segment_id=1,
                session_id=0,
                stage=TaskStatus.PUBLISHING,
                clip_id=500,
                worker_id="w1",
                claimed_by="w1",
                claimed_at=datetime.now(UTC),
            )
            db.add(task)
            ut = UploadTask(id=400, clip_id=500, uploader="manual", status=UploadStatus.SUCCESS)
            db.add(ut)
            db.flush()  # ensure UploadTask exists before UploadAttempt
            attempt = UploadAttempt(
                upload_task_id=400,
                publish_generation=1,
                attempt_token="sync-test",
                platform="bilibili",
                clip_id=500,
                status="success",
                remote_id="BV_synced",
            )
            db.add(attempt)
            db.commit()

        synced = sync_segment_task_from_attempt()
        assert synced == 1

        with get_session() as db:
            task = db.get(SegmentTask, 1000)
            assert task is not None
            assert task.stage == TaskStatus.COMPLETED


class TestClassifyUploadError:
    """classify_upload_error 异常分类测试。"""

    def test_dns_retryable(self):
        result = classify_upload_error(OSError("DNS lookup failed"))
        assert result.outcome == "failed_retryable"
        assert not result.request_may_have_been_sent

    def test_connection_refused_retryable(self):
        result = classify_upload_error(OSError("Connection refused errno 111"))
        assert result.outcome == "failed_retryable"
        assert not result.request_may_have_been_sent

    def test_timeout_unknown(self):
        result = classify_upload_error(TimeoutError("timed out after 30s"))
        assert result.outcome == "remote_result_unknown"
        assert result.request_may_have_been_sent

    def test_broken_pipe_unknown(self):
        result = classify_upload_error(OSError("broken pipe on write"))
        assert result.outcome == "remote_result_unknown"
        assert result.request_may_have_been_sent

    def test_permission_permanent(self):
        result = classify_upload_error(PermissionError("unauthorized access"))
        assert result.outcome == "failed_permanent"

    def test_unclassified_conservative(self):
        result = classify_upload_error(ValueError("unknown error"))
        assert result.outcome == "remote_result_unknown"
        assert result.request_may_have_been_sent
