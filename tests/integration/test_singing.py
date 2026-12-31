from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.analysis._singing import SingingEvidence, Song
from app.analysis.audio import analyze_audio
from app.core.config import settings
from app.core.paths import raw_dir, session_clips_dir
from app.db.entities import Danmaku, LiveRoom, RawSegment, RecordingSession, SessionStatus, Transcript
from app.db.session import get_session
from app.jobs.context import JobContext
from app.jobs.contracts import JobCancelled, validate_payload
from app.pipeline._singing import (
    _comments,
    _Inputs,
    _playlist_time,
    _song_inputs,
    _song_sections,
    _sources,
    _text_identity,
    run_singing_export,
)
from app.recording.source_location import SourceSection


def _fixture_video(
    path: Path,
    seconds: int,
    dim: str,
    sound: bool = True,
    *,
    packet_gap: bool = False,
    delayed: bool = False,
    fps: int = 10,
) -> None:
    audio = "sine=frequency=440:sample_rate=48000" if sound else "anullsrc=r=48000:cl=stereo"
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=s={dim}:r={fps}",
            "-f",
            "lavfi",
            "-i",
            audio,
            *(
                ["-vf", "drawbox=color=white:t=fill:enable='gte(t,5)',trim=start=0.5", "-fps_mode", "passthrough"]
                if delayed
                else []
            ),
            # 在编码之后丢包，避免部分 FFmpeg 版本在编码过程中重排音频时间戳。
            *(["-bsf:a", "noise=drop='between(pts*tb,10,11)'"] if packet_gap else []),
            "-t",
            str(seconds),
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        timeout=30,
    )


def _setup(*, packet_gap: bool = False, boundary_ms: int = 0, delayed: bool = False, intro: bool = True) -> int:
    t = datetime(2026, 1, 1, tzinfo=UTC)
    with get_session() as db:
        room = LiveRoom(room_id=12345, input_url="12345", authorized=True)
        db.add(room)
        db.flush()
        session = RecordingSession(
            room_id=room.id, status=SessionStatus.STOPPED, started_at=t, ended_at=t + timedelta(seconds=95)
        )
        db.add(session)
        db.flush()
        sid = session.id
        assert sid is not None
        db.add(Danmaku(session_id=sid, room_id=12345, ts=t + timedelta(seconds=70), content="《海边》"))
    for index, (offset, seconds, dim) in enumerate([(0, 25, "128x72"), (25 + boundary_ms / 1000, 70, "96x72")]):
        path = raw_dir() / f"song-{index}.mp4"
        _fixture_video(path, seconds, dim, packet_gap=packet_gap and index == 0, delayed=delayed and index == 0)
        with get_session() as db:
            seg = RawSegment(
                session_id=sid,
                seq=index,
                file_path=str(path),
                duration_s=seconds,
                start_ts=t + timedelta(seconds=offset),
                end_ts=t + timedelta(seconds=offset + seconds),
            )
            db.add(seg)
            db.flush()
            events = (
                [{"type": "music" if intro else "singing", "start": 5 if intro else 0, "end": 25}]
                if not index
                else [
                    {"type": "music", "start": 0, "end": 15},
                    {"type": "applause", "start": 15, "end": 18},
                    {"type": "singing", "start": 30, "end": 65},
                ]
            )
            text = "下一首唱《月光》" if not index and intro else ""
            db.add(
                Transcript(
                    segment_id=seg.id,
                    final_text=text,
                    words_json=json.dumps([{"w": text, "start": 1, "end": 4}] if text else []),
                    auxiliary_json=json.dumps({"emotions": events, "sensevoice_status": "available"}),
                )
            )
    return sid


def _run(client: TestClient, url: str) -> dict[str, object]:
    response = client.post(url)
    assert response.status_code == 200, response.text
    job = response.json()["job"]
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        state = client.get("/api/jobs/" + job["id"]).json()
        if state["status"] in {"succeeded", "failed", "cancelled"}:
            return state
        time.sleep(0.15)
    raise AssertionError("歌回作业未按时结束")


def test_reclaim_only_replaced_song_files_after_replacement_retention(temp_db: None) -> None:
    from app.core.media_usage import media_reference_scope
    from app.db.entities import WebJobRecord
    from app.pipeline.managed_cleanup import cleanup_export_files
    from app.web.main import app
    from tests.integration.test_managed_cleanup import _expire

    sid = _setup()
    root = session_clips_dir(sid)
    url = f"/api/sessions/{sid}/singing-stream"
    with TestClient(app) as client:

        def export() -> Path:
            job = _run(client, url)
            assert job["status"] == "succeeded", job.get("error")
            result = client.get(url).json()
            folder = root / f"singing-{result['export_id']}"
            for path in folder.iterdir():
                _expire(path)
            return folder

        old, new = export(), export()
        assert new != old
        assert cleanup_export_files(None) == 0
        with get_session() as db:
            jobs = db.exec(
                select(WebJobRecord).where(WebJobRecord.job_type == "singing_stream").order_by(WebJobRecord.updated_at)
            ).all()
            assert len(jobs) == 2
            for n, row in enumerate(jobs):
                data = json.loads(row.payload_json)
                row.updated_at = (datetime.now(UTC) - timedelta(days=settings.raw_retention_days + 2 - n)).isoformat()
                data.update(updated_at=row.updated_at, finished_at=row.updated_at)
                row.payload_json = json.dumps(data)
                db.add(row)
            session = db.get(RecordingSession, sid)
            assert session
            session.status = SessionStatus.RECORDING
        assert _run(client, url)["status"] == "failed"
        with media_reference_scope():
            assert cleanup_export_files(None) == 0
        track = new / "1.flac"
        displaced = track.rename(new / "displaced.flac")
        assert cleanup_export_files(None) == 0
        displaced.rename(track)
        extra = old / "3.mp4"
        extra.write_bytes(b"unregistered")
        _expire(extra)
        assert cleanup_export_files(None) == 0
        extra.unlink()
        assert cleanup_export_files(None) == 6
        assert not old.exists()
        assert cleanup_export_files(None) == 0
        assert client.get(f"{url}/{old.name.removeprefix('singing-')}/0/playlist").status_code == 404
        assert client.get(f"{url}/{new.name.removeprefix('singing-')}/0/playlist").status_code == 200
        assert (raw_dir() / "song-0.mp4").is_file()
        with get_session() as db:
            assert len(db.exec(select(WebJobRecord).where(WebJobRecord.job_type == "singing_stream")).all()) == 3


def test_singing_job_exports_contiguous_sources_and_keeps_last_success(temp_db: None) -> None:
    from app.web.main import app

    sid = _setup()
    url = f"/api/sessions/{sid}/singing-stream"
    with TestClient(app) as client:
        assert client.get(url).json() is None
        job = _run(client, url)
        assert job["status"] == "succeeded", job.get("error")
        result = client.get(url).json()
        first, second = result["tracks"]
        assert (first["title"], first["source"], first["evidence"]) == ("月光", "报幕", "音乐候选")
        assert (first["start_s"], first["end_s"]) == (4, 43)
        assert second["collection_s"] == pytest.approx(39, abs=0.1)
        assert (second["title"], second["source"], second["evidence"]) == ("海边", "弹幕", "歌声标签")
        assert result["playlist"] == "00:00 《月光》\n00:39 《海边》"
        suffix = "/" + result["export_id"]
        assert client.get(url + suffix + "/0/playlist").content.decode().strip() == result["playlist"]
        audio = client.get(url + suffix + "/1/flac", headers={"Range": "bytes=0-3"})
        assert audio.status_code == 206 and audio.content == b"fLaC"
        for idx in (0, 1, 2):
            assert client.get(url + suffix + f"/{idx}/mp4", headers={"Range": "bytes=4-7"}).content == b"ftyp"
        for bad in ("/3/mp4", "/0/flac", "/1/playlist"):
            assert client.get(url + suffix + bad).status_code == 404
        assert client.get(f"/api/sessions/{sid + 1}/singing-stream" + suffix + "/1/mp4").status_code == 404
        with get_session() as db:
            session = db.get(RecordingSession, sid)
            assert session
            session.status = SessionStatus.RECORDING
        assert _run(client, url)["status"] == "failed"
        assert client.get(url).json() == result
        assert len(list(session_clips_dir(sid).glob("singing-*"))) == 1


def test_singing_keeps_song_beginning_inside_previous_group_overlap(temp_db: None) -> None:
    from app.web.main import app

    sid = _setup(boundary_ms=-200)
    with get_session() as db:
        segment = db.exec(select(RawSegment).where(RawSegment.session_id == sid, RawSegment.seq == 1)).one()
        row = db.exec(select(Transcript).where(Transcript.segment_id == segment.id)).one()
        row.auxiliary_json = json.dumps(
            {"emotions": [{"type": "singing", "start": 0, "end": 50}], "sensevoice_status": "available"}
        )
    url = f"/api/sessions/{sid}/singing-stream"
    with TestClient(app) as client:
        job = _run(client, url)
        assert job["status"] == "succeeded", job.get("error")
        (track,) = client.get(url).json()["tracks"]
        assert track["start_s"] == pytest.approx(24.8)


@pytest.mark.parametrize(("boundary_ms", "titles"), [(1, ["月光", "海边"]), (2, ["海边"]), (-100, ["海边"])])
def test_singing_joins_only_clock_rounding_and_preserves_other_songs(
    temp_db: None, boundary_ms: int, titles: list[str]
) -> None:
    from app.web.main import app

    sid = _setup(boundary_ms=boundary_ms)
    with get_session() as db:
        media = _sources(db, sid)
    song = Song(4, 43, "月光", "报幕", "音乐候选")
    if boundary_ms == 1:
        first, second = _song_sections(media, song)
        assert not first.can_join(second)
        assert second.segment.id is not None
        media.reconnect_ids.add(second.segment.id)
    with pytest.raises(ValueError, match="重连或重叠"):
        _song_sections(media, song)
    url = f"/api/sessions/{sid}/singing-stream"
    with TestClient(app) as client:
        result = _run(client, url)
        assert result["status"] == "succeeded", result.get("error")
        assert [track["title"] for track in client.get(url).json()["tracks"]] == titles


@pytest.mark.parametrize("start", [0, 4])
def test_singing_preserves_delayed_video_clock(temp_db: None, start: int) -> None:
    from app.pipeline._singing import song_file
    from app.web.main import app

    sid = _setup(delayed=True, intro=bool(start))
    url = f"/api/sessions/{sid}/singing-stream"
    with TestClient(app) as client:
        job = _run(client, url)
        assert job["status"] == "succeeded", job.get("error")
        result = client.get(url).json()
        assert result["tracks"][0]["start_s"] == start
        for index in (1, 0):
            _check_video_clock(song_file(sid, result["export_id"], "mp4", index), start)


@pytest.mark.parametrize("edge", ["head", "tail", "mixed_tail", "truncated"])
def test_song_empty_edge_uses_only_verified_video_gap(tmp_path: Path, edge: str) -> None:
    from app.clipping.core import _checked_render
    from app.pipeline._singing import _check_audio, _render, _video_output

    now = datetime(2026, 1, 1, tzinfo=UTC)
    first, second = tmp_path / "first.mp4", tmp_path / "second.mp4"
    _fixture_video(first, 2, "160x90")
    _fixture_video(second, 8, "160x90", delayed=True)
    if edge == "truncated":
        short = tmp_path / "short.mp4"
        subprocess.run(
            [
                settings.ffmpeg_path,
                "-v",
                "error",
                "-i",
                str(second),
                "-vf",
                "trim=end=3",
                "-fps_mode",
                "passthrough",
                "-c:v",
                "libx264",
                "-c:a",
                "copy",
                str(short),
            ],
            check=True,
            timeout=30,
        )
        second = short
    inputs = _Inputs(paths={1: first, 2: second}, durations={1: 2, 2: 8})
    head = RawSegment(id=1, seq=0, session_id=1, file_path=str(first), start_ts=now, duration_s=2)
    tail = RawSegment(
        id=2, seq=1, session_id=1, file_path=str(second), start_ts=now + timedelta(seconds=2), duration_s=8
    )
    start, end = (1.98 if edge == "head" else 0), (0.3 if edge.endswith("tail") else 7)
    context = JobContext("test", threading.Event())
    sections = [SourceSection(head, start, 2), SourceSection(tail, 0, end)]
    if edge == "mixed_tail":
        middle = tmp_path / "middle.mp4"
        _fixture_video(middle, 2, "160x90", fps=25)
        inputs.paths[3] = middle
        inputs.durations[3] = 2
        mid = RawSegment(
            id=3, seq=1, session_id=1, file_path=str(middle), start_ts=now + timedelta(seconds=2), duration_s=2
        )
        tail.seq = 2
        tail.start_ts = now + timedelta(seconds=4)
        sections.insert(1, SourceSection(mid, 0, 2))
    args = _song_inputs(sections, inputs, context.cancelled)
    video, flac = tmp_path / "out.mp4", tmp_path / "out.flac"
    _render([*args, *_video_output(video), "-map", "[flac]", "-c:a", "flac", "-sample_fmt", "s16", str(flac)], context)
    expected = (4 if edge == "mixed_tail" else 2) - start + end
    _check_audio(video, expected, context)
    _check_audio(flac, expected, context)
    if edge == "truncated":
        with pytest.raises(ValueError, match="视频时长不足"):
            _checked_render(video, expected)
        return
    duration, _, _ = _checked_render(video, expected)
    assert abs(duration - expected) <= 0.1
    first_pts = subprocess.check_output(
        [
            settings.ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=start_time",
            "-of",
            "csv=p=0",
            str(video),
        ],
        timeout=15,
    )
    assert float(first_pts) == 0
    if edge == "head":
        _check_video_clock(video, 0)


def _check_video_clock(output: Path, start: int) -> None:
    for at, white in [(4.7 - start, False), (5.3 - start, True)]:
        pixels = subprocess.check_output(
            [
                settings.ffmpeg_path,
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


def test_singing_fills_timestamp_gap_in_place_and_writes_16_bit_flac(temp_db: None) -> None:
    from app.pipeline._singing import song_file
    from app.web.main import app

    sid = _setup(packet_gap=True)
    source = str(raw_dir() / "song-0.mp4")
    packets = json.loads(
        subprocess.check_output(
            [
                settings.ffprobe_path,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "packet=pts_time",
                "-of",
                "json",
                source,
            ],
            timeout=20,
        )
    )["packets"]
    pts = [float(packet["pts_time"]) for packet in packets]
    assert pts[0] == pytest.approx(0, abs=0.05)
    assert pts[-1] == pytest.approx(25, abs=0.05)
    (gap,) = [(a, b) for a, b in pairwise(pts) if b - a > 0.1]
    assert gap == pytest.approx((10, 11), abs=0.05)
    assert analyze_audio(source).duration_s < 24.2
    url = f"/api/sessions/{sid}/singing-stream"
    with TestClient(app) as client:
        job = _run(client, url)
        assert job["status"] == "succeeded", job.get("error")
        result = client.get(url).json()
        flac = song_file(sid, result["export_id"], "flac", 1)
        for path in (flac, song_file(sid, result["export_id"], "mp4", 1)):
            audio = analyze_audio(str(path))
            assert any(a <= 6.2 and b >= 6.8 for a, b in audio.silences)
            assert audio.rms[50] > 0.5 and audio.rms[80] > 0.5
    stream = json.loads(
        subprocess.check_output(
            [settings.ffprobe_path, "-v", "error", "-show_streams", "-of", "json", str(flac)], timeout=20
        )
    )["streams"][0]
    assert (stream["sample_fmt"], stream["sample_rate"], stream["channels"]) == ("s16", "48000", 2)
    assert float(stream["duration"]) == pytest.approx(39, abs=0.1)


def test_singing_analysis_checks_the_first_audio_track(tmp_path: Path) -> None:
    path = tmp_path / "two-audio.mp4"
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=d=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=d=3:cl=stereo",
            "-map",
            "0:a",
            "-map",
            "1:a",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        timeout=20,
    )
    assert analyze_audio(str(path), timeline_s=3).duration_s == pytest.approx(1, abs=0.1)


def test_singing_ignores_silent_media_without_energy_and_invalid_job(temp_db: None) -> None:
    path = raw_dir() / "silence.mp4"
    _fixture_video(path, 35, "128x72", False)
    audio = analyze_audio(str(path))
    evidence = SingingEvidence(0, 35)
    evidence.add(
        Transcript(
            segment_id=1,
            final_text="",
            auxiliary_json=json.dumps({"emotions": [{"type": "singing", "start": 0, "end": 35}]}),
        ),
        0,
        35,
        audio,
    )
    assert not evidence.detect([])
    with pytest.raises(ValueError, match="场次编号"):
        validate_payload("singing_stream", {"session_id": True})


def test_singing_cancel_before_media_and_reject_active_export(temp_db: None) -> None:
    sid = _setup()
    stopped = threading.Event()
    stopped.set()
    with pytest.raises(JobCancelled):
        run_singing_export(JobContext("a" * 32, stopped), {"session_id": sid})
    assert not list(session_clips_dir(sid).iterdir())


def test_singing_splits_at_announcement_and_never_promotes_tied_titles() -> None:
    evidence = SingingEvidence(
        0, 126, music=[(0, 60, False), (60, 120, True)], announcements=[(59, "新曲")], applause=[(120, 140)]
    )
    first, last = evidence.detect([(1, "甲"), (3, "乙")])
    assert first.title == "未识别" and first.end == 60
    assert (last.title, last.start, last.end) == ("新曲", 60, 126)
    assert not SingingEvidence(0, 50, music=[(0, 50, False)]).detect([])


@pytest.mark.parametrize(
    ("seconds", "stamp"), [(3599.4, "59:59"), (3599.6, "01:00:00"), (3665, "01:01:05"), (7530, "02:05:30")]
)
def test_playlist_carries_rounded_seconds_into_hours(seconds: float, stamp: str) -> None:
    assert _playlist_time(seconds) == stamp


def test_singing_preserves_english_word_boundaries_and_announcement_end_time() -> None:
    evidence = SingingEvidence(0, 120)
    words = [{"w": token, "start": i, "end": i + 1} for i, token in enumerate(["下一首唱《", "My", "Heart", "》"])]
    row = Transcript(segment_id=1, final_text="下一首唱《My Heart》", words_json=json.dumps(words))
    evidence.add(row, 10, 30, None)
    assert evidence.announcements == [(13, "My Heart")]


def test_singing_uses_announcement_word_time_within_continuous_music() -> None:
    evidence = SingingEvidence(0, 120, music=[(0, 120, True)])
    words = [{"w": "下一首唱《星空》", "start": 73, "end": 75}, {"w": "啦", "start": 75, "end": 100}]
    evidence.add(Transcript(segment_id=1, final_text="下一首唱《星空》啦", words_json=json.dumps(words)), 0, 120, None)
    first, last = evidence.detect([])
    assert first.end == last.start == 75 and last.title == "星空"
    assert SingingEvidence(80, 115, music=[(80, 115, True)]).detect([(79, "上首歌")])[0].title == "未识别"


def test_singing_rejects_mid_export_text_change_and_short_audio(temp_db: None) -> None:
    sid = _setup()
    with get_session() as db:
        media = _sources(db, sid)
        inputs = _Inputs()
        row = db.exec(select(Transcript).order_by(Transcript.id)).first()
        assert row
        inputs.texts[row.segment_id] = _text_identity(row)
        comments = _comments(db, media)
        inputs.verify(db, media, comments)
        row.final_text = "改名"
        db.flush()
        with pytest.raises(ValueError, match="转写已变化"):
            inputs.verify(db, media, comments)
        segment = media.by_id[row.segment_id]
        inputs.paths[row.segment_id] = Path(segment.file_path)
        inputs.durations[row.segment_id] = 12
        with pytest.raises(ValueError, match="音轨或时长不完整"):
            _song_inputs([SourceSection(segment, 0, 25)], inputs, threading.Event().is_set)
