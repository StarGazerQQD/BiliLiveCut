"""T3.4 安全与并发韧性加固集成测试：AuthStore WAL + PBKDF2 并发槽位节流 + 长耗时写路由异步作业化。"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from app.core.docker_auth import AuthError, AuthStore, password_matches
from app.db.entities import (
    ClipStatus,
    FinalClip,
    HighlightCandidate,
    LiveRoom,
    RecordingSession,
    Topic,
    UploadStatus,
    UploadTask,
)
from app.db.session import get_session

PASSWORD = "我的后台管理口令-T34-安全加固"
ORIGIN = "http://127.0.0.1"


def test_auth_store_enables_wal_and_supports_concurrent_reads_during_write(tmp_path: Path) -> None:
    store = AuthStore(tmp_path, idle_seconds=60, session_seconds=300)
    code = store.boot("")
    assert code is not None
    assert store.journal_mode() == "wal"

    store.initialize(code, PASSWORD, "127.0.0.1")
    auth = store.authenticate("admin", PASSWORD, {}, "127.0.0.1", create_session=True)
    assert auth is not None
    token = auth["token"]

    with store.connect(write=True):
        assert store.journal_mode() == "wal"
        assert store.state()["setup_required"] is False
        assert store.session(token, touch=False) is not None


@pytest.mark.parametrize(("same_ip_count", "expected_slots"), [(5, 3), (10, 2)])
def test_auth_store_pbkdf2_global_and_per_ip_concurrency_limits(
    tmp_path: Path, same_ip_count: int, expected_slots: int
) -> None:
    store = AuthStore(
        tmp_path,
        max_concurrent_hashes=3,
        max_concurrent_per_ip=2,
        hash_acquire_timeout_s=0.02,
    )
    store.boot(PASSWORD)

    # 每个请求在占用槽位或收到限流后抵达同一个屏障，避免慢线程复用已释放的槽位。
    requests = 10
    decisions = threading.Barrier(requests, timeout=15)
    lock = threading.Lock()
    active_global = 0
    peak_global = 0
    active_ip: dict[str, int] = {}
    peak_per_ip = 0

    def synchronized_matches(password: str, verifier: str) -> bool:
        nonlocal active_global, peak_global, peak_per_ip
        ip = threading.current_thread().name
        with lock:
            active_global += 1
            peak_global = max(peak_global, active_global)
            active_ip[ip] = active_ip.get(ip, 0) + 1
            peak_per_ip = max(peak_per_ip, active_ip[ip])
        try:
            decisions.wait()
            return password_matches(password, verifier)
        finally:
            with lock:
                active_global -= 1
                active_ip[ip] -= 1

    def worker(idx: int) -> tuple[str, int]:
        ip = "10.0.0.1" if idx < same_ip_count else f"10.0.0.{idx}"
        threading.current_thread().name = ip
        try:
            res = store.authenticate("admin", PASSWORD, {}, ip)
            return ("ok", 200 if res else 401)
        except AuthError as exc:
            decisions.wait()
            assert exc.headers == {"Retry-After": "1"}
            return ("throttled", exc.status)

    with patch("app.core.docker_auth.password_matches", synchronized_matches):
        with ThreadPoolExecutor(max_workers=requests) as pool:
            outcomes = list(pool.map(worker, range(requests)))

    assert peak_global == expected_slots
    assert peak_per_ip <= 2
    throttled = [status for tag, status in outcomes if tag == "throttled"]
    succeeded = [status for tag, status in outcomes if tag == "ok"]
    assert throttled == [429] * (requests - expected_slots)
    assert succeeded == [200] * expected_slots
    assert store._active_hashes == 0  # noqa: SLF001
    assert store._active_hashes_by_ip == {}  # noqa: SLF001


@pytest.mark.asyncio
async def test_docker_auth_http_burst_returns_429_with_retry_after(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.web import main

    store = AuthStore(
        tmp_path,
        max_concurrent_hashes=2,
        max_concurrent_per_ip=1,
        hash_acquire_timeout_s=0.01,
    )
    store.boot(PASSWORD)
    monkeypatch.setattr(main, "_DOCKER_AUTH", store)

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def synchronized_matches(password: str, verifier: str) -> bool:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=15), "并发请求未及时完成"
        return password_matches(password, verifier)

    monkeypatch.setattr("app.core.docker_auth.password_matches", synchronized_matches)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app),
        base_url=ORIGIN,
        headers={"Origin": ORIGIN},
    ) as client:

        async def login() -> httpx.Response:
            return await client.post("/auth/login", json={"username": "admin", "password": PASSWORD})

        async with asyncio.TaskGroup() as group:
            first = group.create_task(login())
            try:
                await asyncio.wait_for(started.wait(), timeout=10)
                responses = await asyncio.gather(login(), login(), login(), client.get("/auth/status"))
            finally:
                release.set()

    login_responses = [first.result(), *responses[:3]]
    status_response = responses[3]
    assert status_response.status_code == 200

    throttled = [r for r in login_responses if r.status_code == 429]
    ok = [r for r in login_responses if r.status_code == 200]
    assert len(ok) == 1
    assert len(throttled) == 3
    for resp in throttled:
        assert resp.headers.get("Retry-After") == "1"


@pytest.mark.asyncio
async def test_long_running_write_endpoints_run_via_web_job_manager(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.web import main
    from app.web.services import clips as clips_service
    from app.web.services.background_jobs import web_job_manager

    monkeypatch.setattr(main, "_DOCKER_AUTH", None)
    monkeypatch.setattr(main, "_ADMIN_PASSWORD", "")

    with get_session() as db:
        room = LiveRoom(input_url="777", room_id=777, title="测试直播间")
        db.add(room)
        db.flush()
        session = RecordingSession(room_db_id=room.id, room_id=777, status="completed", session_title="测试场次")
        db.add(session)
        db.flush()
        topic = Topic(session_id=session.id, title="测试合集主题", status="active", is_collection=True)
        db.add(topic)
        now = datetime.now(UTC).replace(tzinfo=None)
        candidate = HighlightCandidate(
            session_id=int(session.id),
            start_ts=now,
            peak_ts=now,
            end_ts=now,
            score=0.9,
            dedup_hash="t34-cand-1",
        )
        db.add(candidate)
        db.flush()
        clip = FinalClip(
            candidate_id=int(candidate.id),
            file_path="dummy.mp4",
            title="成片 1",
            description="简介",
            status=ClipStatus.READY,
            duration_s=12.0,
        )
        db.add(clip)
        db.flush()
        upload_task = UploadTask(clip_id=clip.id, uploader="biliup", status=UploadStatus.FAILED, last_error="network")
        db.add(upload_task)
        db.flush()
        session_id = int(session.id)
        topic_id = int(topic.id)
        clip_id = int(clip.id)
        upload_task_id = int(upload_task.id)

    monkeypatch.setattr(
        "app.web.services.trends.collect_trends_sync",
        lambda topic="": {"enabled": True, "saved": 3, "topic": topic},
    )
    monkeypatch.setattr(
        "app.analysis.topic_cluster.cluster_candidates",
        lambda sid: [{"id": topic_id, "session_id": sid, "title": "自动聚类", "status": "active"}],
    )
    monkeypatch.setattr(
        "app.publishing.collection_copywriter.generate_copywriter_for_topic",
        lambda tid: {"title": f"合集标题-{tid}", "description": "精彩看点", "tags": ["高能"]},
    )
    monkeypatch.setattr(
        "app.publishing.uploader.enqueue_and_upload",
        lambda cid, **_kw: UploadTask(id=upload_task_id, clip_id=cid, uploader="biliup", status="success"),
    )
    monkeypatch.setattr(
        "app.publishing.uploader.process_upload_task",
        lambda tid, **_kw: UploadTask(id=tid, clip_id=clip_id, uploader="biliup", status="success"),
    )

    await web_job_manager.start()
    try:
        upload_submission = await clips_service.enqueue_clip_upload(clip_id, owner="local-admin")
        retry_submission = await clips_service.retry_upload(upload_task_id, owner="local-admin")
        assert upload_submission["status"] == "accepted"
        assert retry_submission["status"] == "accepted"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://localhost",
            headers={"Origin": "http://localhost", "Host": "localhost"},
        ) as client:
            r_trend = await client.post("/api/trends/collect", json={"topic": "游戏"})
            r_cluster = await client.post(f"/api/sessions/{session_id}/cluster")
            r_copy = await client.post(f"/collection/api/{topic_id}/copywriter")
            r_disk = await client.post("/api/monitor/disk-maintenance")

            for resp in (r_trend, r_cluster, r_copy, r_disk):
                assert resp.status_code == 200, resp.text
                payload = resp.json()
                assert payload["status"] == "accepted"
                assert payload["job"]["id"]

            job_ids = [
                upload_submission["job"]["id"],
                retry_submission["job"]["id"],
                r_trend.json()["job"]["id"],
                r_cluster.json()["job"]["id"],
                r_copy.json()["job"]["id"],
                r_disk.json()["job"]["id"],
            ]

            deadline = time.monotonic() + 5.0
            final_jobs: dict[str, dict] = {}
            while time.monotonic() < deadline:
                all_done = True
                for jid in job_ids:
                    detail = (await client.get(f"/api/jobs/{jid}")).json()
                    final_jobs[jid] = detail
                    if detail["status"] in {"queued", "running"}:
                        all_done = False
                if all_done:
                    break
                await asyncio.sleep(0.05)

            for jid in job_ids:
                assert final_jobs[jid]["status"] == "succeeded", final_jobs[jid]

            assert final_jobs[r_trend.json()["job"]["id"]]["result"]["saved"] == 3
            assert final_jobs[r_cluster.json()["job"]["id"]]["result"]["topic_count"] == 1
            assert final_jobs[r_copy.json()["job"]["id"]]["result"]["title"] == f"合集标题-{topic_id}"
            assert final_jobs[r_disk.json()["job"]["id"]]["result"]["cleaned_raw"] == 0
    finally:
        await web_job_manager.stop()
