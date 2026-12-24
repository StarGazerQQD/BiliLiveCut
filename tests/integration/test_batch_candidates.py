from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from app.core.paths import session_upload_dir
from app.db.entities import CandidateStatus, ClipStatus, FinalClip, HighlightCandidate
from app.db.session import get_session


def _candidate(cid: int) -> HighlightCandidate:
    now = datetime.now(UTC)
    return HighlightCandidate(
        id=cid,
        session_id=1,
        peak_ts=now,
        start_ts=now,
        end_ts=now + timedelta(seconds=15),
        highlight_score=0.7,
        status=CandidateStatus.CLIPPED,
        reason="测试候选",
        dedup_hash=f"test-candidate-{cid}",
    )


@pytest.mark.parametrize(
    ("path", "payload", "expected"),
    [
        ("/api/candidates/99/approve", None, 404),
        ("/api/candidates/batch", {"action": "approve", "candidate_ids": [99]}, 200),
        ("/api/sessions/99/cluster", None, 404),
        ("/collection/api/99/render", {"event_ids": [1]}, 404),
        ("/collection/api/99/copywriter", None, 404),
    ],
)
def test_job_preflight_queries_run_off_event_loop(
    temp_db: None, path: str, payload: dict[str, object] | None, expected: int
) -> None:
    import asyncio

    from app.db.session import engine
    from app.web.main import app

    observations: list[bool] = []

    def observe(statement: str, **_kwargs: object) -> None:
        if not statement.lstrip().upper().startswith("SELECT"):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            observations.append(False)
        else:
            observations.append(True)

    with closing(TestClient(app)) as client:
        event.listen(engine, "before_cursor_execute", observe, named=True)
        try:
            response = client.post(path, json=payload)
        finally:
            event.remove(engine, "before_cursor_execute", observe)
    assert response.status_code == expected
    if expected == 200:
        assert response.json()["failed"][0]["candidate_id"] == 99
    assert observations and not any(observations)


def test_approval_without_event_reports_conflict_before_enqueuing(temp_db: None) -> None:
    from app.web.main import app

    with get_session() as db:
        db.add(_candidate(1))
    with closing(TestClient(app, raise_server_exceptions=False)) as client:
        response = client.post("/api/candidates/1/approve")
        assert response.status_code == 409
        assert "候选身份" in response.json()["detail"]


def test_batch_publish_resolves_only_unambiguous_candidate_clip(temp_db: None) -> None:
    from app.web.main import app

    with get_session() as db:
        db.add_all([_candidate(cid) for cid in range(1, 6)])
        for clip_id, cid in [(1, 2), (10, 1), (11, 3), (12, 3), (13, 5)]:
            status = ClipStatus.PUBLISHED if cid == 5 else ClipStatus.REVIEWING
            db.add(FinalClip(id=clip_id, candidate_id=cid, file_path=f"clip-{clip_id}.mp4", status=status))

    with TestClient(app) as client:
        response = client.post("/api/candidates/batch", json={"action": "publish", "candidate_ids": [1, 3, 4, 5, 9]})
    assert response.status_code == 200
    result = response.json()
    assert [item["candidate_id"] for item in result["failed"]] == [3, 4, 5, 9]
    with get_session() as db:
        assert db.get(FinalClip, 1).status == ClipStatus.REVIEWING
        assert db.get(FinalClip, 10).status == ClipStatus.READY
        assert db.get(FinalClip, 13).status == ClipStatus.PUBLISHED
    assert [item["clip_id"] for item in result["success"]] == [10]
    directory = session_upload_dir(None)
    assert json.loads((directory / "clip_10.json").read_bytes())["candidate_id"] == 1
    assert not (directory / "clip_1.json").exists()


def test_delete_excludes_competing_writer_through_reference_checks(temp_db: None) -> None:
    from app.db.session import engine
    from app.web.services.candidates import delete_candidate

    with get_session() as db:
        db.add(_candidate(1))
    assert engine.url.database
    with closing(sqlite3.connect(engine.url.database, timeout=0)) as writer:
        checks = 0

        def probe_writer(*, statement: str, **_kwargs: object) -> None:
            nonlocal checks
            if statement.startswith("SELECT"):
                with pytest.raises(sqlite3.OperationalError) as error:
                    writer.execute("BEGIN IMMEDIATE")
                assert error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
                checks += 1

        event.listen(engine, "before_cursor_execute", probe_writer, named=True)
        try:
            delete_candidate(1)
        finally:
            event.remove(engine, "before_cursor_execute", probe_writer)
        assert checks > 1
        writer.execute("BEGIN IMMEDIATE")
        writer.rollback()
    with get_session() as db:
        assert db.get(HighlightCandidate, 1) is None


def test_delete_detaches_terminal_task_and_removes_event_and_feedback(temp_db: None) -> None:
    from app.db.entities import HighlightEvent, SegmentTask, ThresholdFeedback
    from app.web.main import app

    with get_session() as db:
        db.add(_candidate(1))
        db.flush()
        db.add(HighlightEvent(id=7, candidate_id=1, session_id=1))
        db.add(SegmentTask(id=2, session_id=1, segment_id=1, event_id=7, candidate_id=1, stage="awaiting_review"))
        db.add(ThresholdFeedback(room_id=1, candidate_id=1, action="rejected", old_threshold=0.6, highlight_score=0.7))
    with TestClient(app) as client:
        assert client.delete("/api/candidates/1").status_code == 409
        with get_session() as db:
            task = db.get(SegmentTask, 2)
            task.stage = "completed"
            db.add(task)
        assert client.delete("/api/candidates/1").status_code == 200
    with get_session() as db:
        task = db.get(SegmentTask, 2)
        assert task.candidate_id is None and task.event_id is None and task.stage == "completed"
        assert db.get(HighlightEvent, 7) is None and db.get(HighlightCandidate, 1) is None
        assert db.get(ThresholdFeedback, 1) is None


def test_delete_preserves_references_and_continues_with_unlinked_candidates(temp_db: None) -> None:
    from app.db.entities import HighlightEvent
    from app.web.main import app
    from app.web.services.review_workflow import claim_event

    with get_session() as db:
        db.add_all([_candidate(cid) for cid in (1, 2, 3)])
        db.flush()
        claimed = HighlightEvent(id=7, candidate_id=1, session_id=1)
        claim_event(claimed, "reviewer", "reviewer")
        db.add(claimed)
        db.add(FinalClip(id=8, candidate_id=2, file_path="clip.mp4"))
    with TestClient(app) as client:
        response = client.delete("/api/candidates/1")
        assert response.status_code == 409
        assert "高光事件" in response.json()["detail"]
        batch = client.post("/api/candidates/batch", json={"action": "delete", "candidate_ids": [1, 2, 3]})
    assert batch.status_code == 200
    assert [item["candidate_id"] for item in batch.json()["failed"]] == [1, 2]
    assert batch.json()["success"] == [{"candidate_id": 3, "status": "deleted"}]
    with get_session() as db:
        assert db.get(HighlightEvent, 7).candidate_id == 1
        assert db.get(FinalClip, 8).candidate_id == 2
        assert db.get(HighlightCandidate, 1)
        assert db.get(HighlightCandidate, 2)
        assert db.get(HighlightCandidate, 3) is None
