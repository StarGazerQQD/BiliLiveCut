from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlmodel import select

from app.core import settings_store
from app.core.config import Settings, settings
from app.db import job_store
from app.db.entities import (
    AppSetting,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    LiveRoom,
    RawSegment,
    RecordingSession,
    SegmentTask,
    UploadTask,
)
from app.db.session import get_session
from app.notify import _flash, delivery
from app.pipeline.workers.analyze import _get_or_create_candidate, _get_or_create_event
from app.publishing import uploader
from app.web.services._flash import check_request, offer
from app.web.services.background_jobs import WebJobManager

if TYPE_CHECKING:
    from pytest import MonkeyPatch

    from app.jobs.contracts import JobData


@pytest.fixture
def flash(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "notify_enabled", True)
    monkeypatch.setattr(settings, "notify_flash_enabled", True)
    monkeypatch.setattr(settings, "notify_flash_origin", "https://review.example.org")
    monkeypatch.setattr(settings, "notify_flash_telegram_token", "123:unit-test")
    monkeypatch.setattr(settings, "notify_flash_telegram_chat", "-100")
    monkeypatch.setattr(settings, "clip_loudnorm", False)
    monkeypatch.setattr(settings, "clip_remove_silence", False)
    monkeypatch.setattr(settings, "clip_preset", "ultrafast")
    monkeypatch.setattr(settings, "biliup_upload_cmd", 'biliup upload "{file}"')
    settings_store.set_bool("biliup_enabled", True)
    monkeypatch.setattr(delivery, "_accepting", False)


def _source(tmp_path: Path) -> Path:
    path = tmp_path / "recording.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x90:r=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000",
            "-t",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path


def _seed(
    source: Path,
    *,
    score: float = 0.9,
    status: str = "recording",
    reanalysis: bool = False,
    linked: bool = True,
    rollback: bool = False,
) -> int:
    start = datetime.now(UTC) - timedelta(seconds=24)
    end = start + timedelta(seconds=22)
    with get_session() as db:
        room = LiveRoom(input_url="flash", room_id=777, authorized=True)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status=status, started_at=start)
        db.add(session)
        db.flush()
        segment = RawSegment(
            session_id=session.id, seq=0, file_path=str(source), start_ts=start, end_ts=end, duration_s=22
        )
        db.add(segment)
        db.flush()
        task = SegmentTask(
            session_id=session.id,
            segment_id=segment.id,
            stage="analyzing",
            context_json='{"reanalysis":{}}' if reanalysis else None,
        )
        db.add(task)
        db.flush()
        assert session.id is not None
        c = _get_or_create_candidate(
            db,
            "flash-id",
            session.id,
            start + timedelta(seconds=11),
            start,
            end,
            score,
            0,
            score,
            "{}",
            "test",
            "pending",
            live_task=task,
        )
        assert c.id is not None
        cid = c.id
        event_id = _get_or_create_event(
            db, cid, session.id, start, end, score, 0, score, "{}", "test", segment_id=segment.id
        )
        if linked:
            task.candidate_id, task.event_id, task.stage = cid, event_id, "awaiting_review"
        else:
            task.stage = "completed"
        db.add(task)
        db.flush()
        if rollback:
            db.rollback()
    return cid


@pytest.mark.parametrize(
    ("score", "status", "reanalysis", "rollback"),
    [
        (0.899, "recording", False, False),
        (0.98, "stopped", False, False),
        (0.98, "recording", True, False),
        (0.98, "recording", False, True),
    ],
)
def test_uncommitted_or_ineligible_candidates_are_not_notified(
    flash: None, tmp_path: Path, score: float, status: str, reanalysis: bool, rollback: bool
) -> None:
    _seed(tmp_path / "not-opened", score=score, status=status, reanalysis=reanalysis, rollback=rollback)
    with get_session() as db:
        assert not db.exec(select(AppSetting).where(AppSetting.key_prefix(_flash._PREFIX))).all()


class _Receiver:
    requests: list[tuple[str, str, dict[str, object]]]

    def __init__(self, host: str, *args: object, **kwargs: object) -> None:
        self.host = host
        self.status = 200

    def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
        assert method == "POST"
        self.requests.append((self.host, path, json.loads(body)))

    def getresponse(self) -> _Receiver:
        return self

    def read(self, limit: int) -> bytes:
        return {
            "127.0.0.1": b'{"status":"ok","retcode":0}',
            "discord.com": b'{"id":"123"}',
            "api.telegram.org": b'{"ok":true}',
            "api.day.app": b'{"code":200}',
        }[self.host]

    def close(self) -> None:
        pass


@pytest.mark.parametrize("shutdown", [False, True])
def test_interrupted_preview_preserves_channel_and_retry_budget(flash: None, tmp_path: Path, shutdown: bool) -> None:
    from app.core.cancellation import cancellation_scope, shutdown_event
    from app.core.process_control import ProcessCancelledError

    cid = _seed(tmp_path / "input.mp4")
    key = _flash._PREFIX + str(cid)
    with get_session() as db:
        saved = db.get_one(AppSetting, key).value

    def interrupted() -> bool:
        raise ProcessCancelledError("媒体命令中断")

    if shutdown:
        shutdown_event.set()
    try:
        with cancellation_scope(interrupted):
            assert not _flash._deliver(key)
    finally:
        shutdown_event.clear()
    with get_session() as db:
        assert db.get_one(AppSetting, key).value == saved


def test_real_preview_and_channel_receipts_are_consumed_once(
    flash: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "notify_flash_qq_token", "testing")
    monkeypatch.setattr(settings, "notify_flash_qq_group", "333")
    monkeypatch.setattr(settings, "notify_flash_discord_secret", "https://discord.com/api/webhooks/123/test")
    monkeypatch.setattr(settings, "notify_flash_bark_token", "device")
    monkeypatch.setattr(_flash, "HTTPSConnection", _Receiver)
    monkeypatch.setattr(_flash, "HTTPConnection", _Receiver)
    _Receiver.requests = []
    cid = _seed(_source(tmp_path))
    key = _flash._PREFIX + str(cid)
    assert _flash._deliver(key)
    assert not _flash._deliver(key)
    assert {r[0] for r in _Receiver.requests} == {"127.0.0.1", "discord.com", "api.telegram.org", "api.day.app"}
    assert len(_Receiver.requests) == 4
    for _, _, body in _Receiver.requests:
        assert f"https://review.example.org/review/{cid}?flash=1" in json.dumps(body)
        assert "unit-test" not in json.dumps(body)
    assert len(list(tmp_path.rglob("review_previews/*.mp4"))) == 1


@pytest.mark.parametrize(
    "origin",
    ["https://actor@sample.org", "http://example.org", "https://example.org/?auth=unsafe", "https://example.org:99999"],
)
def test_rejects_untrusted_origins(origin: str) -> None:
    with pytest.raises(ValidationError):
        Settings(notify_flash_origin=origin)


def test_confirmation_requires_admin_current_revision_and_live_source(
    flash: None, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.web import main

    cid = _seed(_source(tmp_path))
    monkeypatch.setattr(main, "_ADMIN_PASSWORD", "admin-pass")
    monkeypatch.setattr(main, "_REVIEWER_PASSWORDS", {"alice": "alice-pass"})
    admin = ("admin", "admin-pass")
    reviewer = ("alice", "alice-pass")
    path = f"/review/api/{cid}"
    with TestClient(main.app) as client:
        revision = client.get(path, auth=admin).json()["candidate"]["flash_revision"]
        assert "flash_revision" not in client.get(path, auth=reviewer).json()["candidate"]
        assert client.post(path + "/flash", auth=reviewer, json={"revision": revision}).status_code == 403
        with get_session() as db:
            event = db.exec(select(HighlightEvent)).one()
            event.adjusted_start_ts = event.raw_start_ts + timedelta(seconds=5)
            db.add(event)
        assert client.post(path + "/flash", auth=admin, json={"revision": revision}).status_code == 409
        settings_store.set_bool("biliup_enabled", False)
        assert "flash_revision" not in client.get(path, auth=admin).json()["candidate"]
        assert not job_store.list_jobs()


@pytest.mark.parametrize("invalid", ["window", "receiver", "disabled"])
def test_stale_destinations_and_short_windows_are_discarded(
    flash: None, tmp_path: Path, monkeypatch: MonkeyPatch, invalid: str
) -> None:
    monkeypatch.setattr(_flash, "HTTPSConnection", _Receiver)
    _Receiver.requests = []
    cid = _seed(_source(tmp_path))
    with get_session() as db:
        if invalid == "window":
            event = db.exec(select(HighlightEvent)).one()
            event.adjusted_start_ts = event.raw_end_ts - timedelta(seconds=1)
            db.add(event)
        elif invalid == "receiver":
            db.add(AppSetting(key="notify_flash_telegram_chat", value="-999"))
        else:
            db.add(AppSetting(key="notify_flash_enabled", value="false"))
    key = _flash._PREFIX + str(cid)
    assert not _flash._deliver(key)
    assert not _Receiver.requests
    with get_session() as db:
        assert db.get(AppSetting, key) is None


def _render_job(cid: int, kind: str, owner: str = "admin") -> JobData:
    from tests.integration.test_job_transactions import _job

    job = _job(job_type=kind, owner=owner)
    if kind == "flash_publish":
        with get_session() as db:
            revision = offer(db, db.get_one(HighlightCandidate, cid), db.exec(select(HighlightEvent)).one())
        assert revision
        job["payload"] = {"candidate_id": cid, "revision": revision}
        job["cancellable_while_running"] = False
    elif kind == "candidate_render":
        job["payload"] = {"candidate_id": cid, "reviewed_by": owner}
    else:
        job["payload"] = {"candidate_id": cid, "start_ts": None, "end_ts": None, "version": "v1"}
    return job


@pytest.mark.parametrize("kind", ["candidate_render", "review_rerender", "flash_publish"])
def test_flash_registration_and_retry_exclude_other_owners(flash: None, tmp_path: Path, kind: str) -> None:
    from app.jobs.contracts import JobAttempt

    cid = _seed(tmp_path / "input.mp4", linked=False)
    first = job_store.register(_render_job(cid, kind, "alice"))
    second = _render_job(cid, "flash_publish")
    with pytest.raises(job_store.JobConflict, match="闪切"):
        job_store.register(second)
    job_store.fail(JobAttempt(first["id"], 1), "中断")
    same = _render_job(cid, "flash_publish")
    job_store.register(second)
    assert job_store.register(same)["id"] == second["id"]
    with pytest.raises(job_store.JobConflict, match="闪切"):
        job_store.register(_render_job(cid, kind, "bob"))
    with pytest.raises(job_store.JobConflict, match="闪切"):
        job_store.retry(first["id"], "alice")
    job_store.fail(JobAttempt(second["id"], 1), "中断")
    assert job_store.retry(first["id"], "alice")["attempt"] == 2


@pytest.mark.parametrize("action", ["adjust", "rerender", "undo"])
def test_active_flash_blocks_review_edits(flash: None, tmp_path: Path, monkeypatch: MonkeyPatch, action: str) -> None:
    from app.web import main
    from app.web.services.review_workflow import push_history

    cid = _seed(tmp_path / "input.mp4", linked=False)
    monkeypatch.setattr(main, "_ADMIN_PASSWORD", "admin-pass")
    with TestClient(main.app) as client:
        with get_session() as db:
            event = db.exec(select(HighlightEvent)).one()
            push_history(db, event, db.get_one(HighlightCandidate, cid), action="adjust_boundary", actor="admin")
            saved = event.features_json
        job_store.register(_render_job(cid, "flash_publish"))
        payload = {"adjust_s": 1, "side": "start"} if action == "adjust" else None
        result = client.post(f"/review/api/{cid}/{action}", auth=("admin", "admin-pass"), json=payload)
        assert result.status_code == 409 and "闪切" in result.text
        with get_session() as db:
            assert db.exec(select(HighlightEvent)).one().features_json == saved


@pytest.mark.parametrize("running", [False, True])
def test_flash_blocks_claim_draft_and_candidate_rejection(
    flash: None, tmp_path: Path, monkeypatch: MonkeyPatch, running: bool
) -> None:
    from app.jobs.contracts import JobAttempt
    from app.web import main

    cid = _seed(tmp_path / "input.mp4", linked=True)
    monkeypatch.setattr(main, "_ADMIN_PASSWORD", "admin-pass")
    admin = ("admin", "admin-pass")
    with TestClient(main.app) as client:
        job = job_store.register(_render_job(cid, "flash_publish"))
        if running:
            job_store.claim(JobAttempt(job["id"], 1))
        with get_session() as db:
            event = db.exec(select(HighlightEvent)).one()
            saved = event.features_json, event.review_status, db.get_one(HighlightCandidate, cid).status
        path = f"/review/api/{cid}"
        for result in (
            client.post(path + "/claim", json={}, auth=admin),
            client.post(path + "/release", auth=admin),
            client.put(path + "/draft", json={"reason": "草稿"}, auth=admin),
            client.post(f"/api/candidates/{cid}/reject", auth=admin),
        ):
            assert result.status_code == 409 and "闪切" in result.text
        batch = client.post("/api/candidates/batch", json={"action": "reject", "candidate_ids": [cid]}, auth=admin)
        assert batch.status_code == 200 and not batch.json()["success"]
        assert "闪切" in batch.json()["failed"][0]["error"]
        with get_session() as db:
            event = db.exec(select(HighlightEvent)).one()
            assert (event.features_json, event.review_status, db.get_one(HighlightCandidate, cid).status) == saved
            assert db.exec(select(SegmentTask)).one().stage == "awaiting_review"


@pytest.mark.parametrize("stage", ["awaiting_review", "rendering", "failed"])
def test_flash_reserves_segment_task_until_job_ends(flash: None, tmp_path: Path, stage: str) -> None:
    from app.jobs.contracts import JobAttempt
    from app.pipeline.task_worker import cancel_task, retry_task
    from app.web.services.rooms import _cancel_pending_tasks

    cid = _seed(tmp_path / "input.mp4")
    job = job_store.register(_render_job(cid, "flash_publish"))
    attempt = JobAttempt(job["id"], 1)
    if stage != "awaiting_review":
        job_store.claim(attempt)
    with get_session() as db:
        task = db.exec(select(SegmentTask)).one()
        task.stage = stage
        if stage == "rendering":
            task.claimed_by, task.lease_token = "flash", "active"
        tid, sid = task.id, task.session_id
    assert not cancel_task(tid)
    assert not retry_task(tid)
    assert _cancel_pending_tasks(sid) == 0
    with get_session() as db:
        task = db.get_one(SegmentTask, tid)
        assert task.stage == stage
        if stage == "rendering":
            assert (task.claimed_by, task.lease_token) == ("flash", "active")
    job_store.fail(attempt, "中断")
    assert retry_task(tid) if stage == "failed" else cancel_task(tid)


@pytest.mark.parametrize(
    "kind", ["candidate_render", "review_rerender", "flash_publish", "editorial_reanalysis", "collection_render"]
)
def test_retranscribe_blocks_active_jobs_without_task_link(flash: None, tmp_path: Path, kind: str) -> None:
    from app.db.entities import Transcript
    from app.web.main import app
    from tests.integration.test_job_transactions import _job

    cid = _seed(tmp_path / "input.mp4", linked=False)
    with get_session() as db:
        task = db.exec(select(SegmentTask)).one()
        transcript = Transcript(segment_id=task.segment_id, final_text="原文")
        db.add(transcript)
        db.flush()
        tid, sid = transcript.id, task.session_id
        eid = db.exec(select(HighlightEvent.id)).one()
    with TestClient(app) as client:
        if kind == "editorial_reanalysis":
            job = _job(job_type=kind)
            job["payload"] = {"session_id": sid, "targets": []}
        elif kind == "collection_render":
            job = _job(job_type=kind)
            job["payload"] = {"topic_id": 1, "event_ids": [eid], "chapter_titles": [], "include_chapter_cards": False}
        else:
            job = _render_job(cid, kind)
        job_store.register(job)
        response = client.post(f"/api/transcripts/{tid}/retranscribe")
        assert response.status_code == 409 and "作业" in response.text
    with get_session() as db:
        assert db.get_one(Transcript, tid).final_text == "原文"
        assert db.exec(select(HighlightEvent)).one().candidate_id == cid


def test_active_flash_protects_clip_before_upload_exists(flash: None, tmp_path: Path) -> None:
    from app.jobs.contracts import JobAttempt
    from app.pipeline.rejection import publication_protected
    from app.web.services.candidates import approve_candidate_sync
    from app.web.services.clips import ClipConflict, publish_clip
    from app.web.services.publishing import manual_confirmation_records

    cid = _seed(tmp_path / "input.mp4", linked=False)
    job = job_store.register(_render_job(cid, "flash_publish"))
    attempt = JobAttempt(job["id"], 1)
    job_store.claim(attempt)
    with pytest.raises(RuntimeError, match="闪切"):
        approve_candidate_sync(cid)
    with get_session() as db:
        clip = FinalClip(candidate_id=cid, file_path="peak.mp4", status="generated")
        db.add(clip)
        db.flush()
        assert clip.id
        clip_id = clip.id
        assert publication_protected(db, clip)
        assert publication_protected(db, clip, flash_attempt=JobAttempt(job["id"], 2))
        assert not publication_protected(db, clip, flash_attempt=attempt)
        with pytest.raises(ClipConflict, match="闪切"):
            manual_confirmation_records(db, clip_id, None)
    with pytest.raises(ClipConflict):
        publish_clip(clip_id)
    job_store.fail(attempt, "中断")
    with get_session() as db:
        assert not publication_protected(db, db.get_one(FinalClip, clip_id))


def test_flash_blocks_scheduling_and_upload_claims_until_job_ends(
    flash: None, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.clipping.drafts import input_fingerprint
    from app.db.entities import UploadAttempt, UploadStatus
    from app.jobs.contracts import JobAttempt
    from app.pipeline.workers.publish import prepare_upload_attempt
    from app.publishing.scheduler import PublishPlan, ScheduleConflict, schedule
    from tests.integration.test_job_transactions import _job
    from tests.integration.test_publish_schedule import _clip

    clip_id = _clip(pcm_wav, monkeypatch)
    with get_session() as db:
        cid = db.get_one(FinalClip, clip_id).candidate_id
        job = _job(job_type="flash_publish")
        job["payload"] = {"candidate_id": cid, "revision": input_fingerprint(db, cid)}
    job_store.register(job)
    token = JobAttempt(job["id"], 1)
    job_store.claim(token)
    plan = PublishPlan(
        clips=[clip_id], targets=["biliup"], times=[datetime.now(UTC) + timedelta(hours=1)], confirm=True
    )
    with pytest.raises(ScheduleConflict, match="闪切"):
        schedule(plan, "admin")
    with get_session() as db:
        assert not db.exec(select(UploadTask)).all()
        manual = UploadTask(clip_id=clip_id, uploader="manual")
        remote = UploadTask(clip_id=clip_id, uploader="biliup")
        db.add_all([manual, remote])
        db.flush()
        assert manual.id and remote.id
        local_id, remote_id = manual.id, remote.id
    with pytest.raises(ValueError, match="闪切"):
        uploader.process_upload_task(local_id)
    assert "闪切" in prepare_upload_attempt(remote_id, "cli")["error"]
    with get_session() as db:
        assert not db.exec(select(UploadAttempt)).all()
        assert all(t.status == UploadStatus.QUEUED and t.attempts == 0 for t in db.exec(select(UploadTask)))


@pytest.mark.parametrize("expired", [False, True])
def test_admin_can_take_over_only_current_automatic_approval(
    flash: None, pcm_wav: Path, monkeypatch: MonkeyPatch, expired: bool
) -> None:
    from threading import Event

    from app.analysis.editorial_review_sources import media_validation_scope
    from app.db.entities import SessionStatus, TaskStatus
    from app.jobs.context import JobContext
    from app.pipeline.scheduler import advance_approved
    from app.web.services._flash import FlashApproval
    from app.web.services.review_workflow import has_flash_review
    from tests.approval_fixtures import seed_automatic_task

    stage = TaskStatus.APPROVED_WAITING_RENDER if expired else TaskStatus.APPROVED
    tid = seed_automatic_task(pcm_wav, monkeypatch, stage=stage)
    with get_session() as db:
        task = db.get_one(SegmentTask, tid)
        cid = task.candidate_id
        assert cid
        db.get_one(HighlightCandidate, cid).highlight_score = 0.95
        db.get_one(RecordingSession, task.session_id).status = SessionStatus.RECORDING
        db.exec(select(LiveRoom)).one().auto_approve = True
    job = job_store.register(_render_job(cid, "flash_publish"))
    ctx = JobContext(job["id"], Event())
    advance_approved()
    with get_session() as db:
        assert db.get_one(SegmentTask, tid).stage == stage
    job_store.claim(ctx.token)
    approval = FlashApproval(ctx, str(job["payload"]["revision"]))
    if expired:
        pcm_wav.unlink()
    with media_validation_scope(task_id=tid), get_session() as db:
        event = db.exec(select(HighlightEvent)).one()
        task = db.get_one(SegmentTask, tid)
        if expired:
            with pytest.raises(ValueError, match="自动批准已失效"):
                approval.prepare(db, event, task, "admin")
        else:
            approval.prepare(db, event, task, "admin")
        assert has_flash_review(event, db.get_one(HighlightCandidate, cid)) is not expired


@pytest.mark.parametrize("legacy", [False, True])
def test_peak_trim_does_not_train_room_padding(flash: None, tmp_path: Path, legacy: bool) -> None:
    from app.analysis.editorial_samples import assign
    from app.clipping._preview import peak_window
    from app.db.entities import ReviewStatus
    from app.web.services._review_triage import suggestions
    from app.web.services.review_workflow import FLASH_REASON, has_flash_review, push_history

    cid = _seed(tmp_path / "input.mp4", linked=False)
    with get_session() as db:
        c = db.get_one(HighlightCandidate, cid)
        sid = c.session_id
        rid = db.get_one(RecordingSession, sid).room_id
        assign(db, sid, "tuning")
        for index in range(3):
            candidate = HighlightCandidate(
                session_id=sid, peak_ts=c.peak_ts, start_ts=c.start_ts, end_ts=c.end_ts, dedup_hash=f"peak-{index}"
            )
            db.add(candidate)
            db.flush()
            event = HighlightEvent(
                candidate_id=candidate.id, session_id=sid, raw_start_ts=c.start_ts, raw_end_ts=c.end_ts
            )
            db.add(event)
            db.flush()
            event.adjusted_start_ts = c.start_ts + timedelta(seconds=1)
            push_history(db, event, candidate, action="submit_review" if legacy else "flash_publish", actor="admin")
            event.adjusted_start_ts, event.adjusted_end_ts = peak_window(candidate, event)
            event.review_reason = FLASH_REASON
            event.review_status = ReviewStatus.APPROVED_SOLO
            event.review_by = "admin"
    with get_session() as db:
        samples = db.exec(select(HighlightEvent).where(HighlightEvent.review_by == "admin")).all()
        assert len(samples) == 3
        assert all(has_flash_review(item, db.get_one(HighlightCandidate, item.candidate_id)) for item in samples)
        assert suggestions(db, rid) == []


def test_returned_legacy_approval_without_subtitles_does_not_reopen_flash(flash: None, tmp_path: Path) -> None:
    from app.db.entities import CandidateStatus, ReviewStatus, TaskStatus
    from app.pipeline.scheduler import advance_approved

    cid = _seed(tmp_path / "input.mp4")
    with get_session() as db:
        candidate = db.get_one(HighlightCandidate, cid)
        candidate.status = CandidateStatus.APPROVED
        event = db.exec(select(HighlightEvent)).one()
        event.review_status = ReviewStatus.APPROVED_SOLO
        task = db.exec(select(SegmentTask)).one()
        task.stage = TaskStatus.APPROVED_WAITING_RENDER
        db.flush()
        assert offer(db, candidate, event)
    advance_approved()
    with get_session() as db:
        event = db.exec(select(HighlightEvent)).one()
        assert event.review_status == ReviewStatus.PENDING
        assert offer(db, db.get_one(HighlightCandidate, cid), event) is None


def test_flash_offer_distinguishes_automatic_shortlist_from_queued_render(flash: None, tmp_path: Path) -> None:
    from app.db.entities import CandidateStatus, ReviewStatus, TaskStatus

    cid = _seed(tmp_path / "input.mp4")
    with get_session() as db:
        db.exec(select(LiveRoom)).one().auto_approve = True
        candidate = db.get_one(HighlightCandidate, cid)
        candidate.status = CandidateStatus.APPROVED
        event = db.exec(select(HighlightEvent)).one()
        assert event.review_status == ReviewStatus.PENDING
        assert offer(db, candidate, event)
        event.review_status = ReviewStatus.APPROVED_SOLO
        task = db.exec(select(SegmentTask)).one()
        task.stage = TaskStatus.QUEUED_FOR_RENDER
        db.flush()
        assert offer(db, candidate, event) is None


@pytest.mark.parametrize("linked", [True, False])
async def test_confirmed_peak_renders_and_publishes_exactly_once(
    flash: None, tmp_path: Path, monkeypatch: MonkeyPatch, linked: bool
) -> None:
    sent: list[list[str]] = []

    def send(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        sent.append(args)
        return subprocess.CompletedProcess(args, 0, b"BV12345678901", b"")

    monkeypatch.setattr(uploader, "run_cancellable", send)
    monkeypatch.setattr(settings, "clip_remove_silence", True)
    cid = _seed(_source(tmp_path), linked=linked)
    with get_session() as db:
        revision = offer(db, db.exec(select(HighlightCandidate)).one(), db.exec(select(HighlightEvent)).one())
    assert revision
    identity = check_request(cid, revision, "admin")
    manager = WebJobManager()
    try:
        job = await manager.enqueue(
            "flash_publish",
            {"candidate_id": cid, "candidate_identity": identity, "revision": revision},
            owner="admin",
            label="闪切",
            cancellable_while_running=False,
        )
        await asyncio.wait_for(asyncio.gather(*tuple(manager._tasks.values())), timeout=60)
        state = job_store.get_job(job["id"])
        assert state and state["status"] == "succeeded", state and state["error"]
        assert len(sent) == 1
        with get_session() as db:
            clip = db.exec(select(FinalClip)).one()
            assert clip.duration_s == pytest.approx(16, abs=0.25)
            assert clip.status == "published"
            event = db.exec(select(HighlightEvent)).one()
            assert (event.adjusted_end_ts - event.adjusted_start_ts).total_seconds() == 16
            if linked:
                from app.pipeline.approval import automatic_publish_error

                assert "禁止自动投稿" in automatic_publish_error(db, db.exec(select(SegmentTask)).one())
            assert db.exec(select(UploadTask)).one().clip_id == clip.id
            from app.publishing._flash import flash_source_matches
            from app.publishing.execution import UploadFile

            proof = UploadFile.inspect(clip.file_path).fingerprint(clip)
            assert flash_source_matches(db, state, clip.id, proof)
            assert not flash_source_matches(db, state, clip.id, "0" * 64)
            db.add(AppSetting(key="notify_flash_enabled", value="false"))
            db.flush()
            assert not flash_source_matches(db, state, clip.id, proof)
            assert offer(db, db.exec(select(HighlightCandidate)).one(), db.exec(select(HighlightEvent)).one()) is None
            if not linked:
                from app.web.services.review_workflow import MAX_HISTORY, has_flash_review, push_history

                candidate = db.get_one(HighlightCandidate, cid)
                assert has_flash_review(event, candidate)
                for _ in range(MAX_HISTORY):
                    push_history(db, event, candidate, action="save_draft", actor="admin")
                assert not has_flash_review(event, candidate)
        from app.web.services.candidates import approve_candidate_sync

        with pytest.raises(job_store.JobConflict, match="闪切"):
            job_store.register(_render_job(cid, "candidate_render"))
        with pytest.raises(RuntimeError, match="闪切"):
            approve_candidate_sync(cid)
        with get_session() as db:
            assert db.exec(select(FinalClip)).one().id == clip.id
        assert len(sent) == 1
    finally:
        await manager.stop()
