from __future__ import annotations

import io
import json
import subprocess
import threading
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from pydantic import JsonValue
from sqlmodel import select

from app.analysis.editorial_evaluation_io import session_records
from app.analysis.editorial_samples import assign
from app.analysis.highlight import _is_duplicate
from app.analysis.interaction_index import refresh
from app.analysis.threshold_learning import _collect_scores, record_feedback, sync_candidate_feedback
from app.analysis.timeline import datetime_epoch
from app.analysis.topic_cluster import add_event_to_topic, get_topic, list_topics, reorder_topic_events, split_topic
from app.cli import app
from app.clipping.core import prepare_clip, render_clip_to_file
from app.clipping.drafts import is_collection_clip
from app.clipping.narrative import NarrativeError
from app.core.config import settings
from app.core.paths import resolve_storage_path, session_clips_dir
from app.db.candidate_origin import is_chronicle_candidate
from app.db.entities import (
    CandidateStatus,
    ClipStatus,
    ClipVariant,
    Danmaku,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    HighlightTopic,
    LiveRoom,
    RawSegment,
    ReviewStatus,
    SubtitleTemplate,
    ThresholdFeedback,
    Topic,
    Transcript,
    UploadTask,
)
from app.db.session import get_session
from app.jobs.context import JobContext
from app.jobs.contracts import JobCancelled, validate_payload
from app.pipeline._chronicle import chronicle_identity, render_chronicle
from app.pipeline.collection import collection_source_clip, get_collection_events
from app.publishing.collection_copywriter import generate_copywriter_for_topic
from app.publishing.copywriter import generate_copy
from app.web.services.candidates import approve_candidate_sync, list_candidates
from app.web.services.timeline import _timeline_candidates
from tests.integration.test_interactions import START, _room, _session
from tests.integration.test_narrative_project import _client, _range
from tests.integration.test_review_workflow import review_client as review_client
from tests.integration.test_singing import _fixture_video


@pytest.mark.parametrize("key", ["chronicle:old", "library:2:library:1:chronicle:old"])
def test_historical_chronicle_cannot_be_reviewed_or_learned_as_a_single_clip(
    review_client: TestClient, tmp_path: Path, key: str
) -> None:
    room = _room()
    sid = _session(tmp_path, room, START, [])
    with get_session() as db:
        candidate = HighlightCandidate(
            session_id=sid,
            dedup_hash=key,
            peak_ts=START,
            start_ts=START,
            end_ts=START + timedelta(seconds=1),
            status=CandidateStatus.CLIPPED,
        )
        db.add(candidate)
        db.flush()
        cid = candidate.id
        assert cid
        event = HighlightEvent(candidate_id=cid, session_id=sid, review_by="manual")
        topic = Topic(session_id=sid)
        db.add(event)
        db.add(topic)
        db.add(
            ThresholdFeedback(room_id=room, candidate_id=cid, action="approved", old_threshold=0.6, highlight_score=0)
        )
        db.flush()
        eid, tid = event.id, topic.id
        assert eid and tid
    admin = ("admin", "admin-pass")
    assert review_client.get("/review/api/queue?status=pending", auth=admin).json()["total"] == 0
    assert review_client.get(f"/review/api/{cid}", auth=admin).status_code == 409
    draft = review_client.get(f"/api/sessions/{sid}/narrative?candidate={cid}", auth=admin)
    assert draft.status_code == 422 and "编年史" in draft.json()["detail"]
    for action in ("approve", "reject"):
        assert review_client.post(f"/api/candidates/{cid}/{action}", auth=admin).status_code == 409
    rejected = review_client.post(f"/review/api/{cid}/review", json={"decision": "rejected"}, auth=admin)
    assert rejected.status_code == 409 and "成片页" in rejected.text
    split = review_client.post(
        f"/api/sessions/{sid}/editorial-selections",
        json={"operation_id": str(uuid4()), "action": "split", "parents": [cid], "cut_s": 0.5, "reason": "拆分"},
        auth=admin,
    )
    assert split.status_code == 409 and "编年史" in split.json()["detail"]
    assert not list_candidates()
    runner = CliRunner()
    listing = runner.invoke(app, ["list-candidates"])
    assert listing.exit_code == 0 and "暂无高光候选" in listing.output
    for command in ("clip", "produce"):
        denied = runner.invoke(app, [command, str(cid)])
        assert denied.exit_code == 1 and "编年史" in denied.output
    with pytest.raises(ValueError, match="独立出片"):
        prepare_clip(cid)
    target = tmp_path / "standalone" / "single.mp4"
    with pytest.raises(ValueError, match="独立出片"):
        render_clip_to_file(cid, target)
    assert not target.parent.exists()
    with pytest.raises(ValueError, match="独立出片"):
        approve_candidate_sync(cid)
    assert not add_event_to_topic(eid, tid)
    assert not _collect_scores(room)
    assert record_feedback(room, cid, "rejected") is None
    assert sync_candidate_feedback(cid, decision=ReviewStatus.APPROVED_SOLO)["action"] is None
    with get_session() as db:
        assert not db.exec(select(FinalClip)).all()
        assert _timeline_candidates(db, [sid])[0] == []
        assert session_records(db, sid)[1] == []
        assert db.exec(select(ThresholdFeedback)).one().action == "approved"
        assert db.get_one(HighlightEvent, eid).review_status == ReviewStatus.PENDING
        db.get_one(HighlightEvent, eid).review_status = ReviewStatus.IN_COLLECTION
        db.flush()
        assert assign(db, sid, "holdout") == "holdout"


def test_old_topic_membership_cannot_turn_a_chronicle_into_collection_material(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, [])
    with get_session() as db:
        topic = Topic(session_id=sid)
        db.add(topic)
        db.flush()
        tid = topic.id
        assert tid
        ids: list[int] = []
        for key in ("library:2:chronicle:old", "regular"):
            candidate = HighlightCandidate(
                session_id=sid,
                dedup_hash=key,
                peak_ts=START,
                start_ts=START,
                end_ts=START + timedelta(seconds=10),
            )
            db.add(candidate)
            db.flush()
            event = HighlightEvent(candidate_id=candidate.id, session_id=sid)
            db.add(event)
            db.flush()
            assert event.id
            ids.append(event.id)
            db.add(HighlightTopic(event_id=event.id, topic_id=tid))
            db.add(FinalClip(candidate_id=candidate.id, file_path=f"clips/{event.id}.mp4", status=ClipStatus.READY))
            db.flush()
            assert (collection_source_clip(db, candidate) is None) == key.startswith("library:")
    old, regular = ids
    listed = list_topics(sid)
    detail = get_topic(tid)
    assert detail and detail["event_ids"] == listed[0]["event_ids"] == [regular]
    assert detail["event_count"] == listed[0]["event_count"] == 1
    assert [event["event_id"] for event in get_collection_events(tid)] == [regular]
    assert not reorder_topic_events(tid, [old, regular])
    assert reorder_topic_events(tid, [regular])
    assert split_topic(tid, [old]) is None
    with pytest.raises(ValueError, match="不属于当前主题"):
        generate_copywriter_for_topic(tid, event_ids=[old])
    assert split_topic(tid, [regular]) is not None
    assert generate_copywriter_for_topic(tid) is None
    with get_session() as db:
        assert db.exec(select(HighlightTopic).where(HighlightTopic.topic_id == tid)).one().event_id == old


def test_chronicle_never_suppresses_real_highlights_in_the_same_time_window(temp_db: None, tmp_path: Path) -> None:
    sid = _session(tmp_path, _room(), START, [])
    start = datetime_epoch(START)
    for key, duplicate in (("chronicle:1", False), ("library:2:chronicle:1", False), ("regular", True)):
        with get_session() as db:
            db.add(
                HighlightCandidate(
                    session_id=sid,
                    peak_ts=START + timedelta(seconds=5),
                    start_ts=START,
                    end_ts=START + timedelta(seconds=10),
                    dedup_hash=key,
                )
            )
        assert _is_duplicate(sid, (start, start + 10), 0.8) is duplicate
        assert (
            _is_duplicate(sid, (start + 11, start + 20), 0.8, peak_ts=START + timedelta(seconds=12), cooldown_s=10)
            is duplicate
        )


def test_dashboard_counts_chronicle_outputs_without_inflating_candidates(
    review_client: TestClient, tmp_path: Path
) -> None:
    sid = _session(tmp_path, _room(), START, [])
    with get_session() as db:
        for key, score in (("regular", 0.8), ("chronicle:old", 0.0), ("library:2:chronicle:import", 0.0)):
            candidate = HighlightCandidate(
                session_id=sid,
                dedup_hash=key,
                peak_ts=START,
                start_ts=START,
                end_ts=START + timedelta(seconds=5),
                highlight_score=score,
            )
            db.add(candidate)
            db.flush()
            db.add(FinalClip(candidate_id=candidate.id, file_path=f"clips/{candidate.id}.mp4", duration_s=5))
    admin = ("admin", "admin-pass")
    counts = review_client.get("/api/dashboard", auth=admin).json()["counts"]
    assert counts["candidates"] == 1 and counts["clips"] == 3
    report = review_client.get("/api/analytics", auth=admin).json()
    assert report["overview"]["total_candidates"] == 1 and report["overview"]["avg_highlight_score"] == 0.8
    assert report["score_distribution"]["0.0-0.3"] == 0 and report["score_distribution"]["0.7-0.85"] == 1
    assert sum(day["candidates"] for day in report["daily_trend"]) == 1
    assert sum(day["clips"] for day in report["daily_trend"]) == report["overview"]["total_clips"] == 3
    assert sum(room["clips"] for room in report["room_ranking"]) == 3


def test_long_editor_archive_keeps_srt_xml_and_referenced_materials(tmp_path: Path) -> None:
    from uuid import UUID

    from app.clipping._editor_formats import editor_archive
    from app.clipping.narrative import CutRange, NarrativeDraft, NarrativeView, TimelineCue, TimelinePiece
    from app.clipping.narrative_project import _INVALID_XML, _subtitles

    source = tmp_path / "private.mp4"
    _fixture_video(source, 1, "128x72")
    label = '甲 & <乙> "丙"\t🌙'
    piece = TimelinePiece(
        item=0,
        session_id=1,
        segment_id=1,
        source_in=0,
        sequence_in=0,
        sequence_out=30,
        media_url=None,
        status="located",
    )
    spans = [
        TimelineCue(kind="subtitle", start=i // 20, end=i // 20 + 1, text=f"{i} {label}\n行\x01") for i in range(580)
    ]
    view = NarrativeView(
        draft=NarrativeDraft(revision=1, ranges=[CutRange(session_id=1, start_us=0, end_us=1000000, label=label)]),
        frames=30,
        pieces=[piece],
        cues=[*spans, TimelineCue(kind="cut", start=0, end=0, text=label)],
    )
    with ZipFile(io.BytesIO(editor_archive(view, {1: source}))) as archive:
        assert archive.testzip() is None
        assert all(info.extract_version < 45 for info in archive.infolist())
        assert all(b"private.mp4" not in archive.read(name) for name in archive.namelist())
        assert archive.read("subtitles.srt").decode() == _INVALID_XML.sub("", _subtitles(spans, 30, interaction=False))
        clip = ET.fromstring(archive.read("timeline.fcpxml")).find(".//asset-clip")
        assert clip is not None and clip.get("name") == label
        assert len(clip.findall("caption")) == len(spans)
        assert clip[-1].tag == "marker" and clip[-1].get("value") == label
        assert clip[0].findtext("text/text-style") == f"0 {label}\n行"
        draft = json.loads(archive.read("Jianying/draft_content.json"))
        texts = draft["materials"]["texts"]
        assert len(texts) == 581 and json.loads(texts[-1]["content"])["text"] == spans[-1].text
        tracks = draft["tracks"][1:]
        assert len([t for t in tracks if t["name"] == "字幕"]) == 20
        segments = [s for t in tracks for s in t["segments"]]
        assert sorted(s["material_id"] for s in segments) == sorted(t["id"] for t in texts)
        ids = [UUID(item["id"]) for item in [*texts, *tracks, *segments]]
        assert len(set(ids)) == len(ids)
        for track in tracks:
            ranges = [s["target_timerange"] for s in track["segments"]]
            assert all(a["start"] + a["duration"] <= b["start"] for a, b in zip(ranges, ranges[1:], strict=False))


def test_editor_archive_limits_last_frame_and_moves_following_cues(tmp_path: Path) -> None:
    from app.clipping._editor_formats import editor_archive
    from app.clipping.narrative import CutRange, NarrativeDraft, NarrativeView, TimelineCue, TimelinePiece

    source = tmp_path / "one.mp4"
    _fixture_video(source, 1, "128x72")
    item = CutRange(session_id=1, start_us=0, end_us=1033333, label="试剪")
    part = TimelinePiece(
        item=0,
        session_id=1,
        segment_id=1,
        source_in=0,
        sequence_in=0,
        sequence_out=31,
        media_url=None,
        status="located",
    )
    view = NarrativeView(
        draft=NarrativeDraft(revision=1, ranges=[item, item]),
        frames=62,
        pieces=[part, part.model_copy(update={"item": 1, "sequence_in": 31, "sequence_out": 62})],
        cues=[
            TimelineCue(kind="subtitle", start=28, end=31, text="前🌙𠮷"),
            TimelineCue(kind="interaction", start=30, end=30, text="越界"),
            TimelineCue(kind="cut", start=31, end=31, text="后"),
        ],
    )
    with ZipFile(io.BytesIO(editor_archive(view, {1: source}))) as archive:
        tree = ET.fromstring(archive.read("timeline.fcpxml"))
        assert all(node.get("frameDuration") == "1/30s" for node in tree.findall(".//format"))
        a, b = tree.findall(".//asset-clip")
        assert a.get("duration") == b.get("duration") == b.get("offset") == "30/30s"
        assert a.find("caption").get("duration") == "2/30s"
        assert json.loads(archive.read("markers.json")) == [{"kind": "cut", "start": 30, "end": 30, "text": "后"}]
        draft = json.loads(archive.read("Jianying/draft_content.json"))
        assert draft["duration"] == 2000000
        styles = {
            content["text"]: content["styles"][0]["range"]
            for content in (json.loads(item["content"]) for item in draft["materials"]["texts"])
        }
        assert styles == {"前🌙𠮷": [0, 5], "后": [0, 1]}
        assert all(seg["source_timerange"]["duration"] == 1000000 for seg in draft["tracks"][0]["segments"])
    assert view.frames == 62 and part.sequence_out == 31
    with pytest.raises(NarrativeError, match="超过实际原片"):
        editor_archive(view.model_copy(update={"pieces": [part.model_copy(update={"sequence_out": 32})]}), {1: source})


def test_editor_archive_respects_frames_markers_and_revision(temp_db: None, tmp_path: Path) -> None:
    room = _room()
    first = _session(tmp_path, room, START, [], playable=True)
    second = _session(tmp_path, room, START + timedelta(days=5), ["字幕"], playable=True)
    with get_session() as db:
        t = db.exec(select(Transcript).order_by(Transcript.id)).first()
        assert t
        t.final_text = "甲乙"
        t.words_json = json.dumps([{"w": "甲", "start": 1, "end": 1.1}, {"w": "乙", "start": 1.1, "end": 1.4}])
        for i in range(4):
            db.add(Danmaku(room_id=123, session_id=first, ts=START + timedelta(seconds=1.3), content="鼓掌" + str(i)))
    refresh(first)
    with _client() as client:
        path = f"/sessions/{first}/narrative"
        req = {"revision": 0, "ranges": [_range(second, 1, 2, "后 & <场>"), _range(first, 1, 2, "前场")]}
        assert client.put(path, json=req).status_code == 200
        assert client.get(path + "/project?revision=0&editors=true").status_code == 409
        response = client.get(path + "/project?revision=1&editors=true")
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        with ZipFile(io.BytesIO(response.content)) as archive:
            assert archive.testzip() is None
            xml = ET.fromstring(archive.read("timeline.fcpxml"))
            clips = xml.findall(".//spine/asset-clip")
            assert [(c.get("offset"), c.get("name")) for c in clips] == [("0/30s", "后 & <场>"), ("30/30s", "前场")]
            assert [n.text for n in clips[1].findall("./caption/text/text-style")] == ["甲", "乙"]
            assert any("弹幕峰值 4 条" in str(n.get("value")) for n in clips[1].findall("marker"))
            assert "00:00:01:00 00:00:02:00 00:00:00:00 00:00:01:00" in archive.read("timeline.edl").decode()
            draft = json.loads(archive.read("Jianying/draft_content.json"))
            assert draft["id"] == json.loads(archive.read("Jianying/draft_meta_info.json"))["draft_id"]
            links = {asset.attrib["src"] for asset in xml.findall(".//media-rep")}
            assert len(links) == 2
            assert all(link.startswith("media/") and Path(link).stem.isdecimal() for link in links)
            assert {item["path"] for item in draft["materials"]["videos"]} == links
            assert all(link.encode() in archive.read("timeline.edl") for link in links)
            assert all(link.encode() in archive.read("Jianying/draft_meta_info.json") for link in links)
            assert all(b"part.mp4" not in archive.read(name) for name in archive.namelist())
            video, subtitles, marks, *_ = draft["tracks"]
            assert len(draft["materials"]["videos"]) == 2 and draft["duration"] == 2000000
            assert video["segments"][0]["source_timerange"] == {"start": 1000000, "duration": 1000000}
            assert subtitles["segments"][-1]["target_timerange"] == {"start": 1100000, "duration": 300000}
            assert all(not seg["visible"] for seg in marks["segments"])
            assert not any(name.endswith(".mp4") for name in archive.namelist())


def test_cross_session_checks_host_room_and_rechecks_holdout_after_save(temp_db: None, tmp_path: Path) -> None:
    room = _room()
    host = _session(tmp_path, room, START, [], playable=True)
    source = _session(tmp_path, room, START + timedelta(days=1), [], playable=True)
    with get_session() as db:
        other = LiveRoom(input_url="456", room_id=456, authorized=True)
        db.add(other)
        db.flush()
        assert other.id
        other_id = other.id
        db.get_one(LiveRoom, room).authorized = True
    foreign = _session(tmp_path, other_id, START, [], playable=True)
    with _client() as client:
        path = f"/sessions/{host}/narrative"
        invalid = client.put(path, json={"revision": 0, "ranges": [_range(foreign, 0, 1, "跨房间")]})
        assert invalid.status_code == 422 and "同一房间" in invalid.json()["detail"]
        data = {"revision": 0, "ranges": [_range(source, 0, 1, "另一场")]}
        assert client.put(path, json=data).status_code == 200
        assert chronicle_identity(host, None, 1)
        with get_session() as db:
            assign(db, source, "holdout")
        with pytest.raises(NarrativeError, match="留出"):
            chronicle_identity(host, None, 1)
        assert client.put(path, json={**data, "revision": 1}).status_code == 422
        assert client.get(path + "/project?revision=1").status_code == 409
        assert client.put(f"/sessions/{source}/narrative", json=data).status_code == 200
        with pytest.raises(NarrativeError, match="留出"):
            chronicle_identity(source, None, 1)


def test_chronicle_binds_burned_subtitles_to_default_style(temp_db: None, tmp_path: Path) -> None:
    from app.clipping._editor_formats import inspect_media
    from app.pipeline._chronicle import _load, _piece

    room = _room()
    sid = _session(tmp_path, room, START, ["字幕"], playable=True)
    with get_session() as db:
        owner = db.get(LiveRoom, room)
        assert owner
        owner.authorized = True
    with _client() as client:
        request = {"revision": 0, "ranges": [_range(sid, 1, 2, "字幕")]}
        assert client.put(f"/sessions/{sid}/narrative", json=request).status_code == 200
    original = chronicle_identity(sid, None, 1)
    assert original == chronicle_identity(sid, None, 1)
    with get_session() as db:
        db.add(
            SubtitleTemplate(name="自定", is_default=True, font_name="Arial", font_size=51, primary_color="&H00ABCDEF")
        )
    with get_session() as db:
        view, paths, identity, style = _load(db, sid, None, 1)
        assert identity != original
        db.exec(select(SubtitleTemplate).where(SubtitleTemplate.name == "自定")).one().primary_color = "&H00FEDCBA"
    assert identity != chronicle_identity(sid, None, 1)
    part = view.pieces[0]
    media = inspect_media(view, paths)[part.segment_id]
    output = tmp_path / "chapter.mov"
    _piece(JobContext("a" * 32, threading.Event()), view, part, media, output, 192, 108, 0, style)
    assert "Style: Default,Arial,51,&H00ABCDEF," in output.with_suffix(".ass").read_text(encoding="utf-8")


def test_chronicle_uses_video_end_and_rejects_truncated_picture(temp_db: None, tmp_path: Path) -> None:
    from app.clipping._editor_formats import inspect_media
    from app.db import job_store
    from app.pipeline._chronicle import _encode, _load
    from tests.integration.test_job_transactions import _job

    room = _room()
    sid = _session(tmp_path, room, START, [], playable=True)
    with get_session() as db:
        owner = db.get(LiveRoom, room)
        assert owner
        owner.authorized = True
    with _client() as client:
        request = {"revision": 0, "ranges": [_range(sid, 0, 4, "结尾")]}
        assert client.put(f"/sessions/{sid}/narrative", json=request).status_code == 200
    with get_session() as db:
        view, paths, identity, style = _load(db, sid, None, 1)
    key = next(iter(paths))
    job = _job(job_type="chronicle_render")
    job["payload"] = {"session_id": sid, "candidate": None, "revision": 1, "identity": identity}
    ctx = JobContext(job_store.register(job)["id"], threading.Event())
    job_store.claim(ctx.token)
    path = tmp_path / "delayed.mp4"
    _fixture_video(path, 4, "192x108", delayed=True)
    media = inspect_media(view, {key: path})
    assert media[key].duration_us == 4_000_000
    # 探测后原片被截短，补齐的音频不能掩盖缺帧。
    _fixture_video(tmp_path / "short.mp4", 2, "192x108")
    (tmp_path / "short.mp4").replace(path)
    with pytest.raises(ValueError, match="成片视频时长不足"):
        _encode(ctx, view, media, tmp_path / "final.mp4", style)
    assert (tmp_path / "part0.mov").is_file()


def _wait_for_render(client: TestClient, url: str) -> dict[str, JsonValue]:
    response = client.post(url)
    assert response.status_code == 200, response.text
    job_id = response.json()["job"]["id"]
    deadline = time.monotonic() + 60
    while True:
        response = client.get("/api/jobs/" + job_id)
        assert response.status_code == 200
        state = response.json()
        if state["status"] in ("failed", "succeeded", "cancelled") or time.monotonic() >= deadline:
            assert state["status"] == "succeeded", {
                key: state.get(key) for key in ("status", "progress", "message", "error")
            }
            assert isinstance(state["result"], dict)
            return state["result"]
        time.sleep(0.15)


@pytest.mark.parametrize("delay", [0.0, 0.5])
def test_chronicle_cuts_transport_stream_accurately_and_pads_short_audio(
    temp_db: None, tmp_path: Path, delay: float
) -> None:
    from app.analysis.audio import analyze_audio
    from app.web.main import app

    room = _room()
    first = _session(tmp_path, room, START, [], playable=True)
    second = _session(tmp_path, room, START + timedelta(days=1), [], playable=True)
    with get_session() as db:
        owner = db.get(LiveRoom, room)
        assert owner
        owner.authorized = True
        raw = db.exec(select(RawSegment).where(RawSegment.session_id == first)).one()
        source = resolve_storage_path(raw.file_path).with_name("直播.ts")
        subprocess.run(
            [
                settings.ffmpeg_path,
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=192x108:r=30:d=4,drawbox=color=white:t=fill:enable='gte(t,1.5)'",
                "-f",
                "lavfi",
                "-i",
                "sine=d=1.4:r=48000",
                "-vf",
                f"trim=start={delay}",
                "-fps_mode",
                "passthrough",
                "-c:v",
                "libx264",
                "-g",
                "120",
                "-sc_threshold",
                "0",
                "-c:a",
                "aac",
                str(source),
            ],
            check=True,
            timeout=20,
        )
        raw.file_path = str(source)
        other = db.exec(select(RawSegment).where(RawSegment.session_id == second)).one()
        next_source = resolve_storage_path(other.file_path).with_name("第二章.mp4")
        _fixture_video(next_source, 4, "192x108")
        other.file_path = str(next_source)
    path = f"/api/sessions/{first}/narrative"
    with TestClient(app) as client:
        req = {"revision": 0, "ranges": [_range(first, 1, 2, "前"), _range(second, 1, 2, "后")]}
        assert client.put(path, json=req).status_code == 200
        result = _wait_for_render(client, path + "/render?revision=1")
        with get_session() as db:
            clip = db.get(FinalClip, result["clip_id"])
            assert clip
            output = resolve_storage_path(clip.file_path)
        audio = analyze_audio(str(output))
        assert audio.duration_s == pytest.approx(6, abs=0.1)
        assert audio.rms[22] > 0.4 and audio.rms[52] > 0.4
        assert audio.rms[26:49].max() < 0.05
        for at, white in [(2.2, False), (2.8, True)]:
            pixels = subprocess.check_output(
                [
                    settings.ffmpeg_path,
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    str(output),
                    "-ss",
                    str(at),
                    "-frames:v",
                    "1",
                    "-vf",
                    "crop=16:16,format=gray",
                    "-f",
                    "rawvideo",
                    "pipe:1",
                ],
                timeout=20,
            )
            assert len(pixels) == 256
            assert min(pixels) > 200 if white else max(pixels) < 50


def test_render_cross_session_rechecks_source_and_registers_for_review(temp_db: None, tmp_path: Path) -> None:
    from app.web.main import app

    room = _room()
    first = _session(tmp_path, room, START, ["字幕"], playable=True)
    second = _session(tmp_path, room, START + timedelta(days=7), [], playable=True)
    with get_session() as db:
        raw = db.exec(select(RawSegment).where(RawSegment.session_id == second)).one()
        filename = resolve_storage_path(raw.file_path).with_name("带音轨.mp4")
        _fixture_video(filename, 4, "192x108")
        raw.file_path = str(filename)
    path = f"/api/sessions/{first}/narrative"
    with TestClient(app) as client:
        req = {"revision": 0, "ranges": [_range(second, 1, 2, "标题 % & 录制"), _range(first, 1, 2, "第一场")]}
        assert client.put(path, json=req).status_code == 200
        url = path + "/render?revision=1"
        assert client.post(url).status_code == 409
        with get_session() as db:
            owner = db.get(LiveRoom, room)
            assert owner
            owner.authorized = True
        assert client.post(path + "/render?revision=2").status_code == 409
        result = _wait_for_render(client, url)
        assert result["duration_s"] == pytest.approx(6, abs=0.1)
        assert result["sources"] == [second, first]
        with get_session() as db:
            clip = db.exec(select(FinalClip).where(is_collection_clip())).one()
            assert clip.id == result["clip_id"] and clip.status == ClipStatus.REVIEWING
            variant = db.exec(select(ClipVariant)).one()
            assert variant.id == result["variant_id"] and variant.file_path == clip.file_path
            candidate = db.exec(select(HighlightCandidate).where(is_chronicle_candidate())).one()
            assert candidate.session_id == first and clip.candidate_id == candidate.id
            assert resolve_storage_path(clip.file_path).parent == session_clips_dir(first)
            event = db.exec(select(HighlightEvent)).one()
            assert event.session_id == first and event.segment_id is None
            assert event.review_status == ReviewStatus.IN_COLLECTION
            ranges = json.loads(candidate.features_json or "{}")["chronicle"]["ranges"]
            assert [item["session_id"] for item in ranges] == [second, first]
            assert not db.exec(select(UploadTask)).all()
        assert client.get(f"/api/clips/{clip.id}/video", headers={"Range": "bytes=4-7"}).content == b"ftyp"
        with pytest.raises(ValueError, match="单片文案"):
            generate_copy(result["clip_id"])
        assert client.post(f"/api/clips/{clip.id}/publish").status_code == 200
        with get_session() as db:
            assert db.exec(select(FinalClip)).one().status == ClipStatus.READY


async def test_chronicle_rejects_bad_requests_and_material_changed_in_queue(temp_db: None, tmp_path: Path) -> None:
    from app.web.services.background_jobs import WebJobManager
    from tests.integration.test_background_jobs import _wait_for_status

    with pytest.raises(ValueError):
        validate_payload(
            "chronicle_render", {"session_id": 1, "candidate": None, "revision": True, "identity": "0" * 64}
        )
    room = _room()
    sid = _session(tmp_path, room, START, [], playable=True)
    with get_session() as db:
        owner = db.get(LiveRoom, room)
        assert owner
        owner.authorized = True
    with _client() as client:
        request = {"revision": 0, "ranges": [_range(sid, 0, 2, "开场")]}
        assert client.put(f"/sessions/{sid}/narrative", json=request).status_code == 200
    before = chronicle_identity(sid, None, 1)
    with get_session() as db:
        resolve_storage_path(db.exec(select(RawSegment)).one().file_path).touch()
    with pytest.raises(NarrativeError, match="核对"):
        chronicle_identity(sid, None, 2)
    assert chronicle_identity(sid, None, 1) != before
    manager = WebJobManager()
    try:
        job = await manager.enqueue(
            "chronicle_render",
            {"session_id": sid, "candidate": None, "revision": 1, "identity": before},
            owner="editor",
            label="编年史",
        )
        state = await _wait_for_status(job["id"], {"failed", "succeeded"})
        assert state["status"] == "failed" and "来源已变化" in state["error"]
    finally:
        await manager.stop()
    stopped = threading.Event()
    stopped.set()
    with pytest.raises(JobCancelled):
        render_chronicle(
            JobContext("a" * 32, stopped), {"session_id": sid, "candidate": None, "revision": 1, "identity": before}
        )
    with get_session() as db:
        assert not db.exec(select(FinalClip)).all()
