from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING

import httpx
import pytest
from sqlmodel import select

from app.analysis.session_summary import (
    claim_pending_session_summary,
    compensate_session_summaries,
    session_timeline_summary_view,
)
from app.core.config import settings
from app.db.entities import AppSetting, RawSegment
from app.db.session import get_session
from tests.integration.test_session_summary_recovery import _grounding_reply, _payload, _run, _seed
from tests.integration.test_structured_llm import response

if TYPE_CHECKING:
    from pytest import MonkeyPatch


def _hours(count: int) -> int:
    sid = _seed(count=count, length=40)
    with get_session() as db:
        for row in db.exec(select(RawSegment)).all():
            row.start_ts += timedelta(minutes=row.seq * 55)
            row.end_ts = row.start_ts + timedelta(hours=1)
            row.duration_s = 3600
    return sid


@pytest.mark.parametrize("hours", [6, 7])
def test_chapter_switch_keeps_verified_summary_until_manual_regeneration(
    temp_db: None, monkeypatch: MonkeyPatch, hours: int
) -> None:
    sid = _hours(hours)
    monkeypatch.setattr(settings, "summary_chapters_enabled", False)
    monkeypatch.setattr(settings, "summary_model_max_attempts", 32)
    calls: list[str] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if checked := _grounding_reply(request):
            calls.append("核验")
            return checked
        stage = _payload(request)["stage"]
        calls.append(stage)
        return httpx.Response(200, json=response(json.dumps({"summary": f"已生成 {stage}"})))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert _run(sid)
    assert calls == ["whole", "核验"]
    for enable in (True, False):
        calls.clear()
        monkeypatch.setattr(settings, "summary_chapters_enabled", enable)
        assert compensate_session_summaries() == (0, 0)
        assert claim_pending_session_summary() is None
        current = session_timeline_summary_view(sid, processing_state="completed", ended=True)
        assert current["needs_regeneration"] is (hours > 6)
        assert current["status"] == "ready" and current["verification"]["status"] == "verified"
        had_chapters = not enable and hours > 6
        assert current["summary"] == ("已生成 final" if had_chapters else "已生成 whole")
        assert len(current["chapters"]) == (hours if had_chapters else 0)
        assert not calls
        assert _run(sid)
        use_chapters = enable and hours > 6
        assert calls == (["chapter", "核验"] * hours + ["final", "核验"] if use_chapters else ["whole", "核验"])
        updated = session_timeline_summary_view(sid, processing_state="completed", ended=True)
        assert updated["needs_regeneration"] is False
        assert len(updated["chapters"]) == (hours if use_chapters else 0)


def test_chapter_day_charges_one_operation_and_reuses_only_verified_leaves(
    temp_db: None, monkeypatch: MonkeyPatch
) -> None:
    sid = _hours(24)
    monkeypatch.setattr(settings, "summary_chapters_enabled", True)
    monkeypatch.setattr(settings, "summary_model_max_attempts", 32)
    calls: list[str] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if checked := _grounding_reply(request):
            calls.append("核验")
            return checked
        data = _payload(request)
        calls.append(data["stage"])
        if data["stage"] == "chapter":
            assert len(data["content"]) == 1
            text = f"章节{data['content'][0]['sequence']}\n时间范围以录制为准"
        else:
            assert data["stage"] == "final"
            assert [c["text"].splitlines()[0] for c in data["content"]] == [f"章节{i}" for i in range(24)]
            text = "全天总纲"
        return httpx.Response(200, json=response(json.dumps({"summary": text})))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert not _run(sid)
    assert not calls
    monkeypatch.setattr(settings, "summary_model_max_attempts", 50)
    assert _run(sid)
    assert calls == ["chapter", "核验"] * 24 + ["final", "核验"]
    with get_session() as db:
        rows = db.exec(select(AppSetting).where(AppSetting.key.startswith("model_request:v1:"))).all()
        assert len(rows) == 50
        assert len({json.loads(row.value)["operation_id"] for row in rows}) == 1
    view = session_timeline_summary_view(sid, processing_state="completed", ended=True)
    assert view["summary"] == "全天总纲"
    assert view["verification"]["completed_nodes"] == 25
    assert len(view["chapters"]) == 24
    assert view["chapter_timeline"].splitlines()[-1] == "23:00:00 章节23"
    calls.clear()
    assert _run(sid)
    assert calls == ["final", "核验"]


def test_chapter_capacity_fallback_preserves_full_text_without_guessed_timestamps(
    temp_db: None, monkeypatch: MonkeyPatch
) -> None:
    sid = _seed(count=1, length=300000)
    monkeypatch.setattr(settings, "summary_chapters_enabled", True)
    parts: list[dict[str, object]] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if checked := _grounding_reply(request):
            return checked
        data = _payload(request)
        if data["stage"] == "chapter":
            parts.extend(data["content"])
        return httpx.Response(200, json=response('{"summary":"长片"}'))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert _run(sid)
    assert len(parts) > 1
    assert "".join(p["text"] for p in parts) == "segment0:" + "x" * 300000
    assert len({p["start_at"] for p in parts}) == 1
    assert (
        session_timeline_summary_view(sid, processing_state="completed", ended=True)["chapter_timeline"]
        == "00:00:00 长片"
    )


def test_invalid_chapter_never_becomes_whole_and_earlier_verified_node_survives(
    temp_db: None, monkeypatch: MonkeyPatch
) -> None:
    sid = _hours(7)
    monkeypatch.setattr(settings, "summary_chapters_enabled", True)
    calls: list[int] = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if checked := _grounding_reply(request):
            return checked
        data = _payload(request)
        assert data["stage"] == "chapter"
        calls.append(data["content"][0]["sequence"])
        return httpx.Response(200, json=response("缺少结构的草稿" if len(calls) > 1 else '{"summary":"首章"}'))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert not _run(sid)
    view = session_timeline_summary_view(sid, processing_state="completed", ended=True)
    assert view["draft_chapter"] == 2 and view["draft_summary"] == "缺少结构的草稿"
    assert view["summary"] is None and not view.get("chapter_timeline")
    assert not _run(sid)
    assert calls == [0, 1, 1]
