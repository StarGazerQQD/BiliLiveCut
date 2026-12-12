from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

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


def test_delete_preserves_references_and_continues_with_unlinked_candidates(temp_db: None) -> None:
    from app.db.entities import HighlightEvent
    from app.web.main import app

    with get_session() as db:
        db.add_all([_candidate(cid) for cid in (1, 2, 3)])
        db.flush()
        db.add(HighlightEvent(id=7, candidate_id=1, session_id=1))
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
