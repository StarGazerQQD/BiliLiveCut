from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import URL
from sqlmodel import Session, create_engine

from app.cli import app
from app.core.recording_storage import RecordingStorage
from app.db.entities import (
    AppSetting,
    Danmaku,
    HighlightCandidate,
    HotspotEvent,
    LiveRoom,
    RawSegment,
    RecordingSession,
    Transcript,
)
from app.db.schema import create_schema
from app.recording.library_rebuild import LibraryRebuild, LibrarySource, rebuild_library
from app.recording.session_storage import LEGACY_FILE_PREFIX, LOCATION_PREFIX
from app.recording.source_clocks import CLOCK_PREFIX, MessageClock
from app.recording.source_location import message_clocks, session_maps


def _source(storage: Path, version: int, name: str, *, session_id: int = 1) -> LibrarySource:
    relative = f"raw/session_{session_id}/part.ts"
    media = storage / relative
    media.parent.mkdir(parents=True)
    media.write_bytes(name.encode())
    database = storage / "blc.db"
    engine = create_engine(URL.create("sqlite", database=str(database)))
    try:
        with Session(engine) as db:
            create_schema(db)
            db.add(LiveRoom(id=1, input_url=name, platform="local", uploader_name=name))
            db.add(RecordingSession(id=session_id, room_id=1))
            db.add(RawSegment(id=1, session_id=session_id, seq=0, file_path=relative))
            db.add(Transcript(id=1, segment_id=1, final_text=name))
            db.add(Danmaku(id=1, session_id=session_id, room_id=1, content=name))
            db.commit()
    finally:
        engine.dispose()
    if version == 5:
        with closing(sqlite3.connect(database)) as conn, conn:
            old_root = storage.parent / "original-before-move" / "storage"
            conn.execute("UPDATE raw_segments SET file_path=?", (str(old_root / "raw/session_1/part.ts"),))
            conn.execute("ALTER TABLE recording_sessions ADD COLUMN stream_url VARCHAR")
            conn.execute("ALTER TABLE recording_sessions ADD COLUMN quality INTEGER")
            conn.execute("ALTER TABLE clip_variants ADD COLUMN backup_path VARCHAR")
            conn.execute("UPDATE schema_meta SET schema_version=5")
    return LibrarySource(database=database, storage=storage, original_storage=old_root if version == 5 else None)


def test_rebuild_maps_overlapping_ids_and_keeps_original_media_and_databases(tmp_path: Path) -> None:
    sources = [_source(tmp_path / name, ver, name) for name, ver in (("new", 6), ("old", 5))]
    original = {p: hashlib.sha256(p.read_bytes()).digest() for p in tmp_path.rglob("*") if p.is_file()}
    result = rebuild_library(LibraryRebuild(sources=sources), tmp_path / "result")
    assert (result.sessions, result.segments, result.messages, result.missing_files) == (2, 2, 2, 0)
    with closing(sqlite3.connect(result.database)) as db:
        rows = db.execute(
            "SELECT s.id,r.uploader_name,d.content,d.room_id,r.id,g.file_path,t.final_text "
            "FROM recording_sessions s JOIN live_rooms r ON s.room_id=r.id "
            "JOIN danmaku d ON d.session_id=s.id JOIN raw_segments g ON g.session_id=s.id "
            "JOIN transcripts t ON t.segment_id=g.id ORDER BY s.id"
        ).fetchall()
        assert [row[1] for row in rows] == ["new", "old"]
        for sid, name, message, public, room, path, transcript in rows:
            assert name == message == transcript and public == room
            layout = RecordingStorage.model_validate_json(
                db.execute("SELECT value FROM app_settings WHERE key=?", (f"{LOCATION_PREFIX}{sid}",)).fetchone()[0]
            )
            assert layout.session_dir(sid, tmp_path) == Path(path).parent
            assert Path(path).read_text() == name
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT schema_version FROM schema_meta").fetchone() == (7,)
    assert all(hashlib.sha256(p.read_bytes()).digest() == digest for p, digest in original.items())


def _song_history(source: LibrarySource, sid: int, job_id: str, *, legacy: bool = False) -> Path:
    assert source.database
    export_id = f"{job_id}-1"
    playlist = source.storage / "clips" / f"session_{sid}" / f"singing-{export_id}" / "playlist.txt"
    playlist.parent.mkdir(parents=True)
    playlist.write_text(source.storage.name, encoding="utf-8")
    stamp = datetime.now(UTC).isoformat()
    raw = json.dumps(
        {
            "version": 1,
            "id": job_id,
            "type": "singing_stream",
            "label": "歌回",
            "owner": "admin",
            "payload": {"session_id": sid},
            "dedup_key": f"singing:{sid}",
            "cancellable_while_running": True,
            "status": "succeeded",
            "progress": 100,
            "message": "完成",
            "error": None,
            "attempt": 1,
            "created_at": stamp,
            "updated_at": stamp,
            "started_at": stamp,
            "finished_at": stamp,
            "recovered": False,
            "result": {
                "session_id": sid,
                "export_id": export_id,
                "tracks": [],
                "playlist": source.storage.name,
                "missing_transcripts": 0,
            },
        }
    )
    with closing(sqlite3.connect(source.database)) as db, db:
        db.execute("INSERT INTO app_settings VALUES(?,?,?)", ("web_job:" + job_id, raw, stamp))
        if not legacy:
            db.execute(
                "INSERT INTO web_jobs(job_id,owner,job_type,status,dedup_key,attempt,updated_at,payload_json) "
                "VALUES(?,'admin','singing_stream','succeeded',?,1,?,?)",
                (job_id, f"singing:{sid}", stamp, raw),
            )
    return playlist


def test_rebuilt_song_downloads_survive_id_collisions_and_second_rebuild(
    tmp_path: Path, temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.db import session
    from app.pipeline._singing import latest_export, song_file

    a, b = [_source(tmp_path / name, 7, name) for name in ("first", "second")]
    shared = "a" * 32
    first = _song_history(a, 1, shared, legacy=True)
    second = _song_history(b, 1, shared)
    shadow = "c" * 32
    _song_history(b, 1, shadow)
    assert b.database
    with closing(sqlite3.connect(b.database)) as db, db:
        db.execute("UPDATE web_jobs SET status='failed' WHERE job_id=?", (shadow,))
    merged = rebuild_library(LibraryRebuild(sources=[a, b]), tmp_path / "merged")
    middle = LibrarySource(
        storage=tmp_path / "merged",
        database=Path(merged.database),
        directory_maps={str(s.storage): s.storage for s in (a, b)},
    )
    current = _song_history(middle, 2, "b" * 32)
    result = rebuild_library(LibraryRebuild(sources=[middle]), tmp_path / "again")
    engine = create_engine(URL.create("sqlite", database=result.database))
    session.install_database_telemetry(engine)
    try:
        monkeypatch.setattr(session, "engine", engine)
        with closing(sqlite3.connect(result.database)) as db:
            assert db.execute("SELECT count(*) FROM web_jobs").fetchone() == (0,)
        assert song_file(1, shared + "-1", "playlist", 0) == first
        assert song_file(2, shared + "-1", "playlist", 0) == second
        latest = latest_export(2)
        assert latest and latest.session_id == 2 and latest.playlist == "merged"
        assert str(tmp_path) not in latest.model_dump_json()
        assert song_file(2, latest.export_id, "playlist", 0) == current
        assert latest_export(2, shadow) is None
        with pytest.raises(FileNotFoundError):
            song_file(1, latest.export_id, "playlist", 0)
    finally:
        engine.dispose()


def test_legacy_library_identity_includes_committed_wal_and_survives_checkpoint(tmp_path: Path) -> None:
    from app.db.library_identity import LIBRARY_ID_KEY
    from app.recording.source_clocks import IDENTITY_PREFIX

    source = _source(tmp_path / "storage", 6, "same-room", session_id=17)
    database = source.database
    assert database is not None
    snapshots = []
    with closing(sqlite3.connect(database)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("DELETE FROM app_settings WHERE key=?", (LIBRARY_ID_KEY,))
        writer.commit()
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        for label in ("first", "second"):
            writer.execute("UPDATE transcripts SET final_text=? WHERE id=1", (label,))
            writer.commit()
            copy = tmp_path / f"{label}.db"
            shutil.copyfile(database, copy)
            shutil.copyfile(database.with_suffix(".db-wal"), copy.with_suffix(".db-wal"))
            snapshots.append(copy)
        assert snapshots[0].read_bytes() == snapshots[1].read_bytes()
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        checkpointed = tmp_path / "checkpointed.db"
        shutil.copyfile(database, checkpointed)
        snapshots.append(checkpointed)

    originals = {p: hashlib.sha256(p.read_bytes()).digest() for p in tmp_path.glob("*.db*")}
    sources = [LibrarySource(storage=source.storage, database=path) for path in snapshots]
    result = rebuild_library(LibraryRebuild(sources=sources), tmp_path / "merged")
    with closing(sqlite3.connect(result.database)) as db:
        rows = db.execute(
            "SELECT t.final_text,json_extract(i.value,'$.library_id'),json_extract(i.value,'$.namespace') "
            "FROM raw_segments r JOIN transcripts t ON t.segment_id=r.id "
            "JOIN app_settings i ON i.key=? || r.session_id ORDER BY r.id",
            (IDENTITY_PREFIX,),
        ).fetchall()
    assert [row[0] for row in rows] == ["first", "second", "second"]
    assert len({row[2] for row in rows}) == 1
    assert rows[0][1] != rows[1][1]
    assert rows[1][1] == rows[2][1] == "snapshot-" + originals[checkpointed].hex()
    assert {p: hashlib.sha256(p.read_bytes()).digest() for p in tmp_path.glob("*.db*")} == originals


def test_session_17_from_two_libraries_keeps_revision_media_and_sc_through_two_rebuilds(tmp_path: Path) -> None:
    from app.analysis.room_config import learn_room_aliases
    from app.analysis.source_history import (
        correction_sources,
        ensure_history,
        observed_revisions,
        prompt_sources,
        remember_hint_sources,
        source_address,
    )
    from app.db.entities import DanmakuType
    from app.web.services.transcripts import _registered_media

    inputs = [_source(tmp_path / name, 6, name, session_id=17) for name in ("left", "right")]
    expected = {}
    for index, source in enumerate(inputs):
        engine = create_engine(URL.create("sqlite", database=str(source.database)))
        try:
            with Session(engine) as db:
                session = db.get_one(RecordingSession, 17)
                session.started_at = datetime(2026, 10, 21, tzinfo=UTC)
                room = db.get_one(LiveRoom, 1)
                room.input_url = "same-room"
                room.room_config_json = json.dumps(learn_room_aliases(room, {"闻": "文"}))
                msg = db.get_one(Danmaku, 1)
                msg.msg_type = DanmakuType.SUPERCHAT
                db.add_all([msg, session, room])
                db.flush()
                raw, transcript = db.get_one(RawSegment, 1), db.get_one(Transcript, 1)
                roots = correction_sources(db, raw, [1])
                remember_hint_sources(db, 1, ["文"], roots)
                addr = source_address(db, raw)
                version = ensure_history(db, transcript)[0] if index == 0 else observed_revisions(transcript, addr)[0]
                expected[room.uploader_name] = (addr.library, addr.session_key, version.id, roots)
                db.commit()
        finally:
            engine.dispose()
    assert expected["left"][0] != expected["right"][0]
    assert expected["left"][1] == expected["right"][1]
    originals = {src.database: hashlib.sha256(src.database.read_bytes()).digest() for src in inputs}
    original_roots = {str(src.storage): src.storage for src in inputs}
    for out in (tmp_path / "merged", tmp_path / "again"):
        rebuilt = rebuild_library(LibraryRebuild(sources=inputs), out)
        engine = create_engine(URL.create("sqlite", database=str(rebuilt.database)))
        try:
            with Session(engine) as db:
                from sqlmodel import select

                raws = db.exec(select(RawSegment).order_by(RawSegment.id)).all()
                assert len(raws) == 2
                for raw in raws:
                    transcript = db.exec(select(Transcript).where(Transcript.segment_id == raw.id)).one()
                    addr = source_address(db, raw)
                    name = addr.uploader
                    assert addr.session == 17 and addr.segment == 1
                    assert _registered_media(db, raw).read_text() == name
                    assert (addr.library, addr.session_key, ensure_history(db, transcript)[0].id) == expected[name][:3]
                    assert prompt_sources(db, raw, ["文"]) == {"文": expected[name][3]}
        finally:
            engine.dispose()
        inputs = [LibrarySource(database=rebuilt.database, storage=out, directory_maps=original_roots)]
    assert all(hashlib.sha256(path.read_bytes()).digest() == value for path, value in originals.items())


def test_rebuild_preserves_approved_subtitles_for_overlapping_candidate_ids(tmp_path: Path) -> None:
    from sqlmodel import select

    from app.analysis.source_history import append_revision
    from app.clipping.approved_sources import for_render, subtitle_rows
    from app.db.entities import HighlightEvent
    from app.pipeline.approval import approve_event_and_task
    from app.web.services.review_workflow import claim_event, public_workflow, save_draft

    start = datetime(2026, 11, 18, 9, tzinfo=UTC)
    end = start + timedelta(seconds=30)
    sources = [_source(tmp_path / name, 6, name, session_id=17) for name in ("甲", "乙")]
    folders = {str(source.storage): source.storage for source in sources}
    for source in sources:
        engine = create_engine(URL.create("sqlite", database=str(source.database)))
        try:
            with Session(engine) as db:
                segment = db.get_one(RawSegment, 1)
                segment.start_ts, segment.end_ts = start, end
                db.add(segment)
                db.add(
                    HighlightCandidate(id=1, session_id=17, start_ts=start, end_ts=end, peak_ts=end, dedup_hash="同号")
                )
                db.flush()
                db.add(HighlightEvent(id=1, candidate_id=1, session_id=17, segment_id=1))
                db.flush()
                assert approve_event_and_task(task_id=None, event_id=1, approved_by="admin", source="human", db=db)
                event = db.get_one(HighlightEvent, 1)
                actor = source.storage.name
                claim_event(event, actor, "reviewer")
                save_draft(event, actor, {"decision": "keep", "reason": actor})
                db.add(event)
                transcript = db.get_one(Transcript, 1)
                transcript.final_text = "后来修正的字幕"
                append_revision(db, transcript, "manual", actor="admin")
                db.commit()
        finally:
            engine.dispose()
    for output in (tmp_path / "merged", tmp_path / "again"):
        rebuilt = rebuild_library(LibraryRebuild(sources=sources), output)
        engine = create_engine(URL.create("sqlite", database=str(rebuilt.database)))
        try:
            with Session(engine) as db:
                texts = []
                for event in db.exec(select(HighlightEvent).order_by(HighlightEvent.id)):
                    snapshot = for_render(db, event, start, end)
                    assert snapshot and event.segment_id is not None
                    segment = db.get_one(RawSegment, event.segment_id)
                    texts.append(subtitle_rows(db, [segment], snapshot)[event.segment_id].final_text)
                    actor = texts[-1]
                    state = public_workflow(event, actor, "reviewer")
                    assert state["draft"]["reason"] == state["draft"]["updated_by"] == actor
                    assert not state["claim"]["active"] and not state["can_undo"]
                    assert public_workflow(event, "其他审核员", "reviewer")["draft"] is None
                assert texts == ["甲", "乙"]
        finally:
            engine.dispose()
        sources = [LibrarySource(database=rebuilt.database, storage=output, directory_maps=folders)]


def test_knowledge_restores_independent_evidence_and_withdrawals_from_overlapping_sessions(tmp_path: Path) -> None:
    from app.analysis.knowledge import Scope, Statement, create_entry, decide, versions
    from app.analysis.knowledge_sources import LocalSource, capture
    from app.web.services.knowledge import resolve

    inputs = [_source(tmp_path / name, 6, name, session_id=17) for name in ("left", "right")]
    expected = {}
    for source in inputs:
        name = source.storage.name
        engine = create_engine(URL.create("sqlite", database=str(source.database)))
        with Session(engine) as db:
            audio = capture(db, LocalSource(kind="audio", session_id=17, row_id=1))
            chat = capture(db, LocalSource(kind="chat", session_id=17, row_id=1))
            item = create_entry(
                db, Scope(kind="global", key="global"), Statement(topic="赛制", body=name), [audio, chat], actor="admin"
            )
            decide(db, item.entry, 1, "confirm", "admin")
            decide(db, item.entry, 2, "withdraw", "admin")
            expected[name] = item.entry
            db.commit()
        engine.dispose()
    roots = {str(src.storage): src.storage for src in inputs}
    for target in (tmp_path / "merged", tmp_path / "again"):
        result = rebuild_library(LibraryRebuild(sources=inputs), target)
        engine = create_engine(URL.create("sqlite", database=str(result.database)))
        with Session(engine) as db:
            sessions = set()
            for name, key in expected.items():
                history = versions(db, key)
                assert [v.decision for v in history] == ["pending", "confirmed", "withdrawn"]
                audio, chat = [resolve(db, ref) for ref in history[0].evidence]
                assert audio.local and chat.local and audio.local.session_id == chat.local.session_id
                assert audio.excerpt == chat.excerpt == name
                sessions.add(audio.local.session_id)
            assert len(sessions) == 2
        engine.dispose()
        inputs = [LibrarySource(database=result.database, storage=target, directory_maps=roots)]


def test_knowledge_from_two_snapshots_finds_pinned_revision_without_adopting_private_preferences(
    tmp_path: Path,
) -> None:
    from app.analysis.knowledge import Scope, Statement, create_entry, decide, scope_for, versions
    from app.analysis.knowledge_search import search
    from app.analysis.knowledge_sources import LocalSource, capture
    from app.analysis.source_history import append_revision
    from app.web.services.knowledge import resolve

    source = _source(tmp_path / "source", 6, "甲", session_id=17)
    backup_file = tmp_path / "earlier.db"
    engine = create_engine(URL.create("sqlite", database=str(source.database)))
    try:
        with Session(engine) as db:
            ref = capture(db, LocalSource(kind="audio", session_id=17, row_id=1))
            first = create_entry(
                db, Scope(kind="global", key="global"), Statement(topic="初始", body="甲"), [ref], actor="admin"
            )
            private = create_entry(
                db,
                scope_for(db, "user", None, "admin", initialize=True),
                Statement(topic="偏好", body="个人说明"),
                [],
                actor="admin",
            )
            db.commit()
        with closing(sqlite3.connect(source.database)) as db, closing(sqlite3.connect(backup_file)) as backup:
            db.backup(backup)
        with Session(engine) as db:
            transcript = db.get_one(Transcript, 1)
            transcript.final_text = "乙"
            append_revision(db, transcript, "manual", actor="admin")
            ref = capture(db, LocalSource(kind="audio", session_id=17, row_id=1))
            second = create_entry(
                db, Scope(kind="global", key="global"), Statement(topic="纠正", body="乙"), [ref], actor="admin"
            )
            db.commit()
    finally:
        engine.dispose()
    older = source.model_copy(update={"database": backup_file})
    result = rebuild_library(LibraryRebuild(sources=[older, source]), tmp_path / "merged")
    engine = create_engine(URL.create("sqlite", database=str(result.database)))
    try:
        with Session(engine) as db:
            old = resolve(db, versions(db, first.entry)[0].evidence[0])
            new = resolve(db, versions(db, second.entry)[0].evidence[0])
            assert old.excerpt == "甲" and new.excerpt == "乙"
            assert old.local and new.local and old.local.session_id != new.local.session_id
            assert capture(db, new.local).revision == ref.revision
            assert search(db, "admin", query="个人说明").total == 0
            assert len(versions(db, private.entry)) == 1
            with pytest.raises(KeyError):
                decide(db, private.entry, 1, "confirm", "admin")
    finally:
        engine.dispose()


def _assert_clips_origin(db: sqlite3.Connection, storage: Path) -> None:
    (row,) = db.execute("SELECT value FROM app_settings WHERE key GLOB ?", (LOCATION_PREFIX + "*",)).fetchall()
    layout = RecordingStorage.model_validate_json(row[0])
    assert layout.source_clips == str(storage / "clips")


def test_files_only_cli_preserves_archive_and_uses_manifest_timing(tmp_path: Path) -> None:
    storage = tmp_path / "original"
    directory = storage / "raw" / "session_7"
    directory.mkdir(parents=True)
    (directory / "part.ts").write_bytes(b"sample")
    (directory / "segments.csv").write_text("part.ts,0,3.5\n", encoding="utf-8")
    identity = {"session_id": 7, "received_at": "2026-01-01T00:00:00Z", "platform": "fixture", "source_id": "example"}
    event = {"occurred_at": "2026-01-01T00:00:00Z", "content": "fixture message"}
    archive = directory / "danmaku.jsonl"
    lines = [
        {**identity, "kind": "session"},
        {**identity, "kind": "normalized", "payload": event},
        {**identity, "kind": "session"},
        {**identity, "kind": "normalized", "payload": {**event, "content": "续写"}},
    ]
    archive.write_bytes(b"".join(json.dumps(line).encode() + b"\n" for line in lines))
    before = archive.read_bytes()
    result = CliRunner().invoke(app, ["storage-rebuild", "--files", str(storage), "--output", str(tmp_path / "new")])
    assert result.exit_code == 0, result.output
    with closing(sqlite3.connect(tmp_path / "new" / "blc.db")) as db:
        _assert_clips_origin(db, storage)
        assert db.execute("SELECT file_path,duration_s FROM raw_segments").fetchone() == (
            str(directory / "part.ts"),
            3.5,
        )
        assert db.execute("SELECT content FROM danmaku ORDER BY id").fetchall() == [("fixture message",), ("续写",)]
    assert archive.read_bytes() == before


@pytest.mark.parametrize(("field", "error"), [("storage_identity", "存储身份"), ("source_id", "场次或房间")])
def test_files_only_rejects_foreign_resumed_header(tmp_path: Path, field: str, error: str) -> None:
    folder = tmp_path / "original" / "raw" / "session_7"
    folder.mkdir(parents=True)
    header = dict(kind="session", session_id=7, received_at="2026-01-01T00:00:00Z", platform="fixture", source_id="123")
    lines = [header, {**header, field: "other"}]
    archive = folder / "danmaku.jsonl"
    original = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    archive.write_bytes(original)
    with pytest.raises(ValueError, match=error):
        rebuild_library(LibraryRebuild(sources=[LibrarySource(storage=tmp_path / "original")]), tmp_path / "new")
    assert archive.read_bytes() == original
    assert not (tmp_path / "new" / "blc.db").exists()


def test_rebuild_retains_original_evidence_identity_and_remaps_each_hotspot_segment(tmp_path: Path) -> None:
    sources = [_source(tmp_path / name, 6, name) for name in ("first", "second")]
    legacy_keys = []
    candidate_keys = []
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    for source in sources:
        engine = create_engine(URL.create("sqlite", database=str(source.database)))
        try:
            with Session(engine) as db:
                identity = session_maps(db, [1])[1]
                legacy_keys.append(identity.transcript(db.get(RawSegment, 1)).evidence_id)
                candidate = HighlightCandidate(
                    session_id=1, peak_ts=stamp, start_ts=stamp, end_ts=stamp, dedup_hash="original"
                )
                db.add(candidate)
                db.flush()
                candidate_keys.append(identity.candidate_key(candidate))
                db.add(AppSetting(key=f"{CLOCK_PREFIX}1", value=MessageClock(collected_at=stamp).model_dump_json()))
                db.add(RawSegment(id=2, session_id=1, seq=1, file_path="raw/session_1/missing.ts"))
                items = [{"id": f"observation:{seg_id}", "detail": {"segment_id": seg_id}} for seg_id in (1, 2, 99)]
                db.add(
                    HotspotEvent(
                        id=1,
                        session_id=1,
                        event_key="shared-key",
                        start_ts=stamp,
                        end_ts=stamp,
                        peak_ts=stamp,
                        evidence_json=json.dumps({"items": items}),
                    )
                )
                db.add(
                    AppSetting(
                        key="editorial_segment:2",
                        value=json.dumps({"schema_version": "segment-editorial-v1", "segment_id": 2, "windows": []}),
                    )
                )
                db.commit()
        finally:
            engine.dispose()
    result = rebuild_library(LibraryRebuild(sources=sources), tmp_path / "recovered")
    engine = create_engine(URL.create("sqlite", database=str(result.database)))
    try:
        with Session(engine) as db:
            media = session_maps(db, [1, 2])
            for sid, segment_id in ((1, 1), (2, 3)):
                assert media[sid].transcript(db.get(RawSegment, segment_id)).evidence_id == legacy_keys[sid - 1]
                assert media[sid].candidate_key(db.get(HighlightCandidate, sid)) == candidate_keys[sid - 1]
            assert legacy_keys[0] != legacy_keys[1]
            assert [clock.collected_at for clock in message_clocks(db, [1, 2]).values()] == [stamp, stamp]
            second_hotspot = db.get(HotspotEvent, 2)
            assert second_hotspot is not None
            items = json.loads(second_hotspot.evidence_json)["items"]
            assert [(e["id"], e["detail"]["segment_id"]) for e in items] == [
                ("observation:1", 3),
                ("observation:2", 4),
                ("observation:99", None),
            ]
            assert items[2]["detail"]["source_segment_id"] == 99
            assert json.loads(db.get(AppSetting, "editorial_segment:4").value)["segment_id"] == 4
    finally:
        engine.dispose()


def test_invalid_source_or_existing_destination_never_publishes_partial_database(tmp_path: Path) -> None:
    source = _source(tmp_path / "source", 6, "source")
    out = tmp_path / "new"
    with pytest.raises(ValueError, match="重复"):
        rebuild_library(LibraryRebuild(sources=[source, source]), out)
    assert source.database is not None
    with closing(sqlite3.connect(source.database)) as db, db:
        db.execute("UPDATE schema_meta SET schema_version=4")
    with pytest.raises(ValueError, match="Schema"):
        rebuild_library(LibraryRebuild(sources=[source]), out)
    assert not out.exists()
    out.mkdir()
    (out / "blc.db").write_bytes(b"original")
    with pytest.raises(FileExistsError):
        rebuild_library(LibraryRebuild(sources=[source]), out)
    assert (out / "blc.db").read_bytes() == b"original"


async def test_web_job_rebuilds_detached_import_through_settings(temp_db: None, tmp_path: Path) -> None:
    from app.web.routers.container import router
    from app.web.routers.jobs import router as jobs
    from app.web.services.background_jobs import web_job_manager

    storage = tmp_path / "library"
    directory = storage / "raw" / "imports" / ("a" * 32) / "segments"
    directory.mkdir(parents=True)
    media = directory / "part_000000.mkv"
    media.write_bytes(b"media")
    service = FastAPI()
    service.include_router(router, prefix="/api")
    service.include_router(jobs, prefix="/api")
    async with AsyncClient(transport=ASGITransport(app=service), base_url="http://test") as http:
        try:
            response = await http.post("/api/settings/storage-rebuild", json={"sources": [{"storage": str(storage)}]})
            assert response.status_code == 202
            job = response.json()["job"]
            async with asyncio.timeout(15):
                while job["status"] not in {"succeeded", "failed", "cancelled"}:
                    await asyncio.sleep(0.05)
                    job = (await http.get(f"/api/jobs/{job['id']}")).json()
            assert job["status"] == "succeeded", job.get("error")
            with closing(sqlite3.connect(job["result"]["database"])) as db:
                _assert_clips_origin(db, storage)
                assert db.execute("SELECT file_path FROM raw_segments").fetchone() == (str(media),)
        finally:
            await web_job_manager.stop()


def test_database_replays_only_uncommitted_journal_suffix(tmp_path: Path) -> None:
    source = _source(tmp_path / "original", 6, "history")
    assert source.database is not None
    journal = source.storage / "raw/session_1/danmaku-pending.jsonl"
    header = {"version": 1, "identity": "prior", "session_id": 1}
    event = {
        "kind": "message",
        "room_id": 1,
        "ts": "2026-01-01T00:00:00Z",
        "msg_type": "danmaku",
        "user": None,
        "content": "history",
        "value": 1,
    }
    prefix = b"".join(json.dumps(record).encode() + b"\n" for record in (header, event))
    journal.write_bytes(prefix + json.dumps({**event, "content": "remaining"}).encode() + b"\n")
    with closing(sqlite3.connect(source.database)) as db, db:
        db.execute(
            "INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)",
            ("session_danmaku_cursor:v1:1", json.dumps({"identity": "prior", "offset": len(prefix)})),
        )
    result = rebuild_library(LibraryRebuild(sources=[source]), tmp_path / "result")
    with closing(sqlite3.connect(result.database)) as db:
        assert db.execute("SELECT content FROM danmaku ORDER BY id").fetchall() == [("history",), ("remaining",)]


def test_previous_schema_recovers_local_import_using_original_metadata(tmp_path: Path) -> None:
    source = _source(tmp_path / "local", 5, "local")
    assert source.database is not None and source.original_storage is not None
    import_id = "b" * 32
    relative = Path("raw", "imports", import_id, "segments", "part.ts")
    original = source.storage / relative
    original.parent.mkdir(parents=True)
    (source.storage / "raw/session_1/part.ts").rename(original)
    with closing(sqlite3.connect(source.database)) as db, db:
        db.execute("UPDATE raw_segments SET file_path=?", (str(source.original_storage / relative),))
        db.execute(
            "INSERT INTO app_settings(key,value,updated_at) VALUES('local_source:1',?,CURRENT_TIMESTAMP)",
            (json.dumps({"version": 1, "import_id": import_id, "has_comments": True}),),
        )
    result = rebuild_library(LibraryRebuild(sources=[source]), tmp_path / "result")
    with closing(sqlite3.connect(result.database)) as db:
        layout = RecordingStorage.model_validate_json(
            db.execute("SELECT value FROM app_settings WHERE key=?", (f"{LOCATION_PREFIX}1",)).fetchone()[0]
        )
        assert layout.media_root(1, tmp_path) == original.parent
        assert db.execute("SELECT file_path FROM raw_segments").fetchone() == (str(original),)


def test_rebuilt_flat_raw_reference_is_limited_to_registered_file(tmp_path: Path) -> None:
    source = _source(tmp_path / "source", 6, "flat")
    assert source.database is not None
    media = source.storage / "raw/part.ts"
    (source.storage / "raw/session_1/part.ts").rename(media)
    with closing(sqlite3.connect(source.database)) as db, db:
        db.execute("UPDATE raw_segments SET file_path='raw/part.ts'")
    result = rebuild_library(LibraryRebuild(sources=[source]), tmp_path / "result")
    with closing(sqlite3.connect(result.database)) as db:
        assert db.execute(
            "SELECT key,value FROM app_settings WHERE key GLOB ?", (f"{LEGACY_FILE_PREFIX}*",)
        ).fetchall() == [(f"{LEGACY_FILE_PREFIX}1:1", str(media))]


@pytest.mark.parametrize("with_message", [False, True])
def test_files_with_observations_choose_one_message_source(tmp_path: Path, with_message: bool) -> None:
    storage = tmp_path / "original"
    folder = storage / "raw/session_7"
    folder.mkdir(parents=True)
    stamp = "2026-01-01T01:00:00Z"
    common = {"session_id": 7, "received_at": stamp, "platform": "fixture", "source_id": "room"}
    event = {**common, "kind": "normalized", "payload": {"occurred_at": stamp, "content": "same"}}
    archive = [{**common, "kind": "session"}, event, event]
    journal = [
        {"version": 1, "identity": "old-identity", "session_id": 7},
        {"kind": "observation", "evidence": {"status": "available"}},
    ]
    if with_message:
        journal.append(
            {
                "kind": "message",
                "room_id": 9,
                "ts": stamp,
                "msg_type": "danmaku",
                "user": None,
                "content": "journal",
                "value": 1,
            }
        )
    for name, records in (("danmaku.jsonl", archive), ("danmaku-pending.jsonl", journal)):
        (folder / name).write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records))
    result = rebuild_library(LibraryRebuild(sources=[LibrarySource(storage=storage)]), tmp_path / "result")
    with closing(sqlite3.connect(result.database)) as db:
        assert db.execute("SELECT content FROM danmaku ORDER BY id").fetchall() == (
            [("journal",)] if with_message else [("same",), ("same",)]
        )
        assert (
            json.loads(db.execute("SELECT value FROM app_settings WHERE key='session_danmaku:1'").fetchone()[0])[
                "status"
            ]
            == "available"
        )
        evidence = db.execute("SELECT value FROM app_settings WHERE key='library_rebuild:session:1'").fetchone()[0]
        assert json.loads(evidence)["message_source"] == ("journal" if with_message else "archive")


def test_renumbered_summaries_are_readable_without_resuming_work(
    tmp_path: Path, temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.model_outputs import ModelOutput, OutputIssue, read_outputs
    from app.analysis.segment_summary import SummaryStep, segment_summary_views
    from app.analysis.session_summary import session_timeline_summary_view
    from app.db import session

    sources = [_source(tmp_path / name, 6, name) for name in ("first", "second")]
    assert sources[1].database is not None
    output = ModelOutput(
        kind="segment-summary",
        target_id=1,
        operation_id="original",
        stage="segment_summary",
        number=2,
        status="needs_review",
        body="有一处待复核",
        issues=[OutputIssue(location=["summary"], reason="缺少原文依据")],
    )
    with closing(sqlite3.connect(sources[1].database)) as db, db:
        whole = {
            "version": 3,
            "session_id": 1,
            "analysis_basis": "full_session_asr",
            "transcript_signature": "a" * 64,
            "transcript_count": 1,
            "character_count": 6,
            "source": "llm",
            "summary": "saved whole",
            "generated_at": "2026-01-01T00:00:00Z",
            "coverage": {"mode": "degraded", "missing": [{"segment_id": 1}]},
            "summary_mode": "degraded",
        }
        step = SummaryStep(
            session_id=1,
            segment_id=1,
            signature="old",
            generation="g",
            operation_id="op",
            lease="old",
            status="ready",
            summary="saved segment",
        )
        db.executemany(
            "INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)",
            [
                ("session_timeline_summary:1", json.dumps(whole)),
                ("segment_summary_step:v1:1:1", step.model_dump_json()),
                (output.storage_key(1), output.model_dump_json()),
            ],
        )
    result = rebuild_library(LibraryRebuild(sources=sources), tmp_path / "result")
    engine = create_engine(URL.create("sqlite", database=result.database))
    session.install_database_telemetry(engine)
    try:
        monkeypatch.setattr(session, "engine", engine)
        with Session(engine) as db:
            summary = segment_summary_views(db, 2)[2]
            assert (summary["summary_status"], summary["context_summary"]) == ("archived", "saved segment")
            assert read_outputs(db, 1, "segment-summary", 1, 0, 20) == []
            assert read_outputs(db, 2, "segment-summary", 2, 0, 20) == [output.model_copy(update={"target_id": 2})]
        whole_view = session_timeline_summary_view(2, processing_state="completed", ended=True)
        assert whole_view["status"] == "archived" and whole_view["summary"] == "saved whole"
        assert whole_view["verification"]["status"] == "not_run"
        assert whole_view["coverage"]["missing"] == [{"segment_id": 2}]
        with closing(sqlite3.connect(result.database)) as db:
            assert db.execute(
                "SELECT count(*) FROM app_settings WHERE key GLOB 'segment_summary_queue:*' "
                "OR key GLOB 'session_timeline_summary_request:*'"
            ).fetchone() == (0,)
    finally:
        engine.dispose()
