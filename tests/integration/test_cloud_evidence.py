from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
from sqlmodel import select

from app.analysis import cloud_evidence, llm
from app.analysis.cloud_evidence import CloudCandidate
from app.analysis.knowledge import Statement, create_entry, decide, scope_for
from app.analysis.model_execution import ModelCallBudget
from app.core.configuration import ConfigurationChange, save_configuration
from app.db.entities import AppSetting, LiveRoom, RawSegment, RecordingSession
from app.db.session import get_session
from app.models.contracts import ConnectionChange
from tests.integration.test_structured_llm import Answer, Transport, call, catalog, response, transport

__all__ = ["transport"]

if TYPE_CHECKING:
    from pytest import MonkeyPatch


def _candidate(root: Path, uid: str, public: int) -> CloudCandidate:
    origin = datetime.now(UTC) + timedelta(minutes=5)
    with get_session() as db:
        room = LiveRoom(room_id=public, input_url=str(public), uploader_name="同名主播")
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, started_at=origin)
        db.add(session)
        db.flush()
        assert session.id
        folder = root / "storage" / "raw" / f"session_{session.id}"
        folder.mkdir(parents=True)
        target = folder / "part.mp4"
        target.write_bytes((Path(__file__).resolve().parents[2] / "frontend/e2e/source-location.mp4").read_bytes())
        segment = RawSegment(
            session_id=session.id,
            seq=1,
            file_path=f"raw/session_{session.id}/part.mp4",
            duration_s=4,
            start_ts=origin,
            end_ts=origin + timedelta(seconds=4),
        )
        db.add(segment)
        db.add(AppSetting(key=f"session_metadata:{session.id}", value=json.dumps({"uploader_id": uid})))
        db.flush()
        scope = scope_for(db, "creator", session.id, "")
        version = create_entry(
            db, scope, Statement(topic="星杯", body=f"属于主播{uid}"), [], actor="审核人", operation=None
        )
        decide(db, version.entry, 1, "confirm", "审核人")
        return CloudCandidate(session.id, origin.timestamp(), 1, 2, 1.256, segment.id, None, "聊到星杯")


def test_room_feedback_requires_permission_and_stops_after_withdrawal(
    temp_db: None, tmp_path: Path, transport: Transport
) -> None:
    from app.models.configuration import save_model_configuration
    from app.publishing.copywriter import _llm_copy

    item = replace(_candidate(tmp_path, "123", 1001), allow_feedback=True)
    with get_session() as db:
        scope = scope_for(db, "room", item.session, "")
        entry = create_entry(
            db, scope, Statement(topic="文案风格", category="feedback", body="保留问答铺垫"), [], actor="人工审核员"
        )
        decide(db, entry.entry, 1, "confirm", "人工审核员")
        create_entry(
            db, scope, Statement(topic="审片反例", category="feedback", body="尚未确认的反馈"), [], actor="用户"
        )
    config = catalog(routes=2)
    config.routes[1].capability = "copywriting"
    save_model_configuration(config)
    save_configuration(ConfigurationChange(values={"editorial_cloud_knowledge_enabled": True}))
    requests = transport([(200, response()) for _ in range(5)])
    call(llm.new_editorial_budget(), cloud_candidate=item)
    save_configuration(ConfigurationChange(values={"editorial_room_feedback_enabled": True}))
    call(llm.new_editorial_budget(), cloud_candidate=item)
    call(llm.new_editorial_budget(), cloud_candidate=replace(item, allow_knowledge=False))
    _llm_copy("问答", "片段", feedback_session=item.session)
    with get_session() as db:
        decide(db, entry.entry, 2, "withdraw", "管理员")
    _llm_copy("问答", "片段", feedback_session=item.session)
    wires = [json.dumps(json.loads(request.content)["messages"], ensure_ascii=False) for request in requests]
    assert ["保留问答铺垫" in wire for wire in wires] == [False, True, False, True, False]
    assert all("尚未确认的反馈" not in wire and "人工审核员" not in wire for wire in wires)


def test_empty_text_retry_reloads_room_feedback(temp_db: None, tmp_path: Path, transport: Transport) -> None:
    from app.analysis._review_preferences import copy_examples
    from app.models.configuration import save_model_configuration

    item = _candidate(tmp_path, "001", 301)
    with get_session() as db:
        entry = create_entry(
            db,
            scope_for(db, "room", item.session, ""),
            Statement(topic="风格", body="少用网络梗", category="feedback"),
            [],
            actor="admin",
        )
        decide(db, entry.entry, 1, "confirm", "admin")
    config = catalog()
    config.routes[0].capability = "copywriting"
    save_model_configuration(config)
    save_configuration(ConfigurationChange(values={"editorial_room_feedback_enabled": True}))
    requests = transport([(200, response("")), (200, response("已生成"))])

    def context() -> str:
        if requests:
            with get_session() as db:
                decide(db, entry.entry, 2, "withdraw", "admin")
        return copy_examples(item.session)

    assert llm.call_text("成片文案", capability="copywriting", private_context=context) == "已生成"
    assert ["少用网络梗" in json.dumps(json.loads(request.content), ensure_ascii=False) for request in requests] == [
        True,
        False,
    ]


def test_real_frame_timing_and_opt_in_scoped_knowledge_in_wire_request(
    temp_db: None, tmp_path: Path, transport: Transport
) -> None:
    from app.analysis.llm_providers import active_providers
    from app.models.configuration import save_model_configuration

    first = _candidate(tmp_path, "123", 1001)
    second = _candidate(tmp_path, "456", 1002)
    route = catalog(base_url="https://api.deepseek.com")
    route.routes[0].model = "deepseek-flash"
    save_model_configuration(route)
    requests = transport([(200, response()), (200, response()), (200, response())])
    disabled = llm.new_editorial_budget()
    assert call(disabled, cloud_candidate=first).value == Answer(answer="有效正文")
    assert b"image_url" not in requests[0].content and b"historical_background" not in requests[0].content

    save_configuration(
        ConfigurationChange(values={"editorial_cloud_frames_enabled": True, "editorial_cloud_knowledge_enabled": True})
    )
    enabled = llm.new_editorial_budget()
    assert call(enabled, cloud_candidate=first).value == Answer(answer="有效正文")
    receipt = enabled.attempts[0].cloud_evidence
    assert receipt and receipt.frame and receipt.frame_status == "attached"
    assert receipt.frame.file_seconds == receipt.frame.session_seconds == 1.5
    assert receipt.frame.segment_id == first.segment and receipt.frame.session_id == first.session
    assert (
        len(receipt.knowledge) == 1 and receipt.knowledge[0].sequence == 2 and receipt.knowledge_token_upper_bound > 0
    )
    wire = json.loads(requests[1].content)["messages"]
    jpeg = base64.b64decode(
        wire[-1]["content"][1]["image_url"]["url"].removeprefix("data:image/jpeg;base64,"), validate=True
    )
    assert hashlib.sha256(jpeg).hexdigest() == receipt.frame.sha256
    actual = json.dumps(wire, ensure_ascii=False)
    assert (
        "属于主播123" in actual
        and "属于主播456" not in actual
        and "审核人" not in actual
        and str(tmp_path) not in actual
    )
    assert "data:image" not in receipt.model_dump_json() and "属于主播" not in receipt.model_dump_json()
    fixed = llm.new_editorial_budget()
    assert call(fixed, cloud_candidate=replace(first, allow_knowledge=False, end=1.45)).value
    assert fixed.attempts[0].cloud_evidence.frame_status == "out_of_range"
    assert b"image_url" not in requests[2].content and b"historical_background" not in requests[2].content
    pro = replace(active_providers()[0], model="deepseek-v4-pro")
    assert cloud_evidence.prepare(second, pro).receipt.frame_status == "unsupported"
    assert not cloud_evidence.can_receive_frames(replace(pro, supports_image_input=True))
    compatible = replace(pro, base_url="https://vision.example/v1", supports_image_input=True)
    assert cloud_evidence.prepare(first, compatible).receipt.frame_status == "attached"
    with get_session() as db:
        row = db.get(RawSegment, first.segment)
        row.duration_s = 1.4
        db.add(row)
    assert cloud_evidence.prepare(first, active_providers()[0]).receipt.frame_status == "out_of_range"
    with get_session() as db:
        row = db.exec(select(RawSegment).where(RawSegment.id == first.segment)).one()
        row.file_path = "raw/session_1/missing.mp4"
        db.add(row)
    assert cloud_evidence.prepare(first, active_providers()[0]).receipt.frame_status == "missing"


def test_storyboard_four_sources_one_image_and_revocation(temp_db: None, tmp_path: Path, transport: Transport) -> None:
    from app.analysis.llm_providers import active_providers
    from app.models.configuration import save_model_configuration

    candidate = replace(_candidate(tmp_path, "123", 1001), start=0, end=4, point=2)
    route = catalog(base_url="https://api.deepseek.com")
    route.routes[0].model = "deepseek-flash"
    save_model_configuration(route)
    requests = transport([(200, response())])
    save_configuration(ConfigurationChange(values={"editorial_cloud_storyboard": True}))
    provider = active_providers()[0]
    assert cloud_evidence.prepare(candidate, provider) is None
    save_configuration(ConfigurationChange(values={"editorial_cloud_frames_enabled": True}))
    budget = llm.new_editorial_budget()
    assert call(budget, cloud_candidate=candidate).value == Answer(answer="有效正文")
    receipt = budget.attempts[0].cloud_evidence
    assert receipt and receipt.frame
    frames = receipt.frame.storyboard
    assert [f.session_seconds for f in frames] == [0, 1, 2, 3.5]
    assert all(f.segment_id == candidate.segment for f in frames)
    image_parts = [
        part for part in json.loads(requests[0].content)["messages"][-1]["content"] if part["type"] == "image_url"
    ]
    assert len(image_parts) == 1
    image = base64.b64decode(image_parts[0]["image_url"]["url"].split(",")[1], validate=True)
    assert hashlib.sha256(image).hexdigest() == receipt.frame.sha256
    assert receipt.frame.sha256 not in {f.sha256 for f in frames}
    attachment = cloud_evidence.prepare(candidate, provider)
    assert attachment and cloud_evidence.permitted(attachment, candidate)
    assert not cloud_evidence.permitted(attachment, replace(candidate, start=0.5))
    assert cloud_evidence.prepare(replace(candidate, start=1.8, end=2.1), provider).image is None
    save_configuration(ConfigurationChange(values={"editorial_cloud_storyboard": False}))
    assert not cloud_evidence.permitted(attachment, candidate)


def test_storyboard_preserves_peak_near_last_sample(temp_db: None, tmp_path: Path, transport: Transport) -> None:
    from app.models.configuration import save_model_configuration

    candidate = replace(_candidate(tmp_path, "123", 1001), start=0, end=4, point=3.49)
    route = catalog(base_url="https://api.deepseek.com")
    route.routes[0].model = "deepseek-flash"
    save_model_configuration(route)
    requests = transport([(200, response())])
    save_configuration(
        ConfigurationChange(values={"editorial_cloud_storyboard": True, "editorial_cloud_frames_enabled": True})
    )
    budget = llm.new_editorial_budget()
    assert call(budget, cloud_candidate=candidate).value == Answer(answer="有效正文")
    receipt = budget.attempts[0].cloud_evidence
    assert receipt and receipt.frame_status == "attached" and receipt.frame
    times = [frame.session_seconds for frame in receipt.frame.storyboard]
    assert len(times) == 4 and times == sorted(set(times))
    assert 0 <= times[0] < times[-1] == receipt.frame.session_seconds < 4
    assert times[-1] == pytest.approx(candidate.point, abs=0.1)
    parts = json.loads(requests[0].content)["messages"][-1]["content"]
    assert sum(part["type"] == "image_url" for part in parts) == 1


def test_prepared_frame_is_invalidated_when_segment_start_changes(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.llm_providers import active_providers
    from app.models.configuration import save_model_configuration

    candidate = _candidate(tmp_path, "123", 1001)
    route = catalog(base_url="https://api.deepseek.com")
    route.routes[0].model = "deepseek-flash"
    save_model_configuration(route)
    save_configuration(ConfigurationChange(values={"editorial_cloud_frames_enabled": True}))
    attachment = cloud_evidence.prepare(candidate, active_providers()[0])
    assert attachment and attachment.receipt.frame and attachment.receipt.frame.file_seconds == 1.5
    assert cloud_evidence.permitted(attachment, candidate)
    with get_session() as db:
        segment = db.get(RawSegment, candidate.segment)
        assert segment and segment.start_ts
        segment.start_ts += timedelta(milliseconds=750)
    assert not cloud_evidence.permitted(attachment, candidate)


def test_knowledge_size_limit_and_withdrawal_before_repair(temp_db: None, tmp_path: Path, transport: Transport) -> None:
    from app.models.configuration import save_model_configuration

    candidate = _candidate(tmp_path, "789", 1003)
    save_model_configuration(catalog())
    save_configuration(ConfigurationChange(values={"editorial_cloud_knowledge_enabled": True}))
    requests = transport([(200, response()), (200, response('{"answer":4}'))])
    limited = llm.new_editorial_budget()
    assert call(limited, cloud_candidate=candidate, input_max_bytes=58).value
    assert b"historical_background" not in requests[0].content
    assert limited.attempts[0].cloud_evidence.knowledge == []

    def validate(value: dict[str, object]) -> Answer:
        save_configuration(ConfigurationChange(values={"editorial_cloud_knowledge_enabled": False}))
        return Answer.model_validate(value)

    budget = llm.new_editorial_budget()
    result = call(budget, cloud_candidate=candidate, validate=validate)
    assert result.error == "evidence_changed"
    assert len(requests) == 2 and b"historical_background" in requests[1].content


def test_analysis_consent_does_not_attach_material_to_transcript_route(
    temp_db: None, tmp_path: Path, transport: Transport
) -> None:
    from app.models.configuration import save_model_configuration

    candidate = _candidate(tmp_path, "234", 1004)
    config = catalog(routes=2)
    config.connections.append(
        ConnectionChange(id="transcript", name="分段总结", base_url="https://transcript.invalid/v1", api_key="fixture")
    )
    route = config.routes[1]
    route.connection_id = "transcript"
    route.capability = "transcript"
    route.supports_image_input = True
    save_model_configuration(config)
    save_configuration(
        ConfigurationChange(values={"editorial_cloud_frames_enabled": True, "editorial_cloud_knowledge_enabled": True})
    )
    requests = transport([(200, response())])
    budget = llm.new_editorial_budget()
    assert call(budget, capability="transcript", cloud_candidate=candidate).value
    assert requests[0].url.host == "transcript.invalid"
    assert b"historical_background" not in requests[0].content and b"image_url" not in requests[0].content
    assert budget.attempts[0].cloud_evidence is None


def test_rate_limit_keeps_knowledge_version_and_unknown_cost_for_first_request(
    temp_db: None, tmp_path: Path, transport: Transport
) -> None:
    from app.analysis.model_journal import ModelRequestRecord
    from app.models.configuration import save_model_configuration

    candidate = _candidate(tmp_path, "345", 1005)
    save_model_configuration(catalog())
    save_configuration(ConfigurationChange(values={"editorial_cloud_knowledge_enabled": True}))
    requests = transport([(429, {"error": {"message": "slow down"}}), (200, response())])
    budget = llm.new_editorial_budget(target="test:segment")
    assert call(budget, cloud_candidate=candidate).value
    first, second = budget.attempts
    assert len(requests) == 2 and all(b"historical_background" in request.content for request in requests)
    assert first.error == "rate_limited" and first.usage.estimated_cost_usd is None
    assert first.cloud_evidence and first.cloud_evidence == second.cloud_evidence
    assert first.cloud_evidence.knowledge and first.cloud_evidence.delivery == "response_received"
    with get_session() as db:
        saved = db.get(AppSetting, f"model_request:v1:{budget.operation_id}:{first.number}")
        assert (
            saved is not None
            and ModelRequestRecord.model_validate_json(saved.value).cloud_evidence == first.cloud_evidence
        )


@pytest.mark.parametrize("received", [False, True])
def test_material_delivery_follows_http_response_even_when_no_usage_is_available(
    temp_db: None, tmp_path: Path, monkeypatch: MonkeyPatch, received: bool
) -> None:
    from app.models.configuration import save_model_configuration

    candidate = _candidate(tmp_path, "456", 1006)
    save_model_configuration(catalog())
    save_configuration(ConfigurationChange(values={"editorial_cloud_knowledge_enabled": True}))

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        assert b"historical_background" in request.content
        if received:
            return httpx.Response(200, content=b"invalid-json", request=request)
        raise httpx.ConnectError("受控连接失败", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    budget = ModelCallBudget(max_attempts=1, max_elapsed_s=10)
    assert call(budget, cloud_candidate=candidate).value is None
    (attempt,) = budget.attempts
    assert attempt.cloud_evidence and attempt.cloud_evidence.knowledge
    assert attempt.cloud_evidence.delivery == ("response_received" if received else "unconfirmed")
    assert attempt.usage.estimated_cost_usd is None
