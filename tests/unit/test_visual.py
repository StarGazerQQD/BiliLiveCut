# ruff: noqa: D100
from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from app.accelerators import dispatcher
from app.accelerators.python_fallback import speedups_round2 as reference
from app.analysis.hotspot_detector import (
    HotspotDetector,
    SignalBucket,
    _pack_signal_buckets_soa,
    detect_segment_hotspots,
)
from app.analysis.visual import Change
from app.core.config import settings
from app.db.entities import LiveRoom, RawSegment, RecordingSession
from app.db.session import get_session

if TYPE_CHECKING:
    from pathlib import Path


def test_visual_delta_single_pass_and_dynamic_weights() -> None:
    raw = bytes(43200) * 2 + bytes([255, 200, 0]) * 14400
    for kernel in (dispatcher, reference):
        assert kernel.visual_deltas(raw) == [(0, 0, 0), (1, 455 / 765, 1)]
        with pytest.raises(ValueError, match="RGB"):
            kernel.visual_deltas(raw[:-1])
    start = datetime.now(UTC)
    buckets = [
        SignalBucket(
            start + timedelta(seconds=10 * i),
            start + timedelta(seconds=10 * i + 10),
            visual=Change(63, 1, 1, 0) if i == 6 else None,
            visual_offset_s=3 if i == 6 else None,
        )
        for i in range(10)
    ]
    args = (*_pack_signal_buckets_soa(buckets), 9, 2, 3, 0.55)
    visual = [b.visual.score if b.visual else None for b in buckets]
    for kernel in (dispatcher, reference):
        assert not kernel.detect_hotspot_ticks_soa(*args)
        with pytest.raises(ValueError, match="视觉"):
            kernel.detect_hotspot_ticks_soa(*args, visual=[0.0])
    expected = reference.detect_hotspot_ticks_soa(*args, visual=visual)
    assert expected and dispatcher.detect_hotspot_ticks_soa(*args, visual=visual) == expected
    detector = HotspotDetector()
    (draft,) = detector.detect(1, buckets)
    assert draft.peak_ts == start + timedelta(seconds=63)
    assert draft.evidence[0].type == "visual" and draft.semantic_confidence == 0
    assert draft.evidence_coverage == pytest.approx(0.3 / 1.3)


@pytest.mark.parametrize(("length", "clock", "cut"), [(100, 100.0, 90), (90, 90.2, 60)])
def test_silent_video_detects_bright_cut_across_batches(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, length: int, clock: float, cut: int
) -> None:
    start = datetime.now(UTC)
    with get_session() as db:
        db.add(LiveRoom(id=1, room_id=177, input_url="177"))
        db.flush()
        db.add(RecordingSession(id=1, room_id=1, started_at=start))
        db.flush()
        db.add(
            RawSegment(
                id=1,
                session_id=1,
                seq=1,
                file_path="raw/session_1/cut.mp4",
                duration_s=length,
                start_ts=start,
                end_ts=start + timedelta(seconds=clock),
            )
        )
    folder = tmp_path / "storage" / "raw" / "session_1"
    folder.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            settings.ffmpeg_path,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=black:s=160x90:r=2:d={length}",
            "-vf",
            f"drawbox=c=white:t=fill:enable='gte(t,{cut})'",
            "-c:v",
            "mpeg4",
            str(folder / "cut.mp4"),
        ],
        check=True,
        timeout=20,
    )
    assert detect_segment_hotspots(1) == []
    monkeypatch.setattr(settings, "hotspot_visual_enabled", True)
    (draft,) = detect_segment_hotspots(1)
    assert draft.evidence[0].type == "visual" and draft.evidence[0].metrics["light"] > 0.9
    assert draft.evidence[0].metrics["source_seconds"] == cut
    assert draft.semantic_confidence == 0
