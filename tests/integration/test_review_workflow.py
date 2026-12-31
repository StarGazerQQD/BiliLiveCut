"""多人审核队列、权限、草稿、盲审、撤销和审计回归测试。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import select  # noqa: E402

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


def _seed_candidate() -> int:
    from app.db.entities import HighlightCandidate, HighlightEvent, LiveRoom, RecordingSession, SessionStatus
    from app.db.session import get_session

    now = datetime.now(UTC).replace(microsecond=0)
    with get_session() as db:
        room = LiveRoom(input_url="review", room_id=200, authorized=True)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status=SessionStatus.STOPPED, ended_at=now)
        db.add(session)
        db.flush()
        candidate = HighlightCandidate(
            session_id=session.id,
            peak_ts=now,
            start_ts=now - timedelta(seconds=20),
            end_ts=now + timedelta(seconds=20),
            rule_score=0.8,
            llm_score=0.9,
            highlight_score=0.85,
            reason="model reason",
            dedup_hash=f"review-{session.id}",
        )
        db.add(candidate)
        db.flush()
        candidate_id = candidate.id
        assert candidate_id is not None
        db.add(
            HighlightEvent(
                candidate_id=candidate_id,
                session_id=session.id,
                raw_start_ts=candidate.start_ts,
                raw_end_ts=candidate.end_ts,
            )
        )
    return candidate_id


def test_queue_filters_before_pagination_and_counts_all_history(review_client: TestClient) -> None:
    from app.db.entities import HighlightCandidate, HighlightEvent
    from app.db.session import get_session

    now = datetime.now(UTC)
    ids: list[int] = []
    with get_session() as db:
        for index in range(504):
            candidate = HighlightCandidate(
                session_id=1, peak_ts=now, start_ts=now, end_ts=now, dedup_hash=f"page-{index}", created_at=now
            )
            db.add(candidate)
            db.flush()
            ids.append(candidate.id)
            db.add(
                HighlightEvent(
                    candidate_id=candidate.id, session_id=1, review_status="approved_solo" if index < 500 else "pending"
                )
            )
    with review_client as client:
        first = client.get("/review/api/queue?limit=2", auth=("alice", "alice-pass")).json()
        second = client.get("/review/api/queue?limit=2&offset=2", auth=("alice", "alice-pass")).json()
        assert first["counts"] == {"pending": 4, "claimed": 0, "reviewed": 500}
        assert first["total"] == 4 and first["has_more"] and not second["has_more"]
        assert [row["id"] for row in first["items"] + second["items"]] == ids[500:]
        client.post(f"/review/api/{ids[-1]}/claim", json={"force": False}, auth=("alice", "alice-pass"))
        mine = client.get("/review/api/queue?status=all&mine=true&limit=1", auth=("alice", "alice-pass")).json()
        assert mine["total"] == 1 and mine["items"][0]["id"] == ids[-1]


def test_review_and_configuration_schema_match_public_fields(review_client: TestClient) -> None:
    from app.web.main import app

    candidate_id = _seed_candidate()
    fields = app.openapi()["components"]["schemas"]
    assert "schema" in fields["ConfigurationFieldView"]["properties"]
    assert "schema_" not in fields["ConfigurationFieldView"]["properties"]
    with review_client as client:
        for endpoint, name in (("queue", "ReviewQueueResponse"), (str(candidate_id), "ReviewDetailResponse")):
            response = client.get(f"/review/api/{endpoint}", auth=("alice", "alice-pass"))
            assert response.status_code == 200
            assert set(response.json()) == set(fields[name]["properties"])
    assert {
        "undone",
        "review_status",
        "adjusted_start_ts",
        "adjusted_end_ts",
        "event_id",
        "duration_s",
        "reason",
        "version",
        "start_ts",
        "end_ts",
    } <= set(fields["ReviewMutationResponse"]["properties"])


def test_queue_excludes_broken_events_before_pagination_but_detail_rejects_them(review_client: TestClient) -> None:
    from app.db.entities import HighlightCandidate, HighlightEvent
    from app.db.session import get_session

    now = datetime.now(UTC)
    with get_session() as db:
        for index in range(1, 5):
            db.add(
                HighlightCandidate(
                    id=index,
                    session_id=1,
                    peak_ts=now,
                    start_ts=now,
                    end_ts=now,
                    dedup_hash=f"partial-{index}",
                    created_at=now,
                )
            )
            db.flush()
            if index != 2:
                db.add(HighlightEvent(candidate_id=index, session_id=2 if index == 3 else 1))
    auth = ("alice", "alice-pass")
    with review_client as client:
        response = client.get("/review/api/queue?limit=1&offset=1", auth=auth)
        assert response.status_code == 200
        page = response.json()
        assert page["counts"]["pending"] == page["total"] == 2
        assert not page["has_more"] and [row["id"] for row in page["items"]] == [4]
        for broken in (2, 3):
            assert client.get(f"/review/api/{broken}", auth=auth).status_code == 409
    with get_session() as db:
        assert len(db.exec(select(HighlightCandidate)).all()) == 4
        assert len(db.exec(select(HighlightEvent)).all()) == 3


def test_only_admin_sees_existing_clip_paths(review_client: TestClient) -> None:
    from app.db.entities import FinalClip
    from app.db.session import get_session

    cid = _seed_candidate()
    with get_session() as db:
        clip = FinalClip(candidate_id=cid, file_path="private/review.mp4")
        db.add(clip)
        db.flush()
        clip_id = clip.id
    with review_client as client:
        path = f"/review/api/{cid}"
        admin = client.get(path, auth=("admin", "admin-pass")).json()["existing_clips"][0]
        reviewer = client.get(path, auth=("alice", "alice-pass")).json()["existing_clips"][0]
        assert admin.pop("file_path") == "private/review.mp4"
        assert reviewer == admin
        assert reviewer["video_url"] == f"/api/clips/{clip_id}/video"


def test_review_transcript_and_sc_resolve_the_same_registered_media_with_role_permissions(
    review_client: TestClient, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    from app.core.config import settings
    from app.db.entities import AppSetting, Danmaku, HighlightCandidate, RawSegment, Transcript
    from app.db.session import get_session
    from app.recording.source_clocks import CLOCK_PREFIX, MessageClock

    monkeypatch.setattr(settings, "storage_root", str(tmp_path))
    cid = _seed_candidate()
    with get_session() as db:
        candidate = db.get(HighlightCandidate, cid)
        assert candidate is not None
        sid = candidate.session_id
        raw = tmp_path / "raw" / f"session_{sid}"
        raw.mkdir(parents=True, exist_ok=True)
        for index, (start, end) in enumerate(
            ((candidate.start_ts, candidate.peak_ts), (candidate.peak_ts, candidate.end_ts))
        ):
            path = raw / f"part{index}.mp4"
            path.write_bytes(bytes([index]) * 512)
            segment = RawSegment(
                session_id=sid, seq=index, file_path=str(path), start_ts=start, end_ts=end, duration_s=20
            )
            db.add(segment)
            db.flush()
            if index == 1:
                db.add(Transcript(segment_id=segment.id, final_text="独立的完整分段转写"))
        dm = Danmaku(
            session_id=sid,
            room_id=200,
            ts=candidate.peak_ts + timedelta(seconds=5),
            msg_type="superchat",
            content="测试",
        )
        db.add(dm)
        db.flush()
        occurred = candidate.peak_ts.replace(tzinfo=UTC) + timedelta(seconds=2)
        db.add(AppSetting(key=f"{CLOCK_PREFIX}{dm.id}", value=MessageClock(occurred_at=occurred).model_dump_json()))

    admin = ("admin", "admin-pass")
    reviewer = ("alice", "alice-pass")
    with review_client as client:
        location = client.get(f"/review/api/{cid}", auth=admin).json()["source_location"]
        assert location["status"] == "located" and len(location["spans"]) == 2
        timeline = client.get(f"/api/sessions/{sid}/timeline", auth=admin).json()
        candidate_point = next(point for point in timeline["points"] if point["candidate_id"] == cid)
        assert candidate_point["source_location"]["evidence_id"] == location["evidence_id"]
        source = location["spans"][1]["media_url"]
        restricted = client.get(f"/review/api/{cid}", auth=reviewer).json()
        assert all(s["media_url"] is None for s in restricted["source_location"]["spans"])
        assert restricted["media_url"] == f"/review/api/{cid}/preview"
        assert client.get(source, auth=reviewer).status_code == 403
        played = client.get(source, headers={"Range": "bytes=1-7"}, auth=admin)
        assert played.status_code == 206 and played.content == b"\x01" * 7
        comment = client.get(f"/api/danmaku?session_id={sid}", auth=admin).json()["recent"][0]["source_location"]
        assert (comment["spans"][0]["media_url"], comment["spans"][0]["source_start_s"]) == (source, 2)
        results = client.get(f"/api/transcripts?session_id={sid}", auth=admin).json()
        transcript = results[0]["source_location"]
        assert results[0]["evidence_id"] == transcript["evidence_id"]
        assert transcript["spans"][0]["media_url"] == source and transcript["spans"][0]["source_end_s"] == 20


@pytest.fixture()
def review_client(temp_db: None, monkeypatch: MonkeyPatch) -> Iterator[TestClient]:
    """启用管理员和两个审核员账号。"""
    from app.web import main
    from app.web.services import notifications

    monkeypatch.setattr(main, "_ADMIN_PASSWORD", "admin-pass")
    monkeypatch.setattr(main, "_REVIEWER_PASSWORDS", {"alice": "alice-pass", "bob": "bob-pass"})
    main._rate_buckets.clear()
    notifications._NOTIFICATIONS.clear()
    yield TestClient(main.app)
    main._rate_buckets.clear()
    notifications._NOTIFICATIONS.clear()


def test_model_output_history_only_exposes_candidate_hotspot_outside_blind_review(
    review_client: TestClient, monkeypatch: MonkeyPatch
) -> None:
    from app.analysis.model_outputs import ModelOutput, OutputIssue, output_prefix
    from app.core.config import settings
    from app.db.entities import AppSetting, HighlightCandidate, HotspotEvent
    from app.db.session import get_session

    cid = _seed_candidate()
    with get_session() as db:
        candidate = db.get_one(HighlightCandidate, cid)
        sid = candidate.session_id
        hotspot = HotspotEvent(
            event_key="output-history",
            session_id=sid,
            candidate_id=cid,
            start_ts=candidate.start_ts,
            peak_ts=candidate.peak_ts,
            end_ts=candidate.end_ts,
        )
        db.add(hotspot)
        db.flush()
        assert hotspot.id is not None
        for target, body in ((hotspot.id, "本候选草稿"), (hotspot.id + 10, "其他候选正文")):
            item = ModelOutput(
                kind="hotspot",
                target_id=target,
                operation_id="op",
                stage="explanation",
                number=1,
                body=body,
                status="needs_review",
                issues=[OutputIssue(reason="事件尚待复核")],
            )
            db.add(
                AppSetting(key=f"{output_prefix(sid, 'hotspot', target)}op:1:explanation", value=item.model_dump_json())
            )
    path = f"/review/api/{cid}/model-outputs"
    reviewer = ("alice", "alice-pass")
    admin = ("admin", "admin-pass")
    with review_client as client:
        monkeypatch.setattr(settings, "review_blind_mode", True)
        assert client.get(path, auth=reviewer).status_code == 403
        assert client.get(f"/api/sessions/{sid}/model-outputs", auth=reviewer).status_code == 403
        assert [r["body"] for r in client.get(path, auth=admin).json()] == ["本候选草稿"]
        monkeypatch.setattr(settings, "review_blind_mode", False)
        assert [r["body"] for r in client.get(path, auth=reviewer).json()] == ["本候选草稿"]
        assert client.get(path + "?offset=1&limit=1", auth=reviewer).json() == []
        assert client.put(f"/api/sessions/{sid}/editorial-sample?split=holdout", auth=admin).status_code == 200
        assert client.get(path, auth=reviewer).status_code == 403


def test_reviewer_role_is_limited_to_review_routes(review_client: TestClient) -> None:
    """审核员可进入审核队列，但不能访问普通管理 API。"""
    with review_client as client:
        queue = client.get("/review/api/queue", auth=("alice", "alice-pass"))
        forbidden = client.get("/api/stats", auth=("alice", "alice-pass"))
    assert queue.status_code == 200
    assert queue.json()["role"] == "reviewer"
    assert forbidden.status_code == 403


@pytest.mark.parametrize("holdout", [False, True])
def test_review_feedback_respects_frozen_split_and_undo(review_client: TestClient, holdout: bool) -> None:
    from app.db.entities import HighlightCandidate, LiveRoom, RecordingSession, ThresholdFeedback
    from app.db.session import get_session

    cid = _seed_candidate()
    with get_session() as db:
        sid = db.get_one(HighlightCandidate, cid).session_id
        room = db.get_one(LiveRoom, db.get_one(RecordingSession, sid).room_id)
        room.auto_threshold_enabled = True
        db.add(room)
    reviewer = ("alice", "alice-pass")
    with review_client as client:
        sample = f"/api/sessions/{sid}/editorial-sample"
        if holdout:
            assert client.put(sample + "?split=holdout", auth=("admin", "admin-pass")).status_code == 200
        path = f"/review/api/{cid}"
        assert client.post(path + "/claim", json={"force": False}, auth=reviewer).status_code == 200
        assert (
            client.post(
                path + "/review", json={"decision": "rejected", "reason": "边界较早", "goal": "故事"}, auth=reviewer
            ).status_code
            == 200
        )
        with get_session() as db:
            feedback = db.exec(select(ThresholdFeedback).where(ThresholdFeedback.candidate_id == cid)).all()
            assert [r.action for r in feedback] == ([] if holdout else ["rejected"])
        if holdout:
            assert client.get(path, auth=reviewer).json()["viewer"]["blinded"]
        assert client.post(path + "/claim", json={"force": False}, auth=reviewer).status_code == 200
        assert client.post(path + "/undo", auth=reviewer).status_code == 200
        assert client.get(sample, auth=("admin", "admin-pass")).json() == ("holdout" if holdout else "tuning")
    with get_session() as db:
        assert not db.exec(select(ThresholdFeedback).where(ThresholdFeedback.candidate_id == cid)).all()


def test_claim_collision_blind_queue_and_draft_privacy(review_client: TestClient) -> None:
    """有效领取不可被覆盖，盲审隐藏评分，草稿不泄露给其他审核员。"""
    candidate_id = _seed_candidate()
    with review_client as client:
        queue = client.get("/review/api/queue", auth=("alice", "alice-pass")).json()
        assert queue["items"][0]["score"] is None
        assert queue["items"][0]["reason"] is None

        claimed = client.post(
            f"/review/api/{candidate_id}/claim",
            json={"force": False},
            auth=("alice", "alice-pass"),
        )
        collision = client.post(
            f"/review/api/{candidate_id}/claim",
            json={"force": False},
            auth=("bob", "bob-pass"),
        )
        draft = client.put(
            f"/review/api/{candidate_id}/draft",
            json={"decision": "hold", "reason": "需要回看"},
            auth=("alice", "alice-pass"),
        )
        alice_view = client.get(f"/review/api/{candidate_id}", auth=("alice", "alice-pass")).json()
        bob_view = client.get(f"/review/api/{candidate_id}", auth=("bob", "bob-pass")).json()

    assert claimed.status_code == 200
    assert collision.status_code == 409
    assert draft.status_code == 200
    assert alice_view["candidate"]["highlight_score"] is None
    assert alice_view["score_breakdown"] == []
    assert alice_view["workflow"]["draft"]["reason"] == "需要回看"
    assert bob_view["workflow"]["draft"] is None


def test_review_workflow_rejects_old_or_partial_persisted_format(temp_db: None) -> None:
    """审核工作流不迁移缺版本、旧 task_stage 或缺字段快照。"""
    from app.db.entities import HighlightEvent
    from app.web.services.review_workflow import workflow

    old_workflow = {
        "claimed_by": None,
        "claimed_at": None,
        "claim_expires_at": None,
        "draft": None,
        "history": [{"task_stage": "awaiting_review"}],
    }
    event = HighlightEvent(
        candidate_id=1,
        session_id=1,
        features_json=json.dumps({"_review_workflow": old_workflow}),
    )

    with pytest.raises(ValueError, match="审核工作流"):
        workflow(event)


@pytest.mark.parametrize(
    "conflict",
    [
        "rendering",
        "publishing",
        "lease",
        "past_lease",
        "published",
        "missing_task",
        "missing_clip",
        "uploading",
        "scheduled",
        "reconciliation_required",
    ],
)
def test_undo_conflict_preserves_history_and_current_results(review_client: TestClient, conflict: str) -> None:
    from app.db.entities import ClipStatus, FinalClip, HighlightCandidate, HighlightEvent, SegmentTask, TaskStatus
    from app.db.session import get_session
    from app.web.services.review_workflow import push_history

    cid = _seed_candidate()
    with get_session() as db:
        candidate = db.get(HighlightCandidate, cid)
        assert candidate is not None
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == cid)).one()
        task = SegmentTask(
            segment_id=9001, session_id=candidate.session_id, candidate_id=cid, stage=TaskStatus.AWAITING_REVIEW
        )
        clip = FinalClip(candidate_id=cid, file_path="review.mp4", status=ClipStatus.REVIEWING)
        if conflict == "past_lease":
            task.lease_token = "fixture-before"
        db.add_all([task, clip])
        db.flush()
        push_history(db, event, candidate, action="submit_review", actor="admin")
        if conflict in {"rendering", "publishing"}:
            task.stage = conflict
        task.lease_token = "fixture-current" if conflict == "lease" else None
        if conflict == "published":
            clip.status = ClipStatus.PUBLISHED
        if conflict in {"uploading", "scheduled", "reconciliation_required"}:
            from app.db.entities import UploadTask

            db.add(UploadTask(clip_id=clip.id, uploader="biliup", status=conflict))
        if conflict == "missing_task":
            db.delete(task)
        if conflict == "missing_clip":
            db.delete(clip)
        saved = event.features_json

    with review_client as client:
        result = client.post(f"/review/api/{cid}/undo", auth=("admin", "admin-pass"))
        assert result.status_code == 409, result.text
    with get_session() as db:
        assert db.get(HighlightEvent, event.id).features_json == saved
        current = db.get(SegmentTask, task.id)
        assert (current is None) == (conflict == "missing_task")
        if current is not None:
            assert (current.stage, current.lease_token) == (task.stage, task.lease_token)
        existing = db.get(FinalClip, clip.id)
        assert (existing is None) == (conflict == "missing_clip")
        if existing is not None:
            assert existing.status == clip.status


def test_review_submission_releases_claim_and_can_be_undone(
    review_client: TestClient,
    monkeypatch: MonkeyPatch,
) -> None:
    """提交决策后自动释放，重新领取后可撤销并留下审计记录。"""
    from app.db.entities import (
        CandidateStatus,
        ClipStatus,
        FinalClip,
        HighlightCandidate,
        HighlightEvent,
        ReviewStatus,
        SegmentTask,
        SystemLog,
        TaskStatus,
    )
    from app.db.session import get_session
    from app.pipeline import highlight_feedback

    feedback_calls: list[tuple[int, str, str]] = []

    def record_feedback(
        candidate_id: int,
        *,
        decision: str,
        reviewed_by: str,
        reviewed_at: datetime | None = None,
    ) -> None:
        feedback_calls.append((candidate_id, decision, reviewed_by))

    monkeypatch.setattr(highlight_feedback, "record_candidate_review_feedback", record_feedback)

    candidate_id = _seed_candidate()
    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        assert candidate is not None
        clip = FinalClip(
            candidate_id=candidate_id,
            file_path="reviewing.mp4",
            status=ClipStatus.REVIEWING,
        )
        db.add(clip)
        db.flush()
        clip_id = clip.id
        task = SegmentTask(
            segment_id=9001,
            session_id=candidate.session_id,
            candidate_id=candidate_id,
            clip_id=clip_id,
            stage=TaskStatus.AWAITING_PUBLISH_CONFIRMATION,
            stage_key="stage:9001:awaiting_publish_confirmation",
        )
        db.add(task)
        db.flush()
        task_id = task.id
    assert clip_id is not None
    assert task_id is not None

    auth = ("alice", "alice-pass")
    with review_client as client:
        client.post(f"/review/api/{candidate_id}/claim", json={"force": False}, auth=auth)
        submitted = client.post(
            f"/review/api/{candidate_id}/review",
            json={"decision": "rejected", "reason": "无有效内容"},
            auth=auth,
        )
        after_submit = client.get(f"/review/api/{candidate_id}", auth=auth).json()
        clips_after_submit = client.get("/api/clips", auth=("admin", "admin-pass")).json()
        client.post(f"/review/api/{candidate_id}/claim", json={"force": False}, auth=auth)
        undone = client.post(f"/review/api/{candidate_id}/undo", auth=auth)
        clips_after_undo = client.get("/api/clips", auth=("admin", "admin-pass")).json()
        audit = client.get("/review/api/audit", auth=("admin", "admin-pass"))

    assert submitted.status_code == 200
    assert after_submit["workflow"]["claim"]["active"] is False
    assert all(item["id"] != clip_id for item in clips_after_submit)
    assert undone.status_code == 200
    assert undone.json()["review_status"] == ReviewStatus.PENDING
    assert any(item["id"] == clip_id and item["status"] == ClipStatus.REVIEWING for item in clips_after_undo)
    assert audit.status_code == 200
    assert {item["event"] for item in audit.json()["items"]} >= {
        "review.claim",
        "review.submit_review",
        "review.undo",
    }

    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).one()
        clip = db.get(FinalClip, clip_id)
        task = db.get(SegmentTask, task_id)
        logs = db.exec(select(SystemLog).where(SystemLog.module == "review")).all()
    assert candidate is not None and candidate.status == CandidateStatus.PENDING
    assert event.review_status == ReviewStatus.PENDING
    assert clip is not None and clip.status == ClipStatus.REVIEWING
    assert task is not None and task.stage == TaskStatus.AWAITING_PUBLISH_CONFIRMATION
    assert task.stage_key == "stage:9001:awaiting_publish_confirmation"
    assert len(logs) >= 4
    assert feedback_calls == [
        (candidate_id, ReviewStatus.REJECTED, "alice"),
        (candidate_id, ReviewStatus.PENDING, "alice"),
    ]


def test_review_submission_does_not_fail_after_threshold_learning_error(
    review_client: TestClient,
    monkeypatch: MonkeyPatch,
) -> None:
    """审核事务已提交后，阈值学习异常只能降级记录，不能返回 500。"""
    from app.analysis import threshold_learning

    def fail_sync(candidate_id: int, *, decision: str) -> dict[str, object]:
        raise ValueError(f"invalid feedback candidate={candidate_id} decision={decision}")

    monkeypatch.setattr(threshold_learning, "sync_candidate_feedback", fail_sync)
    candidate_id = _seed_candidate()
    auth = ("alice", "alice-pass")
    with review_client as client:
        claimed = client.post(f"/review/api/{candidate_id}/claim", json={"force": False}, auth=auth)
        submitted = client.post(
            f"/review/api/{candidate_id}/review",
            json={"decision": "hold", "reason": "稍后复核"},
            auth=auth,
        )

    assert claimed.status_code == 200
    assert submitted.status_code == 200
    assert submitted.json()["status"] == "hold"


@pytest.mark.parametrize(
    ("decision", "expected_stage"),
    [
        ("hold", "reviewed_waiting_action"),
        ("end_too_early", "reviewed_waiting_action"),
        ("approved_solo", "queued_for_render"),
    ],
)
def test_review_submission_advances_linked_task_state(
    review_client: TestClient,
    decision: str,
    expected_stage: str,
) -> None:
    """人工反馈必须离开 awaiting_review，独立成片还要立即进入渲染队列。"""
    from app.db.entities import HighlightCandidate, RawSegment, SegmentTask, TaskStatus
    from app.db.session import get_session

    candidate_id = _seed_candidate()
    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        assert candidate is not None
        db.add(RawSegment(id=9100 + candidate_id, session_id=candidate.session_id, seq=0, file_path="source.mp4"))
        task = SegmentTask(
            segment_id=9100 + candidate_id,
            session_id=candidate.session_id,
            candidate_id=candidate_id,
            stage=TaskStatus.AWAITING_REVIEW,
            pipeline_key=f"pipeline:{9100 + candidate_id}",
        )
        db.add(task)
        db.flush()
        task_id = task.id
    assert task_id is not None

    auth = ("alice", "alice-pass")
    # 此处验证审核事务的排队结果，不启动 lifespan 中会立即领取任务的消费者。
    try:
        claimed = review_client.post(f"/review/api/{candidate_id}/claim", json={"force": False}, auth=auth)
        submitted = review_client.post(
            f"/review/api/{candidate_id}/review",
            json={"decision": decision, "reason": "回归测试"},
            auth=auth,
        )
    finally:
        review_client.close()

    assert claimed.status_code == 200
    assert submitted.status_code == 200
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        assert task is not None
        assert task.stage == expected_stage


def test_preview_and_waveform_reject_event_from_another_session(review_client: TestClient) -> None:
    from app.db.entities import HighlightEvent
    from app.db.session import get_session

    candidate_id = _seed_candidate()
    with get_session() as db:
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).one()
        event.session_id += 1
        db.add(event)
    with review_client as client:
        for endpoint in ("preview", "waveform"):
            response = client.get(f"/review/api/{candidate_id}/{endpoint}", auth=("alice", "alice-pass"))
            assert response.status_code == 409
            assert "同一录制场次" in response.text


def test_invalid_review_relationship_returns_conflict_without_partial_audit(review_client: TestClient) -> None:
    from app.db.entities import HighlightCandidate, HighlightEvent, RawSegment, SegmentTask
    from app.db.session import get_session

    candidate_id = _seed_candidate()
    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        segment = RawSegment(session_id=candidate.session_id, seq=0, file_path="source.mp4")
        db.add(segment)
        db.flush()
        task = SegmentTask(segment_id=segment.id, session_id=99999, candidate_id=candidate_id, stage="awaiting_review")
        db.add(task)
        db.flush()
        task_id = task.id
    auth = ("alice", "alice-pass")
    with review_client as client:
        assert client.post(f"/review/api/{candidate_id}/claim", json={"force": False}, auth=auth).status_code == 200
        with get_session() as db:
            event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).one()
            before = event.model_dump()
        result = client.post(
            f"/review/api/{candidate_id}/review", json={"decision": "approved_solo", "reason": "批准"}, auth=auth
        )
    assert result.status_code == 409
    with get_session() as db:
        assert db.get(HighlightEvent, before["id"]).model_dump() == before
        assert db.get(HighlightCandidate, candidate_id).status == "pending"
        assert db.get(SegmentTask, task_id).stage == "awaiting_review"


def test_unlinked_approved_candidate_enqueues_background_render(
    review_client: TestClient,
    monkeypatch: MonkeyPatch,
) -> None:
    """没有主 SegmentTask 的额外爆点通过审核后也必须进入后台出片作业。"""
    from app.db.job_store import require_candidate_identity
    from app.db.session import get_session
    from app.web.services.background_jobs import web_job_manager

    calls: list[tuple[str, dict[str, object]]] = []

    async def fake_enqueue(job_type: str, payload: dict[str, object], **_kwargs: object) -> dict[str, object]:
        calls.append((job_type, payload))
        return {"id": "job-1", "status": "queued"}

    monkeypatch.setattr(web_job_manager, "enqueue", fake_enqueue)
    candidate_id = _seed_candidate()
    with get_session() as db:
        identity = require_candidate_identity(db, candidate_id)
    auth = ("alice", "alice-pass")
    with review_client as client:
        client.post(f"/review/api/{candidate_id}/claim", json={"force": False}, auth=auth)
        submitted = client.post(
            f"/review/api/{candidate_id}/review",
            json={"decision": "approved_solo", "reason": "独立成片"},
            auth=auth,
        )

    assert submitted.status_code == 200
    assert submitted.json()["job"]["id"] == "job-1"
    assert calls == [
        ("candidate_render", {"candidate_id": candidate_id, "candidate_identity": identity, "reviewed_by": "alice"})
    ]


def test_background_candidate_render_keeps_task_lease_until_clip_is_recorded(
    temp_db: None,
    monkeypatch: MonkeyPatch,
) -> None:
    """网页后台渲染必须持有心跳租约，且成功后把任务推进到成品阶段。"""
    import threading

    from app.db.entities import FinalClip, HighlightCandidate, HighlightEvent, RawSegment, SegmentTask, TaskStatus
    from app.db.session import get_session
    from app.pipeline import heartbeat, orchestrator
    from app.pipeline.stale_recovery import recover_orphans
    from app.web.services.candidates import approve_candidate_sync

    candidate_id = _seed_candidate()
    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        assert candidate is not None
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate_id)).one()
        db.add(RawSegment(id=9101, session_id=candidate.session_id, seq=0, file_path="source.mp4"))
        task = SegmentTask(
            segment_id=9101,
            session_id=candidate.session_id,
            candidate_id=candidate_id,
            event_id=event.id,
            stage=TaskStatus.AWAITING_REVIEW,
            stage_key="stage:9101:awaiting_review",
        )
        db.add(task)
        db.flush()
        task_id = task.id
    assert task_id is not None

    heartbeat_calls: list[tuple[int, str | None, str | None]] = []
    heartbeat_stop = threading.Event()

    def fake_start_heartbeat(
        claimed_task_id: int,
        lease_token: str | None = None,
        expected_stage: str | None = None,
    ) -> threading.Event:
        heartbeat_calls.append((claimed_task_id, lease_token, expected_stage))
        return heartbeat_stop

    def fake_produce_clip(render_candidate_id: int, **_kwargs: object) -> FinalClip:
        assert render_candidate_id == candidate_id
        with get_session() as db:
            claimed = db.get(SegmentTask, task_id)
            assert claimed is not None
            assert claimed.stage == TaskStatus.RENDERING
            assert claimed.heartbeat_at is not None
            assert claimed.lease_token
        recover_orphans()
        with get_session() as db:
            claimed = db.get(SegmentTask, task_id)
            assert claimed is not None
            assert claimed.stage == TaskStatus.RENDERING
            clip = FinalClip(candidate_id=candidate_id, file_path="approved.mp4")
            db.add(clip)
            db.flush()
            clip_id = clip.id
        assert clip_id is not None
        return clip

    monkeypatch.setattr(heartbeat, "start_heartbeat_thread", fake_start_heartbeat)
    monkeypatch.setattr(orchestrator, "produce_clip", fake_produce_clip)

    clip_id = approve_candidate_sync(candidate_id, reviewed_by="alice")

    assert clip_id is not None
    assert heartbeat_stop.is_set()
    assert len(heartbeat_calls) == 1
    claimed_task_id, lease_token, expected_stage = heartbeat_calls[0]
    assert claimed_task_id == task_id
    assert lease_token
    assert expected_stage == TaskStatus.RENDERING
    with get_session() as db:
        task = db.get(SegmentTask, task_id)
        assert task is not None
        assert task.stage == TaskStatus.RENDERED
        assert task.clip_id == clip_id


def test_admin_can_force_take_over_claim(review_client: TestClient) -> None:
    """管理员只有显式 force 时才能接管他人的有效领取。"""
    candidate_id = _seed_candidate()
    with review_client as client:
        client.post(
            f"/review/api/{candidate_id}/claim",
            json={"force": False},
            auth=("alice", "alice-pass"),
        )
        conflict = client.post(
            f"/review/api/{candidate_id}/claim",
            json={"force": False},
            auth=("admin", "admin-pass"),
        )
        edit_conflict = client.put(
            f"/review/api/{candidate_id}/draft",
            json={"reason": "admin edit"},
            auth=("admin", "admin-pass"),
        )
        takeover = client.post(
            f"/review/api/{candidate_id}/claim",
            json={"force": True},
            auth=("admin", "admin-pass"),
        )
    assert conflict.status_code == 409
    assert edit_conflict.status_code == 409
    assert takeover.status_code == 200
    assert takeover.json()["claim"]["claimed_by"] == "admin"


def test_reviewer_rejects_wrong_method_and_unlisted_actions(review_client: TestClient) -> None:
    auth = ("alice", "alice-pass")
    with review_client as client:
        for method, url in (
            ("POST", "/api/events"),
            ("PATCH", "/api/jobs/job-1"),
            ("GET", "/api/jobs/job-1/cancel"),
            ("DELETE", "/api/clips/1/cover"),
            ("POST", "/review/api/1/preview"),
            ("PUT", "/review/api/1/review"),
            ("POST", "/review/api/1/draft"),
            ("GET", "/review/api/audit"),
            ("POST", "/review/api/1/unknown"),
        ):
            assert client.request(method, url, auth=auth).status_code == 403, (method, url)
        assert client.get("/api/jobs/missing", auth=auth).status_code == 404
        assert client.get("/review/api/queue", auth=auth).status_code == 200


def test_review_queue_api_exposes_filter_counts_and_claims(review_client: TestClient) -> None:
    """审核队列 API 保留筛选和领取数据，页面由 React 提供。"""
    with review_client as client:
        assert client.get("/review/queue", auth=("alice", "alice-pass")).status_code == 404
        response = client.get("/review/api/queue?status=pending&mine=true", auth=("alice", "alice-pass"))
    assert response.status_code == 200
    assert set(response.json()["counts"]) == {"pending", "claimed", "reviewed"}
    assert response.json()["actor"] == "alice"


def test_review_data_buckets_scalar_danmaku_timestamps(review_client: TestClient) -> None:
    """ORM 无时区时间按 UTC 返回桶坐标，并保留单列查询的标量分桶。"""
    from app.db.entities import Danmaku, HighlightCandidate
    from app.db.session import get_session

    candidate_id = _seed_candidate()
    with get_session() as db:
        candidate = db.get(HighlightCandidate, candidate_id)
        assert candidate is not None
        assert candidate.start_ts is not None
        window_start = candidate.start_ts - timedelta(seconds=30)
        expected_start_epoch = int(window_start.replace(tzinfo=UTC).timestamp())
        expected_peak_bucket = int((candidate.peak_ts - window_start).total_seconds()) // 5
        db.add(
            Danmaku(
                session_id=candidate.session_id,
                room_id=200,
                ts=candidate.peak_ts,
                msg_type="danmaku",
                content="测试弹幕",
            )
        )

    with review_client as client:
        response = client.get(f"/review/api/{candidate_id}", auth=("admin", "admin-pass"))

    assert response.status_code == 200
    buckets = response.json()["danmaku_buckets"]
    assert sum(bucket["count"] for bucket in buckets) == 1
    assert [bucket["t"] for bucket in buckets] == [expected_start_epoch + index * 5 for index in range(len(buckets))]
    assert buckets[expected_peak_bucket]["count"] == 1


def test_multi_room_queues_keep_source_identity_and_candidate_transcript(
    review_client: TestClient,
) -> None:
    """多直播间任务不得串来源，审片转写应覆盖候选跨分段前文。"""
    from app.db.entities import (
        HighlightCandidate,
        HighlightEvent,
        LiveRoom,
        RawSegment,
        RecordingSession,
        SegmentTask,
        SessionStatus,
        Transcript,
    )
    from app.db.session import get_session

    base = datetime.now(UTC).replace(microsecond=0)
    with get_session() as db:
        room_a = LiveRoom(input_url="a", room_id=1001, uploader_name="主播甲", title="甲的直播")
        room_b = LiveRoom(input_url="b", room_id=1002, uploader_name="主播乙", title="乙的直播")
        db.add(room_a)
        db.add(room_b)
        db.flush()
        session_a = RecordingSession(room_id=room_a.id, status=SessionStatus.STOPPED, ended_at=base)
        session_b = RecordingSession(room_id=room_b.id, status=SessionStatus.STOPPED, ended_at=base)
        db.add(session_a)
        db.add(session_b)
        db.flush()
        segment_a1 = RawSegment(
            session_id=session_a.id,
            seq=1,
            file_path="a-1.ts",
            start_ts=base,
            end_ts=base + timedelta(seconds=300),
            duration_s=300,
        )
        segment_a2 = RawSegment(
            session_id=session_a.id,
            seq=2,
            file_path="a-2.ts",
            start_ts=base + timedelta(seconds=300),
            end_ts=base + timedelta(seconds=600),
            duration_s=300,
        )
        segment_b = RawSegment(
            session_id=session_b.id,
            seq=1,
            file_path="b-1.ts",
            start_ts=base,
            end_ts=base + timedelta(seconds=300),
            duration_s=300,
        )
        db.add(segment_a1)
        db.add(segment_a2)
        db.add(segment_b)
        db.flush()
        candidate_a = HighlightCandidate(
            session_id=session_a.id,
            peak_ts=base + timedelta(seconds=315),
            start_ts=base + timedelta(seconds=240),
            end_ts=base + timedelta(seconds=360),
            highlight_score=0.7,
            dedup_hash="multi-room-a",
        )
        candidate_b = HighlightCandidate(
            session_id=session_b.id,
            peak_ts=base + timedelta(seconds=120),
            start_ts=base + timedelta(seconds=60),
            end_ts=base + timedelta(seconds=150),
            highlight_score=0.6,
            dedup_hash="multi-room-b",
        )
        db.add(candidate_a)
        db.add(candidate_b)
        db.flush()
        db.add(
            HighlightEvent(
                candidate_id=candidate_a.id,
                session_id=session_a.id,
                segment_id=segment_a2.id,
                raw_start_ts=candidate_a.start_ts,
                raw_end_ts=candidate_a.end_ts,
            )
        )
        db.add(
            HighlightEvent(
                candidate_id=candidate_b.id,
                session_id=session_b.id,
                segment_id=segment_b.id,
                raw_start_ts=candidate_b.start_ts,
                raw_end_ts=candidate_b.end_ts,
            )
        )
        db.add(
            Transcript(
                segment_id=segment_a1.id,
                final_text="前文",
                words_json=json.dumps([{"w": "前文", "start": 250, "end": 252}]),
            )
        )
        db.add(
            Transcript(
                segment_id=segment_a2.id,
                final_text="爆点。候选结束后才发生的内容。",
                words_json=json.dumps(
                    [
                        {"w": "爆点", "start": 5, "end": 7},
                        {"w": "候选结束后才发生的内容", "start": 120, "end": 125},
                    ]
                ),
            )
        )
        db.add(
            SegmentTask(
                segment_id=segment_a2.id,
                session_id=session_a.id,
                candidate_id=candidate_a.id,
                pipeline_key=f"pipeline:{segment_a2.id}",
            )
        )
        db.add(
            SegmentTask(
                segment_id=segment_b.id,
                session_id=session_b.id,
                candidate_id=candidate_b.id,
                pipeline_key=f"pipeline:{segment_b.id}",
            )
        )
        db.flush()
        candidate_a_id = candidate_a.id
        session_a_id = session_a.id
        session_b_id = session_b.id
        segment_a1_id = segment_a1.id
        segment_a2_id = segment_a2.id

    assert candidate_a_id is not None
    assert session_a_id is not None and session_b_id is not None
    assert segment_a1_id is not None and segment_a2_id is not None
    admin_auth = ("admin", "admin-pass")
    with review_client as client:
        tasks = client.get("/api/tasks", auth=admin_auth).json()["tasks"]
        candidates = client.get("/api/candidates", auth=admin_auth).json()
        queue = client.get("/review/api/queue", auth=("alice", "alice-pass")).json()["items"]
        review = client.get(f"/review/api/{candidate_a_id}", auth=admin_auth).json()

    expected = {session_a_id: "主播甲 · 房间 1001", session_b_id: "主播乙 · 房间 1002"}
    assert {item["session_id"]: item["source_label"] for item in tasks} == expected
    assert {item["session_id"]: item["source_label"] for item in candidates} == expected
    assert {item["session_id"]: item["source_label"] for item in queue} == expected
    assert review["source"]["source_label"] == expected[session_a_id]
    assert review["transcript"]["text"] == "前文\n爆点"
    assert review["transcript"]["segment_ids"] == [segment_a1_id, segment_a2_id]
    assert [word["start"] for word in review["transcript"]["words"]] == [10.0, 65.0]


def test_pending_candidate_preview_is_available_without_final_clip(
    review_client: TestClient,
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    """候选状态尚未出片时，审片工作台仍应返回可播放预览。"""
    from app.web.routers import review_router

    candidate_id = _seed_candidate()
    preview = tmp_path / "candidate-preview.mp4"
    preview.write_bytes(b"preview-video")

    def fake_preview(_candidate_id: int, _start_ts: datetime, _end_ts: datetime) -> Path:
        return preview

    monkeypatch.setattr(review_router, "_ensure_review_preview", fake_preview)
    with review_client as client:
        data = client.get(f"/review/api/{candidate_id}", auth=("admin", "admin-pass"))
        media = client.get(f"/review/api/{candidate_id}/preview", auth=("admin", "admin-pass"))

    assert data.status_code == 200
    assert data.json()["existing_clips"] == []
    assert data.json()["media_url"] == f"/review/api/{candidate_id}/preview"
    assert media.status_code == 200
    assert media.headers["content-type"].startswith("video/mp4")
    assert media.content == b"preview-video"


def test_review_preview_cache_path_is_opaque_and_contained(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    """候选请求参数不得直接进入预览文件名，缓存路径必须留在受控目录。"""
    from app.core import paths
    from app.web.routers import review_router

    clips_root = tmp_path / "clips"
    monkeypatch.setattr(paths, "clips_dir", lambda: clips_root)
    start_ts = datetime(2026, 8, 2, 12, 0, tzinfo=UTC)
    end_ts = start_ts + timedelta(minutes=5)

    preview_path = review_router._review_preview_path(123456, start_ts, end_ts)

    assert preview_path.parent == (clips_root / "review_previews").resolve()
    assert "123456" not in preview_path.name
    key_parts = preview_path.stem.split("_")
    assert len(key_parts) == 2
    assert all(len(part) == 16 and set(part) <= set("0123456789abcdef") for part in key_parts)


def test_review_preview_render_uses_server_generated_temporary_path(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    """预览渲染仅向受控缓存目录内的随机临时文件写入。"""
    from app.clipping import core
    from app.core import paths
    from app.web.routers import review_router

    clips_root = tmp_path / "clips"
    monkeypatch.setattr(paths, "clips_dir", lambda: clips_root)
    rendered_paths: list[Path] = []

    def fake_render(
        candidate_id: int,
        output_path: str | Path,
        _options: object,
        *,
        start_ts: datetime | None = None,
        end_ts: datetime | None = None,
        preview: bool = False,
    ) -> dict[str, object]:
        assert candidate_id == 987654
        assert preview
        assert start_ts is not None and end_ts is not None
        target = Path(output_path)
        rendered_paths.append(target)
        target.write_bytes(b"preview-video")
        return {"file_path": str(target)}

    monkeypatch.setattr(core, "render_clip_to_file", fake_render)
    start_ts = datetime(2026, 8, 2, 12, 0, tzinfo=UTC)
    end_ts = start_ts + timedelta(minutes=5)

    first = review_router._ensure_review_preview(987654, start_ts, end_ts)
    second = review_router._ensure_review_preview(987654, start_ts, end_ts)

    assert first == second
    assert first.read_bytes() == b"preview-video"
    assert len(rendered_paths) == 1
    assert rendered_paths[0].parent == first.parent
    assert rendered_paths[0].name.endswith(".partial.mp4")
    assert "987654" not in rendered_paths[0].name


def test_waveform_uses_selected_clip_and_rejects_other_candidates(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    import shutil
    import subprocess

    from app.core.config import settings
    from app.core.paths import clips_dir
    from app.db.entities import FinalClip
    from app.db.session import get_session

    cid = _seed_candidate()
    target = clips_dir() / "歌.wav"
    shutil.copyfile(pcm_wav, target)
    original = subprocess.run
    encodings = []

    def run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
        if command[0] == settings.ffprobe_path:
            encodings.append((kwargs.get("encoding"), kwargs.get("errors")))
        return original(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    with get_session() as db:
        clip = FinalClip(candidate_id=cid, file_path=str(target))
        other = FinalClip(candidate_id=cid + 1, file_path=str(target))
        db.add_all([clip, other])
        db.flush()
        path = f"/review/api/{cid}/waveform?clip_id="
        own_url, other_url = path + str(clip.id), path + str(other.id)
    with review_client as client:
        auth = ("alice", "alice-pass")
        result = client.get(own_url, auth=auth)
        assert result.status_code == 200
        assert result.json()["duration_s"] == pytest.approx(8.336, abs=0.01)
        assert ("utf-8", "replace") in encodings
        assert len(result.json()["peaks"]) == 400
        assert client.get(other_url, auth=auth).status_code == 404


def test_waveform_holds_media_reference_and_preview_lock_for_cached_video(
    temp_db: None, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    import shutil
    import subprocess
    from concurrent.futures import ThreadPoolExecutor

    from app.core.media_usage import media_cleanup_scope
    from app.db.entities import HighlightCandidate
    from app.db.session import get_session
    from app.web.routers import review_router

    cid = _seed_candidate()
    with get_session() as db:
        candidate = db.get(HighlightCandidate, cid)
        assert candidate is not None
        preview = review_router._review_preview_path(cid, candidate.start_ts, candidate.end_ts)
    preview.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pcm_wav, preview)
    run = subprocess.run
    checks: list[tuple[bool, bool]] = []

    def competing_writer() -> tuple[bool, bool]:
        lock = review_router._preview_lock(cid)
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        with media_cleanup_scope() as exclusive:
            return acquired, exclusive

    def inspect_read(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        with ThreadPoolExecutor(1) as pool:
            checks.append(pool.submit(competing_writer).result(timeout=5))
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", inspect_read)
    waveform = review_router.get_waveform(cid, 64)
    assert len(waveform["peaks"]) == 64
    assert checks == [(False, False)]
    assert competing_writer() == (True, True)


def test_review_preview_errors_do_not_expose_internal_details(
    review_client: TestClient,
    monkeypatch: MonkeyPatch,
) -> None:
    """预览及波形失败响应不得泄露内部路径或异常文本。"""
    from app.web.routers import review_router

    candidate_id = _seed_candidate()
    secret_detail = r"C:\sensitive\recording\source.flv"

    def fail_preview(_candidate_id: int, _start_ts: datetime, _end_ts: datetime) -> Path:
        raise RuntimeError(secret_detail)

    monkeypatch.setattr(review_router, "_ensure_review_preview", fail_preview)
    with review_client as client:
        preview = client.get(f"/review/api/{candidate_id}/preview", auth=("admin", "admin-pass"))
        waveform = client.get(f"/review/api/{candidate_id}/waveform", auth=("admin", "admin-pass"))

    assert preview.status_code == 500
    assert preview.json()["detail"] == "候选预览渲染失败"
    assert waveform.status_code == 200
    assert waveform.json()["error"] == "候选预览渲染失败"
    assert secret_detail not in preview.text
    assert secret_detail not in waveform.text


@pytest.mark.parametrize("probe", [True, False], ids=["ffprobe", "ffmpeg"])
def test_waveform_tool_failure_returns_only_public_diagnostics(
    review_client: TestClient, tmp_path: Path, monkeypatch: MonkeyPatch, probe: bool
) -> None:
    from app.core.config import settings
    from app.db.entities import HighlightCandidate, HighlightEvent
    from app.db.session import get_session
    from app.web.routers.review_router import _review_preview_path

    cid = _seed_candidate()
    with get_session() as db:
        candidate = db.get(HighlightCandidate, cid)
        assert candidate is not None
        start, end = candidate.start_ts, candidate.end_ts
        if probe:
            # 已缓存的预览没有可用时长时才需要调用 FFprobe。
            event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == cid)).one()
            event.adjusted_end_ts = end = start
            db.add(event)
    preview = _review_preview_path(cid, start, end)
    preview.parent.mkdir(parents=True, exist_ok=True)
    preview.write_bytes(b"cached preview")
    monkeypatch.setattr(settings, "ffprobe_path" if probe else "ffmpeg_path", str(tmp_path / "missing-tool"))
    with review_client as client:
        response = client.get(f"/review/api/{cid}/waveform", auth=("alice", "alice-pass"))
    assert response.status_code == 200
    assert response.json() == {
        "peaks": [],
        "duration_s": None if probe else 40,
        "sample_rate": 0 if probe else 8000,
        "error": "波形时长探测失败" if probe else "FFmpeg 波形生成失败",
    }


@pytest.mark.parametrize("resolution", [0, -1, 1000000000])
def test_waveform_resolution_is_bounded(review_client: TestClient, resolution: int) -> None:
    response = review_client.get(f"/review/api/1/waveform?resolution={resolution}", auth=("admin", "admin-pass"))
    assert response.status_code == 422
