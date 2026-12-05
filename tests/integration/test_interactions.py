from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import URL
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, create_engine, select

from app.analysis.interaction_graph import connected, suggest
from app.analysis.interaction_index import MEMBERS, EventPage, copies, list_events, refresh
from app.db.entities import AppSetting, Danmaku, LiveRoom, RawSegment, RecordingSession, Transcript
from app.db.session import get_session
from app.plugins.live_source import SourceRoom
from app.recording.danmaku_archive import DanmakuArchive, archive_path
from app.recording.library_rebuild import LibraryRebuild, LibrarySource, rebuild_library
from app.web.routers.interactions import router
from app.web.routers.segments import router as segments_router
from app.web.services.interactions import detail

START = datetime(2026, 1, 1, tzinfo=UTC)


def _session(root: Path, room: int, started: datetime, sentences: list[str], *, playable: bool = False) -> int:
    duration = 4 if playable else 120
    start, stride, width = (1.25, 0.5, 0.25) if playable else (10, 9, 4)
    with get_session() as db:
        session = RecordingSession(room_id=room, started_at=started, ended_at=started + timedelta(seconds=duration))
        db.add(session)
        db.flush()
        assert session.id
        sid = session.id
        folder = root / "storage" / "raw" / f"session_{sid}"
        folder.mkdir(parents=True)
        fixture = Path(__file__).resolve().parents[2] / "frontend" / "e2e" / "source-location.mp4"
        (folder / "part.mp4").write_bytes(fixture.read_bytes() if playable else b"fixture media for source routing")
        raw = RawSegment(
            session_id=sid,
            seq=1,
            file_path=f"raw/session_{sid}/part.mp4",
            duration_s=duration,
            start_ts=started,
            end_ts=started + timedelta(seconds=duration),
        )
        db.add(raw)
        db.flush()
        timing = dict(
            scope="full_segment",
            coordinate="source_segment_seconds",
            sentences=[
                dict(text=t, start=start + i * stride, end=start + i * stride + width) for i, t in enumerate(sentences)
            ],
        )
        db.add(
            Transcript(
                segment_id=raw.id, final_text="".join(sentences), auxiliary_json=json.dumps({"asr_timing": timing})
            )
        )
    return sid


def _sc(number: int, uid: int, text: str, *, second: int = 5) -> dict[str, object]:
    return {
        "cmd": "SUPER_CHAT_MESSAGE",
        "data": {
            "id": number,
            "uid": uid,
            "user_info": {"uname": "小雨"},
            "price": 30,
            "message": text,
            "start_time": int(START.timestamp()) + second,
        },
    }


def _room() -> int:
    with get_session() as db:
        room = LiveRoom(input_url="https://live.bilibili.com/123", room_id=123)
        db.add(room)
        db.flush()
        assert room.id
        return room.id


def _archive(sid: int) -> DanmakuArchive:
    return DanmakuArchive(
        sid, SourceRoom(platform="bilibili", source_id="123", canonical_url="https://live.bilibili.com/123")
    )


def test_unfiltered_archive_preserves_distinct_payments_and_unknown_identity(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, [])
    writer = _archive(sid)
    a = _sc(101, 71, "想听《春日》")
    gift = {
        "cmd": "SEND_GIFT",
        "data": {"uid": 71, "uname": "小雨", "giftId": 2, "giftName": "花", "num": 1, "tid": "gift-8"},
    }
    guard = {
        "cmd": "GUARD_BUY",
        "data": {"uid": 72, "username": "小雨", "guard_level": 3, "num": 1, "gift_name": "舰长"},
    }
    info: list[object] = [[0] * 15 + [{"extra": json.dumps({"id_str": "message-39"})}], "普通留言", [73, "小雨"]]
    ordinary = {"cmd": "DANMU_MSG", "info": info}
    writer.append(
        [
            a,
            a,
            _sc(102, 71, "想听《春日》"),
            _sc(103, 72, "想听《春日》"),
            gift,
            gift,
            guard,
            guard,
            ordinary,
            ordinary,
        ],
        event_format="raw",
    )
    assert not writer.error
    state = refresh(sid)
    assert (state.observations, state.events) == (10, 7)
    with get_session() as db:
        first = list_events(db, sid, "", "sc", 0, 20)
        assert len(first.items) == 3
        assert sorted(i.record.event.receipts for i in first.items) == [1, 1, 2]
        assert {i.record.event.uid for i in first.items} == {"71", "72"}
        assert list_events(db, sid, "", "guard", 0, 20).total == 2
        assert list_events(db, sid, "", "chat", 0, 20).items[0].record.event.receipts == 2
        assert list_events(db, sid, "", "gift", 0, 20).items[0].record.event.receipts == 2
    with archive_path(sid).open("ab") as stream:
        stream.write(b'{"kind":"raw"')
    assert refresh(sid).events == 7
    with archive_path(sid).open("ab") as stream:
        stream.write(b"}\n")
    with pytest.raises(ValueError):
        refresh(sid)
    with get_session() as db:
        assert list_events(db, sid, "", "sc", 0, 20).items == first.items


def test_request_response_later_performance_and_shared_thanks_survive_rebuild(temp_db: None, tmp_path: Path) -> None:
    room = _room()
    sid = _session(
        tmp_path, room, START, ["谢谢大家。", "谢谢小雨！", "谢谢SC#101。", "明天会唱《春日》。"], playable=True
    )
    other = _session(tmp_path, room, START + timedelta(days=1), ["现在来唱《春日》。", "说到《春日》。"], playable=True)
    item = _sc(101, 71, "点歌《春日》", second=1)
    writer = _archive(sid)
    writer.append(
        [item, _sc(102, 71, "点歌《夏夜》", second=1), _sc(103, 72, "点歌《秋风》", second=1)], event_format="raw"
    )
    api = FastAPI()
    api.include_router(router)
    api.include_router(segments_router, prefix="/api")
    with TestClient(api) as client:
        base = f"/sessions/{sid}/interactions"
        later = f"/sessions/{other}/interactions"
        assert client.post(base + "/refresh").status_code == 200
        assert client.post(later + "/refresh").json()["archive"] == "missing"
        payments = EventPage.model_validate(client.get(base, params={"kind": "sc"}).json()).items
        nodes = {p.record.event.upstream: p.record.event.id for p in payments}
        a, b = nodes["101"], nodes["102"]
        for p in payments:
            assert client.post(f"{base}/{p.record.event.id}/suggest", params={"target_session": sid}).status_code == 200
        details = client.get(f"{base}/{a}").json()
        edges = {c["target"]["hit"]["record"]["event"]["text"]: c for c in details["links"]}
        group = edges["谢谢大家。"]["target"]["hit"]["record"]["event"]["id"]
        assert len(client.get(f"{base}/{group}").json()["links"]) == 3
        assert edges["谢谢小雨！"]["edge"]["strength"] == "possible"
        assert edges["谢谢SC#101。"]["edge"]["strength"] == "explicit"
        promise = edges["明天会唱《春日》。"]
        midpoint = promise["edge"]["target"]
        assert promise["source"]["location"]["spans"][0]["source_start_s"] == 1
        assert promise["target"]["location"]["spans"][0]["source_start_s"] == 2.75
        edges_ab = client.post(f"{base}/{midpoint}/suggest", params={"target_session": other}).json()
        fulfill = next(e for e in edges_ab if e["relation"] == "fulfillment")
        assert fulfill["state"] == "pending"
        assert any(e["strength"] == "topic" for e in edges_ab)
        third = fulfill["target"]
        dest = client.get(f"{later}/{third}").json()["selected"]["location"]
        assert dest["session_id"] == other and dest["spans"][0]["source_start_s"] == 1.25
        for location in (promise["source"]["location"], promise["target"]["location"], dest):
            video = client.get(location["spans"][0]["media_url"], headers={"Range": "bytes=0-11"})
            assert video.status_code == 206 and video.content[4:8] == b"ftyp"
        wrong = next(c["edge"] for c in client.get(f"{base}/{b}").json()["links"] if c["edge"]["target"] == group)
        decision = {"state": "rejected", "expected": 1, "reason": "无法由笼统致谢确定哪一笔"}
        path = "/interaction-links/" + wrong["id"]
        assert client.patch(path, json=decision).json()["version"] == 2
        assert client.patch(path, json=decision).status_code == 409
        assert client.post(base + "/refresh").status_code == 200
        assert (
            next(
                e
                for e in client.post(f"{base}/{b}/suggest", params={"target_session": sid}).json()
                if e["id"] == wrong["id"]
            )["state"]
            == "rejected"
        )
        assert [v["state"] for v in client.get(path + "/history").json()] == ["pending", "rejected"]
        selected = {"target_session": other, "target": third, "relation": "reply", "reason": "初次人工选择"}
        manual = client.post(f"{base}/{a}/links", json=selected).json()
        correction = {**selected, "relation": "fulfillment", "reason": "核对另一场原片后更正", "expected": 1}
        changed = client.post(f"{base}/{a}/links/{manual['id']}/correct", json=correction).json()
        assert changed["id"] != manual["id"] and changed["strength"] == "manual"
        history = client.get(f"/interaction-links/{manual['id']}/history").json()
        assert [r["state"] for r in history] == ["pending", "withdrawn"]
        assert (
            client.patch(
                f"/interaction-links/{changed['id']}",
                json={"state": "confirmed", "reason": "已核对原片", "expected": 1},
            ).json()["state"]
            == "confirmed"
        )
    snapshot = tmp_path / "offline.db"
    with closing(sqlite3.connect(tmp_path / "test.db")) as source, closing(sqlite3.connect(snapshot)) as backup:
        source.backup(backup)
    original = LibrarySource(database=snapshot, storage=tmp_path / "storage")
    first = rebuild_library(LibraryRebuild(sources=[original]), tmp_path / "first")
    second = rebuild_library(
        LibraryRebuild(
            sources=[
                original,
                LibrarySource(
                    database=first.database,
                    storage=tmp_path / "first",
                    directory_maps={str(original.storage): original.storage},
                ),
            ]
        ),
        tmp_path / "second",
    )
    engine = create_engine(URL.create("sqlite", database=str(second.database)))
    try:
        with Session(engine) as db:
            assert {e.id: e.state for e in connected(db, b)}[wrong["id"]] == "rejected"
            views = [detail(db, hit) for hit in copies(db, third)]
            assert len(views) == 2
            assert all(v.selected.location and v.selected.location.spans[0].media_url for v in views)
            assert len({v.selected.location.session_id for v in views if v.selected.location}) == 2
    finally:
        engine.dispose()


def test_foreign_archive_hidden_stage_and_offline_history(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, [])
    writer = _archive(sid)
    writer.append([_sc(1, 9, "第一笔")], event_format="raw")
    initial = refresh(sid)
    path = archive_path(sid)
    original = path.read_bytes()
    path.unlink()
    assert refresh(sid).observations == 1
    with get_session() as db:
        assert list_events(db, sid, "第一笔", "sc", 0, 10).total == 1
    path.write_bytes(original.replace(b'"source_id": "123"', b'"source_id": "456"'))
    with pytest.raises(ValueError, match="直播间"):
        refresh(sid)
    path.write_bytes(original)
    first_line = json.loads(original.splitlines()[0])
    with path.open("ab") as stream:
        stream.write((json.dumps({**first_line, "storage_identity": "another-owner"}) + "\n").encode())
    with pytest.raises(ValueError, match="存储身份"):
        refresh(sid)
    path.write_bytes(original)
    writer.append([_sc(i, i, "后续互动") for i in range(2, 145)], event_format="raw")
    with get_session() as db:
        db.connection().exec_driver_sql(
            f"CREATE TRIGGER stop_publication BEFORE UPDATE ON app_settings WHEN new.key='{MEMBERS}{sid}' "
            "BEGIN SELECT RAISE(ABORT,'storage unavailable'); END"
        )
    with pytest.raises(IntegrityError, match="storage unavailable"):
        refresh(sid)
    with get_session() as db:
        assert list_events(db, sid, "", None, 0, 10).total == initial.events
        db.connection().exec_driver_sql("DROP TRIGGER stop_publication")
    assert refresh(sid).observations == 144


def test_missing_archive_uses_database_records_until_original_returns(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, [])
    with get_session() as db:
        db.add(Danmaku(session_id=sid, room_id=123, ts=START, content="采样留言", user="小雨"))
    state = refresh(sid)
    assert (state.archive, state.observations, state.database_observations) == ("missing", 0, 1)
    with get_session() as db:
        saved = list_events(db, sid, "采样留言", "chat", 0, 10).items[0]
        assert saved.record.event.source == "database"
        assert saved.record.event.uid is None
    _archive(sid).append([_sc(11, 9, "一条原档")], event_format="raw")
    assert refresh(sid).database_observations == 0
    with get_session() as db:
        assert list_events(db, sid, "采样留言", None, 0, 10).total == 0
        assert not next(copies(db, saved.record.event.id)).record.active


def test_sentence_boundaries_namespaces_and_unanswered_chat(temp_db: None, tmp_path: Path) -> None:
    sid = _session(
        tmp_path, _room(), START, ["谢谢大家。SC#12谢谢。", "没有开始演唱《春日》。", "谢谢小雨送来的所有礼物。"]
    )
    writer = _archive(sid)
    gift = {
        "cmd": "SEND_GIFT",
        "data": {
            "uid": 71,
            "uname": "同好",
            "giftId": 2,
            "giftName": "花",
            "num": 1,
            "tid": "12",
            "timestamp": int(START.timestamp()) + 5,
        },
    }
    dm = {
        "cmd": "DANMU_MSG",
        "info": [[0, 0, 0, 0, int(START.timestamp() * 1000) + 6000], "几点收播呢？", [31, "访客"]],
    }
    writer.append([_sc(12, 71, "点歌《春日》"), gift, dm], event_format="raw")
    refresh(sid)
    with get_session() as db:
        payment = list_events(db, sid, "", "sc", 0, 10).items[0].record.event
        gift_item = list_events(db, sid, "", "gift", 0, 10).items[0].record.event
        ordinary = list_events(db, sid, "", "chat", 0, 10).items[0].record.event
        phrases = {i.record.event.text: i.record.event for i in list_events(db, sid, "", "speech", 0, 20).items}
    assert gift_item.occurred == START + timedelta(seconds=5)
    assert ordinary.occurred == START + timedelta(seconds=6)
    assert phrases["谢谢大家。"].precision == phrases["SC#12谢谢。"].precision == "segment"
    assert phrases["没有开始演唱《春日》。"].precision == "sentence"
    assert not suggest(sid, ordinary.id, sid)
    assert phrases["SC#12谢谢。"].id not in {e.target for e in suggest(sid, gift_item.id, sid)}
    edges = suggest(sid, payment.id, sid)
    assert next(e for e in edges if e.target == phrases["SC#12谢谢。"].id).strength == "possible"
    assert all(e.relation != "fulfillment" for e in edges)


def test_same_numeric_creator_and_room_are_separate_and_words_locate_late_thanks(temp_db: None, tmp_path: Path) -> None:
    room = _room()
    first = _session(tmp_path, room, START, [])
    later = _session(tmp_path, room, START + timedelta(days=1), ["现在来唱《春日》。"])
    text = "前文" * 700 + "。"
    words = [
        {"w": text, "start": 0, "end": 60},
        {"w": "谢谢", "start": 100, "end": 101},
        {"w": "大家。", "start": 101, "end": 103},
    ]
    with get_session() as db:
        t = db.exec(
            select(Transcript)
            .join(RawSegment, Transcript.segment_id == RawSegment.id)
            .where(RawSegment.session_id == first)
        ).one()
        t.final_text = text + "谢谢大家。"
        t.words_json = json.dumps(words)
        db.add(t)
        db.add(AppSetting(key=f"session_metadata:{first}", value=json.dumps({"uploader_id": "123"})))
    _archive(first).append([_sc(7, 7, "点歌《春日》")], event_format="raw")
    assert refresh(first).community != refresh(later).community
    with get_session() as db:
        thanks = list_events(db, first, "谢谢", "speech", 0, 10).items[0].record.event
        payment = list_events(db, first, "", "sc", 0, 10).items[0].record.event
    assert (thanks.precision, thanks.start, thanks.end) == ("word", 100, 103)
    assert suggest(first, payment.id, later) == []
