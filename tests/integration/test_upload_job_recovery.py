from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.core import settings_store
from app.db import job_store
from app.db.entities import AppSetting, FinalClip, SegmentTask, SystemLog, UploadAttempt, UploadTask
from app.db.session import get_session
from app.jobs.context import JobContext
from app.jobs.contracts import JobAttempt, JobData, JobSuperseded, now_iso
from app.jobs.manager import JobManager
from app.pipeline.publish_recovery import recover_publish_state
from app.pipeline.stale_recovery import sync_segment_task_from_attempt
from app.pipeline.workers.publish import execute_remote_upload, prepare_upload_attempt
from app.publishing import journal, uploader
from app.web.services.job_handlers import _upload_clip, register_job_handlers


def job(clip_id: int) -> JobData:
    now = now_iso()
    return {
        "version": 1,
        "id": uuid4().hex,
        "type": "clip_upload",
        "label": "上传恢复测试",
        "owner": "owner",
        "payload": {"clip_id": clip_id},
        "dedup_key": None,
        "cancellable_while_running": False,
        "status": "queued",
        "progress": 0,
        "message": "等待执行",
        "result": None,
        "error": None,
        "attempt": 1,
        "created_at": now,
        "updated_at": now,
        "started_at": None,
        "finished_at": None,
        "recovered": False,
    }


def test_missing_clip_finishes_in_original_job_transaction(temp_db: None, tmp_path: Path) -> None:
    # 用独立的临时库连接构造旧库遗留的孤立上传任务。
    with get_session() as db:
        db.add(FinalClip(id=55, candidate_id=1, file_path="missing.mp4"))
        db.flush()
        task = UploadTask(clip_id=55)
        db.add(task)
        db.flush()
        task_id = task.id
    assert task_id is not None
    with closing(sqlite3.connect(tmp_path / "test.db")) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("DELETE FROM final_clips WHERE id = 55")
        connection.commit()
    token = JobAttempt(job_store.register(job(55))["id"], 1)
    assert job_store.claim(token) is not None
    with pytest.raises(JobSuperseded):
        uploader.process_upload_task(task_id, job_attempt=JobAttempt(token.job_id, 2))
    failed = uploader.process_upload_task(task_id, job_attempt=token)
    assert failed.status == "failed"
    with get_session() as db:
        saved = db.get(UploadTask, task_id)
        assert saved is not None and saved.status == "failed"
        assert saved.last_error == "切片不存在" and saved.claimed_by is None
        assert not db.exec(select(UploadAttempt)).all()


def seed(tmp_path: Path) -> tuple[int, JobContext]:
    media = tmp_path / "input.mp4"
    media.write_bytes(b"controlled uploader input")
    with get_session() as db:
        clip = FinalClip(candidate_id=1, file_path=str(media), title="标题", description="说明")
        db.add(clip)
        db.flush()
        clip_id = clip.id
    assert clip_id is not None
    registered = job_store.register(job(clip_id))
    token = JobAttempt(registered["id"], 1)
    assert job_store.claim(token) is not None
    return clip_id, JobContext(token.job_id, Event(), token.number)


@pytest.mark.parametrize("next_action", ["retry", "reject"])
def test_admin_confirms_missing_submission_before_explicit_action(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, next_action: str
) -> None:
    from app.web.main import app

    settings_store.set_bool("biliup_enabled", True)
    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    calls: list[list[str]] = []

    def external_upload(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        if len(calls) == 1:
            return subprocess.CompletedProcess(args, 1, b"", b"connection lost")
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    clip_id, context = seed(tmp_path)
    monkeypatch.setattr(uploader, "run_cancellable", external_upload)
    with pytest.raises(RuntimeError, match="reconciliation_required"):
        _upload_clip(context, {"clip_id": clip_id})
    with get_session() as db:
        task_id = db.exec(select(UploadTask.id)).one()
        original_error = db.exec(select(UploadAttempt)).one().error_message
        db.add(SegmentTask(segment_id=1, session_id=1, clip_id=clip_id, stage="awaiting_publish_confirmation"))
    path = f"/api/uploads/{task_id}/confirm-not-received"
    body = {"clip_id": clip_id, "publish_generation": 1, "confirmed": True}
    with closing(TestClient(app)) as client:
        assert client.post(path, json=body).status_code == 409
        job_store.fail(context.token, "connection lost")
        assert client.post(f"/api/uploads/{task_id}/retry").status_code == 409
        assert client.post(f"/api/clips/{clip_id}/reject").status_code == 409
        for invalid in (False, "true", 1):
            assert client.post(path, json={**body, "confirmed": invalid}).status_code == 422
        assert client.post(path, json={**body, "clip_id": clip_id + 1}).status_code == 409
        assert client.post(path, json={**body, "publish_generation": 0}).status_code == 409
        response = client.post(path, json=body)
        assert response.status_code == 200 and response.json() == {"status": "failed_permanent"}
        assert client.post(path, json=body).status_code == 409
        assert uploader.process_upload_task(task_id).status == "failed_permanent"
        assert len(calls) == 1
        with get_session() as db:
            attempt = db.exec(select(UploadAttempt)).one()
            assert attempt.status == "failed_permanent" and attempt.error_message == original_error
            segment = db.exec(select(SegmentTask)).one()
            assert segment.stage == "failed"
            segment_task_id = segment.id
            log = db.exec(select(SystemLog).where(SystemLog.event == "upload_not_received_confirmed")).one()
            assert json.loads(log.context_json) == {
                "actor": "local-admin",
                "clip_id": clip_id,
                "task_id": task_id,
                "publish_generation": 1,
            }
        conflict = client.post(f"/api/tasks/{segment_task_id}/retry")
        assert conflict.status_code == 409 and "重试上传" in conflict.json()["detail"]
        assert sync_segment_task_from_attempt() == sync_segment_task_from_attempt() == 0
        with get_session() as db:
            assert db.get_one(SegmentTask, segment_task_id).stage == "failed"
            assert db.get_one(UploadTask, task_id).publish_generation == 1
        if next_action == "reject":
            assert client.post(f"/api/clips/{clip_id}/reject").status_code == 200
            assert len(calls) == 1
        else:
            retried = uploader.process_upload_task(task_id, explicit_retry=True)
            assert retried.status == "success" and retried.publish_generation == 2
            assert len(calls) == 2
            assert client.post(path, json=body).status_code == 409


def test_legacy_uncertain_upload_blocks_another_uploader_until_confirmed(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.web.main import app

    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    clip_id, context = seed(tmp_path)
    job_store.fail(context.token, "interrupted")
    with get_session() as db:
        old = UploadTask(clip_id=clip_id, uploader="legacy", status="remote_result_unknown")
        queued = UploadTask(clip_id=clip_id, uploader="biliup")
        db.add_all([old, queued])
        db.flush()
        task_id, queued_id = old.id, queued.id
    assert task_id is not None and queued_id is not None
    prepare_upload_attempt(queued_id, "worker")
    with get_session() as db:
        assert db.get(UploadTask, queued_id).status == "queued"
        assert not db.exec(select(UploadAttempt)).all()
    with closing(TestClient(app)) as client:
        response = client.post(
            f"/api/uploads/{task_id}/confirm-not-received",
            json={"clip_id": clip_id, "publish_generation": 0, "confirmed": True},
        )
        assert response.status_code == 200
    prepare_upload_attempt(queued_id, "worker")
    with get_session() as db:
        assert db.exec(select(UploadAttempt)).one().upload_task_id == queued_id


@pytest.mark.parametrize("evidence", ["journal", "remote_id", "another_attempt", "legacy"])
def test_negative_confirmation_preserves_receipts_and_checks_attempt_ownership(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    from app.web.main import app

    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    clip_id, context = seed(tmp_path)
    job_store.fail(context.token, "interrupted")
    with get_session() as db:
        upload = UploadTask(clip_id=clip_id, uploader="biliup", status="reconciliation_required")
        if evidence == "remote_id":
            upload.remote_id = "BV12345678901"
        db.add(upload)
        db.flush()
        task_id = upload.id
        assert task_id is not None
        if evidence == "another_attempt":
            db.add(
                UploadAttempt(
                    upload_task_id=task_id,
                    clip_id=clip_id,
                    publish_generation=1,
                    attempt_token="newer",
                    status="remote_result_unknown",
                )
            )
    if evidence == "journal":
        assert journal.write_remote_success("known", 0, task_id, clip_id, "BV12345678901")
    with closing(TestClient(app)) as client:
        if evidence != "legacy":
            assert (
                client.post(
                    f"/api/clips/{clip_id}/confirm-manual-upload", params={"submission_id": "BV98765432100"}
                ).status_code
                == 409
            )
        response = client.post(
            f"/api/uploads/{task_id}/confirm-not-received",
            json={"clip_id": clip_id, "publish_generation": 0, "confirmed": True},
        )
        assert response.status_code == (200 if evidence == "legacy" else 409)
    with get_session() as db:
        assert db.get(UploadTask, task_id).status == (
            "failed_permanent" if evidence == "legacy" else "reconciliation_required"
        )


def test_only_explicit_retry_can_reclaim_permanent_failure(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.web.services.job_handlers import _retry_upload

    settings_store.set_bool("biliup_enabled", True)
    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    calls: list[list[str]] = []

    def external_upload(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        if len(calls) == 1:
            raise PermissionError("permission")
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(uploader, "run_cancellable", external_upload)
    clip_id, context = seed(tmp_path)
    with pytest.raises(RuntimeError, match="failed_permanent"):
        _upload_clip(context, {"clip_id": clip_id})
    with get_session() as db:
        task_id = db.exec(select(UploadTask.id)).one()
    assert uploader.process_upload_task(task_id).status == "failed_permanent"
    with get_session() as db:
        db.add(SegmentTask(id=5, segment_id=1, session_id=1, clip_id=clip_id, stage="awaiting_publish_confirmation"))
    assert sync_segment_task_from_attempt() == 1
    with get_session() as db:
        assert db.get(SegmentTask, 5).stage == "failed"
        clip = db.get(FinalClip, clip_id)
        original = clip.file_path
        clip.file_path = str(tmp_path / "missing.mp4")
        db.add(clip)
    failed = uploader.process_upload_task(task_id, explicit_retry=True)
    assert failed.status == "failed_permanent" and failed.last_error
    assert sync_segment_task_from_attempt() == 0
    with get_session() as db:
        assert db.get(UploadTask, task_id).last_error == failed.last_error
        assert db.exec(select(UploadAttempt)).one().error_message != failed.last_error
        clip = db.get(FinalClip, clip_id)
        clip.file_path = original
        db.add(clip)
    assert len(calls) == 1
    retry = job(clip_id)
    retry.update(type="upload_retry", payload={"upload_task_id": task_id})
    token = JobAttempt(job_store.register(retry)["id"], 1)
    assert job_store.claim(token) is not None
    result = _retry_upload(JobContext(token.job_id, Event(), 1), retry["payload"])
    assert result["status"] == "success" and len(calls) == 2
    assert sync_segment_task_from_attempt() == 1
    with get_session() as db:
        assert db.get(SegmentTask, 5).stage == "completed"
        attempts = db.exec(select(UploadAttempt).order_by(UploadAttempt.id)).all()
        assert [(a.publish_generation, a.status) for a in attempts] == [(1, "failed_permanent"), (2, "success")]


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("confirm", [False, True])
@pytest.mark.parametrize("interruption", ["after_success", "new_generation", "new_job_attempt"])
async def test_manager_recovers_only_exact_confirmed_upload_without_repeating_effect(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual: bool, interruption: str, confirm: bool
) -> None:
    calls: list[list[str]] = []
    settings_store.set_bool("biliup_enabled", not manual)
    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')

    def external_upload(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(uploader, "run_cancellable", external_upload)
    clip_id, context = seed(tmp_path)
    result = _upload_clip(context, {"clip_id": clip_id})
    assert result["status"] == ("manual_export_ready" if manual else "success")
    if confirm:
        from fastapi import HTTPException

        from app.web.routers.clips import confirm_manual_upload

        with pytest.raises(HTTPException) as conflict:
            confirm_manual_upload(clip_id, submission_id="BV12345678901")
        assert conflict.value.status_code == 409 and "上传作业" in conflict.value.detail
    assert job_store.get_job(context.job_id)["status"] == "running"
    with get_session() as db:
        assert db.get(AppSetting, f"upload_job:v1:{context.job_id}:1") is not None
        if interruption == "new_generation":
            upload = db.get(UploadTask, result["task_id"])
            upload.publish_generation += 1
            db.add(upload)
    if interruption == "new_job_attempt":
        job_store.fail(context.token, "interrupted")
        job_store.retry(context.job_id, "owner", is_admin=False)
        assert job_store.claim(JobAttempt(context.job_id, 2)) is not None
    manager = JobManager()
    register_job_handlers(manager)
    try:
        await manager.start()
        restored = job_store.get_job(context.job_id)
        assert restored is not None
        assert restored["status"] == ("succeeded" if interruption == "after_success" else "failed")
        assert restored["attempt"] == (2 if interruption == "new_job_attempt" else 1)
        assert restored["owner"] == "owner" and restored["recovered"]
        if interruption == "after_success":
            assert restored["result"] == result
            if confirm:
                assert confirm_manual_upload(clip_id, submission_id="BV12345678901")["status"] == "published"
        assert len(calls) == (0 if manual else 1)
    finally:
        await manager.stop()


async def test_receipt_replay_precedes_job_recovery(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_store.set_bool("biliup_enabled", True)
    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    calls: list[list[str]] = []

    def external_upload(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(uploader, "run_cancellable", external_upload)
    clip_id, context = seed(tmp_path)
    upload = uploader.enqueue_upload(clip_id)
    assert upload.id is not None
    prepared = prepare_upload_attempt(upload.id, "job-worker", job_attempt=context.token)
    assert execute_remote_upload(prepared["attempt_token"], job_attempt=context.token)["outcome"] == "success"
    # 模拟业务数据库尚未提交就中断；启动顺序先回放上传成功，再清算页面作业。
    assert job_store.get_job(context.job_id)["status"] == "running"
    assert recover_publish_state()["journal"] == 1
    manager = JobManager()
    register_job_handlers(manager)
    try:
        await manager.start()
        assert job_store.get_job(context.job_id)["status"] == "succeeded"
        assert len(calls) == 1
    finally:
        await manager.stop()


def test_superseded_job_cannot_prepare_external_upload(temp_db: None, tmp_path: Path) -> None:
    clip_id, context = seed(tmp_path)
    upload = uploader.enqueue_upload(clip_id)
    job_store.fail(context.token, "old execution")
    assert upload.id is not None
    with pytest.raises(JobSuperseded):
        prepare_upload_attempt(upload.id, "late-worker", job_attempt=context.token)
    with get_session() as db:
        assert not db.exec(select(UploadAttempt)).all()
        assert db.get(UploadTask, upload.id).publish_generation == 0


@pytest.mark.parametrize("previous", ["failed_permanent", "reconciliation_required"])
def test_manual_confirmation_protects_active_upload_and_survives_recovery(
    temp_db: None, tmp_path: Path, previous: str
) -> None:
    from fastapi import HTTPException

    from app.web.routers.clips import confirm_manual_upload

    clip_id, context = seed(tmp_path)
    job_store.fail(context.token, "interrupted")
    with get_session() as db:
        db.add(UploadTask(id=4, uploader="biliup", clip_id=clip_id, status=previous))
        db.flush()
        db.add(UploadAttempt(upload_task_id=4, clip_id=clip_id, attempt_token="old", status=previous))
        db.add(SegmentTask(id=5, segment_id=1, session_id=1, clip_id=clip_id, stage="publishing", lease_token="owned"))
    with pytest.raises(HTTPException) as conflict:
        confirm_manual_upload(clip_id)
    assert conflict.value.status_code == 409
    with get_session() as db:
        task = db.get(SegmentTask, 5)
        assert task.lease_token == "owned" and db.get(UploadTask, 4).status == previous
        task.stage, task.lease_token = "awaiting_publish_confirmation", None
        db.add(task)
        db.add(SegmentTask(id=6, segment_id=2, session_id=1, clip_id=clip_id, stage="failed", failed_stage="rendering"))
    if previous == "failed_permanent":
        assert sync_segment_task_from_attempt() == 1
        with get_session() as db:
            assert db.get(SegmentTask, 5).stage == "failed"
    with pytest.raises(HTTPException) as missing:
        confirm_manual_upload(clip_id, submission_id="  ")
    assert missing.value.status_code == 409 and "稿件号" in missing.value.detail
    with get_session() as db:
        assert db.get(UploadTask, 4).status == previous
        assert db.exec(select(UploadAttempt)).one().status == previous
    confirm_manual_upload(clip_id, submission_id=" BV12345678901 ")
    assert sync_segment_task_from_attempt() == sync_segment_task_from_attempt() == 0
    with get_session() as db:
        assert db.get(FinalClip, clip_id).status == "published"
        assert db.get(SegmentTask, 5).stage == "completed"
        assert db.get(SegmentTask, 6).stage == "failed"
        upload = db.get(UploadTask, 4)
        assert upload.status == "success" and upload.remote_id == "BV12345678901"
        expected = "success" if previous == "reconciliation_required" else previous
        assert db.exec(select(UploadAttempt)).one().status == expected
