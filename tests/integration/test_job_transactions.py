from __future__ import annotations

import asyncio
import hashlib
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlmodel import select

from app.clipping.drafts import ClipDraft, input_fingerprint, publication, publish_draft
from app.core.paths import resolve_storage_path
from app.db import job_store
from app.db.entities import FinalClip, HighlightCandidate
from app.db.session import get_session
from app.jobs.context import JobContext
from app.jobs.contracts import JobAttempt, JobCancelled, JobData, JobSuperseded, now_iso
from app.jobs.manager import JobManager


def _job(*, owner: str = "alice", job_type: str = "render", value: int = 1) -> JobData:
    now = now_iso()
    return {
        "version": 1,
        "id": uuid4().hex,
        "type": job_type,
        "label": "事务测试",
        "owner": owner,
        "payload": {"value": value},
        "dedup_key": "same-input",
        "cancellable_while_running": True,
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


@pytest.mark.parametrize("operation", ["candidate_render", "review_rerender"])
def test_retry_rejects_reused_candidate_number(temp_db: None, operation: str) -> None:
    from app.db.entities import HighlightEvent
    from app.web.services.candidates import CandidateInUseError, delete_candidate

    now = datetime.now(UTC)

    def seed(session_id: int) -> int:
        with get_session() as db:
            row = HighlightCandidate(
                session_id=session_id, start_ts=now, end_ts=now, peak_ts=now, dedup_hash=f"test-{session_id}"
            )
            db.add(row)
            db.flush()
            assert row.id is not None
            db.add(HighlightEvent(candidate_id=row.id, session_id=session_id))
            return row.id

    candidate_id = seed(1)
    job = _job(job_type=operation)
    job["payload"] = (
        {"candidate_id": candidate_id, "reviewed_by": "alice"}
        if operation == "candidate_render"
        else {"candidate_id": candidate_id, "start_ts": now.isoformat(), "end_ts": now.isoformat(), "version": "v1"}
    )
    job_store.register(job)
    with pytest.raises(CandidateInUseError):
        delete_candidate(candidate_id)
    attempt = JobAttempt(job["id"], 1)
    job_store.claim(attempt)
    job_store.fail(attempt, "出片失败")
    assert job_store.retry(job["id"], "alice")["attempt"] == 2
    job_store.fail(JobAttempt(job["id"], 2), "出片失败")
    with get_session() as db:
        original = job_store.require_candidate_identity(db, candidate_id)
    delete_candidate(candidate_id)
    assert seed(2) == candidate_id
    pending = _job(job_type=operation)
    pending["id"] = "previous-request"
    pending["payload"] = {**job["payload"], "candidate_identity": original}
    with pytest.raises(job_store.JobConflict, match="候选身份"):
        job_store.register(pending)
    with pytest.raises(ValueError, match="候选身份"):
        job_store.retry(job["id"], "alice")
    assert job_store.get_job(job["id"])["status"] == "failed"
    with get_session() as db:
        assert db.exec(select(HighlightCandidate)).one().status == "pending"
        assert not db.exec(select(FinalClip)).all()


def _context() -> JobContext:
    job = job_store.register(_job())
    job_store.claim(JobAttempt(job["id"], 1))
    return JobContext(job["id"], Event())


def _draft() -> ClipDraft:
    now = datetime.now(UTC)
    with get_session() as db:
        candidate = HighlightCandidate(
            session_id=1,
            start_ts=now,
            end_ts=now,
            peak_ts=now,
            dedup_hash=uuid4().hex,
            status="approved",
        )
        db.add(candidate)
        db.flush()
        assert candidate.id is not None
        return ClipDraft(
            clip=FinalClip(candidate_id=candidate.id, file_path="verified-artifact.mp4"),
            variants=[],
            input_fingerprint=input_fingerprint(db, candidate.id),
        )


def test_result_and_success_rollback_together(temp_db: None) -> None:
    context, draft = _context(), _draft()
    with pytest.raises(OSError, match="写入失败"):
        with context.result_transaction() as db:
            clip = publish_draft(db, draft)
            context.complete(db, {"clip_id": clip.id})
            raise OSError("数据库写入失败")
    with get_session() as db:
        assert db.exec(select(FinalClip)).all() == []
        assert db.get(HighlightCandidate, draft.clip.candidate_id).status == "approved"
    assert job_store.get_job(context.job_id)["status"] == "running"


def test_result_scope_requires_success_in_same_transaction(temp_db: None) -> None:
    context, draft = _context(), _draft()
    with pytest.raises(JobSuperseded):
        with context.result_transaction() as db:
            publish_draft(db, draft)
    with get_session() as db:
        assert db.exec(select(FinalClip)).all() == []


def test_cancel_wins_before_result_publication(temp_db: None) -> None:
    context, draft = _context(), _draft()
    job_store.cancel(context.job_id, "alice")
    with pytest.raises(JobSuperseded):
        with context.result_transaction() as db:
            clip = publish_draft(db, draft)
            context.complete(db, {"clip_id": clip.id})
    with get_session() as db:
        assert db.exec(select(FinalClip)).all() == []
    assert job_store.get_job(context.job_id)["status"] == "cancelling"


def test_published_success_rejects_cancel_and_progress(temp_db: None) -> None:
    context, draft = _context(), _draft()
    with context.result_transaction() as db:
        clip = publish_draft(db, draft)
        context.complete(db, {"clip_id": clip.id})
    before = job_store.get_job(context.job_id)
    with pytest.raises(ValueError, match="已经结束"):
        job_store.cancel(context.job_id, "alice")
    with pytest.raises(JobSuperseded):
        context.report(30, "迟到进度")
    job_store.fail(context.token, "迟到错误")
    assert job_store.get_job(context.job_id) == before


@pytest.mark.parametrize("value", [1, 2])
def test_retry_cannot_duplicate_active_key(temp_db: None, value: int) -> None:
    old = _context()
    job_store.fail(old.token, "操作中断")
    active = job_store.register(_job(value=value))
    with pytest.raises(ValueError, match="活动作业"):
        job_store.retry(old.job_id, "alice")
    assert job_store.get_job(old.job_id)["attempt"] == 1
    with get_session() as db:
        assert list(job_store.iter_active_jobs_in_session(db)) == [active]
    job_store.fail(JobAttempt(active["id"], 1), "已结束")
    assert job_store.retry(old.job_id, "alice")["attempt"] == 2


def test_new_attempt_rejects_all_old_reports(temp_db: None) -> None:
    old = _context()
    job_store.fail(old.token, "当前代次失败")
    renewed = job_store.retry(old.job_id, "alice")
    current = JobAttempt(old.job_id, renewed["attempt"])
    job_store.claim(current)
    with pytest.raises(JobSuperseded):
        job_store.finish(old.token, {"stale": True})
    with pytest.raises(JobSuperseded):
        old.report(90, "旧执行")
    job_store.fail(old.token, "旧错误")
    job_store.finish(current, {"current": True})
    assert job_store.get_job(old.job_id)["result"] == {"current": True}


def test_changed_domain_input_rolls_back_job_and_result(temp_db: None) -> None:
    context, draft = _context(), _draft()
    with get_session() as db:
        candidate = db.get(HighlightCandidate, draft.clip.candidate_id)
        candidate.reason = "人工修改"
        db.add(candidate)
    with pytest.raises(ValueError, match="已改变"):
        with context.result_transaction() as db:
            publish_draft(db, draft)
            context.complete(db, {"clip_id": draft.clip.id})
    with get_session() as db:
        assert db.exec(select(FinalClip)).all() == []
        assert db.get(HighlightCandidate, draft.clip.candidate_id).reason == "人工修改"
    assert job_store.get_job(context.job_id)["status"] == "running"


def test_cancelled_web_render_settles_pipeline_cancellation(temp_db: None, pcm_wav: Path) -> None:
    from app.db.entities import HighlightEvent, RawSegment, SegmentTask
    from app.web.services.candidates import approve_candidate_sync

    candidate_id = _draft().clip.candidate_id
    with get_session() as db:
        db.add(RawSegment(id=1, session_id=1, seq=0, file_path=str(pcm_wav)))
        event = HighlightEvent(candidate_id=candidate_id, session_id=1, segment_id=1)
        db.add(event)
        db.flush()
        pipeline = SegmentTask(
            segment_id=1,
            session_id=1,
            candidate_id=candidate_id,
            event_id=event.id,
            stage="awaiting_review",
            stage_key="stage:1:awaiting_review",
        )
        db.add(pipeline)
        db.flush()
        pipeline_id = pipeline.id
    job = _job(job_type="candidate_render")
    job["payload"] = {"candidate_id": candidate_id, "reviewed_by": "alice"}
    job_store.register(job)
    context = JobContext(job["id"], Event())
    job_store.claim(context.token)
    job_store.cancel(context.job_id, "alice")
    with pytest.raises(JobSuperseded):
        approve_candidate_sync(candidate_id, progress_callback=context.report, job_context=context)
    with get_session() as db:
        pipeline = db.get(SegmentTask, pipeline_id)
        assert pipeline.stage == "cancelled"
        assert pipeline.lease_token is None
        assert db.exec(select(FinalClip)).all() == []
    assert job_store.get_job(context.job_id)["status"] == "cancelling"


@pytest.mark.parametrize("referenced", [False, True])
def test_failed_publication_only_cleans_unreferenced_owned_files(
    temp_db: None, tmp_path: Path, referenced: bool
) -> None:
    output = tmp_path / "current.mp4"
    original = tmp_path / "previous.mp4"
    output.write_bytes(b"current artifact")
    original.write_bytes(b"previous artifact")
    if referenced:
        with get_session() as db:
            db.add(FinalClip(candidate_id=1, file_path=str(output)))
    with pytest.raises(OSError, match="失败"):
        with publication((output,)):
            raise OSError("发布失败")
    assert output.exists() == referenced
    assert original.read_bytes() == b"previous artifact"


@pytest.mark.parametrize("interruption", ["cancel", "shutdown", "job_cancel", "job_superseded"])
def test_draft_cleanup_failure_preserves_cancellation_and_original_error(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    from app.core.cancellation import OperationCancelledError, OperationShutdownError

    output = tmp_path / "pending.mp4"
    output.write_bytes(b"unpublished")
    original = Path.unlink
    error = {
        "cancel": OperationCancelledError("user cancelled"),
        "shutdown": OperationShutdownError("service stopping"),
        "job_cancel": JobCancelled("job cancelled"),
        "job_superseded": JobSuperseded("job replaced"),
    }[interruption]

    def locked_file(path: Path, missing_ok: bool = False) -> None:
        if path == output:
            raise PermissionError("fixture locked draft")
        original(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", locked_file)
    with pytest.raises(type(error)) as caught:
        with publication((output,)):
            raise error
    assert caught.value is error
    assert isinstance(caught.value.__cause__, PermissionError)
    assert "fixture locked draft" in str(caught.value.__cause__)
    assert output.read_bytes() == b"unpublished"


@pytest.mark.parametrize("repeat", range(8))
def test_concurrent_cancel_and_publication_have_one_winner(temp_db: None, repeat: int) -> None:
    context, draft = _context(), _draft()
    barrier = Barrier(2)

    def publish() -> bool:
        barrier.wait(timeout=5)
        try:
            with context.result_transaction() as db:
                clip = publish_draft(db, draft)
                context.complete(db, {"clip_id": clip.id})
        except JobSuperseded:
            return False
        return True

    def cancel() -> bool:
        barrier.wait(timeout=5)
        try:
            job_store.cancel(context.job_id, "alice")
        except ValueError as exc:
            assert str(exc) == "作业已经结束"
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        publication, cancellation = pool.submit(publish), pool.submit(cancel)
        published, cancelled = publication.result(timeout=10), cancellation.result(timeout=10)
    assert published != cancelled
    state = job_store.get_job(context.job_id)
    assert state["status"] == ("succeeded" if published else "cancelling")
    with get_session() as db:
        clips = db.exec(select(FinalClip)).all()
        assert len(clips) == int(published)
        if published:
            assert state["result"] == {"clip_id": clips[0].id}


def test_repeated_rerender_keeps_active_version_only_for_matching_boundary(temp_db: None) -> None:
    from app.db.entities import HighlightEvent

    now = datetime.now(UTC)
    with get_session() as db:
        db.add(HighlightCandidate(id=1, session_id=1, start_ts=now, end_ts=now, peak_ts=now, dedup_hash="rerender"))
        db.flush()
        db.add(HighlightEvent(id=1, candidate_id=1, session_id=1))

    def submit(version: str, end: str = "2026-12-01T10:00:30") -> JobData:
        job = _job(job_type="review_rerender")
        job["payload"] = {"candidate_id": 1, "start_ts": "2026-12-01T10:00:00", "end_ts": end, "version": version}
        return job_store.register(job)

    first = submit("review-1-aaaaaaaa")
    repeated = submit("review-1-bbbbbbbb")
    assert repeated["id"] == first["id"]
    assert repeated["payload"]["version"] == "review-1-aaaaaaaa"
    with pytest.raises(job_store.JobConflict):
        submit("review-1-cccccccc", "2026-12-01T10:00:35")
    job_store.cancel(first["id"], "alice")
    assert submit("review-1-dddddddd")["id"] != first["id"]


def test_legacy_trend_retry_distinguishes_literal_topics_from_old_prefixes(temp_db: None) -> None:
    def request(topic: str, key: str) -> JobData:
        job = _job(job_type="trend_collect")
        job["dedup_key"] = f"trend-collect:{key}"
        job["payload"] = {"topic": topic}
        return job

    old = job_store.register(request("游戏", "游戏"))
    assert job_store.register(request("游戏", "topic:游戏"))["id"] == old["id"]
    job_store.cancel(old["id"], "alice")
    current = job_store.register(request("游戏", "topic:游戏"))
    with pytest.raises(ValueError, match="活动作业"):
        job_store.retry(old["id"], "alice")
    assert job_store.register(request("topic:游戏", "topic:游戏"))["id"] != current["id"]
    literal = job_store.register(request("default", "default"))
    assert job_store.register(request("", "default"))["id"] != literal["id"]


def test_registration_is_atomic_and_scoped_to_owner_and_operation(temp_db: None) -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        registered = list(pool.map(job_store.register, [_job() for _ in range(12)]))
    identifiers = {job["id"] for job in registered}
    assert len(identifiers) == 1
    assert job_store.register(_job(owner="bob"))["id"] not in identifiers
    assert job_store.register(_job(job_type="import"))["id"] not in identifiers
    with pytest.raises(ValueError, match="不同请求"):
        job_store.register(_job(value=2))
    with pytest.raises(PermissionError):
        job_store.cancel(registered[0]["id"], "bob")


async def test_concurrent_first_requests_start_manager_once(temp_db: None) -> None:
    manager = JobManager(max_concurrency=1)
    entered, release = Event(), Event()
    calls: list[str] = []

    def handler(context: JobContext, payload: dict[str, object]) -> dict[str, bool]:
        calls.append(context.job_id)
        entered.set()
        assert release.wait(5)
        return {"ok": True}

    manager.register("render", handler)
    try:
        jobs = await asyncio.gather(
            *(manager.enqueue("render", {}, label="test", owner="alice", dedup_key="same") for _ in range(6))
        )
        assert await asyncio.to_thread(entered.wait, 2)
        assert len({job["id"] for job in jobs}) == 1
        release.set()
        await asyncio.gather(*tuple(manager._tasks.values()))
        assert calls == [jobs[0]["id"]]
        assert job_store.get_job(jobs[0]["id"])["status"] == "succeeded"
    finally:
        release.set()
        await manager.stop()


@pytest.mark.parametrize("operation", ["candidate_render", "review_rerender"])
async def test_web_render_publishes_real_media_copy_and_task_together(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    from app.core.config import settings
    from app.db.entities import ClipVariant, HighlightEvent, LiveRoom, RawSegment, RecordingSession, SegmentTask
    from app.web.services.background_jobs import WebJobManager

    monkeypatch.setattr(settings, "clip_loudnorm", False)
    monkeypatch.setattr(settings, "clip_remove_silence", False)
    monkeypatch.setattr(settings, "clip_preset", "ultrafast")
    source = tmp_path / "source.mp4"
    await asyncio.to_thread(
        subprocess.run,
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
            "4",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    base = datetime.now(UTC)
    with get_session() as db:
        room = LiveRoom(platform="local", input_url="local:test", authorized=True)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status="stopped")
        db.add(session)
        db.flush()
        segment = RawSegment(
            session_id=session.id,
            seq=0,
            file_path=str(source),
            start_ts=base,
            end_ts=base + timedelta(seconds=4),
            duration_s=4,
        )
        candidate = HighlightCandidate(
            session_id=session.id,
            start_ts=base,
            end_ts=base + timedelta(seconds=3),
            peak_ts=base,
            dedup_hash="real-job-render",
            status="approved",
        )
        db.add(segment)
        db.add(candidate)
        db.flush()
        event = HighlightEvent(candidate_id=candidate.id, session_id=session.id, segment_id=segment.id)
        db.add(event)
        db.flush()
        pipeline = SegmentTask(
            segment_id=segment.id,
            session_id=session.id,
            candidate_id=candidate.id,
            event_id=event.id,
            stage="awaiting_review",
            stage_key=f"stage:{segment.id}:awaiting_review",
        )
        db.add(pipeline)
        db.flush()
        candidate_id, pipeline_id = candidate.id, pipeline.id
    manager = WebJobManager()
    payload = (
        {"candidate_id": candidate_id, "reviewed_by": "alice"}
        if operation == "candidate_render"
        else {
            "candidate_id": candidate_id,
            "start_ts": base.isoformat(),
            "end_ts": (base + timedelta(seconds=3)).isoformat(),
            "version": "review",
        }
    )
    try:
        job = await manager.enqueue(operation, payload, label="真实媒体", owner="alice")
        await asyncio.wait_for(asyncio.gather(*tuple(manager._tasks.values())), timeout=60)
        state = job_store.get_job(job["id"])
        assert state["status"] == "succeeded", state["error"]
        with get_session() as db:
            clip = db.exec(select(FinalClip)).one()
            assert state["result"]["clip_id"] == clip.id
            assert clip.title and clip.tags_json and clip.status == "reviewing"
            assert resolve_storage_path(clip.file_path).stat().st_size > 0
            assert clip.duration_s == pytest.approx(3, abs=0.2)
            if operation == "candidate_render":
                assert db.get(SegmentTask, pipeline_id).stage == "rendered"
                variants = db.exec(select(ClipVariant)).all()
                assert len(variants) >= 4
                assert all(resolve_storage_path(variant.file_path).is_file() for variant in variants)
    finally:
        await manager.stop()


def test_staged_export_rolls_back_only_its_own_output(temp_db: None) -> None:
    from app.clipping.drafts import staged_export
    from app.core.paths import session_clips_dir

    output = session_clips_dir(1) / "chronicle_test.mp4"
    with pytest.raises(RuntimeError, match="事务失败"):
        with staged_export(output, ".chronicle-") as (staged, publish):
            staged.write_bytes(b"draft")
            assert not output.exists()
            publish()
            assert output.read_bytes() == b"draft"
            raise RuntimeError("事务失败")
    assert not output.exists() and not staged.parent.exists()
    with pytest.raises(FileExistsError):
        with staged_export(output, ".collection-") as (staged, publish):
            staged.write_bytes(b"draft")
            output.write_bytes(b"existing")
            publish()
    assert output.read_bytes() == b"existing" and not staged.parent.exists()


@pytest.mark.parametrize(
    ("publication_state", "titles"),
    [
        ("current", None),
        ("silent_first", None),
        ("auto_cards", None),
        ("auto_cards", ["", "  "]),
        ("renamed", None),
        ("cancelled", None),
        ("changed", None),
        ("current", ["100% %{foo}", ""]),
        ("current", ["", "title"]),
    ],
)
def test_collection_real_media_publication_checks_cancellation_and_inputs(
    temp_db: None, tmp_path: Path, publication_state: str, titles: list[str] | None
) -> None:
    from app.core.config import settings
    from app.core.paths import clips_dir
    from app.db.entities import ClipVariant, HighlightEvent, HighlightTopic, LiveRoom, RecordingSession, Topic
    from app.pipeline.collection import render_collection

    source = tmp_path / "source.mp4"
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x90:r=5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000",
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    silent = tmp_path / "silent.mp4"
    if publication_state == "silent_first":
        subprocess.run(
            [settings.ffmpeg_path, "-v", "error", "-i", str(source), "-c:v", "copy", "-an", str(silent)],
            check=True,
            timeout=30,
        )
    event_ids, candidate_ids = [], []
    base = datetime.now(UTC)
    with get_session() as db:
        room = LiveRoom(platform="local", input_url="local:collection", authorized=True)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status="stopped")
        db.add(session)
        db.flush()
        topic = Topic(session_id=session.id, title="真实合集")
        db.add(topic)
        db.flush()
        topic_id = topic.id
        for index in range(2):
            candidate = HighlightCandidate(
                session_id=session.id,
                start_ts=base,
                end_ts=base + timedelta(seconds=2),
                peak_ts=base,
                dedup_hash=f"collection-{index}",
                status="approved",
            )
            db.add(candidate)
            db.flush()
            candidate_ids.append(candidate.id)
            event = HighlightEvent(candidate_id=candidate.id, session_id=session.id)
            db.add(event)
            db.flush()
            event_ids.append(event.id)
            db.add(HighlightTopic(event_id=event.id, topic_id=topic_id, sort_order=index))
            media = silent if publication_state == "silent_first" and index == 0 else source
            db.add(
                FinalClip(
                    candidate_id=candidate.id, file_path=str(media), title="Chapter", duration_s=2, status="generated"
                )
            )
    context = _context()

    def report(progress: int, message: str) -> None:
        if progress == 90:
            assert not list(clips_dir().glob("session_*/collection_*.mp4"))
            assert len(list(clips_dir().glob(f"session_*/.collection-{context.token.export_id}-*/result.mp4"))) == 1
            if publication_state == "cancelled":
                job_store.cancel(context.job_id, "alice")
            elif publication_state == "renamed":
                with get_session() as db:
                    link = db.exec(select(HighlightTopic).where(HighlightTopic.event_id == event_ids[0])).one()
                    link.chapter_title = "已更新章节"
                    db.add(link)
            elif publication_state == "changed":
                with get_session() as db:
                    candidate = db.get(HighlightCandidate, candidate_ids[0])
                    candidate.reason = "人工更新"
                    db.add(candidate)
        context.report(progress, message)

    def render() -> ClipVariant | None:
        return render_collection(
            topic_id,
            event_ids,
            chapter_titles=titles,
            include_chapter_cards=titles is not None or publication_state in {"auto_cards", "renamed"},
            progress_callback=report,
            job_context=context,
        )

    published = publication_state in {"current", "silent_first", "auto_cards"}
    if published:
        result = render()
        assert result is not None and resolve_storage_path(result.file_path).stat().st_size > 0
        assert result.duration_s == pytest.approx(
            8 if publication_state == "auto_cards" else 6 if titles else 4, abs=0.3
        )
        assert result.resolution == "160x90"
        output = resolve_storage_path(result.file_path)
        if publication_state == "silent_first":
            audio = subprocess.run(
                [
                    settings.ffmpeg_path,
                    "-v",
                    "error",
                    "-i",
                    str(output),
                    "-map",
                    "0:a:0",
                    "-ac",
                    "1",
                    "-ar",
                    "8000",
                    "-f",
                    "u8",
                    "-",
                ],
                capture_output=True,
                check=True,
                timeout=30,
            ).stdout
            assert max(audio[4000:12000]) <= 129
            assert max(audio[20000:28000]) > 132
        with output.open("rb") as stream:
            assert result.file_hash == hashlib.file_digest(stream, "sha256").hexdigest()[:16]
        if titles and publication_state == "current":
            assert not list(output.parent.glob("chapter*"))
            samples = subprocess.run(
                [
                    settings.ffmpeg_path,
                    "-v",
                    "error",
                    "-i",
                    str(output),
                    "-map",
                    "0:a:0",
                    "-ac",
                    "1",
                    "-ar",
                    "8000",
                    "-f",
                    "u8",
                    "-",
                ],
                capture_output=True,
                check=True,
                timeout=30,
            ).stdout
            for index in range(3):
                start = (index * 2 * 8000) + 4000
                window = samples[start : start + 8000]
                assert len(window) == 8000
                assert (max(window) - min(window) <= 2) == (index == (0 if titles[0] else 1))
    else:
        with pytest.raises(JobSuperseded if publication_state == "cancelled" else ValueError):
            render()
        assert not list(clips_dir().rglob("collection_*.mp4"))
    state = job_store.get_job(context.job_id)
    assert state["status"] == (
        "succeeded"
        if published
        else {"cancelled": "cancelling", "changed": "running", "renamed": "running"}[publication_state]
    )
    with get_session() as db:
        variants = db.exec(select(ClipVariant)).all()
        assert len(variants) == int(published)
        assert db.get(Topic, topic_id).is_collection == published
        assert len(db.exec(select(FinalClip)).all()) == len(candidate_ids) + int(published)
        if variants:
            assert state["result"]["variant_id"] == variants[0].id
            clip = db.get(FinalClip, state["result"]["clip_id"])
            assert clip.file_path == variants[0].file_path and clip.status == "reviewing"
            assert (clip.width, clip.height, clip.duration_s) == (160, 90, variants[0].duration_s)
            chapters = state["result"]["chapters"]
            assert [entry["event_id"] for entry in chapters] == event_ids
            assert chapters[0]["start_s"] == 0
            first_card = publication_state == "auto_cards" or (titles and titles[0].strip())
            assert chapters[1]["start_s"] == pytest.approx(4 if first_card else 2, abs=0.1)
        for candidate_id in candidate_ids:
            assert db.get(HighlightCandidate, candidate_id).status == "approved"
    assert source.stat().st_size > 0
