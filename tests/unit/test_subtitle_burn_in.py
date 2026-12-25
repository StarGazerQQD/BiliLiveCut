"""Subtitle regressions cover transcript fallbacks and real FFmpeg pixels."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from sqlmodel import select

from app.clipping.core import (
    _build_srt,
    _render_single_variant,
    _run_ffmpeg_clip,
    _write_concat_list,
    produce_clip,
    render_clip_to_file,
)
from app.clipping.models import ClipOptions
from app.clipping.subtitles import styled_subtitles
from app.core.config import settings
from app.core.paths import resolve_storage_path
from app.db.entities import (
    ClipVariant,
    ClipVariantType,
    FinalClip,
    HighlightCandidate,
    HighlightEvent,
    IntroTemplate,
    RawSegment,
    RecordingSession,
    SubtitleTemplate,
    Transcript,
)
from app.db.session import get_session

_HAS_FFMPEG = shutil.which(settings.ffmpeg_path) is not None


def test_styled_subtitles_keep_columns_and_treat_transcript_as_plain_text() -> None:
    template = SubtitleTemplate(
        name="test",
        font_size=29,
        primary_color="&H00AAFFFF",
        bold=-1,
        italic=-1,
        underline=-1,
        strikeout=-1,
        scale_x=90,
        scale_y=110,
        spacing=3,
        angle=12.5,
        border_style=3,
        outline=1.5,
        shadow=3.5,
        alignment=9,
        margin_l=7,
        margin_r=8,
        margin_v=9,
        encoding=134,
        raw_style_line="Style: untrusted",
    )
    text = "{\\an1}A\\N\nDialogue: injected" + "B" * 150
    ass = styled_subtitles(template, [(0, 0.1, text)], 0.5, "Example")
    assert (
        "Style: Default,Example,29,&H00AAFFFF,&H000000FF,&H00000000,&H80000000,-1,-1,-1,-1,90,110,3,12.5,3,1.5,3.5,9,7,8,9,134"
        in ass
    )
    assert "untrusted" not in ass and "\\" not in ass and "{" not in ass
    assert ass.count("\nDialogue:") == 1 and "0:00:00.50" in ass and "B" * 150 in ass
    with pytest.raises(ValueError, match="字体"):
        styled_subtitles(template, [(0, 1, "text")], 1, "Bad\n[Events]")


def test_dense_estimated_subtitles_do_not_overlap_or_extend_past_clip(temp_db: None) -> None:
    segment = RawSegment(id=7, session_id=1, seq=0, file_path="segment.ts", duration_s=2)
    with get_session() as db:
        db.add(Transcript(segment_id=7, final_text="字" * 56, words_json="[]"))
    srt = _build_srt([segment], 0, 2)
    timings = [block.splitlines()[1] for block in srt.strip().split("\n\n")]
    assert timings == [
        "00:00:00,000 --> 00:00:00,500",
        "00:00:00,500 --> 00:00:01,000",
        "00:00:01,000 --> 00:00:01,500",
        "00:00:01,500 --> 00:00:02,000",
    ]


def test_vertical_ass_uses_output_canvas_without_modifying_template(temp_db: None, tmp_path: Path) -> None:
    from app.clipping.core import _write_subtitles

    segment = RawSegment(id=7, session_id=1, seq=0, file_path="segment.ts", duration_s=3)
    with get_session() as db:
        db.add(SubtitleTemplate(name="layout", is_default=True, play_res_x=1280, play_res_y=720))
        db.add(
            Transcript(
                segment_id=7,
                final_text="Hello world",
                words_json=json.dumps([{"w": "Hello", "start": 0, "end": 1}, {"w": "world", "start": 1, "end": 2}]),
            )
        )
    for vertical, width, height in ((True, 1080, 1920), (False, 1280, 720)):
        path = _write_subtitles(tmp_path, [segment], 0, 3, None, vertical=vertical)
        assert path is not None and path.suffix == ".ass"
        text = path.read_text(encoding="utf-8")
        assert f"PlayResX: {width}" in text and f"PlayResY: {height}" in text
        assert "Hello world" in text


def test_text_only_transcript_does_not_guess_subtitles_for_a_partial_window(temp_db: None) -> None:
    segment = RawSegment(id=7, session_id=1, seq=6, file_path="segment.ts", duration_s=12)
    with get_session() as db:
        db.add(Transcript(segment_id=7, final_text="跳过跳过跳过保留保留保留", words_json="[]"))
    assert _build_srt([segment], 6, 6) == ""


def test_timed_transcript_generates_subtitles_for_the_selected_window(temp_db: None) -> None:
    segment = RawSegment(id=7, session_id=1, seq=6, file_path="segment.ts", duration_s=12)
    with get_session() as db:
        db.add(
            Transcript(
                segment_id=7,
                final_text="跳过跳过跳过保留保留保留",
                words_json=json.dumps(
                    [{"w": "跳过跳过跳过", "start": 0, "end": 5}, {"w": "保留保留保留", "start": 6, "end": 12}]
                ),
            )
        )
    srt = _build_srt([segment], 6, 6)
    assert "保留保留保留" in srt and "跳过" not in srt
    assert "00:00:00,000 -->" in srt


def test_partial_clip_uses_only_contained_provider_sentences(temp_db: None) -> None:
    segment = RawSegment(id=7, session_id=1, seq=2, file_path="segment.ts", duration_s=12)
    timing = {
        "scope": "full_segment",
        "coordinate": "source_segment_seconds",
        "sentences": [{"text": "上句", "start": 4, "end": 7}, {"text": "保留", "start": 8, "end": 9}],
    }
    with get_session() as db:
        db.add(Transcript(segment_id=7, final_text="上句保留", auxiliary_json=json.dumps({"asr_timing": timing})))
    srt = _build_srt([segment], 6, 5)
    assert "上句" not in srt and "保留" in srt
    assert "00:00:02,000 --> 00:00:03,000" in srt


def test_precise_silent_window_does_not_fall_back_to_full_text(temp_db: None) -> None:
    segment = RawSegment(id=7, session_id=1, seq=0, file_path="segment.ts", duration_s=12)
    with get_session() as db:
        db.add(
            Transcript(
                segment_id=7,
                final_text="前面讲话",
                words_json=json.dumps([{"w": "前面讲话", "start": 0, "end": 2}]),
            )
        )
    assert _build_srt([segment], 6, 6) == ""


def test_cross_segment_subtitles_keep_local_timestamps(temp_db: None) -> None:
    segments = [
        RawSegment(id=7, session_id=1, seq=6, file_path="first.ts", duration_s=10),
        RawSegment(id=8, session_id=1, seq=7, file_path="second.ts", duration_s=10),
    ]
    with get_session() as db:
        for segment_id, start, end, content in [(7, 8, 9, "第一段"), (8, 1, 2, "第二段")]:
            db.add(
                Transcript(
                    segment_id=segment_id,
                    final_text=content,
                    words_json=json.dumps([{"w": content, "start": start, "end": end}]),
                )
            )
    srt = _build_srt(segments, 8, 5)
    assert "第一段" in srt and "第二段" in srt
    assert "00:00:00,000 --> 00:00:01,000" in srt
    assert "00:00:03,000 --> 00:00:04,000" in srt


def _make_black_ts(path: Path, duration: int = 3) -> None:
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=black:size=320x240:rate=15:duration={duration}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={duration}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )


def _gray_frame(path: Path, at_s: float, dimensions: tuple[int, int] = (320, 240)) -> bytes:
    pixels = subprocess.run(
        [
            settings.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            str(at_s),
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-pix_fmt",
            "gray",
            "-f",
            "rawvideo",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout
    assert len(pixels) == dimensions[0] * dimensions[1]
    return pixels


def _bright_pixels(path: Path, at_s: float, dimensions: tuple[int, int] = (320, 240)) -> int:
    return sum(value > 150 for value in _gray_frame(path, at_s, dimensions))


@pytest.mark.parametrize("variant", [False, True])
@pytest.mark.skipif(not _HAS_FFMPEG, reason="需要 FFmpeg")
def test_burn_in_survives_nonzero_cross_segment_cut_and_special_path(
    temp_db: None, tmp_path: Path, variant: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "clip_loudnorm", False)
    monkeypatch.setattr(settings, "clip_remove_silence", False)
    special = tmp_path / ("中文 it's [clip],semi;" + (r"\literal" if os.name == "posix" else ""))
    special.mkdir()
    segments = []
    for index in range(2):
        source = special / f"source{index}.ts"
        _make_black_ts(source)
        segments.append(RawSegment(session_id=1, seq=index, file_path=str(source), duration_s=3))
    concat = _write_concat_list(segments, special)
    subtitle = special / "字幕's.srt"
    subtitle.write_text(
        "1\n00:00:00,100 --> 00:00:00,700\n中文 HELLO\n\n2\n00:00:01,300 --> 00:00:02,400\n跨段 WORLD\n",
        encoding="utf-8",
    )
    output = special / "result.mp4"
    if variant:
        with get_session() as db:
            candidate = HighlightCandidate(
                session_id=1,
                peak_ts=datetime.now(UTC),
                start_ts=datetime.now(UTC),
                end_ts=datetime.now(UTC),
                dedup_hash="subtitle-variant",
            )
            db.add(candidate)
            db.flush()
            event = HighlightEvent(candidate_id=candidate.id, session_id=1)
            db.add(event)
            db.flush()
            db.add(ClipVariant(event_id=event.id, variant_type=ClipVariantType.SUBTITLED))
            clip = FinalClip(candidate_id=candidate.id, file_path=str(output))
        monkeypatch.setattr(settings, "clip_vertical", True)
        _render_single_variant(
            concat,
            output,
            2,
            3,
            crf=20,
            preset="ultrafast",
            audio_bitrate="160k",
            subtitle=True,
            srt_path=subtitle,
            variant_type=ClipVariantType.SUBTITLED,
            clip=clip,
            options=ClipOptions(loudnorm=False, vertical=False, subtitle=True, preset="ultrafast"),
        )
    else:
        _run_ffmpeg_clip(
            concat,
            output,
            2,
            3,
            ClipOptions(loudnorm=False, subtitle=True, preset="ultrafast"),
            subtitle,
        )
    assert _bright_pixels(output, 0.3) > 20
    assert _bright_pixels(output, 0.9) == 0
    assert _bright_pixels(output, 1.6) > 20


@pytest.mark.skipif(not _HAS_FFMPEG, reason="需要 FFmpeg")
@pytest.mark.parametrize(
    "transcript_mode,with_intro,with_outro,styled",
    [
        ("words", False, False, False),
        ("absent", False, False, False),
        ("silent", False, False, False),
        ("words", True, False, False),
        ("words", False, True, False),
        ("words", True, True, False),
        ("words", True, True, True),
    ],
)
def test_clean_main_and_subtitled_counterpart_share_covering_segments(
    temp_db: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transcript_mode: str,
    with_intro: bool,
    with_outro: bool,
    styled: bool,
) -> None:
    monkeypatch.setattr(settings, "clip_loudnorm", False)
    monkeypatch.setattr(settings, "clip_remove_silence", False)
    source = tmp_path / "second.ts"
    _make_black_ts(source, 4)
    base = datetime(2026, 10, 8, tzinfo=UTC)
    with get_session() as db:
        if styled:
            db.add(
                SubtitleTemplate(
                    name="top",
                    is_default=True,
                    font_name="Arial",
                    font_size=32,
                    alignment=8,
                    play_res_x=320,
                    play_res_y=240,
                )
            )
        if with_intro or with_outro:
            db.add(
                IntroTemplate(
                    name="intro",
                    is_default=True,
                    intro_text="INTRO",
                    intro_duration_s=1,
                    intro_font_name="Arial",
                    intro_enabled=with_intro,
                    outro_enabled=with_outro,
                    outro_text="END",
                    outro_font_name="Arial",
                    outro_duration_s=1,
                )
            )
        session = RecordingSession(room_id=1, started_at=base)
        db.add(session)
        db.flush()
        earlier = RawSegment(
            session_id=session.id,
            seq=0,
            file_path="not-in-this-cut.ts",
            duration_s=60,
            start_ts=base,
            end_ts=base + timedelta(seconds=60),
        )
        current = RawSegment(
            session_id=session.id,
            seq=1,
            file_path=str(source),
            duration_s=4,
            start_ts=base + timedelta(seconds=60),
            end_ts=base + timedelta(seconds=64),
        )
        db.add_all([earlier, current])
        db.flush()
        db.add(Transcript(segment_id=earlier.id, final_text="wrong earlier text", words_json="[]"))
        if transcript_mode != "absent":
            start, end = (1.1, 2.5) if transcript_mode == "words" else (0.0, 0.5)
            db.add(
                Transcript(
                    segment_id=current.id,
                    final_text="correct local text",
                    words_json=json.dumps([{"w": "CORRECT", "start": start, "end": end}]),
                )
            )
        candidate = HighlightCandidate(
            session_id=session.id,
            peak_ts=base + timedelta(seconds=62),
            start_ts=base + timedelta(seconds=61),
            end_ts=base + timedelta(seconds=63),
            dedup_hash="counterpart-local-timeline",
        )
        db.add(candidate)
        db.flush()
        db.add(HighlightEvent(candidate_id=candidate.id, session_id=session.id))
        candidate_id = candidate.id
    assert candidate_id is not None
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    subtitles: list[str] = []

    def capture(progress: int, _message: str) -> None:
        if progress == 65:
            name = "sub.ass" if styled else "sub.srt"
            subtitles.extend(path.read_text(encoding="utf-8") for path in tmp_path.glob(f"blc_clip_*/{name}"))

    clip = produce_clip(
        candidate_id, ClipOptions(loudnorm=False, subtitle=False, preset="ultrafast"), progress_callback=capture
    )
    clip_path = resolve_storage_path(clip.file_path)
    subtitle_file = clip_path.with_suffix(".srt")
    assert not subtitle_file.exists()
    assert not clip_path.with_name(f"{clip_path.stem}_concat.txt").exists()
    assert not list(tmp_path.glob("blc_clip_*"))
    if transcript_mode != "words":
        assert not subtitles
        with get_session() as db:
            variants = db.exec(select(ClipVariant)).all()
            assert variants and all(not item.has_subtitles for item in variants)
            assert not any(item.variant_type == ClipVariantType.SUBTITLED for item in variants)
        assert not clip_path.with_stem(f"{clip_path.stem}_subtitled").exists()
        return
    assert len(subtitles) == 1 and "CORRECT" in subtitles[0]
    assert "wrong" not in subtitles[0]
    at_s = 1.4 if with_intro else 0.4
    assert _bright_pixels(clip_path, at_s) == 0
    with get_session() as db:
        counterpart = db.exec(select(ClipVariant).where(ClipVariant.variant_type == ClipVariantType.SUBTITLED)).one()
        assert counterpart.has_subtitles is True
        counterpart_path = resolve_storage_path(counterpart.file_path)
        assert counterpart_path.is_file()
        assert _bright_pixels(counterpart_path, at_s) > 20
        if styled:
            pixels = _gray_frame(counterpart_path, at_s)
            assert max(pixels[: 320 * 120]) > 150 and max(pixels[320 * 120 :]) < 150
        duration = 2 + int(with_intro) + int(with_outro)
        assert counterpart.duration_s == pytest.approx(duration, abs=0.15)
        if with_intro and not with_outro:
            # 25 帧片头接 30 帧正文，逐个复核实际展示时间，不能靠补音或复制尾帧通过。
            outputs = [clip_path, *(resolve_storage_path(v.file_path) for v in db.exec(select(ClipVariant)).all())]
            for path in outputs:
                packets = subprocess.run(
                    [
                        settings.ffprobe_path,
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-show_entries",
                        "packet=pts_time:stream=duration",
                        "-of",
                        "json",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
                probe = json.loads(packets.stdout)
                times = sorted(float(row["pts_time"]) for row in probe["packets"])
                expected = [i / 25 for i in range(25)] + [1 + i / 15 for i in range(30)]
                assert times == pytest.approx(expected, abs=0.001)
                assert float(probe["streams"][0]["duration"]) >= 2.9
        if with_outro:
            assert _bright_pixels(counterpart_path, duration - 0.5) > 20
            # 48 像素字号的片尾在 4:3 成片上仍应清晰，避免先画到宽屏卡片再整体缩小。
            frame = _gray_frame(counterpart_path, duration - 0.5)
            bright_rows = {index // 320 for index, value in enumerate(frame) if value > 150}
            assert len(bright_rows) >= 20
    if with_intro or with_outro:
        assert clip.duration_s == pytest.approx(duration, abs=0.15)
        if with_intro:
            assert _bright_pixels(clip_path, 0.4) > 20
        if with_outro:
            assert _bright_pixels(clip_path, duration - 0.5) > 20
        output = tmp_path / "compute.mp4"
        result = render_clip_to_file(
            candidate_id, output, ClipOptions(loudnorm=False, subtitle=True, preset="ultrafast")
        )
        assert result["duration_s"] == pytest.approx(duration, abs=0.15)
        assert result["peak_rel"] == pytest.approx(1 + int(with_intro), abs=0.1)
        assert _bright_pixels(output, at_s) > 20
        if styled:
            pixels = _gray_frame(output, at_s)
            assert max(pixels[: 320 * 120]) > 150 and max(pixels[320 * 120 :]) < 150
        if with_outro:
            assert _bright_pixels(output, duration - 0.5) > 20


@pytest.mark.parametrize("with_intro,vertical", [(False, False), (True, False), (False, True)])
def test_danmaku_and_asr_share_cross_segment_timeline_in_all_render_paths(
    temp_db: None, tmp_path: Path, with_intro: bool, vertical: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.db.entities import Danmaku

    special = tmp_path / "弹幕 it's [safe],semi;"
    special.mkdir()
    base = datetime(2026, 10, 12, tzinfo=UTC)
    with get_session() as db:
        recording = RecordingSession(room_id=1, started_at=base)
        db.add(recording)
        db.flush()
        assert recording.id is not None
        for seq in range(2):
            source = special / f"part{seq}.ts"
            _make_black_ts(source)
            segment = RawSegment(
                session_id=recording.id,
                seq=seq,
                file_path=str(source),
                duration_s=3,
                start_ts=base + timedelta(seconds=3 * seq),
                end_ts=base + timedelta(seconds=3 * (seq + 1)),
            )
            db.add(segment)
            db.flush()
            if seq == 1:
                db.add(
                    Transcript(
                        segment_id=segment.id,
                        final_text="ASR WORDS",
                        words_json=json.dumps([{"w": "ASR WORDS", "start": 0.5, "end": 1.0}]),
                    )
                )
        db.add(Danmaku(session_id=recording.id, room_id=1, ts=base + timedelta(seconds=2.2), content="DANMAKU"))
        candidate = HighlightCandidate(
            session_id=recording.id,
            peak_ts=base + timedelta(seconds=3),
            start_ts=base + timedelta(seconds=2),
            end_ts=base + timedelta(seconds=5),
            dedup_hash="danmaku-render-paths",
        )
        db.add(candidate)
        db.flush()
        candidate_id = candidate.id
        db.add(HighlightEvent(candidate_id=candidate_id, session_id=recording.id))
        if with_intro:
            db.add(
                IntroTemplate(
                    name="intro",
                    is_default=True,
                    intro_text="INTRO",
                    intro_duration_s=1,
                    intro_font_name="Arial",
                    outro_enabled=False,
                )
            )
    assert candidate_id is not None
    options = ClipOptions(
        vertical=vertical,
        loudnorm=False,
        subtitle=True,
        danmaku=True,
        danmaku_mode="top",
        danmaku_font_size=96,
        danmaku_duration_s=2,
        danmaku_opacity=1,
        preset="ultrafast",
    )
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    overlays: list[str] = []

    def capture(progress: int, _message: str) -> None:
        if progress == 65:
            overlays.extend(path.read_text(encoding="utf-8") for path in tmp_path.glob("blc_clip_*/danmaku.ass"))

    clip = produce_clip(candidate_id, options, progress_callback=capture)
    offset = 1 if with_intro else 0
    dimensions = (1080, 1920) if vertical else (320, 240)
    assert (clip.width, clip.height) == dimensions
    assert clip.duration_s == pytest.approx(3 + offset, abs=0.15)
    ass = resolve_storage_path(clip.file_path).with_suffix(".ass")
    assert not ass.exists()
    assert not list(tmp_path.glob("blc_clip_*"))
    assert len(overlays) == 1 and "0:00:00.20,0:00:02.20" in overlays[0]
    with get_session() as db:
        variants = db.exec(select(ClipVariant).where(ClipVariant.file_path != None)).all()  # noqa: E711
    assert {item.variant_type for item in variants} == {
        ClipVariantType.SINGLE,
        ClipVariantType.SUBTITLED,
        ClipVariantType.ARCHIVE,
        ClipVariantType.COMPRESSED,
        ClipVariantType.NO_SUBTITLES,
    }
    assert len({item.file_path for item in variants}) == 4
    for item in variants:
        assert item.render_status == "done"
        video = resolve_storage_path(item.file_path)
        assert _bright_pixels(video, 0.7 + offset, dimensions) > 30
        assert _bright_pixels(video, 2.7 + offset, dimensions) == 0
        if item.variant_type == ClipVariantType.NO_SUBTITLES:
            assert item.has_subtitles is False
        else:
            assert _bright_pixels(video, 1.7 + offset, dimensions) > _bright_pixels(video, 0.7 + offset, dimensions)
    computed = special / "compute.mp4"
    result = render_clip_to_file(candidate_id, computed, options)
    assert result["duration_s"] == pytest.approx(3 + offset, abs=0.15)
    assert _bright_pixels(computed, 0.7 + offset, dimensions) > 30
    assert _bright_pixels(computed, 2.7 + offset, dimensions) == 0


@pytest.mark.parametrize("mode", ["scroll", "top", "bottom"])
def test_real_ass_filter_handles_modes_and_special_paths(
    temp_db: None, tmp_path: Path, mode: Literal["scroll", "top", "bottom"]
) -> None:
    from app.clipping.danmaku import write_danmaku_ass
    from app.db.entities import Danmaku

    special = tmp_path / "中文 it's [clip],semi;"
    special.mkdir()
    source = special / "source.ts"
    _make_black_ts(source)
    concat = _write_concat_list([RawSegment(session_id=1, seq=0, file_path=str(source))], special)
    base = datetime(2026, 10, 12, tzinfo=UTC)
    with get_session() as db:
        db.add(Danmaku(session_id=1, room_id=1, ts=base, content="HELLO"))
    options = ClipOptions(loudnorm=False, danmaku=True, danmaku_font_size=96, danmaku_duration_s=2, preset="ultrafast")
    options.danmaku_mode = mode
    path = write_danmaku_ass(1, base, 3, 320, 240, options, special / "弹幕's.ass")
    assert path is not None
    output = special / "visible.mp4"
    _run_ffmpeg_clip(concat, output, 0, 3, options, None, danmaku_path=path)
    assert _bright_pixels(output, 1) > 30
    assert _bright_pixels(output, 2.7) == 0
