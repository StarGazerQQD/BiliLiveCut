from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import URL
from sqlmodel import Session, create_engine, select

from app.analysis.knowledge import Scope, Statement, create_entry, decide, scope_for, versions
from app.analysis.knowledge_search import rebuild_index, search
from app.analysis.knowledge_sources import LocalSource, capture
from app.db.entities import AppSetting, Danmaku, LiveRoom, RawSegment, RecordingSession, Transcript
from app.db.session import get_session
from app.recording.metadata import SessionMetadata
from app.web.routers.knowledge import router
from app.web.services.knowledge import resolve


def _media(db: Session, public: int, uid: str) -> tuple[int, int, int]:
    room = LiveRoom(input_url=str(public), room_id=public, uploader_name="同名主播")
    db.add(room)
    db.flush()
    session = RecordingSession(room_id=room.id)
    db.add(session)
    db.flush()
    segment = RawSegment(session_id=session.id, seq=1, file_path=f"raw/session_{session.id}/example.ts", duration_s=7)
    chat = Danmaku(session_id=session.id, room_id=public, content="片段标题")
    db.add_all(
        [
            segment,
            chat,
            AppSetting(key=f"session_metadata:{session.id}", value=SessionMetadata(uploader_id=uid).model_dump_json()),
        ]
    )
    db.flush()
    db.add(Transcript(segment_id=segment.id, final_text="现场原文"))
    db.flush()
    assert session.id and segment.id and chat.id
    return session.id, segment.id, chat.id


def test_web_scope_search_conflicts_revision_and_meme_sources(temp_db: None) -> None:
    with get_session() as db:
        a, raw, chat = _media(db, 101, "001")
        b, _, _ = _media(db, 202, "002")
        same_creator, _, _ = _media(db, 303, "001")
    api = FastAPI()
    api.include_router(router, prefix="/api")
    with TestClient(api) as client:
        path = "/api/knowledge"
        common = {"scope": "creator", "session_id": a}
        statement = {"topic": "赛制梗", "body": "中文词中段匹配", "form": "definition"}
        defn = client.post(path, json={**common, "statement": statement})
        assert defn.status_code == 201
        item = defn.json()["entry"]
        other = client.post(path, json={**common, "statement": {**statement, "body": "第二种解释"}}).json()
        aliases = client.post(path, json={**common, "statement": {**statement, "body": "小赛", "form": "alias"}})
        assert aliases.status_code == 201
        ref = {"kind": "chat", "session_id": a, "row_id": chat}
        occurrence = client.post(
            path, json={**common, "statement": {**statement, "form": "occurrence"}, "sources": [ref]}
        ).json()
        assert (
            client.post(
                path, json={**common, "statement": statement, "sources": [{**ref, "session_id": b}]}
            ).status_code
            == 422
        )
        for term in ("中", "中段", "词中段"):
            result = client.get(path, params={"q": term, "scope": "creator", "session_id": same_creator}).json()
            assert {v["entry"] for v in result["items"]} == {item, occurrence["entry"]}
        assert client.get(path, params={"q": "赛制", "scope": "creator", "session_id": b}).json()["total"] == 0
        assert client.get(path, params={"q": '"*%'}).json()["total"] == 0
        detail = client.get(f"{path}/{item}").json()
        assert [v["entry"] for v in detail["conflicts"]] == [other["entry"]]
        assert detail["first_occurrence"]["entry"] == occurrence["entry"]
        evidence = client.get(f"{path}/{occurrence['entry']}").json()["sources"][0]
        assert evidence["local"] == ref and evidence["excerpt"] == "片段标题"
        assert evidence["location"]["session_id"] == a
        assert (
            client.patch(f"{path}/{item}", json={"expected": 1, "action": "confirm"}).json()["decision"] == "confirmed"
        )
        assert client.patch(f"{path}/{item}", json={"expected": 1, "action": "withdraw"}).status_code == 409
        corrected = {
            **statement,
            "body": "新的说明",
            "effective_from": "2026-01-02T00:00:00Z",
            "effective_until": "2026-01-03T00:00:00Z",
        }
        assert (
            client.patch(
                f"{path}/{item}", json={"expected": 2, "action": "correct", "correction": corrected}
            ).status_code
            == 200
        )
        for at, count in [("2026-01-02T00:00:00Z", 1), ("2026-01-03T00:00:00Z", 0)]:
            assert client.get(path, params={"q": "新的说明", "effective_at": at}).json()["total"] == count
        assert client.patch(f"{path}/{item}", json={"expected": 3, "action": "withdraw"}).status_code == 200
        assert [v["decision"] for v in client.get(f"{path}/{item}").json()["history"]] == [
            "pending",
            "confirmed",
            "confirmed",
            "withdrawn",
        ]
        assert client.get(path, params={"q": "词中段", "decision": "withdrawn"}).json()["total"] == 0
        assert client.post(path + "/rebuild-index").json()["revisions"] == 7
        assert client.get(path, params={"q": "新的说明", "decision": "withdrawn"}).json()["total"] == 1
        assert client.get(path + "/accumulation").json() == {"enabled": False}
        assert client.put(path + "/accumulation", json={"enabled": True}).json() == {"enabled": True}
        assert client.put(path + "/accumulation", json={"enabled": False}).json() == {"enabled": False}
        assert (
            client.post(
                path, json={**common, "statement": {**statement, "category": "relation"}, "sources": [ref, ref]}
            ).status_code
            == 422
        )
        audio = {"kind": "audio", "session_id": a, "row_id": raw}
        assert (
            client.post(
                path, json={**common, "statement": {**statement, "category": "relation"}, "sources": [ref, audio]}
            ).status_code
            == 201
        )
        assert (
            client.patch(
                f"{path}/{occurrence['entry']}",
                json={
                    "expected": 1,
                    "action": "correct",
                    "correction": {**statement, "topic": "新典故", "form": "occurrence"},
                },
            ).status_code
            == 200
        )
        assert client.get(f"{path}/{item}").json()["first_occurrence"] is None
        earliest = client.get(f"{path}/{occurrence['entry']}").json()["first_occurrence"]
        assert earliest["sequence"] == 2 and earliest["statement"]["topic"] == "新典故"


def test_source_detail_selects_frozen_revision_and_hides_missing_media(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.source_history import append_revision

    with get_session() as db:
        sid, raw, _ = _media(db, 101, "001")
        registered = tmp_path / "storage" / "raw" / f"session_{sid}" / "example.ts"
        registered.parent.mkdir(parents=True)
        registered.write_bytes(b"offline fixture")
        pointer = LocalSource(kind="audio", session_id=sid, row_id=raw)
        scope = scope_for(db, "session", sid, "admin", initialize=True)
        first = create_entry(
            db, scope, Statement(topic="结论", body="冻结甲"), [capture(db, pointer)], actor=None, operation="a"
        )
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == raw)).one()
        transcript.final_text = "现场修正"
        append_revision(db, transcript, "manual", actor="admin")
        create_entry(
            db, scope, Statement(topic="结论", body="冻结乙"), [capture(db, pointer)], actor=None, operation="b"
        )
    api = FastAPI()
    api.include_router(router)
    with TestClient(api) as client:
        path = "/knowledge/" + first.entry
        assert client.get(path, params={"sequence": 1}).json()["sources"][0]["excerpt"] == "现场原文"
        current = client.get(path).json()["sources"][0]
        assert current["state"] == "located" and current["excerpt"] == "现场修正"
        assert client.get(path, params={"sequence": 3}).status_code == 404
        registered.unlink()
        missing = client.get(path).json()["sources"][0]
        assert missing["state"] == "missing" and missing["excerpt"] == "现场修正"
        assert all(span["media_url"] is None for span in missing["location"]["spans"])


def test_backup_reopen_rebuild_index_and_rollback_preserve_manual_withdrawal(temp_db: None, tmp_path: Path) -> None:
    from app.db.schema import compute_actual_schema_fingerprint

    before = compute_actual_schema_fingerprint()
    with get_session() as db:
        sid, raw, _ = _media(db, 101, "001")
        audio = capture(db, LocalSource(session_id=sid, row_id=raw, kind="audio"))
        proposal = create_entry(
            db,
            scope_for(db, "session", sid, "admin"),
            Statement(topic="原声", body="判断"),
            [audio],
            actor=None,
            operation="first",
        )
        decide(db, proposal.entry, 1, "withdraw", "admin")
        retry = create_entry(
            db, proposal.scope, Statement(topic="原声", body="再次推断"), [audio], actor=None, operation="retry"
        )
        assert retry.sequence == 2 and retry.decision == "withdrawn"
        assert search(db, "admin", query="原声").total == 1
        private = create_entry(
            db,
            scope_for(db, "user", None, "alice", initialize=True),
            Statement(category="feedback", topic="字幕", body="加大字号"),
            [],
            actor="alice",
        )
        assert search(db, "bob", query="字号").total == 0
        with pytest.raises(KeyError):
            decide(db, private.entry, 1, "confirm", "bob")
    assert compute_actual_schema_fingerprint() == before
    copy = tmp_path / "backup.db"
    with closing(sqlite3.connect(tmp_path / "test.db")) as source, closing(sqlite3.connect(copy)) as backup:
        source.backup(backup)
        assert not backup.execute("SELECT name FROM sqlite_master WHERE name LIKE 'knowledge_%'").fetchall()
    engine = create_engine(URL.create("sqlite", database=str(copy)))
    try:
        with Session(engine) as db:
            assert rebuild_index(db) == 3
            assert resolve(db, audio).excerpt == "现场原文"
            assert versions(db, proposal.entry)[-1].decision == "withdrawn"
            create_entry(
                db, Scope(kind="global", key="global"), Statement(topic="中断", body="未提交"), [], actor="admin"
            )
            assert search(db, "admin", query="中断").total == 1
        engine.dispose()
        with Session(engine) as db:
            assert search(db, "admin", query="中断").total == 0
            assert rebuild_index(db) == 3
            assert search(db, "admin", query="原声", decision="withdrawn").total == 1
            assert not search(db, "admin", effective_at=datetime.now(UTC), query="加大").items
    finally:
        engine.dispose()


def test_identical_display_names_keep_asr_hotwords_in_their_own_room(temp_db: None) -> None:
    from app.analysis.transcription.pipeline import _segment_hotwords
    from app.web.services.transcripts import correct_transcript

    with get_session() as db:
        _, first, _ = _media(db, 101, "001")
        _, second, _ = _media(db, 202, "002")
        tid = db.exec(select(Transcript.id).where(Transcript.segment_id == first)).one()
    correct_transcript(tid, "限定热词", aliases={"限定热辞": "限定热词"})
    with get_session() as db:
        assert "限定热词" in _segment_hotwords(db, db.get_one(RawSegment, first))
        assert "限定热词" not in _segment_hotwords(db, db.get_one(RawSegment, second))
