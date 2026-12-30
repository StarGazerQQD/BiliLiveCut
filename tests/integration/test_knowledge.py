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


@pytest.mark.parametrize("legacy_trigger", [False, True])
def test_rebuild_repairs_shared_knowledge_only_and_indexes_vocabulary(temp_db: None, legacy_trigger: bool) -> None:
    from app.analysis.knowledge import VocabularyTerm
    from app.db.session import engine, init_db

    if legacy_trigger:
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TRIGGER trg_fts_knowledge_ai")
            conn.exec_driver_sql("""
                CREATE TRIGGER trg_fts_knowledge_ai AFTER INSERT ON app_settings
                WHEN new.key GLOB 'knowledge:v1:revision:*' BEGIN
                    INSERT INTO fts_search_index(doc_type,source_key,body)
                    VALUES ('knowledge',new.key,json_extract(new.value,'$.statement.body'));
                END""")
    with get_session() as db:
        sid, _, _ = _media(db, 101, "001")
        owner = scope_for(db, "creator", sid, "admin", initialize=True)
        create_entry(
            db,
            owner,
            Statement(topic="专有词", body="现场别名", vocabulary=VocabularyTerm(term="正确名", variant="误写")),
            [],
            actor="editor_only",
        )
    if legacy_trigger:
        with engine.connect() as conn:
            assert (
                conn.exec_driver_sql("SELECT body FROM fts_search_index WHERE doc_type='knowledge'").scalar_one()
                == "现场别名"
            )
        init_db()
        init_db()
    with engine.connect() as conn:
        conn.exec_driver_sql("VACUUM")
    api = FastAPI()
    api.include_router(router, prefix="/api")
    with engine.connect() as reader, Session(reader) as db, TestClient(api) as client:
        assert search(db, "admin", query="正确名").total == 1
        assert search(db, "admin", query="误写").total == 1
        assert search(db, "admin", query="editor_only").total == 0
        assert not reader.exec_driver_sql("SELECT 1 FROM sqlite_temp_master WHERE name='knowledge_fts'").first()
        with engine.begin() as writer:
            writer.exec_driver_sql("DELETE FROM fts_search_index WHERE doc_type='knowledge'")
        assert search(db, "admin", query="正确名").total == 0
        for _ in range(2):
            assert client.post("/api/knowledge/rebuild-index").json()["revisions"] == 1
            assert search(db, "admin", query="正确名").total == 1
            assert search(db, "admin", query="误写").total == 1
            assert (
                reader.exec_driver_sql("SELECT count(*) FROM fts_search_index WHERE doc_type='transcript'").scalar_one()
                == 1
            )


def test_hybrid_requires_installed_model_only_when_requested(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path / "absent"))
    api = FastAPI()
    api.include_router(router, prefix="/api")
    with TestClient(api) as client:
        assert client.get("/api/knowledge", params={"q": "试一下", "hybrid": True}).status_code == 503
        assert client.get("/api/knowledge", params={"q": "试一下"}).status_code == 200


def test_knowledge_page_and_total_share_snapshot_during_write(temp_db: None) -> None:
    from sqlalchemy import event

    from app.db.session import engine

    api = FastAPI()
    api.include_router(router, prefix="/api")
    changed = False

    def after_query(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        nonlocal changed
        if changed or not statement.startswith("SELECT count(*) FROM main.app_settings s WHERE"):
            return
        changed = True
        with get_session() as writer:
            create_entry(
                writer,
                Scope(kind="global", key="global"),
                Statement(topic="并发", body="新文"),
                [],
                actor="local-admin",
            )

    with TestClient(api) as client:
        event.listen(engine, "after_cursor_execute", after_query)
        try:
            page = client.get("/api/knowledge").json()
        finally:
            event.remove(engine, "after_cursor_execute", after_query)
        assert changed and page["total"] == len(page["items"]) == 0
        assert client.get("/api/knowledge").json()["total"] == 1


def test_hybrid_snapshot_respects_existing_transaction(temp_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.analysis.vector_search import snapshot
    from app.core.config import get_settings

    monkeypatch.setenv("HYBRID_INDEX_ENABLED", "false")
    get_settings.cache_clear()
    with get_session() as db:
        conn = db.connection()
        assert not conn.connection.driver_connection.in_transaction
        assert snapshot(db) is None
        assert conn.connection.driver_connection.in_transaction
        db.rollback()
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        assert snapshot(db) is None
        assert db.connection().connection.driver_connection.in_transaction


def test_knowledge_unicode_queries_and_invalid_nul(temp_db: None) -> None:
    with get_session() as db:
        create_entry(db, Scope(kind="global", key="global"), Statement(topic="Ω神", body="Übung"), [], actor="admin")
        db.flush()
        assert search(db, "admin", query="üb", mentioned_in="遇到ω神").total == 1
        with pytest.raises(ValueError, match="空字符"):
            search(db, "admin", query="abc\x00")
    api = FastAPI()
    api.include_router(router, prefix="/api")
    with TestClient(api) as client:
        assert client.get("/api/knowledge?q=%00").status_code == 422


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
        assert client.get(path, params={"q": "新的说明", "current_only": True}).json()["total"] == 0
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


def test_confirmed_creator_terms_freeze_engine_input_and_survive_withdrawal(temp_db: None) -> None:
    import json

    from app.analysis.knowledge import VocabularyTerm
    from app.analysis.knowledge_search import vocabulary_uses
    from app.analysis.room_config import apply_aliases
    from app.analysis.source_history import append_revision
    from app.analysis.transcription.content import auxiliary_fields
    from app.analysis.transcription.models import ASRTranscriptResult
    from app.analysis.transcription.vocabulary import for_segment

    with get_session() as db:
        sid, _, _ = _media(db, 101, "001")
        _, other, _ = _media(db, 202, "002")
        _, same, _ = _media(db, 303, "001")
        owner = scope_for(db, "creator", sid, "admin", initialize=True)
        item = create_entry(
            db,
            owner,
            Statement(topic="专有词", body="现场别名", vocabulary=VocabularyTerm(term="正确名", variant="错名")),
            [],
            actor="admin",
        )
        source = db.get_one(RawSegment, same)
        assert not for_segment(db, source).terms
        confirmed = decide(db, item.entry, 1, "confirm", "admin")
        frozen = for_segment(db, source)
        assert frozen.prompt == "正确名"
        assert not for_segment(db, db.get_one(RawSegment, other)).terms
        assert search(db, "admin", scope=owner, query="正确名").total == 1
        decide(db, item.entry, 2, "withdraw", "admin")
        assert not for_segment(db, source).terms
        applied: set[str] = set()
        assert apply_aliases("输入错名", frozen.aliases, applied=applied) == "输入正确名"
        result = ASRTranscriptResult(text="输入错名", backend="qwen3_asr")
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == same)).one()
        transcript.auxiliary_json = json.dumps(frozen.evidence(result, applied))
        rev = append_revision(db, transcript, "asr")
        assert rev and rev.vocabulary == auxiliary_fields(transcript.auxiliary_json)["asr_vocabulary"]
        uses = vocabulary_uses(db, item.entry, confirmed.sequence, offset=0, limit=10)
        assert [(use.kind, use.reference, use.status) for use in uses] == [("transcript", rev.id, "applied")]


def test_transcript_patch_returns_persisted_revision_and_reanalysis_request(temp_db: None) -> None:
    from app.web.main import app

    with get_session() as db:
        sid, _, _ = _media(db, 101, "001")
    with closing(TestClient(app)) as http:
        url = f"/api/transcripts?session_id={sid}"
        original = http.get(url).json()[0]
        path = f"/api/transcripts/{original['id']}"
        correction = {"corrected_text": "修正后的内容", "scope": "segment", "expected_revision": original["revision"]}
        response = http.patch(path, json=correction)
        assert response.status_code == 200
        data = response.json()
        assert data["transcript_id"] == original["id"] and data["session_id"] == sid
        assert isinstance(data["learned_aliases"], dict)
        assert data["reanalysis"]["session_id"] == sid and isinstance(data["reanalysis"]["requested"], bool)
        assert http.get(url).json()[0]["manual_text"] == correction["corrected_text"]
        assert http.patch(path, json=correction).status_code == 409


def test_transcript_and_reanalysis_roll_back_together(temp_db: None) -> None:
    from app.web.main import app

    with get_session() as db:
        sid, _, _ = _media(db, 101, "001")
        db.get_one(LiveRoom, db.get_one(RecordingSession, sid).room_id).auto_analyze = True
        db.connection().exec_driver_sql(
            "CREATE TRIGGER block_reanalysis BEFORE INSERT ON app_settings "
            f"WHEN NEW.key = 'session_reanalysis:{sid}' BEGIN SELECT RAISE(ABORT, 'reanalysis unavailable'); END"
        )
    with closing(TestClient(app, raise_server_exceptions=False)) as http:
        url = f"/api/transcripts?session_id={sid}"
        original = http.get(url).json()[0]
        path = f"/api/transcripts/{original['id']}"
        change = {"corrected_text": "提交校正", "scope": "segment", "expected_revision": original["revision"]}
        assert http.patch(path, json=change).status_code == 500
        persisted = http.get(url).json()[0]
        assert persisted["revision"] == original["revision"]
        assert persisted["manual_text"] == original["manual_text"]
        with get_session() as db:
            db.connection().exec_driver_sql("DROP TRIGGER block_reanalysis")
        saved = http.patch(path, json=change)
        assert saved.status_code == 200 and saved.json()["reanalysis"]["requested"] is True
        assert http.get(url).json()[0]["manual_text"] == change["corrected_text"]


def test_explicit_transcript_scope_checks_editor_revision_and_preserves_other_rooms(temp_db: None) -> None:
    from app.analysis.transcription.vocabulary import for_segment
    from app.web.services.transcripts import TranscriptRetranscribeConflict, correct_transcript, list_transcripts

    with get_session() as db:
        sid, raw, _ = _media(db, 101, "001")
        _, same_creator, _ = _media(db, 202, "001")
    row = list_transcripts(session_id=sid)[0]
    correct_transcript(
        row["id"],
        "现场正确名",
        aliases={"错名": "正确名"},
        scope="session",
        learn_dictionary=False,
        expected_revision=row["revision"],
        reason="专名",
    )
    with pytest.raises(TranscriptRetranscribeConflict):
        correct_transcript(row["id"], "过期草稿", scope="creator", expected_revision=row["revision"])
    with get_session() as db:
        assert "正确名" in for_segment(db, db.get_one(RawSegment, raw)).terms
        assert "正确名" not in for_segment(db, db.get_one(RawSegment, same_creator)).terms
    row = list_transcripts(session_id=sid)[0]
    assert row["manual_text"] == "现场正确名" and row["corrections"][-1]["reason"] == "专名"
    from app.web.services.transcripts import transcript_session_counts

    assert [r["id"] for r in list_transcripts(q="错名")] == [row["id"]]
    assert transcript_session_counts(q="错名") == {sid: 1}


def test_window_vocabulary_survives_new_input_and_manual_edits_are_derivatives(temp_db: None) -> None:
    import json

    from app.analysis.knowledge import VocabularyTerm
    from app.analysis.knowledge_search import vocabulary_uses
    from app.analysis.source_history import append_revision
    from app.analysis.transcription.models import ASRTranscriptResult
    from app.analysis.transcription.vocabulary import for_segment, remember_window

    with get_session() as db:
        sid, raw, _ = _media(db, 101, "001")
        scope = scope_for(db, "creator", sid, "admin", initialize=True)
        item = create_entry(
            db, scope, Statement(topic="名称", body="示例", vocabulary=VocabularyTerm(term="示例")), [], actor="admin"
        )
        registered = decide(db, item.entry, 1, "confirm", "admin")
        segment = db.get_one(RawSegment, raw)
        result = ASRTranscriptResult(text="示例", backend="qwen3_asr")
        receipt = for_segment(db, segment).evidence(result, set())
        first = remember_window(db, segment, "sample", 1, 3, receipt)
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == raw)).one()
        transcript.auxiliary_json = json.dumps(receipt)
        rev = append_revision(db, transcript, "asr")
        transcript.final_text = "人工修改"
        edited = append_revision(db, transcript, "manual", actor="admin")
        decide(db, item.entry, registered.sequence, "withdraw", "admin")
        second = remember_window(db, segment, "sample", 1, 3, for_segment(db, segment).evidence(result, set()))
        assert second != first
    with get_session() as db:
        uses = vocabulary_uses(db, item.entry, registered.sequence, offset=0, limit=10)
        assert {(u.kind, u.reference, u.status) for u in uses} == {
            ("window", first, "supplied"),
            ("transcript", rev.id, "supplied"),
            ("corrected_transcript", edited.id, "inherited_supplied"),
        }
