from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.analysis.room_config import load_room_config, merge_room_config
from app.clipping import core
from app.clipping._portrait import portrait_options
from app.clipping.drafts import input_fingerprint, publish_draft
from app.clipping.models import ClipOptions
from app.clipping.subtitles import karaoke_subtitles
from app.core.config import settings
from app.core.paths import resolve_storage_path
from app.db.entities import (
    HighlightCandidate,
    HighlightEvent,
    LiveRoom,
    RawSegment,
    RecordingSession,
    SubtitleTemplate,
    Transcript,
)
from app.db.session import get_session

UPPER = {"x": 0, "y": 0, "w": 5000, "h": 10000}
LOWER = {**UPPER, "x": 5000}
SPLIT = {"mode": "split", "upper": UPPER, "lower": LOWER}
START = datetime(2026, 1, 1, tzinfo=UTC)


def _seed() -> tuple[int, int, int]:
    old = load_room_config(None)
    old.pop("portrait")
    with get_session() as db:
        room = LiveRoom(room_id=12345, input_url="https://live.bilibili.com/12345", room_config_json=json.dumps(old))
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, started_at=START)
        db.add(session)
        db.flush()
        candidate = HighlightCandidate(
            session_id=session.id,
            start_ts=START,
            peak_ts=START + timedelta(seconds=2),
            end_ts=START + timedelta(seconds=4),
            dedup_hash="portrait-one",
            features_json=json.dumps({"event": {"title": "A:%{n}"}, "event_enrichment": {"source": "llm"}}),
        )
        db.add(candidate)
        db.flush()
        db.add(HighlightEvent(candidate_id=candidate.id, session_id=session.id))
        assert room.id and session.id and candidate.id
        return room.id, session.id, candidate.id


def test_room_patch_validates_regions_and_invalidates_drafts(temp_db: None) -> None:
    from app.web.main import app

    room, _, candidate = _seed()
    client = TestClient(app)
    with get_session() as db:
        before = input_fingerprint(db, candidate)
    for update in (
        {"mode": "split"},
        {**SPLIT, "upper": {**UPPER, "w": True}},
        {**SPLIT, "lower": {**LOWER, "x": 5001}},
        {"karaoke": "1"},
        {"unknown": 0},
        None,
    ):
        assert client.patch(f"/api/rooms/{room}", json={"room_config": {"portrait": update}}).status_code == 400
    with get_session() as db:
        assert before == input_fingerprint(db, candidate)
    for patch in (SPLIT, {"hook": True}):
        response = client.patch(f"/api/rooms/{room}", json={"room_config": {"portrait": patch}})
        assert response.status_code == 200, response.text
    with get_session() as db:
        assert before != input_fingerprint(db, candidate)
        row = db.get(HighlightCandidate, candidate)
        assert row
        effective = portrait_options(db, row, ClipOptions())
        assert effective.vertical and effective.hook and effective.portrait_title == "A:%{n}"
        assert effective.portrait_regions == ((0, 0, 5000, 10000), (5000, 0, 5000, 10000))


@pytest.mark.parametrize("features", ["{", "[]", "[" * 3000 + "]" * 3000], ids=["broken", "array", "nested"])
def test_portrait_keeps_layout_when_title_features_are_invalid(temp_db: None, features: str) -> None:
    from app.web.main import app

    room, _, candidate = _seed()
    response = TestClient(app).patch(
        f"/api/rooms/{room}", json={"room_config": {"portrait": {**SPLIT, "hook": True, "cover": True}}}
    )
    assert response.status_code == 200
    with get_session() as db:
        db.get_one(HighlightCandidate, candidate).features_json = features
    with get_session() as db:
        row = db.get_one(HighlightCandidate, candidate)
        effective = portrait_options(db, row, ClipOptions())
        assert effective.vertical and effective.hook and effective.peak_cover
        assert effective.portrait_mode == "split" and effective.portrait_title == ""
        assert row.features_json == features


def test_timed_words_are_highlighted_without_injected_tags_or_estimated_karaoke() -> None:
    words = [(0.125, 0.31, "Hi"), (0.343, 0.6, r"{\pos(0,0)}"), (0.85, 1.8, "句级")]
    result = karaoke_subtitles(None, words, set(words[:2]), 1.5, "Arial")
    assert "PlayResY: 1920" in result and r"\pos" not in result
    assert r"\k22" in result and r"\k26" in result and r"\t(" in result
    lines = [line for line in result.splitlines() if line.startswith("Dialogue:")]
    assert len(lines) == 2 and "0:00:01.50" in lines[-1] and r"\k" not in lines[-1]


def test_portrait_karaoke_reserves_speaker_width_and_resets_each_word() -> None:
    words = [(i / 10, (i + 1) / 10, "字") for i in range(12)]
    result = karaoke_subtitles(None, words, set(words), 2, "Arial", speakers=dict.fromkeys(words, "game_audio"))
    lines = [line for line in result.splitlines() if line.startswith("Dialogue:")]
    assert [line.count("字") for line in lines] == [8, 4]
    assert all(r"{\1c&HC6C6C6&}【游戏配音】{\1c&H5CE4FF&}" in line for line in lines)
    assert result.count(r"{\fscx100\fscy100}{\k10") == 12
    assert result.count(r"\fscx112\fscy112") == 12


def test_karaoke_respects_template_scale_and_counts_only_rendered_spaces() -> None:
    style = SubtitleTemplate(name="Test", max_chars_per_line=5, scale_x=80, scale_y=90)
    words = [(i / 10, (i + 1) / 10, text) for i, text in enumerate(["A ", "B", "C", "D"])]
    result = karaoke_subtitles(style, words, set(words), 2, "Arial")
    lines = [line for line in result.splitlines() if line.startswith("Dialogue:")]
    assert [line.count(r"\k") for line in lines] == [3, 1]
    assert lines[0].count(r"{\fscx80\fscy90} {\k10") == 2
    assert r"\fscx90\fscy101" in lines[0]


def test_karaoke_preserves_rows_starting_in_same_tick_and_wraps_untimed_sentences() -> None:
    timed = [(i * 0.0005, 0.3, "字") for i in range(9)]
    words = [*timed, (0.8, 1.6, "甲乙丙丁戊己庚辛壬癸")]
    result = karaoke_subtitles(None, words, set(timed), 2, "Arial", speakers=dict.fromkeys(words, "game_audio"))
    lines = [line for line in result.splitlines() if line.startswith("Dialogue:")]
    assert sum(line.count("字") for line in lines) == 9
    assert sum(line.count(r"\k") for line in lines) == 9
    assert r"甲乙丙丁戊己庚辛\N壬癸" in lines[-1] and r"\k" not in lines[-1]


def _video(source: Path, size: str, seconds: int) -> None:
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=red:s={size}:r=6:d={seconds},drawbox=x=iw/2:y=0:w=iw/2:h=ih:color=blue:t=fill",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(source),
        ],
        check=True,
        timeout=30,
    )


def _pixels(path: Path, seconds: float = 0) -> bytes:
    return subprocess.run(
        [
            settings.ffmpeg_path,
            "-v",
            "error",
            *(["-ss", str(seconds)] if seconds else []),
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "crop=1080:320:0:1080" if path.suffix == ".jpg" else "null",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout


def test_review_preview_uses_source_timeline_with_room_layout_and_title_cards(temp_db: None, tmp_path: Path) -> None:
    from app.clipping._preview import _RENDER_SLOTS, ensure_preview
    from app.core.cancellation import OperationCancelledError, cancellation_scope
    from app.db.entities import IntroTemplate

    room_id, session_id, cid = _seed()
    source = tmp_path / "preview-source.mp4"
    _video(source, "320x180", 4)
    end = START + timedelta(seconds=4)
    with get_session() as db:
        room = db.get_one(LiveRoom, room_id)
        room.room_config_json = json.dumps(merge_room_config(room, {"portrait": {**SPLIT, "hook": True}}))
        db.add(room)
        db.add(
            RawSegment(session_id=session_id, seq=0, file_path=str(source), duration_s=4, start_ts=START, end_ts=end)
        )
        db.add(
            IntroTemplate(
                name="review",
                is_default=True,
                intro_enabled=True,
                intro_duration_s=1,
                intro_text="INTRO",
                outro_enabled=True,
                outro_duration_s=1,
                outro_text="END",
            )
        )
    with _RENDER_SLOTS, _RENDER_SLOTS, cancellation_scope(lambda: True), pytest.raises(OperationCancelledError):
        ensure_preview(cid, START, end)
    preview = ensure_preview(cid, START, end)
    duration, width, height = core.probe_media(str(preview))
    assert (width, height) == (320, 180)
    assert duration == pytest.approx(4, abs=0.1)
    assert not list(preview.parent.glob("*.jpg"))
    with _RENDER_SLOTS, _RENDER_SLOTS, cancellation_scope(lambda: True):
        assert ensure_preview(cid, START, end) == preview


@pytest.mark.parametrize("mode", ["split", "blur"])
def test_room_layout_and_peak_cover_render_through_real_variants(temp_db: None, tmp_path: Path, mode: str) -> None:
    room_id, session_id, cid = _seed()
    source = tmp_path / "original.mp4"
    _video(source, "320x180", 4)
    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        assert room
        room.room_config_json = json.dumps(
            merge_room_config(room, {"portrait": {**SPLIT, "mode": mode, "hook": True, "cover": True, "karaoke": True}})
        )
        db.add(room)
        segment = RawSegment(
            session_id=session_id,
            seq=0,
            file_path=str(source),
            duration_s=4,
            start_ts=START,
            end_ts=START + timedelta(seconds=4),
        )
        db.add(segment)
        db.flush()
        db.add(
            Transcript(
                segment_id=segment.id,
                final_text="AB",
                words_json=json.dumps([{"w": "A", "start": 0.1, "end": 0.3}, {"w": "B", "start": 0.32, "end": 0.7}]),
            )
        )
    options = ClipOptions(loudnorm=False, subtitle=True, preset="ultrafast")
    output = tmp_path / "worker.mp4"
    media = core.render_clip_to_file(cid, output, options)
    assert (media["width"], media["height"]) == (1080, 1920)
    cover = _pixels(output.with_suffix(".jpg"))
    assert len(cover) == 1080 * 320 * 3
    assert any(r > 140 and g > 130 and b < 140 for r, g, b in zip(cover[0::3], cover[1::3], cover[2::3], strict=True))
    early = _pixels(output, 1)
    late = _pixels(output, 3.5)
    assert len(early) == len(late) == 1080 * 1920 * 3
    assert max(early[1 : 1080 * 300 * 3 : 3]) > 180 and max(late[1 : 1080 * 300 * 3 : 3]) < 40
    if mode == "split":
        assert late[0] > 190 and late[2] < 40 and late[-1] > 190 and late[-3] < 40
    else:
        assert late[0] > 100 and late[1080 * 3 - 1] > 100
    assert not options.vertical
    from app.pipeline.orchestrator import produce_clip

    progress: list[int] = []
    published = produce_clip(
        cid, render_variants=False, progress_callback=lambda value, _message: progress.append(value)
    )
    assert published and published.title and published.cover_path
    assert progress.count(20) == 1 and 92 not in progress
    assert resolve_storage_path(published.cover_path).is_file()
    draft = core.prepare_clip(cid, options)
    assert draft.variants and all(resolve_storage_path(v.file_path).is_file() for v in draft.variants)
    with get_session() as db:
        room = db.get(LiveRoom, room_id)
        assert room
        room.room_config_json = json.dumps(merge_room_config(room, {"portrait": {"hook": False}}))
        db.add(room)
    with get_session() as db, pytest.raises(ValueError, match="已改变"):
        publish_draft(db, draft)


@pytest.mark.parametrize("width", [5000, 1])
def test_mixed_sources_keep_per_segment_crop(tmp_path: Path, width: int) -> None:
    sources = [tmp_path / "a.mp4", tmp_path / "b.mp4"]
    for p, size in zip(sources, ("320x180", "180x320"), strict=True):
        _video(p, size, 1)
    playlist = tmp_path / "concat.txt"
    playlist.write_text("".join(f"file '{p.as_posix()}'\n" for p in sources), encoding="utf-8")
    options = ClipOptions(
        vertical=True,
        loudnorm=False,
        preset="ultrafast",
        portrait_mode="split",
        portrait_regions=((0, 0, width, 10000), (10000 - width, 0, width, 10000)),
    )
    target = tmp_path / "mixed.mp4"
    core._run_ffmpeg_clip(playlist, target, 0, 2, options, None)
    for t in (0.5, 1.5):
        rgb = _pixels(target, t)
        assert rgb[0] > 190 and rgb[2] < 40 and rgb[-1] > 190 and rgb[-3] < 40
