# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import numpy as np
import pytest

from app.analysis.editorial_contracts import EvidenceDetail, TimeRange
from app.analysis.editorial_evidence import _window_words
from app.analysis.speaker_turns import clip_turns, speaker_at, stored_turns
from app.analysis.transcription import speakers, vad
from app.analysis.transcription.models import ASRTranscriptResult, Word
from app.analysis.transcription.speakers import SpeakerClusters, speaker_identity, supply_speakers
from app.analysis.transcription.timing import asr_timing
from app.clipping.core import _subtitle_content
from app.core.cancellation import OperationCancelledError, cancellation_scope
from app.core.process_control import ProcessCancelledError, ProcessShutdownError
from app.db.entities import RawSegment, Transcript
from app.db.session import get_session
from app.models import optional_assets
from app.recording.source_location import SourceSection
from app.web.routers.review_router import _candidate_transcript

if TYPE_CHECKING:
    from pathlib import Path

    from numpy.typing import NDArray


def test_profile_cache_is_per_engine_and_invalidates_replaced_audio(pcm_wav: Path) -> None:
    calls = 0

    def measure(samples: NDArray[np.float32]) -> list[tuple[int, int, speakers.Vector]]:
        nonlocal calls
        calls += 1
        return [(0, len(samples), {"samples": float(len(samples))})]

    read = speakers._profile_reader(measure)
    original = optional_assets.stamp(pcm_wav)
    values = read(pcm_wav, original)
    assert values == ({"samples": 133376.0},)
    assert read(pcm_wav, original) is values and calls == 1
    assert speakers._profile_reader(measure)(pcm_wav, original) == values and calls == 2
    moved = pcm_wav.rename(pcm_wav.with_suffix(".old"))
    shutil.copyfile(moved, pcm_wav)
    updated = optional_assets.stamp(pcm_wav)
    assert updated != original
    with cancellation_scope(lambda: True), pytest.raises(OperationCancelledError):
        read(pcm_wav, updated)
    assert read(pcm_wav, updated) == values and calls == 4
    with pytest.raises(ValueError, match="读取期间"):
        speakers._profile_reader(measure)(pcm_wav, original)


def test_concurrent_loading_shares_one_onnx_session_and_wait_is_cancellable(monkeypatch: pytest.MonkeyPatch) -> None:
    # 使用依赖自带的真实 ONNX 文件，只验证会话创建，不对样音作身份判断。
    path = vad._silero_sequence_onnx_path().resolve()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(optional_assets, "SPEAKER_FILES", {path.name: (path.stat().st_size, digest)})
    monkeypatch.setattr(speakers, "_MODEL", path.name)
    ready = threading.Barrier(3)

    def load() -> object:
        ready.wait(timeout=10)
        return speakers._resources(path.parent, None)[0]

    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            models = [pool.submit(load) for _ in range(3)]
            assert len({id(item.result(timeout=30)) for item in models}) == 1
        with speakers._RESOURCE_LOCK, cancellation_scope(lambda: True), pytest.raises(OperationCancelledError):
            speakers._resources(path.parent, None)
    finally:
        speakers._engine.cache_clear()


def test_speaker_lookup_preserves_half_coverage_gaps_and_touching_boundaries() -> None:
    turns = clip_turns(
        [
            {"start": 0, "end": 1, "speaker": "host"},
            {"start": 1, "end": 2, "speaker": "guest_1"},
            {"start": 4, "end": 5, "speaker": "guest_1"},
        ],
        0,
        5,
    )
    assert speaker_at(turns, 4, 5) == "guest_1"
    assert speaker_at(turns, 1, 5) == "guest_1"
    assert speaker_at(turns, 1, 3.01) is None
    assert speaker_at(turns, 0, 1) == "host"
    assert speaker_at(turns, 0, 1.01) is None
    assert speaker_at(turns, 2, 4) is None
    assert speaker_at(turns, 5, 6) is None
    assert speaker_at([], 0, 1) is None


def test_ambiguous_profiles_and_bounded_anonymous_clusters() -> None:
    voice = {"0": 1.0}
    assert SpeakerClusters([("host", voice), ("game_audio", voice)]).identify(voice) is None
    groups = SpeakerClusters([("host", voice), ("game_audio", {"1": 1.0})])
    assert groups.identify(voice) == "host"
    assert groups.identify({"1": 2.0}) == "game_audio"
    assert groups.identify({"0": 0.5, "9": 0.866}) is None
    for n in range(1, 9):
        assert groups.identify({str(n + 1): 1.0}) == f"guest_{n}"
    assert groups.identify({"2": 2.0}) == "guest_1"
    assert groups.identify({"99": 1.0}) is None


def test_dense_profiles_preserve_role_maximum_thresholds_and_guest_snapshot() -> None:
    basis = np.eye(192, dtype=np.float32)
    groups = SpeakerClusters([("host", basis[0]), ("host", basis[1]), ("game_audio", basis[2])])
    assert groups.identify(basis[1]) == "host"
    assert groups.identify(basis[1] + basis[0]) == "host"
    assert groups.identify(basis[1] + basis[2]) is None
    for score, expected in ((0.550001, "host"), (0.549999, None), (0.380001, None), (0.379999, "guest_1")):
        sample = basis[0] * score + basis[3] * np.sqrt(1 - score**2)
        assert groups.identify(sample.astype(np.float32)) == expected
    guest = basis[4].copy()
    assert groups.identify(guest) == "guest_2"
    guest[:] = 0
    assert groups.identify(basis[4]) == "guest_2"
    for invalid in (basis[0, 1:], basis[0:1], np.full(192, np.nan, dtype=np.float32)):
        with pytest.raises(ValueError, match="声纹"):
            groups.identify(invalid)


def test_in_process_vocabulary_keeps_room_profiles_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.analysis.transcription.pipeline import ASRPipeline

    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    base = ASRPipeline()
    host = base.with_aliases({}, speaker_room=18)
    game = base.with_aliases({}, speaker_room=19)
    for room, role in ((18, "host"), (19, "game_audio")):
        folder = tmp_path / "speaker_profiles" / f"bilibili-{room}" / role
        folder.mkdir(parents=True)
        (folder / "a.wav").touch()
    assert [role for role, _ in speakers._references(host.speaker_room)] == ["host"]
    assert [role for role, _ in speakers._references(game.speaker_room)] == ["game_audio"]
    assert base.speaker_room is None and not speakers._references(base.speaker_room)


@pytest.mark.parametrize("signal", [ProcessCancelledError, ProcessShutdownError])
def test_speaker_interruption_preserves_original_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signal: type[ProcessCancelledError]
) -> None:
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    (tmp_path / "campplus").mkdir()
    interruption = signal("媒体命令中断")

    def interrupted() -> bool:
        raise interruption

    result = ASRTranscriptResult("原文")
    with cancellation_scope(interrupted), pytest.raises(signal) as caught:
        supply_speakers(result, "unused", None, None)
    assert caught.value is interruption
    assert result.text == "原文" and "speaker_status" not in result.metadata


def test_speaker_assets_missing_and_room_scoped_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    result = ASRTranscriptResult("文字")
    supply_speakers(result, "unused", None, 18)
    assert result.text == "文字" and result.metadata == {"speaker_status": "missing"}
    root = tmp_path / "campplus"
    root.mkdir()
    (root / "campplus_zh.onnx").touch()
    first, other = speaker_identity(18), speaker_identity(19)
    profile = tmp_path / "speaker_profiles" / "bilibili-18" / "host"
    profile.mkdir(parents=True)
    (profile / "a.wav").touch()
    assert speaker_identity(18) != first
    assert speaker_identity(19) == other


def test_hotspot_maps_speakers_once_and_discards_untrusted_properties() -> None:
    result = ASRTranscriptResult("测试", aligned_words=[Word("测试", 1.0, 2.0)])
    result.metadata["speakers"] = [
        {"speaker": "host", "start": 0, "end": 3, "vector": [1.0]},
        {"speaker": "untrusted", "start": 3, "end": 4},
    ]
    timing, words = asr_timing(result, "hotspot_window", 7, 11)
    assert timing["speakers"] == [{"speaker": "host", "start": 7, "end": 10}]
    raw = {
        "type": "asr",
        "start_ts": "1970-01-01T00:00:27+00:00",
        "detail": {"start_offset_s": 7, "end_offset_s": 11, "asr_timing": {**timing, "words": words}},
    }
    bounds = TimeRange(start_s=28, end_s=29)
    value = _window_words(raw, 0, bounds, bounds)
    assert value and value[0] == "测试"
    assert EvidenceDetail(speaker_turns=value[2]).model_dump()["speaker_turns"] == [
        {"speaker": "host", "start_s": 28, "end_s": 29}
    ]
    assert "speaker_turns" not in EvidenceDetail().model_dump()
    assert clip_turns(timing["speakers"] * 2, 0, 10) == []


def test_saved_roles_visible_on_reopening_review_and_in_relative_ass(temp_db: None) -> None:
    origin = datetime(2026, 1, 1, tzinfo=UTC)
    segment = RawSegment(id=7, session_id=1, seq=0, file_path="segment.ts", duration_s=5, start_ts=origin)
    auxiliary = json.dumps(
        {
            "asr_timing": {
                "coordinate": "source_segment_seconds",
                "speakers": [{"speaker": "host", "start": 0, "end": 2}, {"speaker": "guest_1", "start": 2, "end": 4}],
            }
        }
    )
    words = [{"w": "甲", "start": 1, "end": 2}, {"w": "乙", "start": 2, "end": 3}]
    assert speaker_at(stored_turns(auxiliary), 1, 3) is None
    with get_session() as db:
        db.add(Transcript(segment_id=7, final_text="甲乙", words_json=json.dumps(words), auxiliary_json=auxiliary))
    with get_session() as db:
        result = _candidate_transcript(
            db, [SourceSection(segment, 1, 3)], origin + timedelta(seconds=1), origin + timedelta(seconds=3)
        )
    assert result and result["speaker_turns"] == [
        {"speaker": "host", "label": "主播", "segment_id": 7, "start": 0, "end": 1},
        {"speaker": "guest_1", "label": "说话人1", "segment_id": 7, "start": 1, "end": 2},
    ]
    name, ass = _subtitle_content([segment], 1, 2, None, styled=True)
    assert name == "sub.ass" and "【主播】甲" in ass and "【说话人1】乙" in ass
    assert ass.count("Dialogue:") == 2 and r"\k" not in ass and ass.count(r"\1c&") == 2
    _, vertical = _subtitle_content([segment], 1, 2, None, styled=True, vertical=True, karaoke=True)
    assert "PlayResY: 1920" in vertical and vertical.count(r"\k") == 2
    _, plain = _subtitle_content([segment], 1, 2, None, styled=False)
    assert "主播" not in plain and "甲乙" in plain
