from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

import httpx
import pytest
from loguru import logger
from sqlmodel import select

from app.analysis import llm
from app.analysis import segment_summary as summaries
from app.analysis.model_outputs import read_outputs
from app.core import settings_store
from app.core.cancellation import OperationCancelledError
from app.db.entities import AppSetting, LiveRoom, RawSegment, RecordingSession, Transcript
from app.db.session import get_session
from app.models.configuration import save_model_configuration
from tests.integration.test_structured_llm import catalog, response


@pytest.fixture
def service(temp_db: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, object]]]:
    config = catalog()
    save_model_configuration(
        config.model_copy(
            update={
                "routes": [route.model_copy(update={"capability": "transcript"}) for route in config.routes],
            }
        )
    )
    monkeypatch.setattr(settings_store, "transcript_llm_refine_enabled", lambda: True)
    calls: list[dict[str, object]] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        payload = json.loads(body["messages"][1]["content"])
        target = payload.get("target")
        if target:
            value = {
                "summary": "本段继续讨论赛制。",
                "needs_context": False,
                "memory": [{"text": "正在讨论赛制。", "source_ids": [target["segment_id"]]}],
            }
        else:
            value = {"memory": payload["memory"]}
        return httpx.Response(200, json=response(json.dumps(value, ensure_ascii=False)))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    yield calls
    llm.close_clients()


def seed(texts: list[str | None]) -> tuple[int, list[int]]:
    with get_session() as db:
        room = LiveRoom(input_url="summary-fixture")
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, started_at=datetime(2026, 11, 6))
        db.add(session)
        db.flush()
        ids: list[int] = []
        for index, text in enumerate(texts):
            segment = RawSegment(
                session_id=session.id,
                seq=index,
                file_path=f"raw/{session.id}/{index}.ts",
                start_ts=datetime(2026, 11, 6) + timedelta(minutes=index * 5),
                end_ts=datetime(2026, 11, 6) + timedelta(minutes=(index + 1) * 5),
            )
            db.add(segment)
            db.flush()
            ids.append(segment.id)
            if text is not None:
                db.add(Transcript(segment_id=segment.id, final_text=text, words_json="[]"))
        summaries.request_segment_summary(db, session.id)
        return session.id, ids


def run_one() -> summaries.SegmentSummaryClaim:
    claim = summaries.claim_pending_segment_summary()
    assert claim is not None
    assert summaries.execute_segment_summary_claim(claim)
    return claim


def test_retry_failed_summary_keeps_prefix_and_reports_whole_session_across_pages(
    service: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from app.web.main import app

    session, ids = seed(["第一段正文。", "第二段正文。"])
    first = run_one()

    async def invalid(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "rejected"}})

    with monkeypatch.context() as scope:
        scope.setattr(httpx.AsyncHTTPTransport, "handle_async_request", invalid)
        claim = summaries.claim_pending_segment_summary()
        assert claim and not summaries.execute_segment_summary_claim(claim)
    assert summaries.claim_pending_segment_summary() is None
    with get_session() as db:
        assert (
            json.loads(db.get_one(AppSetting, f"segment_summary_queue:v1:{session}").value)["status"]
            == "partial_failed"
        )
    client = TestClient(app)
    path = f"/api/transcripts?session_id={session}&limit=1"
    retry = f"/api/sessions/{session}/retry-failed-summaries"
    for offset in (0, 1):
        progress = client.get(f"{path}&offset={offset}").json()[0]["summary_progress"]
        assert progress["status"] == "partial_failed" and progress["failed"] == progress["ready"] == 1
    assert client.post(retry).json()["requested"] is True
    assert client.post(retry).json()["requested"] is False
    assert client.get(path).json()[0]["summary_progress"]["status"] == "waiting_retry"
    resumed = run_one()
    assert resumed.step.retry_at is None
    assert resumed.step.segment_id == ids[1] and resumed.step.operation_id != claim.step.operation_id
    assert resumed.parent_operation == first.step.operation_id
    assert summaries.claim_pending_segment_summary() is None
    assert client.post(retry).json()["requested"] is False
    final = client.get(path).json()[0]["summary_progress"]
    assert final["status"] == "ready" and final["ready"] == 2 and final["failed"] == 0
    assert len(service) == 2


def test_unfinished_transcript_prefix_never_reports_all_ready(service: list[dict[str, object]]) -> None:
    from app.web.services.transcripts import list_transcripts

    session, _ = seed(["先前正文。", None, "待处理的正文。"])
    run_one()
    assert summaries.claim_pending_segment_summary() is None
    records = list_transcripts(session_id=session)
    assert {r["summary_status"] for r in records} == {"pending", "ready"}
    assert all(r["summary_progress"]["status"] == "pending" for r in records)


def test_knowledge_switch_and_withdrawal_survive_summary_reanalysis(service: list[dict[str, object]]) -> None:
    from app.analysis.knowledge import decide, set_automatic, versions
    from app.analysis.knowledge_search import search
    from app.web.services.transcripts import correct_transcript

    _, (segment,) = seed(["甲"])
    run_one()
    with get_session() as db:
        assert search(db, "admin").total == 0
        set_automatic(db, True)
        tid = db.exec(select(Transcript.id).where(Transcript.segment_id == segment)).one()
    correct_transcript(tid, "乙")
    run_one()
    with get_session() as db:
        (entry,) = search(db, "admin").items
        assert entry.origin == "model" and entry.evidence[0].revision and entry.operation
        decide(db, entry.entry, 1, "withdraw", "admin")
    correct_transcript(tid, "甲")
    run_one()
    with get_session() as db:
        assert [v.decision for v in versions(db, entry.entry)] == ["pending", "withdrawn"]
        assert search(db, "admin").total == 1
        set_automatic(db, False)
    correct_transcript(tid, "丙")
    run_one()
    with get_session() as db:
        assert search(db, "admin").items[0].decision == "withdrawn"


def test_frozen_summary_tracks_three_revisions_sc_and_earlier_time(service: list[dict[str, object]]) -> None:
    from app.db.entities import Danmaku, DanmakuType
    from app.web.services.source_replay import replay
    from app.web.services.transcripts import correct_transcript

    sid, (seg,) = seed(["甲"])
    with get_session() as db:
        row = db.get_one(RawSegment, seg)
        row.file_path = f"raw/session_{sid}/part.ts"
        db.add(row)
        tid = db.exec(select(Transcript.id).where(Transcript.segment_id == seg)).one()
        msg = Danmaku(session_id=sid, room_id=1, msg_type=DanmakuType.SUPERCHAT, content="乙")
        db.add(msg)
        db.flush()
        mid = msg.id
    run_one()
    first = replay(sid, seg, "current", None)
    assert first.frozen and first.selected
    cutoff = first.frozen.available_at
    correct_transcript(tid, "乙", aliases={"甲": "乙"}, source_message_ids=[mid, mid])
    run_one()
    second = replay(sid, seg, "current", None)
    assert second.selected and second.frozen
    assert len(second.selected.correction_sources) == 1
    assert second.evidence_roots == second.consumed_roots
    assert second.evidence_roots.count(second.selected.correction_sources[0]) == 1
    correct_transcript(tid, "甲", learn_dictionary=False)
    now = replay(sid, seg, "current", None)
    assert [rev.text for rev in now.revisions] == ["甲", "乙", "甲"]
    a, b, c = now.revisions
    assert len({a.id, b.id, c.id}) == 3
    assert (a.previous, b.previous, c.previous) == (None, a.id, b.id)
    past = replay(sid, seg, "as_of", cutoff)
    assert past.selected == a and past.frozen == first.frozen and past.revisions == [a]
    corrected = replay(sid, seg, "corrected", second.frozen.available_at)
    assert corrected.selected == c and corrected.sources[0].consumed == b
    assert corrected.consumed_roots == second.consumed_roots
    assert b.correction_sources[0] not in corrected.evidence_roots
    assert replay(sid, seg, "current", None) == now
    for mode in ("as_of", "corrected"):
        earlier = replay(sid, seg, mode, datetime(2000, 1, 1, tzinfo=UTC))
        assert not earlier.revisions and not earlier.selected and not earlier.sources[0].media_url
    assert len(service) == 2


def test_replay_distinguishes_missing_and_replaced_source_files(
    service: list[dict[str, object]], tmp_path: Path
) -> None:
    from app.recording.session_storage import OWNER_FILE, OWNER_PREFIX
    from app.web.services.source_replay import replay
    from app.web.services.transcripts import TranscriptNotFoundError

    sid, (seg,) = seed(["原文"])
    folder = tmp_path / "storage" / "raw" / f"session_{sid}"
    folder.mkdir(parents=True, exist_ok=True)
    marker = folder / OWNER_FILE
    marker.write_text("a" * 32 + "\n", encoding="ascii", newline="")
    media = folder / "part.ts"
    media.write_bytes(b"fixture")
    with get_session() as db:
        row = db.get_one(RawSegment, seg)
        row.file_path = str(media)
        db.add_all([row, AppSetting(key=f"{OWNER_PREFIX}{sid}", value="a" * 32)])
    run_one()
    assert replay(sid, seg, "current", None).sources[0].state == "available"
    marker.write_text("b" * 32 + "\n", encoding="ascii", newline="")
    ambiguous = replay(sid, seg, "current", None).sources[0]
    assert ambiguous.state == "ambiguous" and ambiguous.media_url is None
    marker.write_text("a" * 32 + "\n", encoding="ascii", newline="")
    media.unlink()
    missing = replay(sid, seg, "current", None).sources[0]
    assert missing.state == "transcript_only" and missing.selected.text == "原文"
    with get_session() as db:
        db.delete(db.get_one(RawSegment, seg))
    assert replay(sid, seg, "current", None).sources[0].selected.id == missing.selected.id
    with pytest.raises(TranscriptNotFoundError):
        replay(sid + 1, seg, "current", None)


def test_summary_uses_committed_originals_in_recording_order_and_keeps_asr(service: list[dict[str, object]]) -> None:
    session, ids = seed(["先说明小明的身份和赛制。", "他接着解释加赛。"])
    run_one()
    run_one()
    assert len(service) == 2
    second = json.loads(service[1]["messages"][1]["content"])
    assert second["target"]["segment_id"] == ids[1]
    assert second["history"][0]["text"] == "先说明小明的身份和赛制。"
    assert second["memory"][0]["source_ids"] == [ids[0]]
    assert "summary" not in second["history"][0]
    with get_session() as db:
        original = db.exec(select(Transcript).where(Transcript.segment_id == ids[0])).one()
        assert original.final_text == "先说明小明的身份和赛制。" and original.words_json == "[]"
        assert summaries.segment_summary_view(db, session, ids[1])["summary_status"] == "ready"


def test_late_predecessor_waits_without_http_and_then_replays_in_order(service: list[dict[str, object]]) -> None:
    session, ids = seed([None, "后一段已经转写完成。"])
    assert summaries.claim_pending_segment_summary() is None and not service
    with get_session() as db:
        db.add(Transcript(segment_id=ids[0], final_text="迟到的前段。"))
        summaries.request_segment_summary(db, session)
    assert run_one().step.segment_id == ids[0]
    assert run_one().step.segment_id == ids[1]


def test_other_sessions_never_receive_each_others_memory(service: list[dict[str, object]]) -> None:
    first, _ = seed(["第一场的私有上下文。"])
    second, _ = seed(["第二场的独立上下文。"])
    assert run_one().step.session_id == first
    assert run_one().step.session_id == second
    payload = json.loads(service[1]["messages"][1]["content"])
    assert payload["memory"] == [] and payload["history"] == []
    assert "第一场" not in json.dumps(payload, ensure_ascii=False)


def test_tail_append_keeps_running_identity_and_model_budget(service: list[dict[str, object]]) -> None:
    session, ids = seed(["本段内容。"])
    claim = summaries.claim_pending_segment_summary()
    assert claim is not None
    with get_session() as db:
        segment = RawSegment(session_id=session, seq=1, file_path="raw/new.ts", start_ts=datetime(2026, 11, 6, 0, 5))
        db.add(segment)
        db.flush()
        db.add(Transcript(segment_id=segment.id, final_text="新追加内容。"))
        summaries.request_segment_summary(db, session)
    assert summaries.execute_segment_summary_claim(claim)
    assert run_one().step.segment_id != ids[0]
    assert len(service) == 2


def test_edit_revokes_old_claim_before_http_and_invalidates_suffix(service: list[dict[str, object]]) -> None:
    session, ids = seed(["原来的人物。", "随后他说话。"])
    run_one()
    claim = summaries.claim_pending_segment_summary()
    assert claim is not None
    with get_session() as db:
        original = db.exec(select(Transcript).where(Transcript.segment_id == ids[0])).one()
        original.final_text, original.final_text_source = "人工改正的人物。", "manual"
        db.add(original)
        summaries.request_segment_summary(db, session)
    with pytest.raises(OperationCancelledError):
        summaries.execute_segment_summary_claim(claim)
    assert len(service) == 1
    summaries.release_segment_summary(claim)
    assert run_one().step.segment_id == ids[0]
    with get_session() as db:
        assert summaries.segment_summary_view(db, session, ids[1])["context_summary"] is None


def test_restart_reuses_step_operation_and_does_not_duplicate_ready_summary(service: list[dict[str, object]]) -> None:
    _, _ = seed(["可恢复的摘要。"])
    claim = summaries.claim_pending_segment_summary()
    assert claim is not None
    summaries.recover_segment_summaries()
    resumed = summaries.claim_pending_segment_summary()
    assert resumed is not None and resumed.step.operation_id == claim.step.operation_id
    assert resumed.step.lease != claim.step.lease
    assert summaries.execute_segment_summary_claim(resumed)
    assert summaries.claim_pending_segment_summary() is None and len(service) == 1


def test_late_release_cannot_revoke_a_committed_success(service: list[dict[str, object]]) -> None:
    session, ids = seed(["已经提交的摘要。"])
    claim = run_one()
    summaries.release_segment_summary(claim, failed=True)
    with get_session() as db:
        view = summaries.segment_summary_view(db, session, ids[0])
        assert view["summary_status"] == "ready" and view["summary_error"] is None
    assert summaries.claim_pending_segment_summary() is None and len(service) == 1


@pytest.mark.parametrize("force", [False, True])
def test_compensation_does_not_overwrite_a_claim_made_during_scan(
    service: list[dict[str, object]], force: bool
) -> None:
    from sqlalchemy import event
    from sqlalchemy.engine import Connection, ExecutionContext

    from app.db import session as database
    from app.db.entities import SegmentTask, TaskStatus

    sid, ids = seed([None, "后段内容。"])
    assert summaries.claim_pending_segment_summary() is None
    key = f"segment_summary_queue:v1:{sid}"
    with get_session() as db:
        before = json.loads(db.get_one(AppSetting, key).value)
        assert before["status"] == "waiting_source"
        db.add(SegmentTask(segment_id=ids[0], session_id=sid, stage=TaskStatus.FAILED))

    triggered = False
    claim: summaries.SegmentSummaryClaim | None = None

    def claim_from_other_connection(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        nonlocal triggered, claim
        if triggered or not statement.startswith("SELECT") or f"segment_summary_step:v1:{sid}:" not in str(parameters):
            return
        triggered = True
        with get_session() as other:
            assert other.connection() is not connection
            summaries.request_segment_summary(other, sid, force=force)
        claim = summaries.claim_pending_segment_summary()

    event.listen(database.engine, "after_cursor_execute", claim_from_other_connection)
    try:
        assert summaries.compensate_segment_summaries(limit=1) == key
    finally:
        event.remove(database.engine, "after_cursor_execute", claim_from_other_connection)
    assert claim is not None and claim.step.segment_id == ids[1]
    assert (claim.step.generation != before["generation"]) is force
    with get_session() as db:
        queue = json.loads(db.get_one(AppSetting, key).value)
        assert queue["generation"] == claim.step.generation
        assert queue["status"] == "running"
    assert summaries.execute_segment_summary_claim(claim)
    assert summaries.claim_pending_segment_summary() is None
    assert len(service) == 1


def test_freeze_long_memory_with_sqlite_limit(service: list[dict[str, object]]) -> None:
    import sqlite3

    from app.analysis.summary_history import frozen_summaries, save_consumption

    sid, ids = seed(["原文"] * 203)
    claim = summaries.claim_pending_segment_summary()
    assert claim is not None
    memory = [summaries.MemoryItem(text="记忆", source_ids=ids[i : i + 32]) for i in range(0, len(ids), 32)]
    with get_session() as db:
        driver = db.connection().connection.driver_connection
        previous = driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 200)
        try:
            save_consumption(db, claim, "compact", memory, [], memory)
        finally:
            driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)
    with get_session() as db:
        (saved,) = frozen_summaries(db, sid, claim.step.segment_id)
        assert [source.segment_id for source in saved.sources] == ids
        assert all(source.role == "memory" and source.revision for source in saved.sources)
    assert not service


def test_summary_respects_sqlite_limit_across_gap(service: list[dict[str, object]]) -> None:
    import sqlite3

    from app.db.entities import SegmentTask, TaskStatus

    session, ids = seed(["原文"] * 201 + [None, "末条"])
    with get_session() as db:
        db.add(SegmentTask(segment_id=ids[-2], session_id=session, stage=TaskStatus.FAILED))
        db.flush()
        driver = db.connection().connection.driver_connection
        previous = driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 200)
        try:
            views = summaries.segment_summary_views(db, session)
        finally:
            driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)
        assert set(views) == set(ids) - {ids[-2]}
        assert views[ids[0]]["summary_status"] == views[ids[-1]]["summary_status"] == "pending"
    claim = summaries.claim_pending_segment_summary()
    assert claim and claim.step.segment_id == ids[0]


def test_terminal_predecessor_gap_wakes_waiting_queue_without_a_transcript(service: list[dict[str, object]]) -> None:
    from app.db.entities import SegmentTask, TaskStatus
    from app.web.services.source_replay import replay

    session, ids = seed([None, "缺失片段之后的原文。"])
    assert summaries.claim_pending_segment_summary() is None
    with get_session() as db:
        db.add(SegmentTask(segment_id=ids[0], session_id=session, stage=TaskStatus.FAILED))
    summaries.compensate_segment_summaries()
    assert run_one().step.segment_id == ids[1]
    payload = json.loads(service[0]["messages"][1]["content"])
    assert payload["history"][0]["gap"] and payload["history"][0]["segment_id"] == ids[0]
    with get_session() as db:
        db.add(Transcript(segment_id=ids[0], final_text="稍后补录的前段。"))
    cutoff = datetime.now(UTC)
    original = replay(session, ids[1], "as_of", cutoff)
    assert original.frozen
    gap = next(source for source in original.sources if source.role == "history")
    assert gap.selected is None and gap.consumed is None
    corrected = replay(session, ids[1], "corrected", cutoff)
    updated = next(source for source in corrected.sources if source.role == "history")
    assert updated.selected and updated.selected.text == "稍后补录的前段。" and updated.consumed is None


@pytest.mark.parametrize("resume", ["direct", "release", "restart"])
def test_forced_failure_preserves_same_source_success_and_separate_error(
    service: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    resume: str,
) -> None:
    session, ids = seed(["有效原文。"])
    published = run_one()

    async def invalid(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        service.append(json.loads(request.content))
        return httpx.Response(200, json=response("not-json"))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", invalid)
    with get_session() as db:
        summaries.request_segment_summary(db, session, force=True)
    claim = summaries.claim_pending_segment_summary()
    assert claim is not None
    if resume != "direct":
        operation = claim.step.operation_id
        if resume == "release":
            summaries.release_segment_summary(claim)
        else:
            summaries.recover_segment_summaries()
        claim = summaries.claim_pending_segment_summary()
        assert claim is not None and claim.step.operation_id == operation
    assert claim is not None and not summaries.execute_segment_summary_claim(claim)
    with get_session() as db:
        view = summaries.segment_summary_view(db, session, ids[0])
        assert view["summary_status"] == "ready" and view["context_summary"] == "本段继续讨论赛制。"
        assert view["summary_error"] == "invalid_output"
        assert view["summary_progress"]["status"] == "failed"
        assert view["summary_progress"]["preserved"] == 1
        records = read_outputs(db, session, "segment-summary", ids[0], 0, 10)
        assert records[0].operation_id == claim.step.operation_id
        assert records[0].body == "not-json" and records[0].status == "needs_review"
        assert records[0].issues[0].status == "needs_review"
    assert summaries.claim_pending_segment_summary() is None
    with get_session() as db:
        tail = RawSegment(session_id=session, seq=1, file_path="raw/next.ts", start_ts=datetime(2026, 11, 6, 0, 5))
        db.add(tail)
        db.flush()
        db.add(Transcript(segment_id=tail.id, final_text="沿用可核查的前文。"))
        summaries.request_segment_summary(db, session)
    downstream = summaries.claim_pending_segment_summary()
    assert downstream and downstream.parent_operation == published.step.operation_id


def test_memory_cannot_cite_future_or_unknown_sources(service: list[dict[str, object]]) -> None:
    value = {
        "summary": "本段摘要。",
        "needs_context": False,
        "memory": [{"text": "来自未来的猜测。", "source_ids": [99]}],
    }
    with pytest.raises(ValueError, match="原文段号"):
        summaries._checked(value, summaries.SegmentSummaryOutput, {1})


@pytest.mark.parametrize("recover", [True, False])
def test_transient_failure_resumes_once_with_same_operation_after_restart(
    service: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch, recover: bool
) -> None:
    session, ids = seed(["第一段原文。", "下一段原文。"])
    clock = datetime.now(UTC)
    responses = 0

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return clock.astimezone(tz)

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        nonlocal responses
        body = json.loads(request.content)
        service.append(body)
        target = json.loads(body["messages"][1]["content"])["target"]["segment_id"]
        if target == ids[0]:
            responses += 1
            if responses <= 2 or not recover:
                return httpx.Response(503, headers={"Retry-After": "0"}, json={"error": {"message": "unavailable"}})
        value = {"summary": "依据本段内容的摘要。", "needs_context": False, "memory": []}
        return httpx.Response(200, json=response(json.dumps(value, ensure_ascii=False)))

    monkeypatch.setattr(summaries, "datetime", Clock)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    first = summaries.claim_pending_segment_summary()
    assert first is not None and not summaries.execute_segment_summary_claim(first)
    assert responses == 2
    summaries.recover_segment_summaries()
    with get_session() as db:
        summaries.request_segment_summary(db, session)
        view = summaries.segment_summary_view(db, session, ids[0])
        assert view["summary_status"] == "pending" and view["summary_error"] == "provider_error"
        assert view["summary_progress"]["status"] == "waiting_retry"
        assert view["summary_retry_at"]
    other, _ = seed(["另一场原文。"])
    assert run_one().step.session_id == other
    assert summaries.claim_pending_segment_summary() is None
    assert responses == 2
    clock += timedelta(seconds=5)
    second = summaries.claim_pending_segment_summary()
    assert second is not None and second.step.segment_id == ids[0]
    assert second.step.operation_id == first.step.operation_id and second.step.lease != first.step.lease
    assert summaries.execute_segment_summary_claim(second) is recover
    assert responses == 3
    with get_session() as db:
        view = summaries.segment_summary_view(db, session, ids[0])
        assert view["summary_status"] == ("ready" if recover else "failed")
    assert run_one().step.segment_id == ids[1]
    assert summaries.claim_pending_segment_summary() is None


@pytest.mark.parametrize("defect", ["blank_summary", "blank_memory", "unknown_source", "long_summary"])
def test_model_repair_receives_exact_segment_validation_location(
    service: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    session, ids = seed(["有效原文。"])
    bad_summary, bad_memory, issue = {
        "blank_summary": (" ", [], {"location": ["summary"], "type": "blank_text"}),
        "blank_memory": (
            "本段摘要。",
            [{"text": " ", "source_ids": ids}],
            {"location": ["memory", 0, "text"], "type": "blank_text"},
        ),
        "unknown_source": (
            "本段摘要。",
            [{"text": "不得引用其他来源。", "source_ids": [ids[0] + 100]}],
            {"location": ["memory", 0, "source_ids", 0], "type": "not_in_enum"},
        ),
        "long_summary": (
            "长" * 1001,
            [],
            {"location": ["summary"], "type": "string_too_long", "limits": {"max_length": 1000}},
        ),
    }[defect]
    recover = defect != "unknown_source"

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        service.append(body)
        if len(service) == 1:
            value = {"summary": bad_summary, "needs_context": False, "memory": bad_memory}
        else:
            feedback = json.loads(body["messages"][-1]["content"])["validation_feedback"]
            assert feedback["issues"] == [issue]
            value = {"summary": "本段摘要。" if recover else " ", "needs_context": False, "memory": []}
        return httpx.Response(200, json=response(json.dumps(value, ensure_ascii=False)))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    claim = summaries.claim_pending_segment_summary()
    assert claim is not None and summaries.execute_segment_summary_claim(claim) is recover
    with get_session() as db:
        view = summaries.segment_summary_view(db, session, ids[0])
        assert view["summary_status"] == ("ready" if recover else "failed")
        assert view["summary_error"] == (None if recover else "invalid_output")
    assert len(service) == 2 and summaries.claim_pending_segment_summary() is None


def test_model_repairs_extra_memory_field_in_same_operation_without_logging_field(
    service: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    session, ids = seed(["本段讨论加赛规则。"])
    monkeypatch.setattr(summaries.settings, "editorial_model_max_attempts", 2)
    extra_field = "unexpected_memory_field"
    extra_value = "synthetic-private-marker"
    memory = {"text": "正在讨论加赛规则。", "source_ids": ids}
    corrected_summary = "本段讨论了加赛规则。"

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        service.append(body)
        if len(service) == 1:
            value = {
                "summary": "待纠错摘要。",
                "needs_context": False,
                "memory": [{**memory, extra_field: extra_value}],
            }
        else:
            feedback = json.loads(body["messages"][-1]["content"])["validation_feedback"]
            assert feedback["issues"] == [
                {"location": ["memory", 0, "<extra_field>"], "type": "extra_forbidden", "limits": {}}
            ]
            value = {"summary": corrected_summary, "needs_context": False, "memory": [memory]}
        return httpx.Response(200, json=response(json.dumps(value, ensure_ascii=False)))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    messages: list[str] = []
    sink = logger.add(messages.append, format="{message}", level="WARNING", diagnose=False)
    try:
        claim = run_one()
    finally:
        logger.remove(sink)

    assert len(service) == 2 and summaries.claim_pending_segment_summary() is None
    diagnostics = [message for message in messages if "structured_model_call_failed" in message]
    assert len(diagnostics) == 1 and "memory[].<额外字段>: extra_forbidden" in diagnostics[0]
    assert all(extra_field not in message and extra_value not in message for message in messages)
    with get_session() as db:
        view = summaries.segment_summary_view(db, session, ids[0])
        assert view["summary_status"] == "ready" and view["context_summary"] == corrected_summary
        assert view["summary_error"] is None
        rows = db.exec(select(AppSetting).where(AppSetting.key.startswith("model_request:v1:"))).all()
        requests = sorted((json.loads(row.value) for row in rows), key=lambda record: record["number"])
        assert {record["operation_id"] for record in requests} == {claim.step.operation_id}
        assert [(record["number"], record["purpose"], record["attempt"]["error"]) for record in requests] == [
            (1, "explanation", "invalid_output"),
            (2, "repair", None),
        ]
        budget = json.loads(db.get(AppSetting, f"model_operation:v1:{claim.step.operation_id}").value)
        assert budget["max_attempts"] == budget["request_count"] == 2


def test_source_revision_is_visible_as_stale_without_overwriting_history(service: list[dict[str, object]]) -> None:
    session, ids = seed(["旧原文。"])
    run_one()
    with get_session() as db:
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == ids[0])).one()
        transcript.final_text = "改变了的原文。"
        db.add(transcript)
    with get_session() as db:
        view = summaries.segment_summary_view(db, session, ids[0])
        assert view["summary_status"] == "stale" and view["context_summary"] is None
        saved = db.get(AppSetting, f"segment_summary_step:v1:{session}:{ids[0]}")
        assert "本段继续讨论赛制" in saved.value


def test_rebuilt_parent_keeps_downstream_stale_while_next_step_is_running(service: list[dict[str, object]]) -> None:
    session, ids = seed(["第一版前文。", "后段内容。", "最后一段。"])
    run_one()
    run_one()
    run_one()
    with get_session() as db:
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == ids[0])).one()
        transcript.final_text = "修订后的前文。"
        db.add(transcript)
        summaries.request_segment_summary(db, session)
    run_one()
    assert summaries.claim_pending_segment_summary().step.segment_id == ids[1]
    with get_session() as db:
        view = summaries.segment_summary_views(db, session)
        assert view[ids[1]]["summary_status"] == "running"
        assert view[ids[2]]["summary_status"] == "stale"
        assert view[ids[2]]["context_summary"] is None


def test_following_asr_revises_waiting_summary_without_consuming_future_memory(
    service: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, ids = seed(["他刚才说的那件事。"])

    async def respond(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        service.append(body)
        payload = json.loads(body["messages"][1]["content"])
        after = payload["following"]
        return httpx.Response(
            200,
            json=response(
                json.dumps(
                    {
                        "summary": "正在讨论加赛。" if after else "指代尚不明确。",
                        "needs_context": not bool(after),
                        "memory": [{"text": "仍在讨论先前事件。", "source_ids": [payload["target"]["segment_id"]]}],
                    }
                )
            ),
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    run_one()
    with get_session() as db:
        segment = RawSegment(session_id=session, seq=1, start_ts=datetime(2026, 11, 6, 0, 5), file_path="raw/next.ts")
        db.add(segment)
        db.flush()
        db.add(Transcript(segment_id=segment.id, final_text="这里的他是小明，他在讨论加赛。"))
        summaries.request_segment_summary(db, session)
    backfill = run_one()
    assert backfill.step.segment_id == ids[0]
    assert json.loads(service[-1]["messages"][1]["content"])["following"][0]["sequence"] == 1
    following = run_one()
    assert following.step.segment_id != ids[0]
    assert summaries.claim_pending_segment_summary() is None
    assert len(service) == 3
    from app.web.services.source_replay import replay

    history = replay(session, ids[0], "current", None)
    later = next(item for item in history.sources if item.role == "following")
    assert later.consumed and later.consumed.chains().isdisjoint(history.consumed_roots)


def test_capacity_rollover_compresses_then_keeps_overlap_originals(service: list[dict[str, object]]) -> None:
    config = catalog(revision=1)
    save_model_configuration(
        config.model_copy(
            update={
                "routes": [
                    r.model_copy(
                        update={
                            "capability": "transcript",
                            "context_window_tokens": 20000,
                        }
                    )
                    for r in config.routes
                ]
            }
        )
    )
    session, ids = seed([f"segment-{i}:" + "a" * 1600 for i in range(12)])
    for _ in ids:
        run_one()
    payloads = [json.loads(c["messages"][1]["content"]) for c in service]
    compressions = [p for p in payloads if "target" not in p]
    assert compressions
    for payload in compressions:
        assert payload["history"] and all("text" in c for c in payload["history"])
    last = payloads[-1]
    assert last["target"]["segment_id"] == ids[-1]
    assert last["history"][-1]["segment_id"] == ids[-2]
    assert last["memory"]
    with get_session() as db:
        assert summaries.segment_summary_view(db, session, ids[-1])["summary_status"] == "ready"
        from app.analysis.summary_history import frozen_summaries

        recorded = [f for seg in ids for f in frozen_summaries(db, session, seg)]
        compact = [f for f in recorded if f.stage == "compact"]
        assert len(compact) == len(compressions)
        for event, request in zip(compact, compressions, strict=True):
            assert event.input_memory == request["memory"]
            assert [s.segment_id for s in event.sources if s.role == "history"] == [
                c["segment_id"] for c in request["history"]
            ]
            summary = next(f for f in recorded if f.stage == "summary" and f.compact_operation == event.operation)
            assert summary.input_memory == event.output_memory


def test_restart_after_compression_reuses_paid_checkpoint(
    service: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.cancellation import OperationShutdownError

    config = catalog(revision=1)
    save_model_configuration(
        config.model_copy(
            update={
                "routes": [
                    r.model_copy(
                        update={
                            "capability": "transcript",
                            "context_window_tokens": 20000,
                        }
                    )
                    for r in config.routes
                ]
            }
        )
    )
    seed([f"segment-{i}:" + "a" * 1600 for i in range(12)])
    send = httpx.AsyncHTTPTransport.handle_async_request
    compacted = False

    async def interrupt_after_compression(
        transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        nonlocal compacted
        payload = json.loads(json.loads(request.content)["messages"][1]["content"])
        if compacted and "target" in payload:
            raise OperationShutdownError("测试关闭边界")
        result = await send(transport, request)
        if "target" not in payload:
            compacted = True
        return result

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", interrupt_after_compression)
    for _ in range(12):
        claim = summaries.claim_pending_segment_summary()
        assert claim is not None
        try:
            summaries.execute_segment_summary_claim(claim)
        except OperationShutdownError:
            break
    assert compacted
    before = len([c for c in service if "target" not in json.loads(c["messages"][1]["content"])])
    summaries.recover_segment_summaries()
    resumed = summaries.claim_pending_segment_summary()
    assert resumed is not None and resumed.step.operation_id == claim.step.operation_id
    assert resumed.step.prepared_memory is not None
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert summaries.execute_segment_summary_claim(resumed)
    assert len([c for c in service if "target" not in json.loads(c["messages"][1]["content"])]) == before


@pytest.mark.asyncio
async def test_worker_tracks_segment_execution_and_never_claims_it_twice(service: list[dict[str, object]]) -> None:
    import asyncio

    from app.pipeline.task_worker import TaskWorker

    session, ids = seed(["后台独立处理的原文。"])
    worker = TaskWorker()
    await worker._dispatch_segment_summaries()
    occupied = tuple(worker._segment_summaries)
    assert len(occupied) == 1 and occupied[0] in worker._executions()
    await worker._dispatch_segment_summaries()
    await asyncio.gather(*occupied)
    await worker._dispatch_segment_summaries()
    assert not worker._segment_summaries and not worker._segment_summary_claims
    assert len(service) == 1
    with get_session() as db:
        assert summaries.segment_summary_view(db, session, ids[0])["summary_status"] == "ready"


def test_full_session_input_uses_original_asr_not_refinement_or_rolling_memory(
    service: list[dict[str, object]],
) -> None:
    from app.analysis.session_summary import _session_transcript_blocks

    session, ids = seed(["必须保留的完整原始ASR。"])
    with get_session() as db:
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == ids[0])).one()
        transcript.auxiliary_json = json.dumps(
            {
                "transcript_refinement": {
                    "version": 1,
                    "applied": True,
                    "clean_text": "整理后的另一种表述。",
                    "summary": "短概括。",
                }
            }
        )
        db.add(transcript)
    run_one()
    with get_session() as db:
        blocks = _session_transcript_blocks(db, session)
        assert [b.text for b in blocks] == ["必须保留的完整原始ASR。"]


def test_repair_feedback_keeps_exact_array_location_and_numeric_limit_out_of_diagnostic(
    service: list[dict[str, object]],
) -> None:
    from pydantic import ValidationError

    from app.analysis.editorial_explanation import GroundingOutput

    payload = {
        "judgements": [
            {"field": f, "supported": False, "reason": "长" * 241, "quotes": []} for f in ("title", "summary")
        ]
    }
    with pytest.raises(ValidationError) as caught:
        GroundingOutput.model_validate(payload)
    feedback = llm._validation_repair_feedback(caught.value, GroundingOutput.model_json_schema())
    assert feedback["issues"][0]["location"] == ["judgements", 0, "reason"]
    assert feedback["issues"][0]["limits"] == {"max_length": 240}
    diagnostic = llm._validation_failure_diagnostic(caught.value, GroundingOutput.model_json_schema())
    assert "长" not in diagnostic.summary and "241" not in diagnostic.summary
