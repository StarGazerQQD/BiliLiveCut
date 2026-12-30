from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.analysis.editorial_samples import assign
from app.db.entities import AppSetting, HighlightCandidate, HighlightEvent, HotspotEvent, RawSegment, ReviewStatus
from app.db.session import get_session
from app.pipeline.workers.analyze import score_hotspot_event
from app.web.services.evaluation_lab import LabComparison, LabReport
from app.web.services.evaluation_lab import compare as compare_lab
from tests.editorial_fixtures import install_editorial_service
from tests.integration.test_review_workflow import review_client as review_client
from tests.unit.test_editorial_review import _seed, _service

if TYPE_CHECKING:
    from pytest import MonkeyPatch

ADMIN = ("admin", "admin-pass")


def test_lab_freezes_only_human_labels_and_never_applies_experiments(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    hid, _ = _seed(pcm_wav)
    with get_session() as db:
        hotspot = db.get_one(HotspotEvent, hid)
        hotspot.features_json = json.dumps({"ticks": [{"modality_scores": {"audio": 1, "danmaku": 0}}]})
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
        assert features["features"] == {"volume": 1, "danmaku": 0}
    response = review_client.post(path, auth=ADMIN)
    assert response.status_code == 200, response.text
    state = response.json()
    version = state["versions"][0]
    assert version["positive"] == version["replayable"] == 1
    with get_session() as db:
        synthetic = HighlightCandidate(
            session_id=candidate.session_id,
            peak_ts=candidate.peak_ts,
            start_ts=candidate.start_ts,
            end_ts=candidate.end_ts,
            dedup_hash="library:1:chronicle:manual",
        )
        db.add(synthetic)
        db.flush()
        db.add(
            HighlightEvent(
                candidate_id=synthetic.id,
                session_id=candidate.session_id,
                review_by="manual",
                review_status=ReviewStatus.IN_COLLECTION,
            )
        )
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
    assert metrics["common"] == 1
    # 模拟旧版只保存信号分数的记录，重新冻结时不修改原候选。
    with get_session() as db:
        row = db.get_one(HighlightCandidate, candidate.id)
        del features["features"]
        row.features_json = json.dumps(features)
    assert review_client.post(path, auth=ADMIN).json()["versions"] == [version]
    with get_session() as db:
        assert "features" not in json.loads(db.get_one(HighlightCandidate, candidate.id).features_json or "{}")
    assert review_client.post(path + "/compare", json=compare, auth=ADMIN).json() == metrics
    sent = _service(monkeypatch, "reject")
    route = state["routes"][0]["id"]
    replay = {"version": version["id"], "route": route, "confirm": True}
    before = review_client.post(
        path + "/compare",
        json=compare
        | {
            "left": {"rules": {"weights": state["weights"] | {"volume": 0, "danmaku": 0}}},
            "right": {"route": route},
        },
        auth=ADMIN,
    ).json()
    assert before["common"] == 0
    assert before["left"]["missing"] == before["left"]["unavailable"] == 1
    assert before["right"]["missing"] == before["right"]["unevaluated"] == 1
    assert before["right"]["curve"] == []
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
    assert metrics["right"]["missing"] == metrics["right"]["unevaluated"] == 0
    with get_session() as db:
        event = db.get(HighlightEvent, event.id)
        assert event and event.review_status == ReviewStatus.APPROVED_SOLO
        event.review_status = ReviewStatus.REJECTED
    assert len(review_client.post(path, auth=ADMIN).json()["versions"]) == 2
    assert review_client.post(path + "/compare", json=compare, auth=ADMIN).json() == metrics
    assert len(sent) == 1


def test_freeze_recovers_only_available_dimensions_and_preserves_original_benchmark(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    hid, _ = _seed(pcm_wav)
    requests = _service(monkeypatch, "recommend")
    candidate = score_hotspot_event(hid)
    assert candidate and candidate.id
    sent = len(requests)
    path = f"/api/sessions/{candidate.session_id}/evaluation-lab"
    with get_session() as db:
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).one()
        event.review_status = ReviewStatus.APPROVED_SOLO
        event.review_by = "manual"
        db.get_one(HighlightCandidate, candidate.id).features_json = '{"features":{}}'
    state = review_client.post(path, auth=ADMIN).json()
    original = state["versions"][0]["id"]
    arm = {"rules": {"weights": state["weights"]}}
    comparison = {"left": arm, "right": arm, "version": original}
    before = review_client.post(path + "/compare", json=comparison, auth=ADMIN).json()
    assert before["common"] == 0 and before["left"]["unavailable"] == 1
    with get_session() as db:
        row = db.get_one(HighlightCandidate, candidate.id)
        row.features_json = '{"signal_scores":{"danmaku":0,"audio":false,"asr":1}}'
    versions = review_client.post(path, auth=ADMIN).json()["versions"]
    assert len(versions) == 2
    new = next(v["id"] for v in versions if v["id"] != original)
    assert review_client.post(path, auth=ADMIN).json()["versions"] == versions
    assert review_client.post(path + "/compare", json=comparison, auth=ADMIN).json() == before
    after = review_client.post(path + "/compare", json=comparison | {"version": new}, auth=ADMIN).json()
    assert after["common"] == 1 and after["left"]["recall"] == 0
    assert len(requests) == sent


def test_lab_separates_inflight_and_failed_predictions_from_negatives(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    hid, _ = _seed(pcm_wav)
    _service(monkeypatch, "recommend")
    candidate = score_hotspot_event(hid)
    assert candidate and candidate.session_id is not None
    sid = candidate.session_id
    with get_session() as db:
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).one()
        event.review_status = ReviewStatus.REJECTED
        event.review_by = "manual"
    path = f"/api/sessions/{sid}/evaluation-lab"
    state = review_client.post(path, auth=ADMIN).json()
    version = state["versions"][0]["id"]
    route = state["routes"][0]["id"]
    comparison = {"version": version, "left": {"route": route}, "right": {"route": route}}
    pending: list[LabReport] = []

    def unavailable(prompt: str, *, max_tokens: int) -> None:
        pending.append(compare_lab(sid, LabComparison.model_validate(comparison)))

    sent = install_editorial_service(monkeypatch, unavailable)
    step = {"version": version, "route": route, "confirm": True}
    result = review_client.post(path + "/step", json=step, auth=ADMIN)
    assert result.status_code == 200 and result.json()["error"]
    assert pending and all(p.left.unconfirmed == p.left.missing == 1 and p.left.failed == 0 for p in pending)
    assert all(not p.left.retryable and p.left == p.right for p in pending)
    count = len(sent)
    assert review_client.post(path + "/step", json=step, auth=ADMIN).json()["remaining"] == 0
    after = review_client.post(path + "/compare", json=comparison, auth=ADMIN).json()
    assert len(sent) == count
    assert after["common"] == after["negatives"] == 0 and after["left"]["false_positive_rate"] is None
    assert after["left"]["failed"] == after["left"]["missing"] == 1
    assert after["left"]["unconfirmed"] == after["left"]["unevaluated"] == after["left"]["unavailable"] == 0
    assert after["left"]["curve"] == [{"tokens": None, "usd": None}]
    assert after["left"] == after["right"]
    ((key, receipt),) = after["left"]["retryable"].items()
    retry = {"sample_key": key, "receipt": receipt, "confirm_possible_charge": True}
    for invalid in (
        {"retry_failed": True},
        {"retry": retry | {"confirm_possible_charge": False}},
        {"retry": {"receipt": receipt}},
    ):
        assert review_client.post(path + "/step", json=step | invalid, auth=ADMIN).status_code == 422
    for stale in ({"sample_key": "unknown"}, {"receipt": "0" * 64}):
        assert review_client.post(path + "/step", json=step | {"retry": retry | stale}, auth=ADMIN).status_code == 409
    assert len(sent) == count
    retried = review_client.post(path + "/step", json=step | {"retry": retry}, auth=ADMIN)
    assert retried.status_code == 200 and retried.json()["error"] == result.json()["error"]
    assert all(not p.left.retryable for p in pending)
    count_after = len(sent)
    assert count_after > count
    assert review_client.post(path + "/step", json=step | {"retry": retry}, auth=ADMIN).status_code == 409
    assert len(sent) == count_after
    updated = review_client.post(path + "/compare", json=comparison, auth=ADMIN).json()
    new_receipt = updated["left"]["retryable"][key]
    assert new_receipt != receipt
    success = _service(monkeypatch, "reject")
    request = step | {"retry": retry | {"receipt": new_receipt}}
    assert review_client.post(path + "/step", json=request, auth=ADMIN).json() == {"remaining": 0, "error": None}
    assert review_client.post(path + "/step", json=request, auth=ADMIN).status_code == 409
    assert len(success) == 1
    final = review_client.post(path + "/compare", json=comparison, auth=ADMIN).json()
    assert final["common"] == 1 and final["left"]["retryable"] == {}
    assert final["left"]["curve"] == [{"tokens": None, "usd": None}]


def test_lab_resumes_legacy_orphan_only_with_matching_confirmation(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    hid, _ = _seed(pcm_wav)
    _service(monkeypatch, "recommend")
    candidate = score_hotspot_event(hid)
    assert candidate
    with get_session() as db:
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).one()
        event.review_status = ReviewStatus.APPROVED_SOLO
        event.review_by = "manual"
    path = f"/api/sessions/{candidate.session_id}/evaluation-lab"
    state = review_client.post(path, auth=ADMIN).json()
    version = state["versions"][0]["id"]
    route = state["routes"][0]["id"]
    step = {"version": version, "route": route, "confirm": True}
    comparison = {"version": version, "left": {"route": route}, "right": {"route": route}}
    with get_session() as db:
        frozen = db.exec(select(AppSetting).where(AppSetting.key_prefix("editorial_lab:v1:"))).one()
        key = json.loads(frozen.value)["samples"][0]["key"]
        trial = frozen.key.removesuffix("set:" + version) + f"trial:{version}:{route}:{key}"
        db.add(AppSetting(key=trial, value='{"selected":null,"tokens":null,"usd":null,"error":"请求中或结果未确认"}'))
    sent = _service(monkeypatch, "recommend")
    assert review_client.post(path, auth=ADMIN).json()["versions"] == state["versions"]
    assert review_client.post(path + "/step", json=step, auth=ADMIN).json()["remaining"] == 0
    report = review_client.post(path + "/compare", json=comparison, auth=ADMIN).json()
    assert report["left"]["unconfirmed"] == 1 and not sent
    retry = {"sample_key": key, "receipt": report["left"]["retryable"][key], "confirm_possible_charge": True}
    response = review_client.post(path + "/step", json=step | {"retry": retry}, auth=ADMIN)
    assert response.status_code == 200 and response.json()["error"] is None
    assert len(sent) == 1
    final = review_client.post(path + "/compare", json=comparison, auth=ADMIN).json()["left"]
    assert final["matches"] == 1 and not final["retryable"] and final["unconfirmed"] == 0
    assert final["curve"] == [{"tokens": None, "usd": None}]


def test_lab_retries_only_after_confirmation_and_accumulates_known_usage(
    review_client: TestClient, pcm_wav: Path, monkeypatch: MonkeyPatch
) -> None:
    hid, _ = _seed(pcm_wav)
    _service(monkeypatch, "recommend")
    candidate = score_hotspot_event(hid)
    assert candidate
    with get_session() as db:
        event = db.exec(select(HighlightEvent).where(HighlightEvent.candidate_id == candidate.id)).one()
        event.review_status = ReviewStatus.APPROVED_SOLO
        event.review_by = "manual"
    path = f"/api/sessions/{candidate.session_id}/evaluation-lab"
    state = review_client.post(path, auth=ADMIN).json()
    version = state["versions"][0]["id"]
    route = state["routes"][0]["id"]
    step = {"version": version, "route": route, "confirm": True}
    comparison = {"version": version, "left": {"route": route}, "right": {"route": route}}

    def malformed(prompt: str, *, max_tokens: int) -> str:
        return "invalid"

    attempts = install_editorial_service(monkeypatch, malformed)
    assert review_client.post(path + "/step", json=step, auth=ADMIN).json()["error"]
    report = review_client.post(path + "/compare", json=comparison, auth=ADMIN).json()["left"]
    ((key, receipt),) = report["retryable"].items()
    assert attempts and report["curve"][0]["tokens"] == len(attempts) * 50
    retry = {"sample_key": key, "receipt": receipt, "confirm_possible_charge": True}
    success = _service(monkeypatch, "recommend")
    assert review_client.post(path + "/step", json=step | {"retry": retry}, auth=ADMIN).json()["error"] is None
    assert len(success) == 1
    final = review_client.post(path + "/compare", json=comparison, auth=ADMIN).json()["left"]
    assert final["matches"] == 1 and final["missing"] == 0
    assert final["curve"][0]["tokens"] == (len(attempts) + 1) * 50
    assert final["curve"][0]["usd"] == pytest.approx((len(attempts) + 1) * 50 / 1_000_000)


def test_lab_protects_holdout(review_client: TestClient, pcm_wav: Path) -> None:
    _, segment_id = _seed(pcm_wav)
    with get_session() as db:
        segment = db.get(RawSegment, segment_id)
        assert segment
        sid = segment.session_id
        assign(db, sid, "holdout")
    assert review_client.get(f"/api/sessions/{sid}/evaluation-lab", auth=ADMIN).status_code == 409
