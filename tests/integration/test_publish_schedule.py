from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlmodel import select

from app.core import settings_store
from app.db.entities import ClipStatus, FinalClip, LiveRoom, SegmentTask, TaskStatus, UploadAttempt, UploadTask
from app.db.session import get_session
from app.pipeline.stale_recovery import sync_segment_task_from_attempt
from app.plugins import manager
from app.publishing import scheduler
from app.publishing.uploader import process_upload_task
from tests.approval_fixtures import seed_automatic_task
from tests.integration.test_review_workflow import review_client as review_client

if TYPE_CHECKING:
    from pytest import MonkeyPatch

ADMIN = ("admin", "admin-pass")
PATH = "/api/uploads/schedule"


def _clip(media: Path, monkeypatch: MonkeyPatch) -> int:
    tid = seed_automatic_task(media, monkeypatch, stage=TaskStatus.AWAITING_PUBLISH_CONFIRMATION)
    settings_store.set_bool("auto_upload", True)
    settings_store.set_bool("biliup_enabled", True)
    with get_session() as db:
        task = db.get(SegmentTask, tid)
        assert task
        clip = FinalClip(
            candidate_id=task.candidate_id,
            file_path=str(media),
            title="成片",
            description="说明",
            status=ClipStatus.READY,
        )
        db.add(clip)
        db.flush()
        assert clip.id
        task.clip_id = clip.id
        return clip.id


@pytest.mark.parametrize("time", ["9999-12-31T23:59:00-05:00", "9999-12-31T23:45:00Z", "0001-01-01T00:00:00+08:00"])
def test_schedule_rejects_unrepresentable_utc_windows(review_client: TestClient, time: str) -> None:
    body = {"clips": [1], "targets": ["biliup"], "times": [time], "confirm": True}
    response = review_client.post(PATH, auth=ADMIN, json=body)
    assert response.status_code == 422
    with get_session() as db:
        assert db.exec(select(UploadTask)).first() is None


@pytest.mark.parametrize("state", ["scheduled", "reconciliation_required", "published"])
def test_cancel_and_recording_stop_preserve_publication(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch, state: str
) -> None:
    from app.web.services.rooms import _cancel_pending_tasks

    cid = _clip(pcm_wav, monkeypatch)
    with get_session() as db:
        task = db.exec(select(SegmentTask)).one()
        tid, sid = task.id, task.session_id
        if state == "published":
            db.get_one(FinalClip, cid).status = ClipStatus.PUBLISHED
        else:
            db.add(UploadTask(clip_id=cid, uploader="biliup", status=state))
    assert review_client.post(f"/api/tasks/{tid}/cancel", auth=ADMIN).status_code == 400
    assert _cancel_pending_tasks(sid) == 0
    with get_session() as db:
        assert db.get_one(SegmentTask, tid).stage == TaskStatus.AWAITING_PUBLISH_CONFIRMATION
        if state != "published":
            assert db.exec(select(UploadTask)).one().status == state


@pytest.mark.parametrize("state", ["scheduled", "uploading", "reconciliation_required", "published"])
def test_candidate_rejection_preserves_publication_and_review_history(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch, state: str
) -> None:
    from app.db.entities import HighlightCandidate, HighlightEvent, ThresholdFeedback

    clip_id = _clip(pcm_wav, monkeypatch)
    with get_session() as db:
        task = db.exec(select(SegmentTask)).one()
        cid = task.candidate_id
        original = db.get_one(HighlightEvent, task.event_id).model_dump()
        status = db.get_one(HighlightCandidate, cid).status
        sibling = FinalClip(candidate_id=cid, file_path="sibling.mp4", status=ClipStatus.REVIEWING)
        db.add(sibling)
        if state == "published":
            db.get_one(FinalClip, clip_id).status = ClipStatus.PUBLISHED
        else:
            db.add(UploadTask(clip_id=clip_id, uploader="biliup", status=state))

    for decision in ("rejected", "not_exciting"):
        response = review_client.post(f"/review/api/{cid}/review", auth=ADMIN, json={"decision": decision})
        assert response.status_code == 409 and "投稿" in response.json()["detail"]
    response = review_client.post(f"/api/candidates/{cid}/reject", auth=ADMIN)
    assert response.status_code == 409 and "投稿" in response.json()["detail"]
    batch = review_client.post("/api/candidates/batch", auth=ADMIN, json={"action": "reject", "candidate_ids": [cid]})
    assert batch.status_code == 200
    assert batch.json() == {"success": [], "failed": [{"candidate_id": cid, "error": response.json()["detail"]}]}

    with get_session() as db:
        assert db.get_one(HighlightCandidate, cid).status == status
        assert db.get_one(HighlightEvent, task.event_id).model_dump() == original
        assert db.get_one(SegmentTask, task.id).stage == TaskStatus.AWAITING_PUBLISH_CONFIRMATION
        assert db.get_one(FinalClip, sibling.id).status == ClipStatus.REVIEWING
        assert db.get_one(FinalClip, clip_id).status == (
            ClipStatus.PUBLISHED if state == "published" else ClipStatus.READY
        )
        if state != "published":
            assert db.exec(select(UploadTask)).one().status == state
        assert db.exec(select(ThresholdFeedback)).first() is None


def test_admin_schedule_cannot_send_early_or_after_cancel_or_revocation(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    cid = _clip(pcm_wav, monkeypatch)
    now = datetime.now(UTC)
    body = {"clips": [cid], "targets": ["biliup"], "times": [(now + timedelta(hours=1)).isoformat()], "confirm": True}
    assert review_client.post(PATH, auth=("alice", "alice-pass"), json=body).status_code == 403
    assert review_client.post(PATH, auth=ADMIN, json=body | {"times": ["2031-05-02T11:00"]}).status_code == 422
    created = review_client.post(PATH, auth=ADMIN, json=body)
    assert created.status_code == 200, created.text
    tid = created.json()[0]
    assert scheduler.next_due() is None
    assert review_client.post(PATH, auth=ADMIN, json=body).status_code == 409
    assert process_upload_task(tid, explicit_retry=True).status == "scheduled"
    assert review_client.post(f"/api/uploads/{tid}/retry", auth=ADMIN).status_code == 409
    assert review_client.post(f"{PATH}/{tid}/cancel", auth=ADMIN).status_code == 200
    assert review_client.post(PATH, auth=ADMIN, json=body).status_code == 200
    with get_session() as db:
        room = db.exec(select(LiveRoom)).one()
        room.authorized = False
    monkeypatch.setattr(scheduler, "utcnow", lambda: now + timedelta(hours=1, seconds=10))
    assert scheduler.next_due() == tid
    scheduler.dispatch_due(tid)
    with get_session() as db:
        task = db.get(UploadTask, tid)
        assert task and task.attempts == 0 and task.status == "failed_permanent"


def test_expired_schedule_without_attempt_can_be_rescheduled_only_explicitly(
    temp_db: None, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    cid = _clip(pcm_wav, monkeypatch)
    due = datetime.now(UTC) + timedelta(hours=1)
    plan = scheduler.PublishPlan(clips=[cid], targets=["biliup"], times=[due], confirm=True)
    (tid,) = scheduler.schedule(plan, "admin")
    monkeypatch.setattr(scheduler, "utcnow", lambda: due + timedelta(minutes=15))
    scheduler.dispatch_due(tid)
    assert scheduler.next_due() is None
    assert sync_segment_task_from_attempt() == 0
    with get_session() as db:
        task = db.get_one(UploadTask, tid)
        assert task.status == "failed_permanent" and task.attempts == 0
        assert db.exec(select(UploadAttempt)).first() is None
        assert db.exec(select(SegmentTask)).one().stage == TaskStatus.AWAITING_PUBLISH_CONFIRMATION
    later = due + timedelta(hours=1)
    replacement = scheduler.PublishPlan(clips=[cid], targets=["biliup"], times=[later], confirm=True)
    assert scheduler.schedule(replacement, "admin") == [tid]
    scheduler.dispatch_due(tid)
    with get_session() as db:
        task = db.get_one(UploadTask, tid)
        assert task.status == "scheduled" and task.attempts == 0
        assert task.scheduled_at and task.scheduled_at.replace(tzinfo=UTC) == later
        assert db.exec(select(UploadAttempt)).first() is None


@pytest.mark.parametrize("mode", ["resume", "expire", "bad_title", "revoked", "raised", "raised_revoked"])
def test_scheduled_quota_wait_has_no_attempt_and_respects_original_window(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch, mode: str
) -> None:
    from app.publishing import journal, uploader

    calls: list[list[str]] = []

    def send(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    cid = _clip(pcm_wav, monkeypatch)
    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(uploader, "run_cancellable", send)
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    monkeypatch.setattr(uploader.settings, "upload_max_per_hour", 1)
    due = datetime.now(UTC) + timedelta(hours=1)
    (tid,) = scheduler.schedule(
        scheduler.PublishPlan(clips=[cid], targets=["biliup"], times=[due], confirm=True), "admin"
    )
    now = due
    monkeypatch.setattr(scheduler, "utcnow", lambda: now)
    monkeypatch.setattr(uploader, "utcnow", lambda: now)
    with get_session() as db:
        clip = db.get_one(FinalClip, cid)
        if mode == "bad_title":
            clip.title = ""
        sent = FinalClip(candidate_id=clip.candidate_id, file_path="prior.mp4")
        db.add(sent)
        db.flush()
        age = {"raised": 5, "raised_revoked": 5, "expire": 45}.get(mode, 55)
        prior = now - timedelta(minutes=age)
        db.add(UploadTask(clip_id=sent.id, uploader="biliup", status="success", updated_at=prior))
    scheduler.dispatch_due(tid)
    assert not calls
    with get_session() as db:
        task = db.get_one(UploadTask, tid)
        assert task.attempts == task.publish_generation == 0
        assert db.exec(select(UploadAttempt)).first() is None
        if mode == "bad_title":
            assert task.status == "failed_permanent" and "标题为空" in (task.last_error or "")
            return
        assert task.status == "scheduled" and "频率" in (task.last_error or "")
        assert task.scheduled_at and task.scheduled_at.replace(tzinfo=UTC) == due
        if mode in {"revoked", "raised_revoked"}:
            db.exec(select(LiveRoom)).one().authorized = False
        other = FinalClip(candidate_id=db.get_one(FinalClip, cid).candidate_id, file_path="next.mp4")
        db.add(other)
        db.flush()
        following = UploadTask(
            clip_id=other.id, uploader="biliup", status="scheduled", scheduled_at=due + timedelta(minutes=1)
        )
        db.add(following)
        db.flush()
        next_id = following.id
    now += timedelta(minutes=5)
    assert next_id and scheduler.next_due() == next_id
    scheduler.cancel(next_id)
    assert scheduler.next_due() is None
    scheduler.dispatch_due(tid)
    assert not calls
    if mode.startswith("raised"):
        monkeypatch.setattr(uploader.settings, "upload_max_per_hour", 2)
    else:
        now = due + (timedelta(minutes=15) if mode == "expire" else timedelta(minutes=5, microseconds=1))
    assert scheduler.next_due() == tid
    scheduler.dispatch_due(tid)
    scheduler.dispatch_due(tid)
    succeeds = mode in {"resume", "raised"}
    assert len(calls) == int(succeeds)
    with get_session() as db:
        task = db.get_one(UploadTask, tid)
        assert task.status == ("success" if succeeds else "failed_permanent")
        assert task.attempts == len(calls)
    if mode == "expire":
        later = now + timedelta(minutes=1)
        assert scheduler.schedule(
            scheduler.PublishPlan(clips=[cid], targets=["biliup"], times=[later], confirm=True), "admin"
        ) == [tid]
        with get_session() as db:
            assert db.get_one(UploadTask, tid).precheck_json is None


@pytest.mark.parametrize("action", ["manual", "biliup"])
@pytest.mark.parametrize("ended", ["cancelled", "failed_permanent"])
def test_ended_slot_allows_new_explicit_submission_without_replaying_schedule(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch, tmp_path: Path, action: str, ended: str
) -> None:
    from app.publishing import journal, uploader

    calls: list[list[str]] = []

    def upload(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(uploader, "run_cancellable", upload)
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    cid = _clip(pcm_wav, monkeypatch)
    at = datetime.now(UTC) + timedelta(hours=1)
    (tid,) = scheduler.schedule(
        scheduler.PublishPlan(clips=[cid], targets=["biliup"], times=[at], confirm=True), "admin"
    )
    if ended == "cancelled":
        scheduler.cancel(tid)
    else:
        monkeypatch.setattr(scheduler, "utcnow", lambda: at + timedelta(minutes=15))
        scheduler.dispatch_due(tid)
    assert uploader.enqueue_and_upload(cid).status == ended
    assert process_upload_task(tid, explicit_retry=True).status == ended
    assert not calls
    if action == "manual":
        result = review_client.post(
            f"/api/clips/{cid}/confirm-manual-upload", auth=ADMIN, params={"submission_id": "BV12345678901"}
        )
        assert result.status_code == 200, result.text
        with get_session() as db:
            assert db.get_one(UploadTask, tid).status == ended
            receipt = db.exec(select(UploadTask).where(UploadTask.uploader == "manual")).one()
            assert receipt.remote_id == "BV12345678901"
    else:
        result_task = uploader.enqueue_and_upload(cid, new_submission=True)
        assert result_task.id == tid and result_task.status == "success" and result_task.scheduled_at is None
        assert result_task.publish_generation == 1 and result_task.remote_id == "BV12345678901"
        assert uploader.enqueue_and_upload(cid, new_submission=True).status == "success"
    monkeypatch.setattr(scheduler, "utcnow", lambda: at + timedelta(seconds=1))
    assert scheduler.next_due() is None
    scheduler.dispatch_due(tid)
    assert len(calls) == int(action == "biliup")


@asynccontextmanager
async def _scheduled_plugins(
    cid: int,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    *,
    unknown: str = "",
    rejected: str | tuple[str, ...] = "",
    names: tuple[str, ...] = ("douyin", "youtube_shorts"),
    transient: bool = False,
    lookup_failed: bool = False,
    sent: bool = False,
    receipt: str | None = None,
) -> AsyncIterator[tuple[datetime, list[int]]]:
    root = tmp_path / "plugins"
    host = manager.PluginManager(root)
    monkeypatch.setattr(manager, "plugin_manager", host)
    failures = (rejected,) if isinstance(rejected, str) else rejected
    for name in names:
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "plugin.json").write_text(
            json.dumps(
                {
                    "id": name,
                    "name": name,
                    "version": "1",
                    "api_version": "1",
                    "entrypoint": "main.py:Plugin",
                    "capabilities": ["uploader"],
                }
            ),
            encoding="utf-8",
        )
        (folder / "main.py").write_text(
            f"""from app.plugins import BasePlugin
from app.publishing.uploader import Uploader, UploadResult
class Plugin(BasePlugin, Uploader):
    name = '{name}'
    def upload(self, clip):
        if {lookup_failed!r}:
            raise RuntimeError('read timeout; receipt lookup: connection refused')
        if {transient!r} and not getattr(self, 'retried', False):
            self.retried = True
            return UploadResult(False, 'failed_retryable', None, '连接尚未建立', {sent!r})
        if self.name in {failures!r}:
            return UploadResult(False, 'failed_permanent', {receipt!r}, '平台拒绝投稿', {sent!r})
        if self.name=={unknown!r}:
            return UploadResult(False,'remote_result_unknown',remote_id={receipt!r},request_may_have_been_sent=True)
        return UploadResult(True, 'success', ' ' + self.name + str(clip['id']) + ' ')
""",
            encoding="utf-8",
        )
    await host.start()
    try:
        for name in names:
            await host.set_enabled(name, True)
        due = datetime.now(UTC) + timedelta(hours=1)
        request = scheduler.PublishPlan(clips=[cid], targets=list(names), times=[due], confirm=True)
        ids = await asyncio.to_thread(scheduler.schedule, request, "admin")
        monkeypatch.setattr(scheduler, "utcnow", lambda: due + timedelta(seconds=1))
        yield due, ids
    finally:
        await host.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["retry", "expired", "uncertain", "receipt", "lookup_failed"])
async def test_scheduled_network_wait_is_bounded_by_original_slot(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch, case: str
) -> None:
    from app.pipeline.workers.publish import prepare_upload_attempt

    cid = await asyncio.to_thread(_clip, pcm_wav, monkeypatch)
    async with _scheduled_plugins(
        cid,
        tmp_path,
        monkeypatch,
        names=("douyin",),
        transient=case != "receipt",
        lookup_failed=case == "lookup_failed",
        sent=case == "uncertain",
        unknown="douyin" if case == "receipt" else "",
        receipt=" remote-1 ",
    ) as (due, ids):
        tid = ids[0]
        await asyncio.to_thread(scheduler.dispatch_due, tid)
        assert scheduler.next_due() is None
        with get_session() as db:
            pending = db.get_one(UploadTask, tid)
            if case in {"uncertain", "receipt", "lookup_failed"}:
                assert pending.status == "reconciliation_required"
                assert pending.remote_id == ("remote-1" if case == "receipt" else None)
                monkeypatch.setattr(scheduler, "utcnow", lambda: due + timedelta(minutes=1))
                assert scheduler.next_due() is None
                return
            assert pending.status == "scheduled" and not pending.claimed_by
            assert db.exec(select(UploadAttempt.status)).one() == "failed_retryable"
        assert not (await asyncio.to_thread(prepare_upload_attempt, tid, "scheduled-second", scheduled=True)).get(
            "ready"
        )
        await asyncio.to_thread(scheduler.dispatch_due, tid)
        monkeypatch.setattr(scheduler, "utcnow", lambda: due + timedelta(seconds=900 if case == "expired" else 32))
        assert scheduler.next_due() == tid
        await asyncio.to_thread(scheduler.dispatch_due, tid)
        with get_session() as db:
            task = db.get_one(UploadTask, tid)
            if case == "expired":
                assert task.status == "failed_permanent" and task.attempts == 1
            else:
                assert (task.status, task.remote_id, task.attempts) == ("success", f"douyin{cid}", 2)
                assert db.exec(select(UploadAttempt.status).order_by(UploadAttempt.id)).all() == [
                    "failed_retryable",
                    "success",
                ]


@pytest.mark.asyncio
async def test_plugin_receipt_replays_before_publish_commit(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.pipeline.publish_recovery import recover_publish_results
    from app.pipeline.workers.publish import execute_remote_upload, prepare_upload_attempt
    from app.publishing import journal

    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    cid = await asyncio.to_thread(_clip, pcm_wav, monkeypatch)
    async with _scheduled_plugins(cid, tmp_path, monkeypatch) as (_, ids):
        prepared = await asyncio.to_thread(prepare_upload_attempt, ids[0], "worker", scheduled=True)
        with manager.plugin_manager.use_uploader("douyin", "1") as uploader:
            result = await asyncio.to_thread(
                execute_remote_upload, prepared["attempt_token"], scheduled_uploader=uploader
            )
        assert result["outcome"] == "success"
        assert journal.read_pending_entries()[0]["platform"] == "douyin"
        assert await asyncio.to_thread(recover_publish_results) == 1
        assert journal.read_pending_entries() == []
        with get_session() as db:
            assert db.get_one(UploadTask, ids[0]).remote_id == f"douyin{cid}"
            assert db.get_one(UploadTask, ids[1]).status == "scheduled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cancel_only", "status"),
    [(False, ClipStatus.READY), (True, ClipStatus.READY), (True, ClipStatus.REVIEWING), (True, ClipStatus.GENERATED)],
)
async def test_reschedule_independent_slots_before_first_success(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch, cancel_only: bool, status: str
) -> None:
    cid = await asyncio.to_thread(_clip, pcm_wav, monkeypatch)
    with get_session() as db:
        db.get_one(FinalClip, cid).status = status
    names = ("douyin", "youtube_shorts")
    async with _scheduled_plugins(cid, tmp_path, monkeypatch, names=names, rejected=names) as (due, ids):
        if cancel_only:
            await asyncio.to_thread(scheduler.cancel, ids[1])
        else:
            for tid in ids:
                await asyncio.to_thread(scheduler.dispatch_due, tid)
            with get_session() as db:
                assert all(db.get_one(UploadTask, tid).status == "failed_permanent" for tid in ids)
        times = [due if cancel_only else due + timedelta(hours=1), due + timedelta(hours=2)]
        for index in [1] if cancel_only else [0, 1]:
            plan = scheduler.PublishPlan(clips=[cid], targets=[names[index]], times=[times[index]], confirm=True)
            assert await asyncio.to_thread(scheduler.schedule, plan, "admin") == [ids[index]]
            with pytest.raises(scheduler.ScheduleConflict):
                await asyncio.to_thread(scheduler.schedule, plan, "admin")
        with get_session() as db:
            for tid, slot in zip(ids, times, strict=True):
                task = db.get_one(UploadTask, tid)
                assert task.status == "scheduled" and task.scheduled_at
                assert task.scheduled_at.replace(tzinfo=UTC) == slot


@pytest.mark.parametrize("running", [False, True])
def test_schedule_waits_for_retry_job(temp_db: None, pcm_wav: Path, monkeypatch: MonkeyPatch, running: bool) -> None:
    from app.db import job_store
    from app.jobs.contracts import JobAttempt
    from tests.integration.test_job_transactions import _job

    cid = _clip(pcm_wav, monkeypatch)
    with get_session() as db:
        task = UploadTask(clip_id=cid, uploader="biliup", status="failed_retryable")
        db.add(task)
        db.flush()
        tid = task.id
    job = _job(job_type="upload_retry")
    job["payload"] = {"upload_task_id": tid}
    attempt = JobAttempt(job_store.register(job)["id"], 1)
    if running:
        job_store.claim(attempt)
    plan = scheduler.PublishPlan(
        clips=[cid], targets=["biliup"], times=[datetime.now(UTC) + timedelta(hours=1)], confirm=True
    )
    with pytest.raises(scheduler.ScheduleConflict, match="上传重试"):
        scheduler.schedule(plan, "admin")
    job_store.fail(attempt, "发送前中断")
    assert scheduler.schedule(plan, "admin") == [tid]


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("old_status", ["skipped", "failed_permanent", "cancelled"])
async def test_reschedule_with_unreserved_history(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch, old_status: str, published: bool
) -> None:
    cid = await asyncio.to_thread(_clip, pcm_wav, monkeypatch)
    with get_session() as db:
        old = UploadTask(clip_id=cid, uploader="biliup", status=old_status)
        db.add(old)
        db.flush()
        old_id = old.id
    async with _scheduled_plugins(cid, tmp_path, monkeypatch) as (due, ids):
        if published:
            await asyncio.to_thread(scheduler.dispatch_due, ids[0])
        await asyncio.to_thread(scheduler.cancel, ids[1])
        plan = scheduler.PublishPlan(
            clips=[cid], targets=["youtube_shorts"], times=[due + timedelta(hours=1)], confirm=True
        )
        assert await asyncio.to_thread(scheduler.schedule, plan, "admin") == [ids[1]]
        with get_session() as db:
            old = db.get_one(UploadTask, old_id)
            assert old.status == old_status and old.scheduled_at is None
            assert db.get_one(UploadTask, ids[0]).status == ("success" if published else "scheduled")


def test_unscheduled_failure_with_receipt_blocks_new_schedule(
    temp_db: None, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    cid = _clip(pcm_wav, monkeypatch)
    with get_session() as db:
        old = UploadTask(clip_id=cid, uploader="douyin", status="failed_permanent")
        db.add(old)
        db.flush()
        db.add(
            UploadAttempt(
                clip_id=cid,
                upload_task_id=old.id,
                platform="douyin",
                attempt_token="old",
                status="failed_permanent",
                remote_id="accepted",
            )
        )
    plan = scheduler.PublishPlan(
        clips=[cid], targets=["biliup"], times=[datetime.now(UTC) + timedelta(hours=1)], confirm=True
    )
    with pytest.raises(scheduler.ScheduleConflict):
        scheduler.schedule(plan, "admin")


@pytest.mark.asyncio
async def test_reschedule_rejects_unsynced_sibling_receipt(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    cid = await asyncio.to_thread(_clip, pcm_wav, monkeypatch)
    async with _scheduled_plugins(cid, tmp_path, monkeypatch) as (due, ids):
        await asyncio.to_thread(scheduler.cancel, ids[1])
        with get_session() as db:
            db.add(
                UploadAttempt(
                    clip_id=cid,
                    upload_task_id=ids[0],
                    platform="douyin",
                    status="success",
                    attempt_token="receipt",
                    remote_id="accepted",
                )
            )
        plan = scheduler.PublishPlan(
            clips=[cid], targets=["youtube_shorts"], times=[due + timedelta(hours=1)], confirm=True
        )
        with pytest.raises(scheduler.ScheduleConflict):
            await asyncio.to_thread(scheduler.schedule, plan, "admin")
        with get_session() as db:
            assert db.get_one(UploadTask, ids[1]).status == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [True, False])
async def test_failed_slots_after_sibling_success(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch, manual: bool
) -> None:
    from app.web.routers.clips import confirm_manual_upload

    cid = await asyncio.to_thread(_clip, pcm_wav, monkeypatch)
    names = ("douyin", "youtube_shorts") if manual else ("douyin", "youtube_shorts", "kuaishou")
    async with _scheduled_plugins(cid, tmp_path, monkeypatch, names=names, rejected=names[1:]) as (due, ids):
        for tid in ids:
            await asyncio.to_thread(scheduler.dispatch_due, tid)
        with get_session() as db:
            assert [db.get_one(UploadTask, tid).status for tid in ids] == ["success"] + ["failed_permanent"] * (
                len(ids) - 1
            )
        if manual:
            with pytest.raises(HTTPException) as conflict:
                await asyncio.to_thread(confirm_manual_upload, cid, submission_id="manual-id")
            assert conflict.value.status_code == 409
            await asyncio.to_thread(confirm_manual_upload, cid, platform=names[1], submission_id="manual-id")
        else:
            for index, target in enumerate(names[1:], 1):
                plan = scheduler.PublishPlan(
                    clips=[cid], targets=[target], times=[due + timedelta(hours=index)], confirm=True
                )
                assert await asyncio.to_thread(scheduler.schedule, plan, "admin") == [ids[index]]
                with pytest.raises(scheduler.ScheduleConflict):
                    await asyncio.to_thread(scheduler.schedule, plan, "admin")
        with get_session() as db:
            assert db.get_one(UploadTask, ids[0]).remote_id == f"douyin{cid}"
            assert (
                db.exec(select(UploadAttempt.status).where(UploadAttempt.upload_task_id == ids[1])).one()
                == "failed_permanent"
            )
            if manual:
                task = db.get_one(UploadTask, ids[1])
                assert (task.status, task.remote_id) == ("success", "manual-id")
            else:
                for index, tid in enumerate(ids[1:], 1):
                    task = db.get_one(UploadTask, tid)
                    assert task.status == "scheduled" and task.scheduled_at
                    assert task.scheduled_at.replace(tzinfo=UTC) == due + timedelta(hours=index)


@pytest.mark.asyncio
@pytest.mark.parametrize("historical", [False, True])
async def test_recovery_between_scheduled_platforms_keeps_other_target_eligible(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch, historical: bool
) -> None:
    from app.pipeline.stage_result import mark_failed

    cid = await asyncio.to_thread(_clip, pcm_wav, monkeypatch)
    async with _scheduled_plugins(cid, tmp_path, monkeypatch, rejected="douyin") as (_, ids):
        await asyncio.to_thread(scheduler.dispatch_due, ids[0])
        await asyncio.to_thread(sync_segment_task_from_attempt)
        with get_session() as db:
            first = db.get_one(UploadTask, ids[0])
            assert (first.status, first.attempts, first.remote_id) == ("failed_permanent", 1, None)
            task = db.exec(select(SegmentTask)).one()
            assert task.stage == TaskStatus.AWAITING_PUBLISH_CONFIRMATION
            if historical:
                assert first.last_error
                mark_failed(task, first.last_error, permanent=True)
        assert scheduler.next_due() == ids[1]
        await asyncio.to_thread(scheduler.dispatch_due, ids[1])
        await asyncio.to_thread(sync_segment_task_from_attempt)
        assert await asyncio.to_thread(sync_segment_task_from_attempt) == 0
        for tid in ids:
            await asyncio.to_thread(scheduler.dispatch_due, tid)
        with get_session() as db:
            tasks = db.exec(select(UploadTask).order_by(UploadTask.id)).all()
            assert [(t.status, t.attempts, t.remote_id) for t in tasks] == [
                ("failed_permanent", 1, None),
                ("success", 1, f"youtube_shorts{cid}"),
            ]
            assert db.exec(select(SegmentTask)).one().stage == TaskStatus.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize(("sent", "receipt"), [(True, None), (False, " pending-123 "), (False, " ")])
async def test_ambiguous_plugin_failure_still_requires_reconciliation(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch, sent: bool, receipt: str | None
) -> None:
    cid = await asyncio.to_thread(_clip, pcm_wav, monkeypatch)
    async with _scheduled_plugins(cid, tmp_path, monkeypatch, rejected="douyin", sent=sent, receipt=receipt) as (
        due,
        ids,
    ):
        await asyncio.to_thread(scheduler.dispatch_due, ids[0])
        await asyncio.to_thread(sync_segment_task_from_attempt)
        assert scheduler.next_due() is None
        with get_session() as db:
            assert db.get_one(UploadTask, ids[0]).status == "reconciliation_required"
            assert db.get_one(UploadTask, ids[0]).remote_id == ((receipt or "").strip() or None)
            assert db.get_one(UploadTask, ids[1]).attempts == 0
        plan = scheduler.PublishPlan(clips=[cid], targets=["douyin"], times=[due + timedelta(hours=1)], confirm=True)
        with pytest.raises(scheduler.ScheduleConflict):
            await asyncio.to_thread(scheduler.schedule, plan, "admin")


def test_historical_schedule_failure_can_reschedule_same_platform_without_replaying_old_attempt(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.pipeline.stage_result import mark_failed
    from app.publishing import journal, uploader

    calls: list[list[str]] = []

    def upload(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(journal, "_JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(uploader, "run_cancellable", upload)
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", "")
    cid = _clip(pcm_wav, monkeypatch)
    due = datetime.now(UTC) + timedelta(hours=1)
    plan = scheduler.PublishPlan(clips=[cid], targets=["biliup"], times=[due], confirm=True)
    (tid,) = scheduler.schedule(plan, "admin")
    monkeypatch.setattr(scheduler, "utcnow", lambda: due)
    scheduler.dispatch_due(tid)
    with get_session() as db:
        upload_task = db.get_one(UploadTask, tid)
        assert upload_task.status == "failed_permanent" and upload_task.last_error
        mark_failed(db.exec(select(SegmentTask)).one(), upload_task.last_error, permanent=True)
    assert not calls
    monkeypatch.setattr(uploader.settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    later = due + timedelta(hours=1)
    replacement = scheduler.PublishPlan(clips=[cid], targets=["biliup"], times=[later], confirm=True)
    assert scheduler.schedule(replacement, "admin") == [tid]
    assert sync_segment_task_from_attempt() == 0
    monkeypatch.setattr(scheduler, "utcnow", lambda: later)
    scheduler.dispatch_due(tid)
    scheduler.dispatch_due(tid)
    assert sync_segment_task_from_attempt() == 1
    assert len(calls) == 1
    with get_session() as db:
        attempts = db.exec(select(UploadAttempt).order_by(UploadAttempt.id)).all()
        assert [(a.publish_generation, a.status) for a in attempts] == [(1, "failed_permanent"), (2, "success")]
        assert db.exec(select(SegmentTask)).one().stage == TaskStatus.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unknown", "received"), [("youtube_shorts", True), ("youtube_shorts", False), ("", False), ("douyin", False)]
)
async def test_two_enabled_upload_plugins_get_independent_receipts(
    temp_db: None, pcm_wav: Path, tmp_path: Path, monkeypatch: MonkeyPatch, unknown: str, received: bool
) -> None:
    cid = await asyncio.to_thread(_clip, pcm_wav, monkeypatch)
    async with _scheduled_plugins(cid, tmp_path, monkeypatch, unknown=unknown) as (due, ids):
        if unknown == "douyin":
            await asyncio.to_thread(scheduler.dispatch_due, ids[0])
            await asyncio.to_thread(sync_segment_task_from_attempt)
            assert await asyncio.to_thread(sync_segment_task_from_attempt) == 0
            with get_session() as db:
                first = db.get_one(UploadTask, ids[0])
                assert (first.status, first.attempts, first.remote_id) == ("reconciliation_required", 1, None)
                assert db.get_one(UploadTask, ids[1]).status == "scheduled"
                assert db.exec(select(SegmentTask)).one().stage == TaskStatus.AWAITING_PUBLISH_CONFIRMATION
                clip = db.get_one(FinalClip, cid)
                independent = FinalClip(candidate_id=clip.candidate_id, file_path=str(pcm_wav), title="独立成片")
                db.add(independent)
                db.flush()
                other = UploadTask(
                    clip_id=independent.id,
                    status="scheduled",
                    uploader="youtube_shorts",
                    scheduled_at=due + timedelta(seconds=1),
                )
                db.add(other)
                db.flush()
                other_id = other.id
            assert other_id and scheduler.next_due() == other_id
            await asyncio.to_thread(scheduler.dispatch_due, ids[1])
            with get_session() as db:
                assert db.get_one(UploadTask, ids[1]).attempts == 0
            monkeypatch.setattr(scheduler, "utcnow", lambda: due + timedelta(minutes=15))
            assert scheduler.next_due() == ids[1]
            await asyncio.to_thread(scheduler.dispatch_due, ids[1])
            with get_session() as db:
                assert db.get_one(UploadTask, ids[1]).status == "failed_permanent"
            return
        for tid in ids:
            assert scheduler.next_due() == tid
            await asyncio.to_thread(scheduler.dispatch_due, tid)
            await asyncio.to_thread(scheduler.dispatch_due, tid)
        assert scheduler.next_due() is None
        with get_session() as db:
            tasks = db.exec(select(UploadTask).order_by(UploadTask.id)).all()
            assert [(t.status, t.attempts, t.remote_id) for t in tasks] == [
                ("success", 1, "douyin" + str(cid)),
                ("reconciliation_required", 1, None) if unknown else ("success", 1, "youtube_shorts" + str(cid)),
            ]
        if received:
            from app.web.routers.clips import confirm_manual_upload

            for identity, generation in ((ids[0], 1), (ids[1], 2)):
                with pytest.raises(HTTPException) as conflict:
                    await asyncio.to_thread(
                        confirm_manual_upload,
                        cid,
                        platform=unknown,
                        submission_id="receipt",
                        upload_task_id=identity,
                        publish_generation=generation,
                    )
                assert conflict.value.status_code == 409
            await asyncio.to_thread(
                confirm_manual_upload,
                cid,
                platform=unknown,
                submission_id="receipt",
                upload_task_id=ids[1],
                publish_generation=1,
            )
            with get_session() as db:
                records = db.exec(select(UploadTask).order_by(UploadTask.id)).all()
                assert [(t.status, t.attempts, t.remote_id) for t in records] == [
                    ("success", 1, "douyin" + str(cid)),
                    ("success", 1, "receipt"),
                ]
        elif unknown:
            from app.web.services.publishing import confirm_not_received

            await asyncio.to_thread(confirm_not_received, ids[1], cid, 1, "admin")
            with get_session() as db:
                statuses = db.exec(select(UploadTask.status).order_by(UploadTask.id)).all()
                assert list(statuses) == ["success", "failed_permanent"]
