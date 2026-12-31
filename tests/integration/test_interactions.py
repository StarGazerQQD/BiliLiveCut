from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter_ns

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import URL
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, create_engine, select

from app.analysis.history_search import search_archive
from app.analysis.interaction_graph import connected, suggest
from app.analysis.interaction_index import EventPage, copies, list_events, refresh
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


def test_imported_comments_keep_utc_media_offsets_on_refresh(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.interaction_index import active_records

    with get_session() as db:
        room = LiveRoom(platform="local", input_url="local:interaction")
        db.add(room)
        db.flush()
        assert room.id is not None
        room_id = room.id
    sid = _session(tmp_path, room_id, START, [])
    offset = START + timedelta(seconds=5.125)
    with get_session() as db:
        db.add(Danmaku(session_id=sid, room_id=room_id, ts=offset, content="导入评论"))
    for _ in range(2):
        assert refresh(sid).database_observations == 1
        with get_session() as db:
            (record,) = active_records(db, sid, "chat")
            assert record.event.media_offset_at == offset
            assert record.event.occurred is None and record.event.received is None


def _archive(sid: int) -> DanmakuArchive:
    return DanmakuArchive(
        sid, SourceRoom(platform="bilibili", source_id="123", canonical_url="https://live.bilibili.com/123")
    )


@pytest.mark.parametrize("new_first", [False, True])
@pytest.mark.parametrize("different_text", [False, True])
def test_restoring_overlapping_backups_preserves_transcript_withdrawal(
    temp_db: None, tmp_path: Path, new_first: bool, different_text: bool
) -> None:
    from app.analysis.interaction_index import active_records, lookup
    from app.analysis.source_history import REVISION_PREFIX, withdraw_transcript

    sid = _session(tmp_path, _room(), START, ["撤回前的原文。"], playable=True)
    refresh(sid)
    sources = []
    for index in range(2):
        with get_session() as db:
            if index == 0:
                eid = list_events(db, sid, "", "speech", 0, 10).items[0].record.event.id
            else:
                # 另一份备份在主播改名后才首次读取旧版转写，正文和原始身份一致。
                room = db.exec(select(LiveRoom)).one()
                room.uploader_name = "新显示名"
                db.add(room)
                for row in db.exec(select(AppSetting).where(AppSetting.key.startswith(REVISION_PREFIX))):
                    db.delete(row)
                db.flush()
                transcript = db.exec(select(Transcript)).one()
                if different_text:
                    transcript.final_text = "另一份旧库的内容。"
                withdraw_transcript(db, transcript)
                db.flush()
                assert not lookup(db, sid, eid).record.active
        backup = tmp_path / f"copy-{index}.db"
        with closing(sqlite3.connect(tmp_path / "test.db")) as source, closing(sqlite3.connect(backup)) as target:
            source.backup(target)
        sources.append(LibrarySource(database=backup, storage=tmp_path / "storage"))
    request = LibraryRebuild(sources=list(reversed(sources)) if new_first else sources)
    output = tmp_path / "recovered"
    calls = 0

    def interrupt() -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise InterruptedError("模拟离线恢复中断")

    with pytest.raises(InterruptedError):
        rebuild_library(request, output, check_cancelled=interrupt)
    assert not output.exists()
    result = rebuild_library(request, output)
    engine = create_engine(URL.create("sqlite", database=result.database))
    try:
        with Session(engine) as db:
            assert search_archive(db, "撤回前").total == int(different_text)
            archived = list(copies(db, eid))
            assert len(archived) == 2
            assert sum(hit.record.active for hit in archived) == int(different_text)
            for hit in archived:
                assert hit.record.event.text == "撤回前的原文。"
                assert bool(list(active_records(db, hit.session_id, "speech"))) == hit.record.active
                assert list_events(db, hit.session_id, "", "speech", 0, 10).total == int(hit.record.active)
    finally:
        engine.dispose()


def test_interaction_page_holds_one_read_snapshot_and_reuses_outer_transaction(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, ["原场次。"])
    refresh(sid)
    with get_session() as db:
        conn = db.connection()
        assert list_events(db, sid, "", "speech", 0, 10).total == 1
        assert conn.connection.driver_connection.in_transaction
        assert list_events(db, sid, "", "speech", 0, 10).total == 1
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        assert list_events(db, sid, "", "speech", 0, 10).total == 1


def test_session_lookup_rechecks_source_before_offering_media(temp_db: None, tmp_path: Path) -> None:
    from uuid import uuid4

    from app.analysis.interaction_index import active_records, lookup
    from app.db.library_identity import LIBRARY_ID_KEY

    sid = _session(tmp_path, _room(), START, ["原场次。"], playable=True)
    refresh(sid)
    with get_session() as db:
        hit = list_events(db, sid, "", "speech", 0, 10).items[0]
        library = db.get_one(AppSetting, LIBRARY_ID_KEY)
        library.value = uuid4().hex
        db.add(library)
        db.flush()
        page = list_events(db, sid, "", None, 0, 10)
        assert page.index is None and page.total == 0 and not list(active_records(db, sid))
        historic = lookup(db, sid, hit.record.event.id)
        assert not historic.record.active and detail(db, historic).selected.location is None
    refresh(sid)
    with get_session() as db:
        assert list_events(db, sid, "", "speech", 0, 10).total == 0
        with pytest.raises(KeyError):
            lookup(db, sid, hit.record.event.id)


def test_missing_semantic_assets_do_not_change_literal_search(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.history_search import search_archive
    from app.analysis.hybrid import SearchUnavailable

    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path / "absent"))
    sid = _session(tmp_path, _room(), START, ["第一次比赛。"], playable=True)
    refresh(sid)
    with get_session() as db:
        assert search_archive(db, "第一次", session_id=sid).total == 1
        with pytest.raises(SearchUnavailable):
            search_archive(db, "第一次", session_id=sid, hybrid=True)
        assert search_archive(db, "", session_id=sid, hybrid=True).total == 1


def test_non_ascii_literals_and_confirmed_aliases_match_both_indexes(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.knowledge import Statement, VocabularyTerm, create_entry, decide, scope_for

    sid = _session(tmp_path, _room(), START, ["ＢＧＭ好听。", "FFⅦ重制版。", "Ω神。", "Straße。"], playable=True)
    refresh(sid)
    with get_session() as db:
        owner = scope_for(db, "session", sid, "编辑")
        entry = create_entry(
            db,
            owner,
            Statement(topic="词典", body="别称", vocabulary=VocabularyTerm(term="ＢＧＭ", variant="Ω神")),
            [],
            actor="编辑",
        )
        decide(db, entry.entry, 1, "confirm", "编辑")
        db.flush()
        for phrase, expected in (
            ("ＢＧＭ", 2),
            ("Ω神", 2),
            ("FFⅦ", 1),
            ("Straße", 1),
            ("ｂｇｍ", 2),
            ("ω神", 2),
            ("ffⅶ", 1),
            ("ｇｍ", 1),
        ):
            assert list_events(db, sid, phrase, None, 0, 10).total == expected
            assert search_archive(db, phrase, session_id=sid).total == expected


def test_archive_fixed_queries_scope_withdrawal_and_reopening(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.knowledge import Statement, VocabularyTerm, create_entry, decide, scope_for
    from app.analysis.source_history import withdraw_transcript
    from app.db import session as database
    from app.db.schema import validate_schema

    room = _room()
    sid = _session(tmp_path, room, START, ["今夜は春。", "现场点歌。"], playable=True)
    other = _session(tmp_path, room, START + timedelta(days=1), ["春日限定。"], playable=True)
    _archive(sid).append([_sc(617, 81, "小春日和", second=1)], event_format="raw")
    for target in (sid, other):
        refresh(target)
    with get_session() as db:
        db.add(AppSetting(key=f"session_metadata:{sid}", value='{"uploader_id":"072"}'))
        db.add(AppSetting(key=f"session_metadata:{other}", value='{"uploader_id":"073"}'))
        db.flush()
        owner = scope_for(db, "creator", sid, "编辑")
        entry = create_entry(
            db,
            owner,
            Statement(topic="词典", body="别称", vocabulary=VocabularyTerm(term="春日", variant="はる")),
            [],
            actor="编辑",
        )
        decide(db, entry.entry, 1, "confirm", "编辑")
    suite = [
        ("今夜は", {"今夜は春。"}),
        ("春", {"今夜は春。", "小春日和", "春日限定。"}),
        ("はる", {"小春日和"}),
        ("小雨", {"小春日和"}),
        ("617", {"小春日和"}),
        ("81", {"小春日和"}),
        ("从未点过的歌", set()),
    ]
    with get_session() as db:
        conn = db.connection()
        pages = conn.exec_driver_sql("PRAGMA main.page_count").scalar_one()
        cold = perf_counter_ns()
        assert search_archive(db, suite[0][0]).total == 1
        elapsed_cold = perf_counter_ns() - cold
        warm = perf_counter_ns()
        for query, names in suite:
            found = search_archive(db, query)
            assert {h.hit.record.event.text for h in found.items} == names and found.total == len(names)
        elapsed_warm = perf_counter_ns() - warm
        temp_bytes = (
            conn.exec_driver_sql("PRAGMA temp.page_count").scalar_one()
            * conn.exec_driver_sql("PRAGMA temp.page_size").scalar_one()
        )
        assert conn.exec_driver_sql("PRAGMA main.page_count").scalar_one() == pages
        print(
            f"archive_sample cold_ms={elapsed_cold / 1e6:.3f} warm_mean_ms={elapsed_warm / len(suite) / 1e6:.3f} temp_database_bytes={temp_bytes}"
        )
        assert search_archive(db, "春", platform="bilibili", creator="073").total == 1
        assert search_archive(db, "春", kind="speech", since=START, until=START + timedelta(days=1)).total == 1
        past = search_archive(db, "春", offset=5)
        assert past.total == 3 and not past.items
        decide(db, entry.entry, 2, "withdraw", "编辑")
        assert search_archive(db, "はる").total == 0
        raw = db.exec(select(RawSegment).where(RawSegment.session_id == sid)).one()
        transcript = db.exec(select(Transcript).where(Transcript.segment_id == raw.id)).one()
        withdraw_transcript(db, transcript)
        db.flush()
        assert search_archive(db, "今夜は").total == 0
    database.engine.dispose()
    assert validate_schema()
    api = FastAPI()
    api.include_router(router)
    with TestClient(api) as client:
        original = tmp_path / "storage" / "raw" / f"session_{sid}" / "part.mp4"
        moved = original.with_suffix(".offline")
        original.rename(moved)
        found = client.get("/history/search", params={"q": "小春日和"}).json()
        assert found["total"] == 1 and found["items"][0]["location"]["status"] == "gap"
        moved.rename(original)
        found = client.get("/history/search", params={"q": "小春日和"}).json()
        assert found["items"][0]["location"]["spans"][0]["source_start_s"] == 1


def test_cross_batch_receipts_keep_clock_representation_and_kind() -> None:
    from datetime import timezone

    from app.analysis.interaction_evidence import Interaction, _merge_observations

    base = Interaction(id="", kind="sc", uid="1", text="甲", upstream="42", occurred=START, record=1)
    other = base.model_copy(update={"occurred": START.astimezone(timezone(timedelta(hours=8))), "record": 2})
    gift = base.model_copy(update={"kind": "gift", "record": 3})
    result = {}
    first = {}
    for batch in ([base], [other, gift], [base.model_copy(), base.model_copy()]):
        _merge_observations(batch, "origin", result, first)
    assert [(row.record, row.identity, row.receipts) for row in result.values()] == [
        (1, "conflict", 3),
        (2, "conflict", 1),
        (3, "platform", 1),
    ]


def test_padded_broadcast_stays_readable_between_two_real_messages(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.interaction_evidence import archive_events
    from app.sources.bilibili.danmaku import OP_MESSAGE, _decode_frame, encode_packet

    sid = _session(tmp_path, _room(), START, [])
    archive = _archive(sid)
    packets = [
        json.dumps(_sc(111, 71, "首条")).encode(),
        b'{"cmd":"ONLINE_RANK_COUNT","data":' + b" " * (4 * 1024 * 1024) + b"{}}",
        json.dumps(_sc(222, 72, "末条")).encode(),
    ]
    _decode_frame(b"".join(encode_packet(OP_MESSAGE, body) for body in packets), archive=archive)
    assert not archive.error
    events = archive_events(sid, "origin", ("bilibili", "123"))
    assert [(e.record, e.text) for e in events.values()] == [(1, "首条"), (3, "末条")]
    assert json.loads(archive_path(sid).read_bytes().splitlines()[2])["payload"] == json.loads(packets[1])


def test_archive_coalesces_retries_across_batches_without_losing_conflicts(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.interaction_evidence import archive_events
    from app.analysis.knowledge import stable_id

    sid = _session(tmp_path, _room(), START, [])
    writer = _archive(sid)
    first = _sc(101, 71, "甲")
    other = _sc(101, 71, "乙")
    writer.append([first] * 4096 + [other, first, other], event_format="raw")
    assert not writer.error
    events = archive_events(sid, "origin", ("bilibili", "123"))
    assert [(e.text, e.record, e.receipts, e.identity) for e in events.values()] == [
        ("甲", 1, 4097, "conflict"),
        ("乙", 4097, 2, "conflict"),
    ]
    for event in events.values():
        signature = stable_id("sc", "71", event.text, str(event.occurred))
        assert event.id == stable_id("origin", "sc", "101", signature)
    bad = dict(
        kind="raw",
        session_id=sid,
        platform="bilibili",
        source_id="456",
        received_at=START.isoformat(),
        payload={"cmd": "ONLINE_RANK_COUNT"},
    )
    with archive_path(sid).open("ab") as stream:
        stream.write(json.dumps(bad).encode() + b"\n")
    with pytest.raises(ValueError, match="场次或房间"):
        archive_events(sid, "origin", ("bilibili", "123"))


def test_invalid_danmaku_extra_preserves_text_and_next_event(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.interaction_evidence import archive_events

    sid = _session(tmp_path, _room(), START, [])
    extras = ["1" * 5000, "[" * 10000, '{"id_str":"valid"}']
    messages = [
        {"cmd": "DANMU_MSG", "info": [[0] * 15 + [{"extra": extra}], f"留言{i}", [73, "小雨"]]}
        for i, extra in enumerate(extras)
    ]
    _archive(sid).append(messages, event_format="raw")
    events = archive_events(sid, "origin", ("bilibili", "123"))
    assert [event.text for event in events.values()] == ["留言0", "留言1", "留言2"]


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
        rejected = client.get(base, params={"q": "ab\x00cd"})
        assert rejected.status_code == 422 and "空字符" in rejected.json()["detail"]
        assert client.get(later + "?q=%00").status_code == 422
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
        result = client.get("/history/search", params={"q": "点歌《春日》", "relation": changed["relation"]})
        assert result.status_code == 200
        assert [x["hit"]["record"]["event"]["id"] for x in result.json()["items"]] == [a]
        assert (
            client.get("/history/search", params={"q": "点歌《夏夜》", "relation": changed["relation"]}).json()["total"]
            == 0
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
            for phrase, eid, expected_start in (
                ("点歌《春日》", a, 1.0),
                ("明天会唱", midpoint, 2.75),
                ("现在来唱", third, 1.25),
            ):
                result = search_archive(db, phrase)
                assert result.total == 1 and result.items[0].hit.record.event.id == eid
                assert len(result.items[0].sessions) == 2
                located = detail(db, result.items[0].hit).selected.location
                assert located and located.spans[0].source_start_s == expected_start and located.spans[0].media_url
            assert search_archive(db, "并未出现的歌名").total == 0
    finally:
        engine.dispose()


def test_long_session_chapters_round_trip_through_edit_and_stored_edition() -> None:
    from app.analysis.chapter_contracts import Chapter, ChapterEdition
    from app.web.services.session_chapters import ChapterEdit

    chapters = [
        Chapter(title=str(i), start=START + timedelta(seconds=i), end=START + timedelta(seconds=i + 1))
        for i in range(3001)
    ]
    generated = ChapterEdition(revision=0, chapters=chapters)
    edit = ChapterEdit.model_validate({"expected": "original", "chapters": generated.chapters})
    edit.chapters[-1].title = "结束"
    saved = ChapterEdition.model_validate_json(ChapterEdition(revision=1, chapters=edit.chapters).model_dump_json())
    assert len(saved.chapters) == 3001 and saved.chapters[-1].title == "结束"


def test_chapters_edit_conflict_reconnect_and_duplicate_libraries(temp_db: None, tmp_path: Path) -> None:
    from app.web.routers.editorial import router as editorial
    from app.web.services.session_chapters import read_chapters

    sid = _session(tmp_path, _room(), START, [], playable=True)
    with get_session() as db:
        db.add(
            RawSegment(
                session_id=sid,
                seq=2,
                file_path=f"raw/session_{sid}/later.mp4",
                start_ts=START + timedelta(seconds=9),
                end_ts=START + timedelta(seconds=12),
                duration_s=3,
            )
        )
    api = FastAPI()
    api.include_router(editorial)
    path = f"/sessions/{sid}/chapters"
    with TestClient(api) as client:
        initial = client.get(path).json()
        parts = initial["edition"]["chapters"]
        assert len(parts) == 2 and initial["edition"]["revision"] == 0
        assert initial["locations"][0]["status"] == "located" and initial["locations"][1]["status"] == "gap"
        for invalid in (
            [dict(parts[0], end=parts[1]["end"])],
            [parts[1], parts[0]],
            [dict(parts[0], evidence="另一场的证据")],
        ):
            assert client.put(path, json={"expected": initial["basis"], "chapters": invalid}).status_code == 422
        changed = [
            dict(parts[0], title="第一首歌", end=(START + timedelta(seconds=2, microseconds=123)).isoformat()),
            dict(parts[0], title="第二首歌", start=(START + timedelta(seconds=2, microseconds=123)).isoformat()),
        ]
        body = {"expected": initial["basis"], "chapters": changed}
        saved = client.put(path, json=body)
        assert saved.status_code == 200 and saved.json()["edition"]["revision"] == 1
        assert client.put(path, json=body).status_code == 409
        assert [c["title"] for c in client.get(path).json()["edition"]["chapters"]] == ["第一首歌", "第二首歌"]
    sources = []
    with closing(sqlite3.connect(tmp_path / "test.db")) as src:
        for name in ("first.db", "second.db"):
            with closing(sqlite3.connect(tmp_path / name)) as dst:
                src.backup(dst)
            sources.append(LibrarySource(database=tmp_path / name, storage=tmp_path / "storage"))
    rebuilt = rebuild_library(LibraryRebuild(sources=sources), tmp_path / "rebuild")
    engine = create_engine(URL.create("sqlite", database=str(rebuilt.database)))
    try:
        with Session(engine) as db:
            for local in db.exec(select(RecordingSession.id)):
                view = read_chapters(db, local)
                assert view.edition.revision == 1 and view.edition.chapters[1].start.microsecond == 123
                assert view.locations[0].session_id == local and view.locations[0].status == "located"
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
            f"CREATE TRIGGER stop_publication BEFORE UPDATE ON interaction_index_states WHEN new.session_id={sid} "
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


def test_suggest_preserves_rules_around_similarity_matches(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, ["明天一起看星空吗。", "SC#44明天一起看星空吧。", "SC#12好的。"])
    _archive(sid).append([_sc(12, 71, "明天一起看星空吧")], event_format="raw")
    refresh(sid)
    with get_session() as db:
        source = list_events(db, sid, "", "sc", 0, 10).items[0].record.event
        phrases = {i.record.event.text: i.record.event.id for i in list_events(db, sid, "", "speech", 0, 10).items}
    edges = suggest(sid, source.id, sid)
    assert [edge.target for edge in edges] == [phrases["明天一起看星空吗。"], phrases["SC#12好的。"]]
    assert edges[0].strength == "topic"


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


def test_terminal_punctuation_keeps_word_precision_in_speech_archive(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, [])
    with get_session() as db:
        transcript = db.exec(select(Transcript)).one()
        transcript.final_text = "谢谢。"
        transcript.words_json = json.dumps(
            [{"w": "谢谢", "start": 115, "end": 119}, {"w": "。", "start": 120, "end": 120}]
        )
        db.add(transcript)
    refresh(sid)
    with get_session() as db:
        event = list_events(db, sid, "谢谢", "speech", 0, 10).items[0].record.event
        assert (event.precision, event.start, event.end) == ("word", 115, 120)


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
