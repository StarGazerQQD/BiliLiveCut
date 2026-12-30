"""离线录播导入的实际分段、原子发布、恢复和 API 边界。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pytest import MonkeyPatch
from sqlmodel import select

from app.core.paths import resolve_storage_path
from app.db.entities import AppSetting, Danmaku, LiveRoom, RawSegment, RecordingSession, SegmentTask
from app.db.import_records import ImportRecord
from app.db.session import get_session
from app.jobs.context import JobContext
from app.jobs.contracts import JobAttempt, JobCancelled, JobData, now_iso
from app.recording.imports import ImportRequest, create_import, get_import, prepare_import, save_import, upload_path


def _video(path: Path, *, audio: bool = True) -> None:
    command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=10"]
    if audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000"]
    command += ["-t", "12", "-c:v", "libx264", "-g", "20", "-pix_fmt", "yuv420p"]
    if audio:
        command += ["-c:a", "aac"]
    subprocess.run([*command, str(path)], check=True, capture_output=True, timeout=30)


def _ready_import(monkeypatch: MonkeyPatch, *, comments: bool = True, audio: bool = True) -> str:
    from app.core.config import settings

    monkeypatch.setattr(settings, "segment_duration_s", 5)
    record = create_import(
        ImportRequest(title="已有录播", video_name="source.mp4", comments_name="comments.xml" if comments else None),
        "local-admin",
    )
    _video(upload_path(record, "video"), audio=audio)
    if comments:
        upload_path(record, "comments").write_text('<i><d p="1.25">第一条</d><d p="8">第二条</d></i>', encoding="utf-8")
    record.video_uploaded = record.sealed = True
    record.comments_uploaded = comments
    with get_session() as db:
        save_import(db, record)
    return _claim_import(record)


def _claim_import(record: ImportRecord) -> str:
    from app.db import job_store

    now = now_iso()
    job: JobData = {
        "version": 1,
        "id": record.id,
        "type": "local_import",
        "label": "导入测试",
        "owner": "local-admin",
        "payload": {"import_id": record.id},
        "dedup_key": f"local-import:{record.id}",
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
    job_store.register(job)
    job_store.claim(JobAttempt(record.id, 1))
    return record.id


def _configure_llm(
    monkeypatch: MonkeyPatch, replies: list[str | None | Callable[[httpx.Request], str]]
) -> list[dict[str, object]]:
    """仅替换 HTTP 边界，验证 SDK、持久配置、请求和结果处理的实际链路。"""
    from app.analysis import llm_providers
    from tests.integration.test_structured_llm import response

    llm_providers.save_providers(
        [
            llm_providers.LLMProvider(
                id="fixture",
                name="测试服务",
                base_url="https://example.invalid/v1",
                api_key="fixture-key",
                model="fixture-model",
            )
        ]
    )
    calls: list[dict[str, object]] = []

    def complete(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://example.invalid/v1/chat/completions"
        calls.append(json.loads(request.content))
        assert replies, "出现了未预期的 LLM 请求"
        content = replies.pop(0)
        if callable(content):
            content = content(request)
        if content is None:
            return httpx.Response(503, headers={"Retry-After": "0"}, json={"error": "模拟服务暂不可用"})
        return httpx.Response(200, json=response(content))

    def send(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        return complete(request)

    async def send_async(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        return complete(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send_async)
    return calls


def test_real_media_import_is_atomic_idempotent_and_aligned(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.analysis.hotspot_detector import build_segment_signal_buckets
    from app.analysis.source_policy import session_danmaku_lag_s, session_has_danmaku
    from app.analysis.timeline import representative_danmaku
    from app.pipeline.scheduler import advance_recorded
    from app.web.services.dashboard import danmaku_overview, dashboard_state
    from app.web.services.transcripts import play_segment_source

    import_id = _ready_import(monkeypatch)
    context = JobContext(import_id, threading.Event())
    result = prepare_import(context, import_id)
    assert prepare_import(context, import_id) == result
    record = get_import(import_id)
    assert record.segment_count == 3  # 目标切点 5、10 秒，实际按 2 秒关键帧边界切分。
    assert record.comment_count == 2
    with get_session() as db:
        sessions = db.exec(select(RecordingSession)).all()
        segments = db.exec(select(RawSegment).order_by(RawSegment.seq)).all()
        tasks = db.exec(select(SegmentTask)).all()
        comments = db.exec(select(Danmaku).order_by(Danmaku.ts)).all()
        room = db.exec(select(LiveRoom)).one()
        assert len(sessions) == 1 and len(tasks) == len(segments) == 3
        assert room.platform == "local" and room.room_id is None
        assert not any((room.enabled, room.auto_record, room.auto_render, room.auto_upload, room.auto_approve))
        assert room.auto_analyze
        assert room.room_config_json is None  # 导入不强制关闭用户配置的分析插件。
        assert segments[1].start_ts == segments[0].end_ts
        assert segments[0].start_ts == sessions[0].started_at
        assert segments[0].duration_s == pytest.approx(6, abs=0.01)
        assert segments[-1].duration_s == pytest.approx(2, abs=0.01)
        assert comments[0].ts - sessions[0].started_at == timedelta(seconds=1.25)
        assert all(resolve_storage_path(segment.file_path).is_file() for segment in segments)
        assert all(not Path(segment.file_path).is_absolute() for segment in segments)
        first_id = segments[0].id
        session_id = sessions[0].id
        start = sessions[0].started_at
    assert session_id is not None and first_id is not None
    assert session_danmaku_lag_s(session_id) == 0
    assert session_has_danmaku(session_id)
    assert representative_danmaku(session_id, start, start + timedelta(seconds=2))[0]["text"] == "第一条"
    second = danmaku_overview(session_id=session_id)["recent"][0]["source_location"]
    assert second["time_basis"] == "import_media_offset" and second["session_start_s"] == 8
    span = second["spans"][0]
    assert span["file_name"].endswith(".mkv") and span["source_start_s"] == pytest.approx(2, abs=0.01)
    exported = play_segment_source(session_id, span["segment_id"])
    assert exported.suffix == ".mp4" and exported.stat().st_size > 0
    buckets, _ = build_segment_signal_buckets(first_id)
    assert sum(bucket.danmaku_count or 0 for bucket in buckets) == 1
    assert dashboard_state()["rooms"] == []
    assert not upload_path(record, "video").exists()
    advance_recorded()
    with get_session() as db:
        assert all(task.stage == "queued_for_analysis" for task in db.exec(select(SegmentTask)).all())


def test_bulk_import_keeps_defaults_and_equal_timestamp_order(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.db.entities import DanmakuType

    import_id = _ready_import(monkeypatch)
    path = upload_path(get_import(import_id), "comments")
    path.write_text("<i>" + "".join(f'<d p="1">{i}</d>' for i in range(1001)) + "</i>", encoding="utf-8")
    prepare_import(JobContext(import_id, threading.Event()), import_id)
    with get_session() as db:
        rows = db.exec(select(Danmaku).order_by(Danmaku.id)).all()
        assert [row.content for row in rows] == [str(i) for i in range(1001)]
        assert all(row.msg_type == DanmakuType.DANMAKU and row.value == 1.0 for row in rows)
        assert len({row.ts for row in rows}) == 1


def test_staged_comments_hidden_between_writes_and_removed_on_cancel(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.analysis.history_search import fts_search_documents
    from app.db.import_records import STAGING_PREFIX, next_room_id
    from app.recording.session_storage import bind_new_storage
    from app.web.services.dashboard import danmaku_overview

    import_id = _ready_import(monkeypatch)
    path = upload_path(get_import(import_id), "comments")
    path.write_text("<i>" + "".join(f'<d p="1">隔离验证{i}</d>' for i in range(2001)) + "</i>", encoding="utf-8")
    cancelled = threading.Event()

    class Interrupted(JobContext):
        def report(self, progress: int, message: str) -> None:
            super().report(progress, message)
            if "1000/2001" not in message:
                return
            with get_session() as db:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                batch = db.exec(select(Danmaku)).all()
                assert len(batch) == 1000
                sid = batch[0].session_id
                assert db.get(RecordingSession, sid) is None
                room = LiveRoom(id=next_room_id(db), input_url="external")
                assert room.id != batch[0].room_id
                db.add(room)
                other = RecordingSession(room_id=room.id)
                bind_new_storage(db, other)
                assert other.id != sid
            for scope in (None, sid):
                page = danmaku_overview(session_id=scope)
                assert page["total"] == 0 and not page["recent"]
                with get_session() as db:
                    for q in ("隔离", "隔离验证"):
                        assert not fts_search_documents(db, q, session_id=scope)
            cancelled.set()

    with pytest.raises(JobCancelled):
        prepare_import(Interrupted(import_id, cancelled), import_id)
    with get_session() as db:
        assert not db.exec(select(Danmaku)).all()
        assert db.get(AppSetting, STAGING_PREFIX + import_id) is None
        assert not fts_search_documents(db, "隔离验证")
        assert (
            db.connection().exec_driver_sql("SELECT count(*) FROM fts_doc_rowid WHERE doc_type='danmaku'").scalar_one()
            == 0
        )
    cancelled.clear()
    prepare_import(JobContext(import_id, cancelled), import_id)
    assert danmaku_overview()["total"] == 2001


def test_restart_discards_abandoned_comment_stage_before_job_recovery(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.recording.import_comments import CommentEvent, CommentReport
    from app.recording.import_staging import recover_import, stage_comments

    import_id = _ready_import(monkeypatch)
    context = JobContext(import_id, threading.Event())
    stage_comments(context, get_import(import_id), CommentReport([CommentEvent(1, "测试")] * 1001, 0, 0))
    assert recover_import(context.token)["status"] == "queued"
    with get_session() as db:
        assert not db.exec(select(Danmaku)).all()
        assert not db.exec(select(RecordingSession)).all()


@pytest.mark.parametrize("action", ["startup", "discard", "wrong_owner"])
def test_failed_job_staging_remains_recoverable(temp_db: None, monkeypatch: MonkeyPatch, action: str) -> None:
    from app.db import job_store
    from app.db.import_records import STAGING_PREFIX
    from app.recording.import_comments import CommentEvent, CommentReport
    from app.recording.import_staging import recover_stages, stage_comments
    from app.web.main import app
    from app.web.services.background_jobs import WebJobManager

    import_id = _ready_import(monkeypatch)
    context = JobContext(import_id, threading.Event())
    record = get_import(import_id)
    stage_comments(context, record, CommentReport([CommentEvent(1, "暂存")] * 1001, 0, 0))
    job_store.fail(context.token, "清理中断")
    record.job_id = "different" if action == "wrong_owner" else import_id
    with get_session() as db:
        save_import(db, record)
    if action == "startup":
        progress: list[int] = []

        async def restart() -> None:
            manager = WebJobManager()
            await manager.start(before_recovery=lambda: recover_stages(lambda: progress.append(1)))
            await manager.stop()

        asyncio.run(restart())
        assert len(progress) == 2
        assert job_store.get_job(import_id)["status"] == "failed"
    else:
        response = TestClient(app).delete(f"/api/recording-imports/{import_id}")
        if action == "wrong_owner":
            assert response.status_code == 409
            assert upload_path(get_import(import_id), "video").exists()
            with get_session() as db:
                assert db.get(AppSetting, STAGING_PREFIX + import_id) is not None
                assert len(db.exec(select(Danmaku)).all()) == 1001
            return
        assert response.status_code == 200
    with get_session() as db:
        assert not db.exec(select(Danmaku)).all()
        assert db.get(AppSetting, STAGING_PREFIX + import_id) is None


def test_no_comments_is_unavailable_evidence(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.analysis.hotspot_detector import build_segment_signal_buckets

    import_id = _ready_import(monkeypatch, comments=False)
    prepare_import(JobContext(import_id, threading.Event()), import_id)
    with get_session() as db:
        segment = db.exec(select(RawSegment)).first()
        assert segment is not None and segment.id is not None
        buckets, _ = build_segment_signal_buckets(segment.id)
    assert all(bucket.danmaku_count is None for bucket in buckets)


def test_segment_without_a_highlight_is_transcribed_searchable_and_locatable(
    temp_db: None, monkeypatch: MonkeyPatch
) -> None:
    from app.analysis.transcription.pipeline import ASRPipeline
    from app.core.config import settings
    from app.db.entities import HighlightCandidate, HotspotEvent, TaskStatus
    from app.pipeline.claiming import pop_and_claim
    from app.pipeline.lease import TaskLease
    from app.pipeline.scheduler import advance_recorded
    from app.pipeline.workers.analyze import run_analyze
    from app.pipeline.workers.transcribe import commit_transcript, transcribe_compute
    from app.web.main import app

    import_id = _ready_import(monkeypatch, comments=False)
    prepared = prepare_import(JobContext(import_id, threading.Event()), import_id)
    advance_recorded()
    detection = pop_and_claim(TaskStatus.QUEUED_FOR_ANALYSIS)
    assert detection and detection.id and detection.claimed_by and detection.lease_token
    run_analyze(TaskLease(detection.id, detection.claimed_by, detection.lease_token, detection.stage))
    claim = pop_and_claim(TaskStatus.QUEUED_FOR_TRANS)
    assert claim and claim.id == detection.id and claim.claimed_by and claim.lease_token
    assert json.loads(claim.context_json)["event_first"]["asr_mode"] == "background"

    # 仅替换外部识别服务；保留真实媒体解码、任务提交和 Web 查询。
    spoken = "谢谢大家一直陪伴我们，接下来一起看看窗外。"
    monkeypatch.setattr(settings, "asr_primary", "openai_compatible")
    monkeypatch.setattr(settings, "asr_remote_base_url", "https://recognition.invalid/v1")
    monkeypatch.setattr(settings, "asr_remote_model", "fixture-asr")

    def recognize(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://recognition.invalid/v1/audio/transcriptions"
        assert b"audio.wav" in request.read() and b"RIFF" in request.content
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps({"text": spoken}).encode()))

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", recognize)
    result = transcribe_compute(claim.id, pipeline=ASRPipeline())
    commit_transcript(TaskLease(claim.id, claim.claimed_by, claim.lease_token, claim.stage), result, 1)
    with get_session() as db:
        assert not db.exec(select(HotspotEvent.id)).all()
        assert not db.exec(select(HighlightCandidate.id)).all()
        segment = db.get(RawSegment, claim.segment_id)
        assert segment and segment.duration_s
    client = TestClient(app)
    response = client.get("/api/transcripts", params={"session_id": prepared["session_id"], "q": "一直陪伴"})
    assert response.status_code == 200
    (row,) = response.json()
    assert row["text"] == spoken and row["scope"] == "full_segment"
    assert row["segment_id"] == segment.id
    location = row["source_location"]
    assert location["status"] == "located" and location["evidence_id"] == row["evidence_id"]
    (span,) = location["spans"]
    assert span["source_start_s"] == 0 and span["source_end_s"] == pytest.approx(segment.duration_s)
    assert span["media_url"] == f"/api/sessions/{segment.session_id}/segments/{segment.id}/source"


def test_invalid_comments_and_audio_publish_no_tasks(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    import_id = _ready_import(monkeypatch)
    record = get_import(import_id)
    upload_path(record, "comments").write_text("<invalid>", encoding="utf-8")
    with pytest.raises(ValueError, match="XML"):
        prepare_import(JobContext(import_id, threading.Event()), import_id)
    with get_session() as db:
        assert db.exec(select(SegmentTask)).all() == []
        assert db.exec(select(RecordingSession)).all() == []
    assert upload_path(record, "video").is_file()
    silent_id = _ready_import(monkeypatch, comments=False, audio=False)
    with pytest.raises(ValueError, match="音频"):
        prepare_import(JobContext(silent_id, threading.Event()), silent_id)


def test_import_job_registration_and_unlinked_active_job_protection(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from uuid import uuid4

    from app.db import job_store
    from app.web.main import app

    import_id = _ready_import(monkeypatch, comments=False)
    record = get_import(import_id)
    assert record.job_id == import_id
    record.job_id = None
    with get_session() as db:
        save_import(db, record)
    assert TestClient(app).delete(f"/api/recording-imports/{import_id}").status_code == 409
    assert upload_path(get_import(import_id), "video").is_file()
    duplicate = job_store.get_job(import_id)
    assert duplicate is not None
    duplicate.update(id=uuid4().hex, status="queued", started_at=None, progress=0)
    assert job_store.register(duplicate)["id"] == import_id
    assert job_store.get_job(duplicate["id"]) is None
    assert get_import(import_id).job_id == import_id


@pytest.mark.parametrize("error", ["分段失败", None])
async def test_restart_sealed_import_requeues_same_job_once(
    temp_db: None, monkeypatch: MonkeyPatch, error: str | None
) -> None:
    from app.db import job_store
    from app.web.main import _rate_buckets, app
    from app.web.routers import recording_imports
    from app.web.services.background_jobs import WebJobManager
    from tests.integration.test_background_jobs import _wait_for_status

    import_id = _ready_import(monkeypatch)
    record = get_import(import_id)
    assert record.sealed and record.uploads_complete()
    record.job_id = import_id
    with get_session() as db:
        save_import(db, record)
    job_store.fail(JobAttempt(import_id, 1), error)
    manager = WebJobManager()
    monkeypatch.setattr(recording_imports, "web_job_manager", manager)
    monkeypatch.setattr("app.web.routers.jobs.web_job_manager", manager)
    _rate_buckets.clear()
    endpoint = f"/api/recording-imports/{import_id}/start"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            with recording_imports.import_lock(import_id):
                assert (await client.post(endpoint)).status_code == 409
                assert (await client.post(f"/api/jobs/{import_id}/retry")).status_code == 409
            original = job_store.get_job(import_id)
            assert original and original["attempt"] == 1 and original["status"] == ("failed" if error else "cancelled")
            response = await client.post(endpoint)
            assert response.status_code == 202
            job = response.json()["job"]
            assert (job["id"], job["status"], job["attempt"]) == (import_id, "queued", 2)
            done = await _wait_for_status(import_id, {"succeeded"}, timeout_s=20)
            again = await client.post(endpoint)
            assert again.status_code == 202
            repeated = again.json()
            assert repeated["job"]["attempt"] == done["attempt"] == 2
            assert repeated["session_id"] == done["result"]["session_id"] == get_import(import_id).session_id
            # 成功事务已提交，模拟后台仍持锁清理上传副本。
            with recording_imports.import_lock(import_id):
                cleaning = await client.post(endpoint)
                assert cleaning.status_code == 202
                assert cleaning.json() == repeated
                assert (await client.delete(f"/api/recording-imports/{import_id}")).status_code == 409
        with get_session() as db:
            assert len(db.exec(select(RecordingSession)).all()) == 1
    finally:
        await manager.stop()


def test_cancelled_import_can_resume_without_duplicate_records(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    import_id = _ready_import(monkeypatch)
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(JobCancelled):
        prepare_import(JobContext(import_id, cancelled), import_id)
    assert get_import(import_id).session_id is None
    cancelled.clear()
    assert prepare_import(JobContext(import_id, cancelled), import_id)["session_id"] is not None


def test_publication_failure_rolls_back_all_entities(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    import app.recording.imports as module

    import_id = _ready_import(monkeypatch)
    original = module.save_import

    def fail_publication(db: object, record: object) -> None:
        raise RuntimeError("模拟提交失败")

    monkeypatch.setattr(module, "save_import", fail_publication)
    with pytest.raises(RuntimeError, match="提交失败"):
        prepare_import(JobContext(import_id, threading.Event()), import_id)
    with get_session() as db:
        for model in (LiveRoom, RecordingSession, RawSegment, Danmaku, SegmentTask):
            assert not db.exec(select(model)).all()
    assert not list((upload_path(get_import(import_id), "video").parent / "segments").glob("*.mkv"))
    monkeypatch.setattr(module, "save_import", original)
    assert prepare_import(JobContext(import_id, threading.Event()), import_id)["session_id"] is not None


def test_upload_limits_sealing_and_cleanup(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.web.main import _rate_buckets, app
    from app.web.routers import recording_imports as router

    _rate_buckets.clear()
    monkeypatch.setattr(router, "MAX_VIDEO_BYTES", 8)
    client = TestClient(app)  # 不启动直播/分析后台；此用例只测上传协议。
    response = client.post("/api/recording-imports", json={"title": "录像", "video_name": "../bad.mp4"})
    assert response.status_code == 400
    data = client.post("/api/recording-imports", json={"title": "录像", "video_name": "ok.mp4"}).json()
    import_id = data["id"]
    endpoint = f"/api/recording-imports/{import_id}"
    assert client.post(endpoint + "/start").status_code == 409
    assert client.put(endpoint + "/files/video", content=b"123456789").status_code == 413
    assert client.put(endpoint + "/files/video", content=b"1234").status_code == 200
    assert client.put(endpoint + "/files/video", content=b"1234").status_code == 409
    assert client.put(endpoint + "/files/comments", content=b"abc").status_code == 400
    assert client.delete(endpoint).status_code == 200
    assert not client.get("/api/recording-imports").json()["imports"]


def test_locked_discard_retains_only_existing_uploads(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    import shutil

    from app.core.config import settings
    from app.web.main import _rate_buckets, app

    _rate_buckets.clear()
    monkeypatch.setattr(settings, "storage_danmaku_dir", "separate-comments")
    client = TestClient(app)
    data = client.post(
        "/api/recording-imports", json={"title": "录像", "video_name": "ok.mp4", "comments_name": "a.xml"}
    ).json()
    endpoint = f"/api/recording-imports/{data['id']}"
    for kind in ("video", "comments"):
        assert client.put(f"{endpoint}/files/{kind}", content=b"1234").status_code == 200
    remove = shutil.rmtree
    locked = upload_path(get_import(data["id"]), "comments")

    def busy(directory: Path) -> None:
        if directory == locked.parent:
            raise PermissionError("文件正在使用")
        remove(directory)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", busy)
        assert client.delete(endpoint).status_code == 409
    record = get_import(data["id"])
    assert not record.video_uploaded and record.comments_uploaded
    assert set(record.receipts) == {"comments"} and locked.read_bytes() == b"1234"
    assert client.post(endpoint + "/start").status_code == 409
    assert client.put(endpoint + "/files/video", content=b"5678").status_code == 200
    assert client.delete(endpoint).status_code == 200
    assert not locked.exists()


def test_import_declaration_retries_are_idempotent_and_owner_bound(temp_db: None) -> None:
    request = ImportRequest(title="重试声明", video_name="source.mp4", request_id="a" * 32)
    first = create_import(request, "owner")
    assert create_import(request, "owner").id == first.id
    with pytest.raises(ValueError, match="已使用"):
        create_import(request, "someone-else")
    with pytest.raises(ValueError, match="已使用"):
        create_import(request.model_copy(update={"title": "不同内容"}), "owner")
    with get_session() as db:
        assert len(db.exec(select(AppSetting).where(AppSetting.key.startswith("recording_import:"))).all()) == 1


def test_import_page_progress_and_exact_session_results(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.db.entities import TaskStatus, Transcript
    from app.pipeline.task_context import update_event_first_context
    from app.web.main import _rate_buckets, app

    import_id = _ready_import(monkeypatch, comments=False)
    prepare_import(JobContext(import_id, threading.Event()), import_id)
    imported_session_id = get_import(import_id).session_id
    with get_session() as db:
        tasks = db.exec(select(SegmentTask).order_by(SegmentTask.id)).all()
        tasks[0].stage = TaskStatus.TRANSIENT_FAILED
        tasks[0].failed_stage = TaskStatus.TRANSCRIBING
        tasks[1].stage = TaskStatus.FAILED
        tasks[1].failed_stage = TaskStatus.RENDERING
        tasks[2].stage = TaskStatus.COMPLETED
        tasks[2].context_json = update_event_first_context(None, asr_evidence_state="unavailable")
        for task in tasks:
            db.add(task)
        db.add(Transcript(segment_id=tasks[1].segment_id, final_text="本地转写"))
        # 足够多的新场次，确保导入结果链接不能只筛选最近 30 条的响应。
        session = db.get(RecordingSession, imported_session_id)
        assert session is not None and session.started_at is not None
        for index in range(35):
            db.add(RecordingSession(room_id=session.room_id, started_at=session.started_at + timedelta(days=index + 1)))
    _rate_buckets.clear()
    client = TestClient(app)
    assert client.get("/imports").status_code == 404
    progress = client.get("/api/recording-imports").json()["imports"][0]["analysis"]
    assert progress == {"total": 3, "done": 2, "failed": 0, "retrying": 1, "asr_unavailable": 1, "transcripts": 1}
    timeline = client.get(f"/api/sessions/timeline?session_id={imported_session_id}").json()
    assert len(timeline) == 1 and timeline[0]["session_id"] == imported_session_id
    assert timeline[0]["session_title"] == "已有录播"
    assert timeline[0]["source_label"].startswith("本地录播")
    rows = client.get(f"/api/transcripts?session_id={imported_session_id}").json()
    assert len(rows) == 1 and rows[0]["source_file_name"].endswith(".mkv")
    assert rows[0]["source_mp4_available"] is False


def test_nano_processes_recording_import_with_retired_fallback_disabled(
    temp_db: None, monkeypatch: MonkeyPatch
) -> None:
    import sys
    from types import SimpleNamespace

    import torch

    from app.analysis.transcription.pipeline import ASRPipeline
    from app.core.config import settings

    import_id = _ready_import(monkeypatch, comments=False)
    monkeypatch.setattr(settings, "asr_primary", "funasr_nano")
    monkeypatch.setattr(settings, "asr_vad_enabled", False)
    monkeypatch.setattr(settings, "asr_fallback_whisper", False)
    calls: list[int] = []

    def generate(*, input: list[torch.Tensor], **kwargs: object) -> list[dict[str, str]]:
        calls.append(input[0].numel())
        return [{"text": "本地主引擎结果"}]

    monkeypatch.setitem(
        sys.modules, "funasr", SimpleNamespace(AutoModel=lambda **kwargs: SimpleNamespace(generate=generate))
    )
    result = ASRPipeline().transcribe(str(upload_path(get_import(import_id), "video")))
    assert result.text == "本地主引擎结果" and len(calls) == 1
    assert calls[0] > 0 and result.primary_backend == "funasr-nano"


def test_disguised_playlist_is_rejected_before_registration(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    import_id = _ready_import(monkeypatch, comments=False)
    record = get_import(import_id)
    upload_path(record, "video").write_text(
        "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\nfile:///private.ts\n#EXT-X-ENDLIST\n", encoding="utf-8"
    )
    with pytest.raises(subprocess.CalledProcessError):
        prepare_import(JobContext(import_id, threading.Event()), import_id)
    assert get_import(import_id).session_id is None


@pytest.mark.parametrize("provider_mode", ["enabled", "disabled", "unavailable"])
def test_local_asr_uses_configured_llm_for_refinement_and_full_summary(
    temp_db: None, monkeypatch: MonkeyPatch, provider_mode: str
) -> None:
    from app.analysis import llm_providers
    from app.analysis.session_summary import (
        SessionSummaryUnconfigured,
        build_session_timeline_summary,
        claim_pending_session_summary,
        ensure_session_timeline_summary_requested,
        execute_session_summary_claim,
        session_timeline_summary_view,
    )
    from app.analysis.transcription import pipeline
    from app.analysis.transcription.models import ASRTranscriptResult
    from app.core import settings_store
    from app.db.entities import TaskStatus, Transcript
    from app.pipeline.workers.transcribe import transcribe_compute

    import_id = _ready_import(monkeypatch, comments=False)
    prepare_import(JobContext(import_id, threading.Event()), import_id)
    text = "今天我们来讨论这个游戏的操作方法。这一段需要先观察对手，再选择合适的位置。"
    cleaned = "今天讨论游戏操作方法。这一段需要先观察对手，再选择合适的位置。"
    expected_summary = "这场录播讲解了观察对手与选择位置的操作方法。"
    monkeypatch.setattr(settings_store, "transcript_llm_refine_enabled", lambda: True)

    def grounding(request: httpx.Request) -> str:
        wire = json.loads(request.content)
        material = json.loads(wire["messages"][1]["content"])["material"]
        return json.dumps(
            {"status": "supported", "reason": "操作方法有原文依据", "evidence_ids": [material[0]["evidence_id"]]}
        )

    replies = (
        [
            json.dumps({"clean_text": cleaned, "summary": "游戏操作方法"}),
            json.dumps({"summary": expected_summary}),
            grounding,
        ]
        if provider_mode == "enabled"
        else [None, None, None, None]
    )
    calls = _configure_llm(monkeypatch, replies)
    if provider_mode == "disabled":
        llm_providers.save_providers([])
    asr_calls: list[str] = []

    class LocalEngine:
        def transcribe(self, path: str, *, initial_prompt: str | None) -> ASRTranscriptResult:
            assert Path(path).is_file()
            asr_calls.append(path)
            return ASRTranscriptResult(text=text, backend="whisper", model_id="local-fixture", audio_duration=6)

    monkeypatch.setattr(pipeline, "get_task_pipeline", lambda: LocalEngine())
    with get_session() as db:
        tasks = db.exec(select(SegmentTask)).all()
        task_id = tasks[0].id
    assert task_id is not None
    result = transcribe_compute(task_id=task_id)
    assert result["final_text"] == text  # 带时间戳的原始转写保留，整理文本单独展示。
    assert result["text"] == (cleaned if provider_mode == "enabled" else text)
    refinement = result["refinement_draft"]
    assert (refinement.status == "succeeded") == (provider_mode == "enabled")
    assert len(asr_calls) == 1
    with get_session() as db:
        for task in db.exec(select(SegmentTask)).all():
            task.stage = TaskStatus.COMPLETED
            db.add(task)
            db.add(Transcript(segment_id=task.segment_id, final_text=f"分段{task.segment_id}：{text}"))
    session_id = get_import(import_id).session_id
    assert session_id is not None
    if provider_mode == "disabled":
        with pytest.raises(SessionSummaryUnconfigured, match="未配置可用的整场总结模型"):
            build_session_timeline_summary(session_id)
        assert ensure_session_timeline_summary_requested(session_id)
        assert claim_pending_session_summary() is None
        with get_session() as db:
            pending = db.get(AppSetting, f"session_timeline_summary_request:{session_id}")
            assert pending is not None
            request = json.loads(pending.value)
            assert request["status"] == "pending" and request["attempts"] == 0
        assert calls == []
        return
    if provider_mode == "unavailable":
        with pytest.raises(RuntimeError, match="整场 ASR 分析未返回有效 summary"):
            build_session_timeline_summary(session_id)
        assert len(calls) == 4
        return
    summary = build_session_timeline_summary(session_id)
    assert summary["source"] == "llm" and summary["summary"] == expected_summary
    assert len(calls) == 3 and all(call["model"] == "fixture-model" for call in calls)
    assert text in str(calls[0]["messages"])
    assert all(f"分段{task.segment_id}" in str(calls[1]["messages"]) for task in tasks)
    assert expected_summary in str(calls[2]["messages"])
    assert all(f"分段{task.segment_id}" in str(calls[2]["messages"]) for task in tasks)

    # 已有转写摘录必须自动失效，用原有转写重新调用 LLM，无需重新导入/ASR。
    with get_session() as db:
        db.add(
            AppSetting(key=f"session_timeline_summary:{session_id}", value=json.dumps({**summary, "source": "local"}))
        )
    replies.extend([json.dumps({"summary": expected_summary}), grounding])
    assert ensure_session_timeline_summary_requested(session_id)
    claim = claim_pending_session_summary()
    assert claim is not None and execute_session_summary_claim(claim)
    assert session_timeline_summary_view(session_id, processing_state="ready", ended=True)["source"] == "llm"
    assert len(asr_calls) == 1 and len(calls) == 5


def test_imported_hotspot_reanalysis_replaces_cached_fallback_with_llm(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.analysis.clip_scorer import (
        compute_hotspot_clip_draft,
        mark_event_clip_evaluated,
        pending_hotspot_event_ids,
    )
    from app.analysis.event_enricher import commit_event_enrichment, compute_event_enrichment
    from app.analysis.reanalysis import queue_session_reanalysis
    from app.db.entities import HotspotEvent, TaskStatus, Transcript
    from app.pipeline.scheduler import advance_recorded
    from app.pipeline.workers.analyze import analyze_compute
    from tests.editorial_fixtures import install_editorial_service

    import_id = _ready_import(monkeypatch, comments=False)
    prepare_import(JobContext(import_id, threading.Event()), import_id)
    advance_recorded()
    text = "主播宣布周末挑战规则，挑战完成后抽取奖励。"
    with get_session() as db:
        segment = db.exec(select(RawSegment).order_by(RawSegment.seq)).first()
        assert segment is not None and segment.start_ts is not None
        for task in db.exec(select(SegmentTask)).all():
            task.stage = TaskStatus.COMPLETED
            db.add(task)
            db.add(Transcript(segment_id=task.segment_id, final_text=text))
        task_id = db.exec(select(SegmentTask.id).where(SegmentTask.segment_id == segment.id)).one()
        session_id = segment.session_id
        event = HotspotEvent(
            session_id=session_id,
            event_key="imported-announcement",
            status="confirmed",
            start_ts=segment.start_ts + timedelta(seconds=1),
            peak_ts=segment.start_ts + timedelta(seconds=2),
            end_ts=segment.start_ts + timedelta(seconds=4),
            transcript_text=text,
            semantic_confidence=0.3,
            heat_score=0.8,
            clip_score=0.8,
            evidence_coverage=0.8,
            evidence_json=json.dumps(
                {
                    "version": 1,
                    "items": [
                        {
                            "id": "evidence:asr:import",
                            "type": "asr",
                            "score": 0.8,
                            "detail": {"quality": {"state": "available", "usable": True}},
                            "excerpts": [text],
                        }
                    ],
                }
            ),
        )
        db.add(event)
        db.flush()
        event_id = event.id
    assert event_id is not None and task_id is not None
    fallback = compute_event_enrichment(event_id)
    assert fallback is not None and fallback.source == "fallback"
    with get_session() as db:
        assert commit_event_enrichment(db, fallback)
    cached_score = compute_hotspot_clip_draft(event_id)
    with get_session() as db:
        event = db.get(HotspotEvent, event_id)
        assert event is not None
        mark_event_clip_evaluated(db, event, cached_score)
    assert event_id not in pending_hotspot_event_ids(session_id)

    def model_response(prompt: str, **_kwargs: object) -> str:
        evidence = json.loads(prompt.rsplit("\n", 1)[1])["evidence"]
        evidence_ids = [item["evidence_id"] for item in evidence if item["excerpts"]]
        if '"verdict"' in prompt:
            return json.dumps(
                {
                    "schema_version": "editorial-review-v1",
                    "verdict": "recommend",
                    "interest_rating": 3,
                    "hook": "周末挑战的规则与奖励",
                    "reason": "挑战说明具有明确的信息价值。",
                    "evidence_ids": evidence_ids,
                    "standalone": None,
                    "boundary_status": "uncertain",
                    "suggested_bounds": None,
                    "missing_context": None,
                    "uncertainties": [],
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "title": "主播宣布周末挑战规则",
                "summary": text,
                "category": "announcement",
                "entities": ["周末挑战"],
                "semantic_confidence": 0.8,
                "evidence_ids": evidence_ids,
            }
        )

    calls = install_editorial_service(monkeypatch, model_response, grounded=True)
    assert queue_session_reanalysis(session_id, reason="llm_enabled").queued == 3
    result = analyze_compute(task_id)
    drafts = [item.payload for item in result["reanalysis_results"]]
    assert len(drafts) == 1
    assert drafts[0] is not None
    enrichment = drafts[0]["enrichment"]
    assert enrichment is not None and enrichment.source == "llm"
    assert enrichment.title == "主播宣布周末挑战规则"
    review = drafts[0]["review"].execution
    assert review.status == "succeeded" and review.result.verdict == "recommend"
    assert review.result.standalone is None and review.result.boundary_status == "uncertain"
    assert review.attempt_offset == 2 and review.attempts[0].number == 3
    assert len(calls) == 4 and text in str(calls[0]["messages"])
    assert drafts[0]["review"].final_review.execution.result.standalone is None
    assert [attempt.number for attempt in drafts[0]["review"].provenance.subsequent_attempts] == [4]
    assert json.loads(drafts[0]["clip_draft"].features_json)["editorial_review"]["execution"] == review.model_dump(
        mode="json"
    )
    with get_session() as db:
        from app.analysis.editorial_reanalysis import commit_reanalysis

        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        committed = commit_reanalysis(db, result["reanalysis_results"], own_task_id=task_id)
        assert committed["updated"] == 1
        event = db.get(HotspotEvent, event_id)
        assert event is not None and event.title == enrichment.title


def test_job_restart_reuses_published_session(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.db.job_store import get_job
    from app.web.services.background_jobs import WebJobManager

    import_id = _ready_import(monkeypatch)
    # 已发布场次在重复请求时复用；原作业与场次已经共同提交。
    result = prepare_import(JobContext(import_id, threading.Event()), import_id)

    async def run() -> None:
        manager = WebJobManager()
        job = await manager.enqueue("local_import", {"import_id": import_id}, label="导入", owner="local-admin")
        await asyncio.gather(*tuple(manager._tasks.values()))
        state = get_job(job["id"])
        assert state is not None and state["status"] == "succeeded"
        assert state["result"] == result
        await manager.stop()

    asyncio.run(run())
    with get_session() as db:
        assert len(db.exec(select(RecordingSession)).all()) == 1
        assert len(db.exec(select(SegmentTask)).all()) == 3
        source = db.get(AppSetting, f"local_source:{result['session_id']}")
        assert source is not None and json.loads(source.value)["has_comments"]


@pytest.mark.parametrize("decision", ["false", False, None, 1, True])
def test_copy_requires_explicit_approval_and_limits_text(
    temp_db: None, monkeypatch: MonkeyPatch, decision: object
) -> None:
    from app.core.config import settings
    from app.publishing import copywriter

    monkeypatch.setattr(settings, "title_max_len", 10)
    monkeypatch.setattr(settings, "desc_max_len", 12)
    payload = {
        "title": "题" * 20,
        "description": "介" * 20,
        "tags": [None, 1, " ", " 标签 "],
        "cover_suggestion": None,
        "worth_publishing": decision,
    }
    _configure_llm(monkeypatch, [json.dumps(payload), '{"title":null,"worth_publishing":true}', "invalid"])
    value = copywriter._llm_copy("正文", "")
    assert value and value.worth_publishing is (decision is True)
    assert value.title == "题" * 10 and value.description == "介" * 12
    assert value.cover_suggestion == "" and value.tags == ["标签"]
    missing = copywriter._llm_copy("正文", "")
    assert missing and not missing.worth_publishing and not missing.title
    fallback = copywriter._llm_copy("正文" * 12, "")
    assert fallback and not fallback.worth_publishing and len(fallback.title) <= 10 and len(fallback.description) <= 12


def test_imported_clip_and_collection_use_configured_llm(temp_db: None, monkeypatch: MonkeyPatch) -> None:
    from app.db.entities import FinalClip, HighlightCandidate, HighlightEvent, HighlightTopic, Topic, Transcript
    from app.publishing import collection_copywriter, copywriter

    import_id = _ready_import(monkeypatch, comments=False)
    prepare_import(JobContext(import_id, threading.Event()), import_id)
    with get_session() as db:
        segment = db.exec(select(RawSegment)).first()
        assert segment and segment.start_ts and segment.end_ts
        candidate = HighlightCandidate(
            session_id=segment.session_id,
            start_ts=segment.start_ts,
            end_ts=segment.end_ts,
            peak_ts=segment.start_ts,
            dedup_hash="local-clip",
            reason="精彩操作",
        )
        db.add(candidate)
        db.flush()
        event = HighlightEvent(
            candidate_id=candidate.id, session_id=segment.session_id, segment_id=segment.id, asr_text="这一段是精彩操作"
        )
        topic = Topic(title="本地合集", session_id=segment.session_id)
        clip = FinalClip(candidate_id=candidate.id, file_path="not-rendered.mp4")
        db.add(Transcript(segment_id=segment.id, final_text="这一段是精彩操作"))
        db.add(event)
        db.add(topic)
        db.add(clip)
        db.flush()
        db.add(HighlightTopic(event_id=event.id, topic_id=topic.id))
        clip_id, topic_id = clip.id, topic.id

    calls = _configure_llm(
        monkeypatch,
        [
            json.dumps(
                {
                    "title": "LLM 单片标题",
                    "description": "单片描述",
                    "tags": ["操作"],
                    "cover_suggestion": "操作瞬间",
                    "publish_suggestion": "可以发布",
                    "worth_publishing": True,
                }
            ),
            json.dumps(
                {
                    "title": "LLM 合集标题",
                    "description": "合集描述",
                    "summary": "操作汇总",
                    "tags": ["操作"],
                    "cover_title": "操作合集",
                    "chapters": [],
                }
            ),
        ],
    )
    assert clip_id is not None and topic_id is not None
    assert copywriter.generate_copy(clip_id).title == "LLM 单片标题"
    assert collection_copywriter.generate_copywriter_for_topic(topic_id)["title"] == "LLM 合集标题"
    assert len(calls) == 2
