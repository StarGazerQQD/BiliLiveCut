from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlmodel import select

from app.analysis.knowledge import decide, versions
from app.analysis.knowledge_search import search
from app.core.configuration import ConfigurationChange, save_configuration
from app.db.entities import HighlightCandidate, HighlightEvent, HighlightTopic, HotspotEvent, Topic
from app.db.session import get_session
from tests.integration.test_review_boundaries import _seed_candidate as seed_recording
from tests.integration.test_review_workflow import _seed_candidate, review_client
from tests.unit.test_editorial_review import _seed, _service

if TYPE_CHECKING:
    from pytest import MonkeyPatch

__all__ = ["review_client"]
ADMIN = ("admin", "admin-pass")
REVIEWER = ("alice", "alice-pass")


def test_feedback_is_opt_in_scoped_and_undoable(review_client: TestClient, tmp_path: Path) -> None:
    cid, _ = seed_recording(tmp_path)
    path = f"/review/api/{cid}"
    with review_client as client:
        assert client.post(path + "/adjust", json={"side": "start", "adjust_s": -1}, auth=ADMIN).is_success
        with get_session() as db:
            assert not search(db, "", category="feedback").items
        save_configuration(ConfigurationChange(values={"review_feedback_enabled": True}))
        assert client.post(
            path + "/adjust", json={"side": "start", "adjust_s": -2, "reason": "私有备注"}, auth=ADMIN
        ).is_success
        assert client.post(
            path + "/review", json={"decision": "rejected", "reason": "挂机背景音乐"}, auth=ADMIN
        ).is_success
        with get_session() as db:
            saved = search(db, "", category="feedback").items
            assert len(saved) == 2 and {v.scope.kind for v in saved} == {"room"}
            assert all(v.decision == "pending" and "私有备注" not in v.statement.body for v in saved)
            assert "提前 2 秒" in saved[1].statement.body
            decide(db, saved[0].entry, 1, "confirm", "admin")
        assert client.post(path + "/undo", auth=ADMIN).is_success
        with get_session() as db:
            assert versions(db, saved[0].entry)[-1].decision == "withdrawn"
            assert versions(db, saved[1].entry)[-1].decision == "pending"
        assert client.post(path + "/undo", auth=ADMIN).is_success
        with get_session() as db:
            assert versions(db, saved[1].entry)[-1].decision == "withdrawn"


def test_holdout_never_contributes_feedback(review_client: TestClient) -> None:
    from app.analysis.editorial_samples import assign

    cid = _seed_candidate()
    save_configuration(ConfigurationChange(values={"review_feedback_enabled": True}))
    with get_session() as db:
        assign(db, db.get_one(HighlightCandidate, cid).session_id, "holdout")
    with review_client as client:
        response = client.post(
            f"/review/api/{cid}/review", json={"decision": "rejected", "reason": "纯读答谢"}, auth=ADMIN
        )
        assert response.is_success
        with get_session() as db:
            assert not search(db, "", category="feedback").items


def test_group_before_pagination_is_blind_and_excludes_unknown_from_low(
    review_client: TestClient, monkeypatch: MonkeyPatch
) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "review_blind_mode", True)
    first = _seed_candidate()
    now = datetime.now(UTC).replace(tzinfo=None)
    with get_session() as db:
        sid = db.get_one(HighlightCandidate, first).session_id
        topic = Topic(session_id=sid, title="同一话题")
        db.add(topic)
        db.flush()
        for index in range(500):
            c = HighlightCandidate(
                session_id=sid, peak_ts=now, start_ts=now, end_ts=now + timedelta(seconds=8), dedup_hash=f"t-{index}"
            )
            db.add(c)
            db.flush()
            event = HighlightEvent(session_id=sid, candidate_id=c.id)
            db.add(event)
            if index == 499:
                db.flush()
                last = c.id
                db.add(HighlightTopic(event_id=event.id, topic_id=topic.id))
    with review_client as client:
        path = "/review/api/queue?triage=topic&limit=500"
        page = client.get(path, auth=ADMIN).json()
        assert page["total"] == 501 and len(page["items"]) == 500
        assert page["items"][0]["id"] == last and page["items"][0]["topic_title"] == "同一话题"
        tail = client.get(path + "&offset=500", auth=ADMIN).json()
        assert not tail["has_more"] and len({x["id"] for x in page["items"] + tail["items"]}) == 501
        hidden = client.get("/review/api/queue?triage=topic&limit=1", auth=REVIEWER).json()["items"][0]
        assert hidden["blinded"] and not {"advice", "topic_title", "confidence", "eligible"}.intersection(hidden)
        assert client.get("/review/api/queue?triage=low", auth=ADMIN).json()["total"] == 0
        result = client.post(
            "/api/candidates/batch", auth=ADMIN, json={"action": "reject_low", "candidate_ids": [first]}
        )
        assert result.json()["failed"][0]["candidate_id"] == first


def test_room_suggestions_count_candidates_and_follow_undo(review_client: TestClient, tmp_path: Path) -> None:
    from app.analysis.scoring_config import get_scoring_config

    first, _ = seed_recording(tmp_path)
    before = get_scoring_config().pre_roll_s
    with get_session() as db:
        original = db.get_one(HighlightCandidate, first)
        ids = [first]
        for i in range(2):
            c = HighlightCandidate(
                session_id=original.session_id,
                peak_ts=original.peak_ts,
                start_ts=original.start_ts,
                end_ts=original.end_ts,
                dedup_hash=f"note-{i}",
            )
            db.add(c)
            db.flush()
            ids.append(c.id)
            db.add(
                HighlightEvent(candidate_id=c.id, session_id=c.session_id, raw_start_ts=c.start_ts, raw_end_ts=c.end_ts)
            )
    with review_client as client:
        for cid, delta in zip(ids, (-1, -2, -6), strict=True):
            assert client.post(
                f"/review/api/{cid}/adjust", json={"adjust_s": delta, "side": "start"}, auth=ADMIN
            ).is_success
        path = "/review/api/queue?triage=advice"
        rows = client.get(path, auth=ADMIN).json()["items"]
        assert any("中位偏差为 +2 秒" in note for row in rows for note in row.get("suggestions", []))
        assert get_scoring_config().pre_roll_s == before
        assert client.post(f"/review/api/{first}/undo", auth=ADMIN).is_success
        assert not any(row.get("suggestions") for row in client.get(path, auth=ADMIN).json()["items"])


def test_low_group_rechecks_claim_and_undo_before_review(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    from app.pipeline.workers.analyze import score_hotspot_event

    hid, _ = _seed(pcm_wav)
    _service(monkeypatch, "needs_review")
    c = score_hotspot_event(hid)
    assert c is not None
    with get_session() as db:
        hotspot = db.get_one(HotspotEvent, hid)
        assert json.loads(hotspot.features_json)["event_enrichment"]["source"] == "llm"
        hotspot.semantic_confidence = 0.25
        db.add(hotspot)
    path = f"/review/api/{c.id}"
    batch = {"action": "reject_low", "candidate_ids": [c.id]}
    with review_client as client:
        group = client.get("/review/api/queue?triage=low", auth=ADMIN).json()
        assert [item["id"] for item in group["items"]] == [c.id]
        batch["triage_revisions"] = {str(c.id): group["items"][0]["triage_revision"]}
        assert (
            client.post("/api/candidates/batch", json=dict(batch, candidate_ids=[c.id, c.id]), auth=ADMIN).status_code
            == 422
        )
        assert client.post("/api/candidates/batch", json=batch, auth=REVIEWER).status_code == 403
        assert client.post(path + "/claim", auth=REVIEWER, json={}).is_success
        assert client.post("/api/candidates/batch", json=batch, auth=ADMIN).json()["failed"]
        assert client.post(path + "/release", auth=REVIEWER).is_success
        from app.db.entities import SegmentTask, TaskStatus

        with get_session() as db:
            task = db.exec(
                select(SegmentTask).where(SegmentTask.segment_id == db.exec(select(HighlightEvent)).one().segment_id)
            ).one()
            previous = task.stage
            task.stage = TaskStatus.ANALYZING
            db.add(task)
            db.flush()
            task_id = task.id
        assert client.get("/review/api/queue?triage=low", auth=ADMIN).json()["total"] == 0
        with get_session() as db:
            queued = db.get_one(SegmentTask, task_id)
            assert queued.stage == TaskStatus.ANALYZING
            queued.stage = previous
            db.add(queued)
        from app.db.entities import Transcript

        with get_session() as db:
            transcript = db.exec(select(Transcript)).one()
            transcript.final_text = "人工修正后的内容"
            db.add(transcript)
        assert client.post("/api/candidates/batch", json=batch, auth=ADMIN).json()["failed"]
        current = client.get("/review/api/queue?triage=low", auth=ADMIN).json()["items"][0]
        batch["triage_revisions"] = {str(c.id): current["triage_revision"]}
        assert client.post("/api/candidates/batch", json=batch, auth=ADMIN).json()["success"]
        assert client.post("/api/candidates/batch", json=batch, auth=ADMIN).json()["failed"]
        assert client.post(path + "/undo", auth=ADMIN).json()["review_status"] == "pending"


def test_adjacent_merge_preserves_originals_checks_gap_and_replays(review_client: TestClient, tmp_path: Path) -> None:
    cid, _ = seed_recording(tmp_path)
    with get_session() as db:
        sid = db.get_one(HighlightCandidate, cid).session_id
    path = f"/api/sessions/{sid}/editorial-selections"
    with review_client as client:

        def add(start: int) -> int:
            result = client.post(
                path,
                json={
                    "action": "add",
                    "reason": "检查合并",
                    "operation_id": str(uuid4()),
                    "start_s": start,
                    "end_s": start + 10,
                },
                auth=ADMIN,
            )
            assert result.is_success
            return result.json()[0]

        near, far = add(46), add(68)
        request = {
            "operation_id": str(uuid4()),
            "action": "merge",
            "parents": [near, cid],
            "reason": "合并",
            "adjacent_only": True,
        }
        merged = client.post(path, json=request, auth=ADMIN)
        assert merged.is_success
        assert client.post(path, json=request, auth=ADMIN).json() == merged.json()
        invalid = client.post(path, json=dict(request, operation_id=str(uuid4()), parents=[near, far]), auth=ADMIN)
        assert invalid.status_code in (400, 409, 422) and "8 秒" in invalid.text
        with get_session() as db:
            assert len(db.exec(select(HighlightCandidate)).all()) == 4
            from app.analysis.reanalysis_policy import event_protection_reason

            derived = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == merged.json()[0])).one()
            assert event_protection_reason(db, derived) == "human_decision"
