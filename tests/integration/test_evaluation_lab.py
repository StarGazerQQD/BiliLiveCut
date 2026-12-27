from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi.testclient import TestClient
from sqlmodel import select

from app.analysis.editorial_samples import assign
from app.db.entities import HighlightCandidate, HighlightEvent, RawSegment, ReviewStatus
from app.db.session import get_session
from app.pipeline.workers.analyze import score_hotspot_event
from tests.integration.test_review_workflow import review_client as review_client
from tests.unit.test_editorial_review import _seed, _service

if TYPE_CHECKING:
    from pytest import MonkeyPatch

ADMIN = ("admin", "admin-pass")


def test_lab_freezes_only_human_labels_and_never_applies_experiments(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    hid, _ = _seed(pcm_wav)
    _service(monkeypatch, "recommend")
    candidate = score_hotspot_event(hid)
    assert candidate is not None
    path = f"/api/sessions/{candidate.session_id}/evaluation-lab"
    assert review_client.post(path, auth=("alice", "alice-pass")).status_code == 403
    assert review_client.post(path, auth=ADMIN).status_code == 409
    with get_session() as db:
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).one()
        event.review_status = ReviewStatus.APPROVED_SOLO
        event.review_by = "manual"
        row = db.get(HighlightCandidate, candidate.id)
        assert row is not None
        features = json.loads(row.features_json or "{}")
        features["features"] = {"volume": 1, "danmaku": 0}
        row.features_json = json.dumps(features)
    response = review_client.post(path, auth=ADMIN)
    assert response.status_code == 200, response.text
    state = response.json()
    version = state["versions"][0]
    assert version["positive"] == version["replayable"] == 1
    assert review_client.post(path, auth=ADMIN).json()["versions"] == [version]
    assert "excerpts" not in response.text and "api_key" not in response.text
    compare = {
        "version": version["id"],
        "left": {"rules": {"weights": state["weights"] | {"volume": 1, "danmaku": 0}}},
        "right": {"rules": {"weights": state["weights"] | {"volume": 0, "danmaku": 1}}},
    }
    metrics = review_client.post(path + "/compare", json=compare, auth=ADMIN).json()
    assert metrics["left"]["recall"] == 1 and metrics["right"]["recall"] == 0
    assert metrics["left"]["false_positive_rate"] is None
    assert metrics["left"]["curve"][-1]["tokens"] == 0
    sent = _service(monkeypatch, "reject")
    route = state["routes"][0]["id"]
    replay = {"version": version["id"], "route": route, "confirm": True}
    assert review_client.post(path + "/step", json=replay | {"route": "0" * 64}, auth=ADMIN).status_code == 409
    assert not sent
    result = review_client.post(path + "/step", json=replay, auth=ADMIN)
    assert result.status_code == 200, result.text
    assert result.json()["remaining"] == 0 and len(sent) == 1
    assert review_client.post(path + "/step", json=replay, auth=ADMIN).json()["remaining"] == 0
    assert len(sent) == 1
    compare["right"] = {"route": route}
    metrics = review_client.post(path + "/compare", json=compare, auth=ADMIN).json()
    assert metrics["right"]["recall"] == 0 and metrics["common"] == 1
    with get_session() as db:
        event = db.get(HighlightEvent, event.id)
        assert event and event.review_status == ReviewStatus.APPROVED_SOLO
        event.review_status = ReviewStatus.REJECTED
    assert len(review_client.post(path, auth=ADMIN).json()["versions"]) == 2
    assert review_client.post(path + "/compare", json=compare, auth=ADMIN).json() == metrics
    assert len(sent) == 1


def test_lab_protects_holdout(review_client: TestClient, pcm_wav: Path) -> None:
    _, segment_id = _seed(pcm_wav)
    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        assert segment
        sid = segment.session_id
        assign(db, sid, "holdout")
    assert review_client.get(f"/api/sessions/{sid}/evaluation-lab", auth=ADMIN).status_code == 409
