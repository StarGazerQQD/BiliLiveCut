from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import URL
from sqlmodel import Session, create_engine, select

from app.clipping.narrative import NarrativeView, compile_timeline, read_draft
from app.db.candidate_origin import is_chronicle_candidate
from app.db.entities import (
    HighlightCandidate,
    HighlightEvent,
    InteractionIndexStateRow,
    RawSegment,
    SubtitleTemplate,
    Transcript,
)
from app.db.session import get_session
from app.recording.library_rebuild import LibraryRebuild, LibrarySource, rebuild_library
from app.web.routers.interactions import router as interactions
from app.web.routers.narrative import router
from tests.integration.test_interactions import START, _archive, _room, _sc, _session

if TYPE_CHECKING:
    from pytest import MonkeyPatch


def _range(sid: int, start: float, end: float, label: str) -> dict[str, object]:
    return {"session_id": sid, "start_us": round(start * 1e6), "end_us": round(end * 1e6), "label": label}


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.include_router(interactions)
    return TestClient(app)


def test_shotcut_marker_batches_preserve_xml_and_raw_tracks(tmp_path: Path) -> None:
    from app.clipping.narrative import NarrativeDraft, TimelineCue, TimelinePiece
    from app.clipping.narrative_project import _subtitles, export_project

    label = "中文 & <标记> <?blc-markers?> {index} 𠮷"
    cues = [
        TimelineCue(kind="cut", start=0, end=0, text="\x00"),
        TimelineCue(kind="subtitle", start=1, end=5, text=" 开头\r\n\u2028 后\x1c文\x85🌙\x01 "),
        *[TimelineCue(kind="interaction", start=i, end=i, text=label + str(i)) for i in range(1100)],
        TimelineCue(kind="interaction", start=1100, end=1100, text="结尾\uffff"),
    ]
    view = NarrativeView(
        draft=NarrativeDraft(revision=1, ranges=[]),
        frames=1101,
        pieces=[
            TimelinePiece(
                item=0,
                session_id=1,
                segment_id=1,
                source_in=0,
                sequence_in=0,
                sequence_out=1101,
                media_url=None,
                status="located",
            )
        ],
        cues=cues,
    )
    with ZipFile(io.BytesIO(export_project(view, {1: tmp_path / "source & raw.mp4"}))) as archive:
        tree = ET.fromstring(archive.read("timeline.mlt"))
        markers = tree.findall("./tractor/properties/properties")
        assert len(markers) == 1102
        assert [m.get("name") for m in markers] == [str(i) for i in range(len(markers))]
        assert markers[0].findtext("property[@name='text']") == ""
        assert markers[-2].findtext("property[@name='text']") == label + "1099"
        assert markers[-1].findtext("property[@name='text']") == "结尾"
        assert markers[-1].findtext("property[@name='start']") == "00:00:36.667"
        assert archive.read("subtitles.srt").decode() == _subtitles(cues, view.frames, interaction=False)
        assert archive.read("danmaku.srt").decode() == _subtitles(cues, view.frames, interaction=True)
        assert json.loads(archive.read("timeline.json")) == view.model_dump(mode="json")
    from app.clipping.narrative_project import _assets

    future = TimelineCue.model_construct(kind="chapter", start=0, end=1, text="章节")
    assert _assets(view.model_copy(update={"cues": [future]}))[2] == [("章节", "00:00:00.000", False)]
    view.cues = [TimelineCue.model_construct(kind="subtitle", start=0, end=1, text="甲\ud800乙")]
    with ZipFile(io.BytesIO(export_project(view, {1: tmp_path / "source.mp4"}))) as archive:
        ET.fromstring(archive.read("timeline.mlt"))
        assert "甲�乙" in archive.read("subtitles.srt").decode()
        assert json.loads(archive.read("timeline.json"))["cues"][0]["text"] == "甲\ud800乙"


def test_streaming_markers_reserve_zip64_only_for_large_members(monkeypatch: MonkeyPatch) -> None:
    from app.clipping.narrative_project import _write_project

    # 在标准库边界降低容量阈值，真实写入并解压两种 ZIP 成员。
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 4096)
    for count in (1, 50):
        buf = io.BytesIO()
        root = ET.Element("mlt")
        marks = ET.SubElement(root, "properties")
        markers = [("&测试" * 8, "00:00:00.000", True)] * count
        with ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            _write_project(archive, root, marks, markers)
        with ZipFile(buf) as archive:
            assert (archive.getinfo("timeline.mlt").extract_version >= 45) == (count == 50)
            assert len(ET.fromstring(archive.read("timeline.mlt")).findall("./properties/properties")) == count


def test_marker_projection_applies_delay_only_to_received_time(temp_db: None, tmp_path: Path) -> None:
    from app.analysis.interaction_index import refresh, timeline_markers
    from app.db.entities import Danmaku

    room = _room()
    sid = _session(tmp_path, room, START, ["一段语音"])
    with get_session() as db:
        db.add(Danmaku(session_id=sid, room_id=room, ts=START + timedelta(seconds=3), content="接收"))
    refresh(sid)
    with get_session() as db:
        assert list(timeline_markers(db, sid, 0.75) or []) == [(START.timestamp() + 2.25, "接收")]
    _archive(sid).append([_sc(21, 1, "发生", second=2)], event_format="raw")
    refresh(sid)
    with get_session() as db:
        assert list(timeline_markers(db, sid, 0.75) or []) == [(START.timestamp() + 2, "发生")]


def test_word_captions_group_within_each_cut_and_round_trip_to_shotcut(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, [], playable=True)
    with get_session() as db:
        t = db.exec(select(Transcript)).one()
        t.final_text = "甲乙丙丁戊己"
        t.words_json = json.dumps(
            [
                {"w": word, "start": i / 10, "end": (i + 1) / 10}
                for word, i in zip(t.final_text, [10, 11, 15, 16, 17, 18], strict=True)
            ]
        )
        db.add(t)
        db.add(SubtitleTemplate(name="test", is_default=True, max_chars_per_line=3, line_gap_ms=200))
    path = f"/sessions/{sid}/narrative"
    edit = {"revision": 0, "ranges": [_range(sid, 1, 2, "第一段"), _range(sid, 1, 1.2, "重放")]}
    with _client() as client:
        preview = NarrativeView.model_validate(client.post(path + "/preview", json=edit).json())
        assert [(c.text, c.start, c.end) for c in preview.cues if c.kind == "subtitle"] == [
            ("甲乙", 0, 15),
            ("丙丁戊", 15, 24),
            ("己", 24, 30),
            ("甲乙", 30, 36),
        ]
        saved = NarrativeView.model_validate(client.put(path, json=edit).json())
        assert preview.cues == saved.cues == NarrativeView.model_validate(client.get(path).json()).cues
        with ZipFile(io.BytesIO(client.get(path + "/project?revision=1").content)) as z:
            assert json.loads(z.read("timeline.json")) == saved.model_dump(mode="json")
            subtitles = z.read("subtitles.srt").decode()
            assert "00:00:00,500 --> 00:00:00,800\n丙丁戊" in subtitles
            assert "00:00:01,000 --> 00:00:01,200\n甲乙" in subtitles
            tree = ET.fromstring(z.read("timeline.mlt"))
            assert subtitles in [n.text for n in tree.findall("./tractor/filter/property[@name='text']")]


def test_three_ordered_cuts_share_media_subtitle_and_marker_frames(temp_db: None, tmp_path: Path) -> None:
    room = _room()
    first = _session(tmp_path, room, START, ["谢谢大家。", "谢谢小雨。", "谢谢点歌。", "明天会唱春日。"], playable=True)
    second = _session(tmp_path, room, START + timedelta(days=1), ["现在来唱春日。"], playable=True)
    _archive(first).append([_sc(101, 71, "点歌《春日》", second=1)], event_format="raw")
    path = f"/sessions/{first}/narrative"
    ranges = [
        _range(first, 1, 1.5, "点歌"),
        _range(first, 2.75, 3.25, "回应"),
        _range(second, 1.25, 1.75, "演唱 & <返场>"),
    ]
    with _client() as client:
        for sid in (first, second):
            assert client.post(f"/sessions/{sid}/interactions/refresh").status_code == 200
        assert client.get(path).json()["draft"] == {"revision": 0, "ranges": []}
        edit = {"revision": 0, "ranges": ranges}
        preview = NarrativeView.model_validate(client.post(path + "/preview", json=edit).json())
        assert [p.source_in for p in preview.pieces] == [30, 83, 38]
        response = client.put(path, json=edit)
        assert response.status_code == 200, response.text
        saved = NarrativeView.model_validate(response.json())
        assert saved.pieces == preview.pieces and saved.cues == preview.cues and saved.frames == 45
        assert [(p.session_id, p.sequence_in, p.sequence_out) for p in saved.pieces] == [
            (first, 0, 15),
            (first, 15, 30),
            (second, 30, 45),
        ]
        assert [(c.text, c.start) for c in saved.cues if c.kind == "interaction"] == [("点歌《春日》", 0)]
        assert [(c.text, c.start) for c in saved.cues if c.kind == "subtitle"] == [
            ("谢谢大家。", 8),
            ("明天会唱春日。", 15),
            ("现在来唱春日。", 30),
        ]
        assert client.put(path, json=edit).status_code == 409
        assert client.get(path + "/project?revision=0").status_code == 409
        from app.web.main import app

        remote = client.get(path + "/project?revision=1&desktop=true")
        with ZipFile(io.BytesIO(remote.content)) as archive:
            project = ET.fromstring(archive.read("timeline.mlt"))
            links = [n.text for n in project.findall("./chain/property[@name='resource']")]
            assert set(links) == {f"media/{piece.segment_id}.mp4" for piece in saved.pieces}
        with TestClient(app) as desktop:
            download = desktop.get("/api" + path + "/project?revision=1")
        assert download.status_code == 200 and "no-store" in download.headers["cache-control"]
        with ZipFile(io.BytesIO(download.content)) as z:
            assert set(z.namelist()) == {"timeline.mlt", "timeline.json", "subtitles.srt", "danmaku.srt"}
            assert json.loads(z.read("timeline.json")) == saved.model_dump(mode="json")
            tree = ET.fromstring(z.read("timeline.mlt"))
            cuts = tree.findall("./playlist[@id='video']/entry")
            assert [(int(n.attrib["in"]), int(n.attrib["out"])) for n in cuts] == [(30, 44), (83, 97), (38, 52)]
            assert cuts[0].get("producer") == cuts[1].get("producer") != cuts[2].get("producer")
            resources = [Path(n.text) for n in tree.findall("./chain/property[@name='resource']")]
            assert len(resources) == 2 and all(p.is_file() for p in resources)
            markers = tree.findall("./tractor/properties/properties/property[@name='text']")
            assert {n.text for n in markers} == {"点歌", "回应", "演唱 & <返场>", "点歌《春日》"}
            subtitles = z.read("subtitles.srt").decode()
            messages = z.read("danmaku.srt").decode()
            assert "00:00:01,000" in subtitles and "现在来唱春日。" in subtitles
            assert "00:00:00,000" in messages and "点歌《春日》" in messages
            assert [n.text for n in tree.findall("./tractor/filter/property[@name='text']")] == [subtitles, messages]
        original = tmp_path / "storage" / "raw" / f"session_{second}" / "part.mp4"
        original.rename(original.with_suffix(".absent"))
        missing = client.get(path).json()
        assert missing["frames"] == 45 and missing["pieces"][-1]["media_url"] is None
        assert client.get(path + "/project?revision=1").status_code == 409
        for invalid in (
            [_range(first, 1, 1, "零")],
            [dict(ranges[0], source_key="other")],
            [dict(ranges[0], owner=9999)],
        ):
            assert client.put(path, json={"revision": 1, "ranges": invalid}).status_code == 422
        assert client.get(path).json()["draft"]["revision"] == 1


def test_foreign_snapshot_omits_danmaku_and_keeps_source_available(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, [], playable=True)
    _archive(sid).append([_sc(101, 71, "点歌", second=1)], event_format="raw")
    with _client() as client:
        client.post(f"/sessions/{sid}/interactions/refresh").raise_for_status()
        with get_session() as db:
            row = db.get_one(InteractionIndexStateRow, sid)
            row.origin = "different-source"
            row.state_json = json.dumps({**json.loads(row.state_json), "origin": "different-source"})
            db.add(row)
        data = client.post(
            f"/sessions/{sid}/narrative/preview", json={"revision": 0, "ranges": [_range(sid, 0, 3, "原片")]}
        ).json()
        assert data["unindexed_sessions"] == [sid] and data["pieces"][0]["status"] == "located"
        assert not any(c["kind"] == "interaction" for c in data["cues"])


def test_fractional_file_boundaries_keep_one_clock_and_original_time(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, [], playable=True)
    with get_session() as db:
        first = db.exec(select(RawSegment)).one()
        first.duration_s = 1.01
        first.end_ts = START + timedelta(seconds=1.01)
        db.add(first)
        transcript = db.exec(select(Transcript)).one()
        transcript.final_text = "完整无词级时钟。"
        db.add(transcript)
        for i in range(1, 30):
            start = 1.01 + (i - 1) * 1.05
            db.add(
                RawSegment(
                    session_id=sid,
                    seq=i + 1,
                    file_path=first.file_path,
                    duration_s=1.05,
                    start_ts=START + timedelta(seconds=start),
                    end_ts=START + timedelta(seconds=start + 1.05),
                )
            )
    path = f"/sessions/{sid}/narrative"
    with _client() as client:
        view = NarrativeView.model_validate(
            client.put(path, json={"revision": 0, "ranges": [_range(sid, 0, 31.46, "连续分片")]}).json()
        )
        assert view.frames == 944 and len(view.pieces) == 30
        assert [(c.text, c.start, c.end) for c in view.cues if c.kind == "subtitle"] == [("完整无词级时钟。", 0, 30)]
        with get_session() as db:
            db.add(
                RawSegment(
                    session_id=sid,
                    seq=31,
                    file_path="early.mp4",
                    start_ts=START - timedelta(seconds=3),
                    end_ts=START - timedelta(seconds=2),
                    duration_s=1,
                )
            )
        reopened = NarrativeView.model_validate(client.get(path).json())
        assert reopened.pieces == view.pieces and reopened.cues == view.cues


def test_old_candidate_and_duplicate_source_libraries_preserve_draft_identity(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, [], playable=True)
    with get_session() as db:
        raw = db.exec(select(RawSegment)).one()
        candidate = HighlightCandidate(
            session_id=sid,
            dedup_hash="narrative-test",
            peak_ts=START + timedelta(seconds=1),
            start_ts=START,
            end_ts=START + timedelta(seconds=3),
        )
        db.add(candidate)
        db.flush()
        cid = candidate.id
        db.add(
            HighlightEvent(
                session_id=sid,
                candidate_id=cid,
                segment_id=raw.id,
                adjusted_start_ts=START + timedelta(seconds=1.5),
                adjusted_end_ts=START + timedelta(seconds=2),
            )
        )
    path = f"/sessions/{sid}/narrative"
    with _client() as client:
        old = client.get(path, params={"candidate": cid}).json()["draft"]
        assert (old["revision"], old["ranges"][0]["start_us"], old["ranges"][0]["end_us"]) == (0, 1500000, 2000000)
        assert client.put(path, params={"candidate": cid}, json=old).json()["draft"]["revision"] == 1
        assert client.get(path).json()["draft"]["ranges"] == []
    sources = []
    with get_session() as db:
        cut = read_draft(db, sid, cid)
        for key, exclude in (("chronicle:new", {"owner"}), ("library:1:chronicle:old", {"owner", "session_id"})):
            record = {"revision": cut.revision, "ranges": [r.model_dump(exclude=exclude) for r in cut.ranges]}
            db.add(
                HighlightCandidate(
                    session_id=sid,
                    dedup_hash=key,
                    peak_ts=START,
                    start_ts=START,
                    end_ts=START + timedelta(seconds=2),
                    features_json=json.dumps({"chronicle": record}),
                )
            )
    with closing(sqlite3.connect(tmp_path / "test.db")) as src:
        for name in ("library-a.db", "library-b.db"):
            with closing(sqlite3.connect(tmp_path / name)) as destination:
                src.backup(destination)
            sources.append(LibrarySource(database=tmp_path / name, storage=tmp_path / "storage"))
    rebuilt = rebuild_library(LibraryRebuild(sources=sources), tmp_path / "rebuilt")
    engine = create_engine(URL.create("sqlite", database=str(rebuilt.database)))
    try:
        with Session(engine) as db:
            synthetic = db.exec(select(HighlightCandidate).where(is_chronicle_candidate())).all()
            assert len(synthetic) == 4
            for item in synthetic:
                source = json.loads(item.features_json or "{}")["chronicle"]["ranges"][0]
                if item.dedup_hash.endswith(":old"):
                    assert "session_id" not in source
                else:
                    assert source["session_id"] == item.session_id
            candidates = db.exec(select(HighlightCandidate).where(~is_chronicle_candidate())).all()
            assert len(candidates) == 2
            for copy in candidates:
                draft = read_draft(db, copy.session_id, copy.id)
                view, paths = compile_timeline(db, copy.session_id, copy.id, draft)
                assert draft.revision == 1 and draft.ranges[0].session_id == copy.session_id
                assert view.frames == 15 and view.pieces[0].segment_id == draft.ranges[0].owner
                assert view.pieces[0].status == "located" and len(paths) == 1
    finally:
        engine.dispose()


def test_reviewer_cannot_open_preview_or_export_private_source_paths(temp_db: None) -> None:
    from starlette.middleware.base import RequestResponseEndpoint
    from starlette.responses import Response

    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def reviewer(request: Request, call_next: RequestResponseEndpoint) -> Response:
        request.state.auth_role = "reviewer"
        return await call_next(request)

    with TestClient(app) as client:
        path = "/sessions/1/narrative"
        for resp in (
            client.get(path),
            client.post(path + "/preview", json={"revision": 0, "ranges": []}),
            client.put(path, json={"revision": 0, "ranges": []}),
            client.get(path + "/project?revision=0"),
        ):
            assert resp.status_code == 403
