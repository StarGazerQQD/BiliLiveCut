from __future__ import annotations

from datetime import datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Self

import httpx
import pytest

from app.analysis import llm, model_execution, model_journal, segment_summary, session_summary
from app.db.entities import AppSetting, SegmentTask, TaskStatus
from app.db.session import get_session
from app.models.configuration import model_configuration_view, save_model_configuration
from app.pipeline.claiming import pop_and_claim
from app.pipeline.task_context import update_event_first_context
from tests.integration.test_review_workflow import review_client as review_client
from tests.integration.test_segment_summary import seed
from tests.integration.test_segment_summary import service as service
from tests.integration.test_session_summary_configuration import _configure, _request, _view
from tests.integration.test_session_summary_recovery import _grounding_reply, _seed
from tests.integration.test_structured_llm import call, catalog, response
from tests.integration.test_structured_llm import transport as transport

if TYPE_CHECKING:
    from fastapi.testclient import TestClient
    from pytest import MonkeyPatch

    from tests.integration.test_structured_llm import Transport

_RESUME = "/api/model-configuration/resume"
_PAYMENT = {"error": {"message": "Insufficient Balance"}}


def _resume_payload() -> dict[str, str]:
    view = model_configuration_view()
    identity = view.connections[0].id
    return {"connection_id": identity, "pause_id": view.balance_pauses[identity]}


def test_payment_required_blocks_shared_routes_until_current_pause_resumed(
    review_client: TestClient, transport: Transport
) -> None:
    save_model_configuration(catalog(routes=2))
    requests = transport([(402, _PAYMENT), (402, _PAYMENT), (200, response())])
    assert call(llm.new_editorial_budget()).error == "insufficient_balance"
    payload = _resume_payload()
    for _ in range(3):
        assert call(llm.new_editorial_budget()).error == "insufficient_balance"
        assert llm.call_text("测试") is None
    assert len(requests) == 1
    assert review_client.post(_RESUME, json=payload, auth=("alice", "alice-pass")).status_code in {401, 403}
    admin = ("admin", "admin-pass")
    assert review_client.post(_RESUME, json=payload, auth=admin).status_code == 200
    assert call(llm.new_editorial_budget()).error == "insufficient_balance"
    assert review_client.post(_RESUME, json=payload, auth=admin).status_code == 409
    assert review_client.post(_RESUME, json=_resume_payload(), auth=admin).status_code == 200
    assert call(llm.new_editorial_budget()).value is not None
    assert len(requests) == 3


def test_independent_fallback_and_changed_credentials_are_not_paused(temp_db: None, transport: Transport) -> None:
    config = catalog(routes=2)
    config.connections.append(config.connections[0].model_copy(update={"id": "other", "name": "备用"}))
    config.routes[1] = config.routes[1].model_copy(update={"connection_id": "other"})
    save_model_configuration(config)
    requests = transport([(402, _PAYMENT), (200, response()), (200, response()), (200, response())])
    assert call(llm.new_editorial_budget()).value is not None
    assert _resume_payload()["connection_id"] == "connection"
    assert call(llm.new_editorial_budget()).value is not None
    assert len(requests) == 3
    changed = catalog(revision=model_configuration_view().revision)
    changed.connections[0] = changed.connections[0].model_copy(update={"api_key": "changed-test-key"})
    save_model_configuration(changed)
    assert call(llm.new_editorial_budget()).value is not None


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("backup", ["paused", "search", "payment", "server"])
def test_available_route_failure_is_not_refunded_by_unfunded_backup(
    temp_db: None, transport: Transport, structured: bool, backup: str
) -> None:
    from app.analysis.llm_providers import active_providers
    from app.models import balance_pause

    config = catalog(base_url="https://api.deepseek.com/v1", routes=2)
    config.connections.append(config.connections[0].model_copy(update={"id": "backup", "name": "备用"}))
    config.routes[1] = config.routes[1].model_copy(
        update={
            "connection_id": "backup",
            "model": "deepseek-flash",
            "deepseek_search_enabled": backup in {"search", "server"},
        }
    )
    save_model_configuration(config)
    primary, secondary = active_providers()
    budget = llm.new_editorial_budget()
    if backup != "payment":
        balance_pause.pause(secondary)
    route = (primary.connection_id or primary.id, primary.base_url, primary.model)
    assert budget.claim_transport_retry(*route)
    if backup != "server":
        budget.connection_failed(*route)
    requests = transport([(503, {"error": "busy"})] if backup == "server" else [(402, _PAYMENT)])
    with balance_pause.queued_analysis():
        if structured:
            assert call(budget).error == "provider_error"
        else:
            assert llm.call_text("测试", budget=budget) is None
            assert budget.last_failure == "provider_error"
    assert len(requests) == budget.request_count == int(backup in {"payment", "server"})


def test_only_connection_paused_during_repair_defers_analysis(temp_db: None, transport: Transport) -> None:
    from app.models import balance_pause

    save_model_configuration(catalog())
    requests = transport([(200, response("{")), (402, _PAYMENT)])
    with balance_pause.queued_analysis(), pytest.raises(balance_pause.BalancePaused):
        call(llm.new_editorial_budget())
    assert len(requests) == 2


def test_rate_limit_does_not_pause_even_with_balance_text(temp_db: None, transport: Transport) -> None:
    save_model_configuration(catalog())
    transport([(429, _PAYMENT), (429, _PAYMENT)])
    assert call(llm.new_editorial_budget()).error == "rate_limited"
    assert not model_configuration_view().balance_pauses


def test_paused_analysis_preserves_queue_budget_and_local_detection(temp_db: None, transport: Transport) -> None:
    save_model_configuration(catalog())
    transport([(402, _PAYMENT)])
    assert llm.call_text("测试") is None
    queue = TaskStatus.QUEUED_FOR_ANALYSIS
    with get_session() as db:
        db.add(SegmentTask(segment_id=1, session_id=1, stage=queue, attempts=2))
        db.add(
            SegmentTask(
                segment_id=2,
                session_id=1,
                stage=queue,
                context_json=update_event_first_context(None, analysis_pass="detect"),
            )
        )
    claimed = pop_and_claim(queue)
    assert claimed and claimed.segment_id == 2
    assert pop_and_claim(queue) is None
    with get_session() as db:
        task = db.get(SegmentTask, 1)
        assert task and task.attempts == 2 and task.stage == queue


def _advance_budget_clock(monkeypatch: MonkeyPatch) -> None:
    class FutureClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return super().now(tz) + timedelta(days=1)

    monkeypatch.setattr(model_execution, "datetime", FutureClock)
    monkeypatch.setattr(model_journal, "datetime", FutureClock)


def _payment_records(operation: str, count: int) -> tuple[str, ...]:
    with get_session() as db:
        state = db.get_one(AppSetting, f"model_operation:v1:{operation}").value
        receipts = tuple(db.get_one(AppSetting, f"model_request:v1:{operation}:{i}").value for i in range(1, count + 1))
    assert model_journal.ModelOperationState.model_validate_json(state).request_count == count
    last = model_journal.ModelRequestRecord.model_validate_json(receipts[-1])
    assert last.attempt and last.attempt.error == "insufficient_balance"
    return (state, *receipts)


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("stop_at", [1, 2])
def test_session_generation_and_verification_resume_with_original_deadline(
    review_client: TestClient, monkeypatch: MonkeyPatch, stop_at: int, expired: bool
) -> None:
    sid = _seed(count=1, length=40)
    _configure("enabled")
    calls: list[httpx.Request] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == stop_at:
            return httpx.Response(402, json=_PAYMENT)
        return _grounding_reply(request) or httpx.Response(200, json=response('{"summary":"已有事实的完整总结"}'))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert session_summary.request_session_timeline_summary(sid, reason="recording_finished")
    original = _request(sid)
    claim = session_summary.claim_pending_session_summary()
    assert claim and not session_summary.execute_session_summary_claim(claim)
    assert "余额" in str(_view(sid)["message"])
    assert _request(sid)["attempts"] == 0
    assert session_summary.claim_pending_session_summary() is None
    assert len(calls) == stop_at
    operation = str(original["operation_id"])
    records = _payment_records(operation, stop_at)
    if expired:
        _advance_budget_clock(monkeypatch)
    assert review_client.post(_RESUME, json=_resume_payload(), auth=("admin", "admin-pass")).status_code == 200
    claim = session_summary.claim_pending_session_summary()
    if expired:
        assert claim and not session_summary.execute_session_summary_claim(claim)
        failed = _request(sid)
        assert failed["status"] == "failed" and failed["attempts"] == 0
        assert "deadline" in str(failed["last_error"])
        assert len(calls) == stop_at and _payment_records(operation, stop_at) == records
        assert session_summary.claim_pending_session_summary() is None
        manual = review_client.post(f"/api/sessions/{sid}/timeline-summary", auth=("admin", "admin-pass"))
        assert manual.json()["requested"] is True and _request(sid)["operation_id"] != operation
        claim = session_summary.claim_pending_session_summary()
        assert claim and session_summary.execute_session_summary_claim(claim)
        assert _view(sid)["status"] == "ready" and len(calls) == stop_at + 2
        assert _payment_records(operation, stop_at) == records
        return
    assert claim and session_summary.execute_session_summary_claim(claim)
    assert _request(sid)["operation_id"] == original["operation_id"]
    assert _view(sid)["status"] == "ready"
    assert len(calls) == 3


@pytest.mark.parametrize("expired", [False, True])
def test_segment_summary_waits_for_resume(
    service: list[dict[str, object]], monkeypatch: MonkeyPatch, review_client: TestClient, expired: bool
) -> None:
    sid, ids = seed(["开始讨论赛制。"])
    claim = segment_summary.claim_pending_segment_summary()
    assert claim

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json=_PAYMENT)

    with monkeypatch.context() as scope:
        scope.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
        assert not segment_summary.execute_segment_summary_claim(claim)
    assert segment_summary.claim_pending_segment_summary() is None
    assert not service
    operation = claim.step.operation_id
    records = _payment_records(operation, 1)
    if expired:
        _advance_budget_clock(monkeypatch)
    assert review_client.post(_RESUME, json=_resume_payload(), auth=("admin", "admin-pass")).status_code == 200
    resumed = segment_summary.claim_pending_segment_summary()
    assert resumed and resumed.step.operation_id == claim.step.operation_id
    if expired:
        assert not segment_summary.execute_segment_summary_claim(resumed)
        assert not service and _payment_records(operation, 1) == records
        with get_session() as db:
            view = segment_summary.segment_summary_view(db, sid, ids[0])
            assert view["summary_status"] == "failed" and view["summary_error"] == "deadline"
        retry = f"/api/sessions/{sid}/retry-failed-summaries"
        assert review_client.post(retry, auth=("admin", "admin-pass")).json()["requested"] is True
        assert review_client.post(retry, auth=("admin", "admin-pass")).json()["requested"] is False
        resumed = segment_summary.claim_pending_segment_summary()
        assert resumed and resumed.step.operation_id != operation
    assert segment_summary.execute_segment_summary_claim(resumed)
    assert len(service) == 1
    if expired:
        assert _payment_records(operation, 1) == records
