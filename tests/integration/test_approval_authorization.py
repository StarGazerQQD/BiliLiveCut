from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta
from os import stat_result
from pathlib import Path

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.engine import Connection, ExecutionContext
from sqlmodel import select

from app.core import settings_store
from app.core.runtime_settings import settings_scope
from app.db import session as database
from app.db.entities import (
    AppSetting,
    CandidateStatus,
    Danmaku,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    LiveRoom,
    ReviewStatus,
    SegmentTask,
    TaskStatus,
    Transcript,
    UploadAttempt,
    UploadTask,
)
from app.db.session import get_session
from app.pipeline.approval import approve_event_and_task, render_approval_error
from app.pipeline.claiming import pop_and_claim
from app.pipeline.lease import TaskLease
from app.pipeline.scheduler import advance_approved, advance_rendered
from app.pipeline.workers.publish import (
    commit_publish_and_advance,
    commit_publish_result,
    execute_remote_upload,
    prepare_publish_attempt,
    prepare_upload_attempt,
    run_publish,
)
from app.pipeline.workers.render import commit_render
from app.publishing import uploader
from tests.approval_fixtures import seed_automatic_task
from tests.unit.pipeline.test_render_commit import seed_render
from tests.unit.pipeline.test_upload_receipts import prepare


@pytest.mark.parametrize("current", [True, False])
def test_missing_publish_clip_only_fails_for_current_owner(temp_db: None, current: bool) -> None:
    with get_session() as db:
        task = SegmentTask(
            id=1,
            segment_id=1,
            session_id=1,
            stage=TaskStatus.PUBLISHING,
            claimed_by="publisher",
            lease_token="current",
            attempts=2,
        )
        db.add(task)
        db.flush()
        db.refresh(task)
        before = task.model_dump()
    run_publish(TaskLease(1, "publisher", "current" if current else "expired", TaskStatus.PUBLISHING))
    with get_session() as db:
        task = db.get(SegmentTask, 1)
        assert task is not None
        if current:
            assert task.stage == TaskStatus.FAILED and task.error_is_permanent
            assert task.last_error and "clip_id" in task.last_error
        else:
            assert task.model_dump() == before
        assert not db.exec(select(UploadAttempt)).all()


@pytest.mark.parametrize("invalid_title", [False, True])
def test_publish_quota_defers_only_valid_clip_and_resumes_once(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, invalid_title: bool
) -> None:
    from app.pipeline import claiming

    stage = TaskStatus.QUEUED_FOR_PUBLISH
    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=stage)
    settings_store.set_bool("biliup_enabled", True)
    settings_store.set_bool("auto_upload", True)
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    monkeypatch.setattr(uploader.settings, "upload_max_per_hour", 2)
    now = datetime.now(UTC)
    monkeypatch.setattr(uploader, "utcnow", lambda: now)
    monkeypatch.setattr(claiming, "now_utc", lambda: now)
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        assert task is not None
        clip = FinalClip(
            candidate_id=task.candidate_id,
            file_path=str(pcm_wav),
            title="" if invalid_title else "标题",
            description="说明",
        )
        db.add(clip)
        db.flush()
        task.clip_id = clip.id
        task.attempts = 2
        for minutes in (50, 30, 10):
            sent = FinalClip(candidate_id=task.candidate_id, file_path=f"sent-{minutes}.mp4")
            db.add(sent)
            db.flush()
            db.add(
                UploadTask(
                    clip_id=sent.id, uploader="biliup", status="success", updated_at=now - timedelta(minutes=minutes)
                )
            )

    calls: list[list[str]] = []

    def send(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(uploader, "run_cancellable", send)
    first = pop_and_claim(stage)
    assert first is not None
    run_publish(TaskLease(task_id, first.claimed_by, first.lease_token, first.stage))
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        assert task is not None and not calls and not db.exec(select(UploadAttempt)).all()
        if invalid_title:
            assert task.stage == TaskStatus.FAILED and "标题为空" in task.last_error
            return
        assert task.stage == stage and task.attempts == 2 and task.lease_token is None
        assert task.next_retry_at is not None and "频率" in task.last_error
        assert task.next_retry_at.replace(tzinfo=UTC) == now + timedelta(minutes=30, microseconds=1)
    now += timedelta(minutes=30)
    assert pop_and_claim(stage) is None
    now += timedelta(microseconds=1)
    second = pop_and_claim(stage)
    assert second is not None and second.attempts == 3
    run_publish(TaskLease(task_id, second.claimed_by, second.lease_token, second.stage))
    with get_session() as db:
        assert db.get(SegmentTask, task_id).stage == TaskStatus.COMPLETED
        assert db.exec(select(UploadAttempt)).one().status == "success"
        assert len(calls) == 1


def test_receipt_arriving_during_media_preflight_precedes_revoked_send_authorization(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.APPROVED)
    settings_store.set_bool("biliup_enabled", True)
    settings_store.set_bool("auto_upload", True)
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    _, token, generation = prepare(tmp_path, pipeline_task=task_id)
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        lease = TaskLease(task.id, task.claimed_by, task.lease_token, task.stage)
    calls: list[list[str]] = []

    def send(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(uploader, "run_cancellable", send)
    result = execute_remote_upload(token, task_lease=lease)
    assert result["outcome"] == "success"
    injected_paths: list[Path] = []
    original_stat = Path.stat

    def media_boundary(path: Path, *, follow_symlinks: bool = True) -> stat_result:
        if path == pcm_wav and not injected_paths:
            # 在真实媒体探测期间提交回执并撤权，交错顺序不依赖线程调度或数据库耗时。
            injected_paths.append(path)
            commit_publish_result(token, generation, result)
            settings_store.set_bool("auto_upload", False)
        return original_stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", media_boundary)
    prepared = prepare_publish_attempt(lease)
    assert injected_paths == [pcm_wav]
    assert settings_store.get_bool("auto_upload") is False
    assert prepared.get("already_success"), prepared
    assert prepared["attempt_token"] == token and len(calls) == 1
    assert prepared["publish_generation"] == generation
    with get_session() as db:
        attempt = db.exec(select(UploadAttempt)).one()
        assert (attempt.status, attempt.remote_id) == ("success", "BV12345678901")


@pytest.mark.parametrize("entry", ["pipeline", "upload"])
@pytest.mark.parametrize(
    "change", ["auto_upload", "biliup_enabled", "room", "threshold", "source", "media", "rejected"]
)
def test_remote_success_recovers_without_new_authorization_or_send(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, change: str
) -> None:
    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.APPROVED)
    settings_store.set_bool("biliup_enabled", True)
    settings_store.set_bool("auto_upload", True)
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    upload_id, token, generation = prepare(tmp_path, pipeline_task=task_id)
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        lease = TaskLease(task.id, task.claimed_by, task.lease_token, task.stage)
    calls: list[list[str]] = []

    def send(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(uploader, "run_cancellable", send)
    result = execute_remote_upload(token, task_lease=lease)
    assert result["outcome"] == "success" and len(calls) == 1
    commit_publish_result(token, generation, result)
    with get_session() as db:
        receipt = db.exec(select(UploadAttempt)).one().model_dump()
        if change in {"auto_upload", "biliup_enabled"}:
            setting = db.get(AppSetting, change)
            setting.value = "false"
            db.add(setting)
        elif change == "source":
            transcript = db.exec(select(Transcript)).one()
            transcript.final_text, transcript.words_json = "changed", "[]"
            db.add(transcript)
        elif change == "media":
            pcm_wav.unlink()
            (tmp_path / "upload.mp4").unlink()
        elif change == "rejected":
            candidate = db.get(HighlightCandidate, task.candidate_id)
            event = db.get(HighlightEvent, task.event_id)
            candidate.status, event.review_status = CandidateStatus.REJECTED, "rejected"
            db.add_all((candidate, event))
        else:
            room = db.exec(select(LiveRoom)).one()
            if change == "room":
                room.auto_upload = False
            else:
                room.auto_publish_threshold = 1.1
            db.add(room)
    if entry == "upload":
        recovered = prepare_upload_attempt(upload_id, lease.worker_id, task_lease=lease)
        assert recovered["already_success"] and recovered["attempt_token"] == token
    run_publish(lease)
    assert len(calls) == 1
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        assert task.stage == TaskStatus.COMPLETED and task.lease_token is None
        assert db.exec(select(UploadAttempt)).one().model_dump() == receipt
        assert db.get(UploadTask, upload_id).publish_generation == generation
        assert len(db.exec(select(UploadTask)).all()) == 1


@pytest.mark.parametrize("change", ["lease", "candidate"])
@pytest.mark.parametrize("when", ["before_prepare", "before_commit"])
def test_success_receipt_does_not_complete_unrelated_task(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, when: str
) -> None:
    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.APPROVED)
    settings_store.set_bool("biliup_enabled", True)
    settings_store.set_bool("auto_upload", True)
    upload_id, token, generation = prepare(tmp_path, pipeline_task=task_id)
    with get_session() as db:
        attempt = db.exec(select(UploadAttempt)).one()
        attempt.status, attempt.remote_id = "success", "BV12345678901"
        db.add(attempt)
        task = db.get(SegmentTask, task_id)
        lease = TaskLease(task.id, task.claimed_by, task.lease_token, task.stage)
    if when == "before_commit":
        assert prepare_publish_attempt(lease)["already_success"]
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        if change == "lease":
            task.lease_token = "new-owner"
        else:
            task.candidate_id = 99999
        db.add(task)
    if when == "before_prepare":
        assert "error" in prepare_publish_attempt(lease)
        assert "error" in prepare_upload_attempt(upload_id, lease.worker_id, task_lease=lease)
    else:
        commit_publish_and_advance(lease, token, generation, {"outcome": "success"})
    with get_session() as db:
        assert db.get(SegmentTask, task_id).stage == TaskStatus.PUBLISHING
        assert db.exec(select(UploadAttempt)).one().attempt_token == token
        assert db.get(UploadTask, upload_id).publish_generation == generation


def test_publish_receipt_commit_does_not_overwrite_concurrent_cancellation(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.APPROVED)
    settings_store.set_bool("biliup_enabled", True)
    settings_store.set_bool("auto_upload", True)
    _, token, generation = prepare(tmp_path, pipeline_task=task_id)
    with get_session() as db:
        attempt = db.exec(select(UploadAttempt)).one()
        attempt.status, attempt.remote_id = "success", "BV12345678901"
        db.add(attempt)
        task = db.get(SegmentTask, task_id)
        lease = TaskLease(task.id, task.claimed_by, task.lease_token, task.stage)
    cancellations: list[bool] = []

    def cancel_from_other_connection(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        if cancellations or not statement.startswith("SELECT segment_tasks."):
            return
        with closing(sqlite3.connect(database.engine.url.database, timeout=0)) as other:
            try:
                other.execute(
                    "UPDATE segment_tasks SET stage='cancelled', claimed_by=NULL, lease_token=NULL WHERE id=?",
                    (task_id,),
                )
                other.commit()
            except sqlite3.OperationalError as exc:
                assert "locked" in str(exc)
                cancellations.append(False)
            else:
                cancellations.append(True)

    sqlalchemy_event.listen(database.engine, "after_cursor_execute", cancel_from_other_connection)
    try:
        commit_publish_and_advance(lease, token, generation, {"outcome": "success"})
    finally:
        sqlalchemy_event.remove(database.engine, "after_cursor_execute", cancel_from_other_connection)
    assert len(cancellations) == 1
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        assert task.stage == (TaskStatus.CANCELLED if cancellations[0] else TaskStatus.COMPLETED)
        assert task.lease_token is None
        assert db.exec(select(UploadAttempt)).one().remote_id == "BV12345678901"


@pytest.mark.parametrize("entry", ["approve", "render", "publish"])
@pytest.mark.parametrize("change", ["missing", "provenance", "revision", "text", "bounds", "policy", "media"])
def test_automatic_entries_revalidate_current_evidence_even_after_approval(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, entry: str, change: str
) -> None:
    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.APPROVED)
    settings_store.set_bool("biliup_enabled", True)
    settings_store.set_bool("auto_upload", True)
    with settings_scope():
        with get_session() as db:
            task = db.get(SegmentTask, task_id)
            event = db.get(HighlightEvent, task.event_id)
            candidate = db.get(HighlightCandidate, task.candidate_id)
            event_id = event.id
            if change in {"missing", "provenance", "revision"}:
                features = json.loads(event.features_json)
                if change == "missing":
                    features.pop("editorial_review")
                elif change == "provenance":
                    features["editorial_review"].pop("provenance")
                else:
                    features["editorial_review"]["revision"] = "changed"
                event.features_json = json.dumps(features)
                db.add(event)
            elif change == "text":
                text = db.exec(select(Transcript)).one()
                text.final_text = "来源转写已重新生成"
                text.words_json = "[]"
                db.add(text)
            elif change == "bounds":
                candidate.start_ts = candidate.end_ts - timedelta(seconds=0.01)
                db.add(candidate)
            elif change == "policy":
                row = db.get(AppSetting, "llm_providers")
                providers = json.loads(row.value)
                providers[0]["model"] = "changed-after-task-start"
                row.value = json.dumps(providers)
                db.add(row)
            else:
                pcm_wav.unlink()
            if entry == "publish":
                task.stage = TaskStatus.RENDERED
                db.add(task)
        if entry == "approve":
            assert not approve_event_and_task(task_id=task_id, event_id=event_id)
        elif entry == "render":
            advance_approved()
        else:
            advance_rendered()
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        assert (
            task.stage
            == {
                "approve": TaskStatus.APPROVED,
                "render": TaskStatus.AWAITING_REVIEW,
                "publish": TaskStatus.AWAITING_PUBLISH_CONFIRMATION,
            }[entry]
        )
        if entry == "render":
            from app.analysis.reanalysis import session_pipeline_pending

            event = db.get_one(HighlightEvent, event_id)
            assert task.last_error and task.last_error == event.review_reason
            assert event.review_status == ReviewStatus.PENDING
            assert db.get_one(HighlightCandidate, task.candidate_id).status == CandidateStatus.PENDING
            assert not session_pipeline_pending(task.session_id)


@pytest.mark.parametrize(("auto_render", "waiting"), [(True, False), (False, False), (False, True)])
@pytest.mark.parametrize("manual_history", [True, False])
def test_expired_automatic_approval_releases_only_its_own_snapshot(
    temp_db: None,
    pcm_wav: Path,
    monkeypatch: pytest.MonkeyPatch,
    auto_render: bool,
    waiting: bool,
    manual_history: bool,
) -> None:
    from app.analysis.reanalysis_policy import event_protection_reason, segment_protection_reason
    from app.clipping.approved_sources import ApprovalHistory, approval_key
    from app.web.services.review_workflow import push_history

    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.APPROVED)
    with get_session() as db:
        room = db.exec(select(LiveRoom)).one()
        room.auto_render = auto_render
        db.add(room)
    if waiting:
        advance_approved()
        advance_approved()
    with get_session() as db:
        task = db.get_one(SegmentTask, task_id)
        assert task.stage == (TaskStatus.APPROVED_WAITING_RENDER if waiting else TaskStatus.APPROVED)
        event = db.get_one(HighlightEvent, task.event_id)
        candidate = db.get_one(HighlightCandidate, task.candidate_id)
        key = approval_key(event.candidate_id, candidate.dedup_hash)
        original = ApprovalHistory.model_validate_json(db.get_one(AppSetting, key).value)
        assert original.current == 0
        if manual_history:
            push_history(db, event, candidate, action="adjust_boundary", actor="人工审核")
            db.add(event)
        transcript = db.exec(select(Transcript)).one()
        transcript.final_text = "来源已变更"
        transcript.words_json = "[]"
        db.add(transcript)
    advance_approved()
    advance_approved()
    with get_session() as db:
        task = db.get_one(SegmentTask, task_id)
        event = db.get_one(HighlightEvent, task.event_id)
        assert (task.stage, event.review_status) == (TaskStatus.AWAITING_REVIEW, ReviewStatus.PENDING)
        assert db.get_one(HighlightCandidate, task.candidate_id).status == CandidateStatus.PENDING
        saved = ApprovalHistory.model_validate_json(db.get_one(AppSetting, key).value)
        assert saved.snapshots[0].revisions == original.snapshots[0].revisions
        if manual_history:
            assert saved == original
            assert event_protection_reason(db, event) == "human_workflow"
        else:
            assert saved.current is None
            assert event_protection_reason(db, event) is None
            assert segment_protection_reason(db, task.segment_id) is None
        candidate_id = event.candidate_id
    if waiting:
        from app.web.services.candidates import approve_candidate_sync

        with pytest.raises(RuntimeError, match="人工复核"):
            approve_candidate_sync(candidate_id, reviewed_by="delayed")
        with get_session() as db:
            assert db.get_one(SegmentTask, task_id).stage == TaskStatus.AWAITING_REVIEW
            assert ApprovalHistory.model_validate_json(db.get_one(AppSetting, key).value) == saved


@pytest.mark.parametrize("legacy", [False, True])
def test_delayed_render_job_does_not_keep_expired_approval_locked(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    from threading import Event

    from app.analysis.reanalysis_policy import event_protection_reason
    from app.clipping.approved_sources import approval_key
    from app.db import job_store
    from app.jobs.context import JobContext
    from app.web.services.job_handlers import _render_candidate
    from tests.integration.test_job_transactions import _job

    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.APPROVED_WAITING_RENDER)
    with get_session() as db:
        task = db.get_one(SegmentTask, task_id)
        event_id, candidate_id = task.event_id, task.candidate_id
        assert event_id and candidate_id
        if legacy:
            candidate = db.get_one(HighlightCandidate, candidate_id)
            db.delete(db.get_one(AppSetting, approval_key(candidate_id, candidate.dedup_hash)))
    job = _job(job_type="candidate_render")
    job["payload"] = {"candidate_id": candidate_id, "reviewed_by": job["owner"]}
    ctx = JobContext(job_store.register(job)["id"], Event())
    pcm_wav.unlink()
    advance_approved()
    with get_session() as db:
        assert event_protection_reason(db, db.get_one(HighlightEvent, event_id)) == "active_media_job"
    claimed = job_store.claim(ctx.token)
    with pytest.raises(RuntimeError, match="人工复核") as exc:
        _render_candidate(ctx, claimed["payload"])
    job_store.fail(ctx.token, str(exc.value))
    with get_session() as db:
        assert db.get_one(SegmentTask, task_id).stage == TaskStatus.AWAITING_REVIEW
        assert event_protection_reason(db, db.get_one(HighlightEvent, event_id)) is None


def test_manual_render_keeps_valid_automatic_approval(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from app.web.services.candidates import approve_candidate_sync
    from tests.integration.test_flash import _source

    task_id = seed_automatic_task(_source(tmp_path), monkeypatch, stage=TaskStatus.APPROVED_WAITING_RENDER)

    async def copy_request(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "fixture.invalid" and request.url.path == "/v1/chat/completions"
        message = {"role": "assistant", "content": json.dumps({"title": "测试视频", "worth_publishing": False})}
        return httpx.Response(
            200,
            json={
                "id": "copy",
                "model": "fixture-model",
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 30},
            },
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", copy_request)
    with get_session() as db:
        task = db.get_one(SegmentTask, task_id)
        event_id, candidate_id = task.event_id, task.candidate_id
        assert event_id and candidate_id
    clip_id = approve_candidate_sync(candidate_id, reviewed_by="operator")
    with get_session() as db:
        assert clip_id and db.get_one(FinalClip, clip_id).candidate_id == candidate_id
        assert db.get_one(HighlightEvent, event_id).review_by == "auto"


def test_queued_automatic_render_cannot_be_claimed_as_human(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.web.services.candidates import approve_candidate_sync

    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.QUEUED_FOR_RENDER)
    with get_session() as db:
        task = db.get_one(SegmentTask, task_id)
        event_id, candidate_id = task.event_id, task.candidate_id
        assert event_id and candidate_id
    with pytest.raises(RuntimeError, match="重复人工出片"):
        approve_candidate_sync(candidate_id, reviewed_by="operator")
    with get_session() as db:
        assert db.get_one(SegmentTask, task_id).stage == TaskStatus.QUEUED_FOR_RENDER
        assert db.get_one(HighlightEvent, event_id).review_by == "auto"


def test_approval_queue_rechecks_more_than_sqlite_variable_limit(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.db.entities import RawSegment, RecordingSession
    from app.pipeline.scheduler import advance_candidate

    waiting = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.APPROVED_WAITING_RENDER)
    transitions = {
        TaskStatus.APPROVED: TaskStatus.APPROVED_WAITING_RENDER,
        TaskStatus.CANDIDATE_CREATED: TaskStatus.AWAITING_REVIEW,
        TaskStatus.RENDERED: TaskStatus.AWAITING_PUBLISH_CONFIRMATION,
    }
    with get_session() as db:
        room = LiveRoom(input_url="manual", room_id=9087, auto_approve=False, auto_render=False, auto_upload=False)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id)
        db.add(session)
        db.flush()
        sid = session.id
        for i, stage in enumerate(transitions, 1):
            for j in range(260):
                part = i * 10000 + j
                db.add(RawSegment(id=part, session_id=sid, seq=part, file_path=f"{part}.ts"))
                db.add(SegmentTask(segment_id=part, session_id=sid, stage=stage))

    limits: dict[sqlite3.Connection, int] = {}

    def restrict(conn: sqlite3.Connection, *_args: object) -> None:
        limits[conn] = conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 250)

    def release(conn: sqlite3.Connection, *_args: object) -> None:
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limits.pop(conn))

    sqlalchemy_event.listen(database.engine, "checkout", restrict)
    sqlalchemy_event.listen(database.engine, "checkin", release)
    try:
        advance_approved()
        advance_candidate()
        advance_rendered()
    finally:
        sqlalchemy_event.remove(database.engine, "checkout", restrict)
        sqlalchemy_event.remove(database.engine, "checkin", release)
    with get_session() as db:
        assert db.get_one(SegmentTask, waiting).stage == TaskStatus.APPROVED_WAITING_RENDER
        tasks = db.exec(select(SegmentTask).where(SegmentTask.session_id == sid).order_by(SegmentTask.segment_id)).all()
        assert [t.stage for t in tasks] == [stage for stage in transitions.values() for _ in range(260)]


@pytest.mark.parametrize("change", ["disabled", "threshold"])
def test_room_withdrawal_returns_automatic_render_to_review(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.APPROVED_WAITING_RENDER)
    with get_session() as db:
        room = db.exec(select(LiveRoom)).one()
        assert room.auto_approve
        if change == "disabled":
            room.auto_approve = False
        else:
            room.auto_approve_threshold = 1.0
    advance_approved()
    with get_session() as db:
        task = db.get_one(SegmentTask, task_id)
        assert task.stage == TaskStatus.AWAITING_REVIEW
        assert db.get_one(HighlightEvent, task.event_id).review_status == ReviewStatus.PENDING
        assert db.get_one(HighlightCandidate, task.candidate_id).status == CandidateStatus.PENDING


@pytest.mark.parametrize("detached", [True, False])
def test_failed_or_secondary_auto_approval_needs_current_source(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, detached: bool
) -> None:
    from app.analysis.source_history import append_revision
    from app.clipping.approved_sources import ApprovalHistory, approval_key
    from app.web.services.candidates import approve_candidate_sync

    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.FAILED)
    with get_session() as db:
        task = db.get_one(SegmentTask, task_id)
        event_id, cid = task.event_id, task.candidate_id
        assert event_id and cid
        key = approval_key(cid, db.get_one(HighlightCandidate, cid).dedup_hash)
        before = ApprovalHistory.model_validate_json(db.get_one(AppSetting, key).value)
        if detached:
            db.delete(task)
        transcript = db.exec(select(Transcript)).one()
        transcript.final_text, transcript.words_json = "人工修订字幕", "[]"
        assert append_revision(db, transcript, "manual", actor="reviewer")
    with pytest.raises(RuntimeError, match="人工复核"):
        approve_candidate_sync(cid, reviewed_by="operator")
    with get_session() as db:
        assert db.get_one(HighlightEvent, event_id).review_by == "auto"
        assert ApprovalHistory.model_validate_json(db.get_one(AppSetting, key).value) == before
    assert approve_event_and_task(
        task_id=None if detached else task_id, event_id=event_id, source="human", approved_by="reviewer"
    )
    with get_session() as db:
        assert ApprovalHistory.model_validate_json(db.get_one(AppSetting, key).value) != before


def test_manual_render_cannot_relabel_stale_auto_approval_but_human_review_freezes_current_revision(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.source_history import append_revision
    from app.clipping.approved_sources import ApprovalHistory, approval_key
    from app.web.services.candidates import approve_candidate_sync

    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.APPROVED_WAITING_RENDER)
    with get_session() as db:
        task = db.get_one(SegmentTask, task_id)
        event_id, candidate_id = task.event_id, task.candidate_id
        assert event_id and candidate_id
        key = approval_key(candidate_id, db.get_one(HighlightCandidate, candidate_id).dedup_hash)
        original = ApprovalHistory.model_validate_json(db.get_one(AppSetting, key).value)
        transcript = db.exec(select(Transcript)).one()
        transcript.final_text = "重新校正的测试字幕"
        transcript.words_json = "[]"
        revision = append_revision(db, transcript, "manual", actor="reviewer")
        assert revision
    with pytest.raises(RuntimeError, match="人工复核"):
        approve_candidate_sync(candidate_id, reviewed_by="operator")
    with get_session() as db:
        assert db.get_one(HighlightEvent, event_id).review_by == "auto"
        assert db.get_one(SegmentTask, task_id).stage == TaskStatus.APPROVED_WAITING_RENDER
        assert ApprovalHistory.model_validate_json(db.get_one(AppSetting, key).value) == original
    assert approve_event_and_task(task_id=task_id, event_id=event_id, source="human", approved_by="reviewer")
    advance_approved()
    with get_session() as db:
        assert db.get_one(HighlightEvent, event_id).review_by == "reviewer"
        assert db.get_one(SegmentTask, task_id).stage == TaskStatus.APPROVED_WAITING_RENDER
        history = ApprovalHistory.model_validate_json(db.get_one(AppSetting, key).value)
        assert history.snapshots[:-1] == original.snapshots
        assert history.current == len(history.snapshots) - 1
        assert revision.id in history.snapshots[-1].revisions


@pytest.mark.parametrize("field", ["candidate_id", "event_id", "session_id", "segment_id"])
def test_approval_rejects_mismatched_task_without_partial_updates(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    task_id = seed_automatic_task(pcm_wav, monkeypatch)
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        event = db.get(HighlightEvent, task.event_id)
        candidate = db.get(HighlightCandidate, task.candidate_id)
        event_id, candidate_id = event.id, candidate.id
        setattr(task, field, 99999)
        db.add(task)
        before = (task.stage, task.event_id, task.candidate_id, event.review_status, event.review_by, candidate.status)
    assert not approve_event_and_task(task_id=task_id, event_id=event_id, source="human", approved_by="reviewer")
    with get_session() as db:
        task, event, candidate = (
            db.get(SegmentTask, task_id),
            db.get(HighlightEvent, event_id),
            db.get(HighlightCandidate, candidate_id),
        )
        assert (
            task.stage,
            task.event_id,
            task.candidate_id,
            event.review_status,
            event.review_by,
            candidate.status,
        ) == before


def test_human_reapproval_preserves_machine_record_and_active_lease(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.RENDERING)
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        task.lease_token, task.claimed_by = "lease", "worker"
        db.add(task)
        event = db.get(HighlightEvent, task.event_id)
        event_id, machine = event.id, event.features_json
    assert approve_event_and_task(task_id=task_id, event_id=event_id, source="human", approved_by="reviewer")
    with get_session() as db:
        task, event = db.get(SegmentTask, task_id), db.get(HighlightEvent, event_id)
        assert (task.stage, task.lease_token, task.claimed_by) == (TaskStatus.RENDERING, "lease", "worker")
        assert event.review_by == "reviewer" and event.features_json == machine


def test_reapproval_after_real_render_preserves_clip_and_completed_state(temp_db: None, tmp_path: Path) -> None:
    lease, result = seed_render(tmp_path)
    commit_render(lease, result, 1)
    with get_session() as db:
        task = db.get(SegmentTask, lease.task_id)
        candidate = db.get(HighlightCandidate, task.candidate_id)
        assert candidate.status == CandidateStatus.CLIPPED
        original = (task.stage, task.clip_id, task.completed_at, task.stage_key)
        event_id = task.event_id
        clips = [row.id for row in db.exec(select(FinalClip)).all()]
    for _ in range(2):
        assert approve_event_and_task(task_id=lease.task_id, event_id=event_id, source="human", approved_by="reviewer")
    with get_session() as db:
        task = db.get(SegmentTask, lease.task_id)
        assert (task.stage, task.clip_id, task.completed_at, task.stage_key) == original
        assert db.get(HighlightCandidate, task.candidate_id).status == CandidateStatus.CLIPPED
        assert [row.id for row in db.exec(select(FinalClip)).all()] == clips


@pytest.mark.parametrize("actor", ["auto", ""])
def test_human_fallback_approval_cannot_be_mistaken_for_machine_approval(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, actor: str
) -> None:
    task_id = seed_automatic_task(pcm_wav, monkeypatch)
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        event = db.get(HighlightEvent, task.event_id)
        event_id = event.id
        features = json.loads(event.features_json)
        features["editorial_review"]["execution"]["result"]["verdict"] = "needs_review"
        event.features_json = json.dumps(features)
        original = event.features_json
        db.add(event)
    assert not approve_event_and_task(task_id=task_id, event_id=event_id)
    assert approve_event_and_task(task_id=task_id, event_id=event_id, source="human", approved_by=actor)
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        event = db.get(HighlightEvent, event_id)
        assert render_approval_error(db, task) is None
        assert event.review_by == ("human:auto" if actor == "auto" else "manual")
        assert event.features_json == original


@pytest.mark.parametrize("change", ["auto_upload", "biliup_enabled", "room", "threshold", "source"])
def test_queued_upload_rechecks_authorization_inside_old_task_snapshot(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    task_id = seed_automatic_task(pcm_wav, monkeypatch, stage=TaskStatus.PUBLISHING)
    settings_store.set_bool("biliup_enabled", True)
    settings_store.set_bool("auto_upload", True)
    upload_id, token, _ = prepare(tmp_path, pipeline_task=task_id)
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        lease = TaskLease(task.id, task.claimed_by, task.lease_token, task.stage)

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("撤销授权后不能发送外部上传请求")

    monkeypatch.setattr(uploader, "run_cancellable", forbidden)
    with settings_scope():
        with get_session() as db:
            if change in {"auto_upload", "biliup_enabled"}:
                row = db.get(AppSetting, change)
                row.value = "false"
                db.add(row)
            elif change == "source":
                text = db.exec(select(Transcript)).one()
                text.final_text, text.words_json = "changed", "[]"
                db.add(text)
            else:
                room = db.exec(select(LiveRoom)).one()
                if change == "room":
                    room.auto_upload = False
                else:
                    room.auto_publish_threshold = 1.1
                db.add(room)
        result = execute_remote_upload(token, task_lease=lease)
    assert result["outcome"] == "failed_permanent" and result["request_may_have_been_sent"] is False
    with get_session() as db:
        assert db.get(UploadTask, upload_id).attempts == 0


def test_manual_upload_requires_current_biliup_but_not_automatic_switch(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_store.set_bool("biliup_enabled", True)
    settings_store.set_bool("auto_upload", False)
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    _, token, _ = prepare(tmp_path)
    calls: list[list[str]] = []

    def send(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(uploader, "run_cancellable", send)
    assert execute_remote_upload(token)["outcome"] == "success"
    assert len(calls) == 1


@pytest.mark.parametrize("change", ["none", "text", "danmaku"])
def test_segment_approval_rebuilds_complete_source_and_detects_edits(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from app.pipeline.workers.analyze import score_segment_direct
    from tests.unit.test_editorial_review import START, _seed, _service

    _, segment_id = _seed(pcm_wav)
    with get_session() as db:
        room = db.exec(select(LiveRoom)).one()
        room.auto_approve = False
        db.add(room)
        db.add(Danmaku(session_id=1, room_id=9541, ts=START + timedelta(seconds=4), content="规则讲明白了"))
    calls = _service(monkeypatch, "recommend")
    candidate = score_segment_direct(segment_id)
    assert candidate is not None
    with get_session() as db:
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).one()
        event_id, machine = event.id, event.features_json
        features = json.loads(machine)
        assert features["editorial_review"]["input"]["target"]["kind"] == "segment"
        assert features["timeline"]["representative_danmaku"]
    requests = len(calls)
    assert approve_event_and_task(task_id=None, event_id=event_id)
    with get_session() as db:
        if change == "text":
            transcript = db.exec(select(Transcript)).one()
            transcript.final_text = "主播开始解释另一场比赛。"
            transcript.words_json = json.dumps([{"w": transcript.final_text, "start": 2.0, "end": 6.0}])
            db.add(transcript)
        elif change == "danmaku":
            comment = db.exec(select(Danmaku)).one()
            comment.content = "弹幕内容已变化"
            db.add(comment)
    assert approve_event_and_task(task_id=None, event_id=event_id) is (change == "none")
    assert len(calls) == requests
    with get_session() as db:
        assert db.get(HighlightEvent, event_id).features_json == machine
        assert len(db.exec(select(HighlightCandidate)).all()) == 1
        assert len(db.exec(select(HighlightEvent)).all()) == 1


def test_invalid_initial_time_origin_does_not_abort_other_review_preflights(
    temp_db: None, pcm_wav: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.editorial_review_sources import automatic_review_is_current, media_validation_scope
    from app.analysis.media_validation_windows import task_media_windows
    from app.pipeline.workers.analyze import score_segment_direct
    from tests.unit.test_editorial_review import _seed, _service

    _, segment_id = _seed(pcm_wav)
    _service(monkeypatch, "recommend")
    candidate = score_segment_direct(segment_id)
    assert candidate is not None
    with get_session() as db:
        good = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).one()
        copied = HighlightCandidate(**candidate.model_dump(exclude={"id"}))
        copied.dedup_hash = "broken-origin"
        db.add(copied)
        db.flush()
        bad = HighlightEvent(**good.model_dump(exclude={"id"}))
        bad.candidate_id = copied.id
        metadata = json.loads(bad.features_json)
        metadata["editorial_review"]["provenance"]["initial_input"]["time_origin_epoch_s"] = None
        bad.features_json = json.dumps(metadata, ensure_ascii=False)
        db.add(bad)
        db.flush()
        bad_id, good_id = bad.id, good.id
    with media_validation_scope(load_windows=lambda db: task_media_windows(db, event_ids=[bad_id, good_id])):
        with get_session() as db:
            bad, good = db.get(HighlightEvent, bad_id), db.get(HighlightEvent, good_id)
            assert not automatic_review_is_current(db, bad, db.get(HighlightCandidate, bad.candidate_id))
            assert automatic_review_is_current(db, good, db.get(HighlightCandidate, good.candidate_id))


def test_manual_upload_obeys_biliup_revocation_inside_old_snapshot(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_store.set_bool("biliup_enabled", True)
    _, token, _ = prepare(tmp_path)

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("人工上传也必须遵守当前全局上传授权")

    monkeypatch.setattr(uploader, "run_cancellable", forbidden)
    with settings_scope():
        with get_session() as db:
            row = db.get(AppSetting, "biliup_enabled")
            row.value = "false"
            db.add(row)
        result = execute_remote_upload(token)
    assert result["outcome"] == "failed_permanent" and result["request_may_have_been_sent"] is False
