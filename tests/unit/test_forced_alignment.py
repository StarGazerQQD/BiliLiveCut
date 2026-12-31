from __future__ import annotations

import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pytest

from app.accelerators import dispatcher
from app.analysis.speaker_turns import stored_turns
from app.analysis.transcription.forced_alignment import (
    _bbpe,
    _collect_scores,
    _ctc_path,
    align_scores,
    align_text,
    alignment_text,
    supply_words,
)
from app.analysis.transcription.models import ASRSegmentResult, ASRTranscriptResult, Word, transcript_from_payload
from app.analysis.transcription.timing import asr_timing
from app.commands.doctor import _report_asr
from app.core.cancellation import cancellation_scope
from app.core.config import Settings, settings
from app.core.process_control import ProcessCancelledError, ProcessShutdownError
from app.core.resource_budget import background_task_cost
from app.db.entities import LiveRoom, RawSegment, RecordingSession, Transcript
from app.db.session import get_session
from app.models import optional_assets
from app.models.optional_assets import alignment_identity, verify_ctc
from app.web.services.transcripts import TranscriptRetranscribeConflict, correct_transcript, list_transcripts

if TYPE_CHECKING:
    from types import FrameType

    from numpy.typing import NDArray
    from pytest import MonkeyPatch


def _scores(*columns: int) -> NDArray[np.float32]:
    values = np.full((len(columns), 7), -18, dtype=np.float32)
    values[np.arange(len(columns)), columns] = 0
    return values


def test_emission_blocks_share_one_read_only_buffer_for_alignment() -> None:
    values = np.full((17, 2000), -18.0, dtype=np.float32)
    values[:16, 6] = 0
    values[16, 8] = 0
    blocks = [values[:16, ::2], values[16:, ::2]]
    scores = _collect_scores(blocks, 17)
    assert isinstance(scores.base, bytes) and len(scores.base) == scores.nbytes
    assert scores.flags.c_contiguous and not scores.flags.writeable
    np.testing.assert_array_equal(scores, values[:, ::2])
    assert align_scores("AB", scores, 0.68, lambda s: [3 if s == "A" else 4]).ends == (0.68,)
    with pytest.raises(ValueError, match="帧数"):
        _collect_scores(blocks, 18)
    with pytest.raises(ValueError, match="矩阵无效"):
        _collect_scores([values], 17)
    values[0, 0] = np.nan
    with pytest.raises(ValueError, match="矩阵无效"):
        _collect_scores(blocks, 17)


def test_ctc_reads_only_the_selected_rows_and_validates_unreachable_columns() -> None:
    raw = _scores(6, 3, 4, 5).tobytes()
    view = np.frombuffer(raw, dtype=np.float32).reshape(-1, 7)[1:3]
    for matrix in (view, view.copy(), view.astype(">f4"), view[::-1].copy()[::-1]):
        assert align_scores("AB", matrix, 0.08, lambda s: [3 if s == "A" else 4]).ends == (0.08,)
    bad = np.zeros((257, 7), dtype=np.float32)
    bad[-1, -1] = np.inf
    with pytest.raises(ValueError, match="发射矩阵"):
        align_scores("A", bad, 11, lambda _: [3])
    if dispatcher.get_backend() == "Rust":
        native = dispatcher.require_native_backend()
        assert native.ctc_path(raw, 7, [3, 4], view) == [0, 1, 1, 2]
        for other in (view[::-1], view.copy(), view.view("i4"), view.reshape(-1), view[:, :6], view.view(">f4")):
            with pytest.raises(ValueError):
                native.ctc_path(raw, 7, [3], other)
        with pytest.raises(ValueError):
            native.ctc_path(bytes(len(raw)), 7, [3], view)


def test_alignment_repeated_characters_subwords_and_punctuation() -> None:
    assert "".join(_bbpe(b) for b in "的".encode()) == "ƎĽĥ"
    values = _scores(0, 3, 3, 0, 3, 4, 5, 0)
    aligned = align_scores("「的的，呀！」", values, 0.32, lambda x: [3] if x == "ƎĽĥ" else [4, 5])
    assert aligned.rows() == [
        {"w": "「的", "start": 0.04, "end": 0.12},
        {"w": "的，", "start": 0.16, "end": 0.2},
        {"w": "呀！」", "start": 0.2, "end": 0.28},
    ]


def test_mixed_words_keep_numbers_and_acronyms_together() -> None:
    values = _scores(3, 4, 5, 6, 5, 6, 3, 4)
    ids = {"B": 3, "2": 5, "0": 6, "6": 6, "A": 3, "I": 4}
    result = align_scores("B站2026 AI", values, 0.32, lambda x: [ids.get(x, 4)])
    assert [word.word for word in result.words] == ["B", "站", "2026 ", "AI"]
    assert result.words[2].start == 0.08 and result.words[2].end == 0.24


def test_uncertain_token_cannot_borrow_confidence_from_its_neighbors() -> None:
    values = _scores(3, 4, 5, 6)
    values[2, 5] = np.log(0.002)
    values[2, 0] = np.log(0.998)
    assert align_scores("A B C D", values, 0.16, lambda x: [ord(x) - 62]).status == "unmatched"


def test_native_ctc_agrees_with_python_with_repetitions_blanks_and_ties() -> None:
    if dispatcher.get_backend() != "Rust":
        return
    native = dispatcher.require_native_backend()
    rng = np.random.default_rng(721)
    for n in (1, 2, 8, 70, 768):
        labels = rng.integers(3, 7, n).tolist()
        matrix = _scores(*(k for t in labels for k in (0, t, t)))
        for scores in (
            matrix,
            np.zeros_like(matrix),
            matrix[::-1].copy(),
            rng.uniform(-10, 0, matrix.shape).astype("f"),
        ):
            actual = native.ctc_path(scores.tobytes(), 7, labels)
            assert list(zip(actual[::2], actual[1::2], strict=True)) == _ctc_path(scores, labels)
    for raw, dim, tokens in [
        (b"", 0, [3]),
        (b"x", 7, [4]),
        (_scores(3).tobytes(), 7, [7]),
        (_scores(3).tobytes(), 7, [0]),
    ]:
        with pytest.raises(ValueError):
            native.ctc_path(raw, dim, tokens)


def test_alignment_refuses_repeats_without_blank_silence_unsupported_and_low_scores() -> None:
    assert align_scores("的的", _scores(3, 3), 0.08, lambda _: [3]).status == "unmatched"
    assert align_scores("的", _scores(0, 0, 0), 0.12, lambda _: [3]).status == "unmatched"
    assert align_scores("的", _scores(4, 4), 0.08, lambda _: [3]).words == ()
    assert align_scores("的", np.full((2, 7), -3.0, dtype=np.float32), 0.08, lambda _: [3]).words == ()
    for text in ("？", "あ", "你好あ", "🛸", "～+￥🛸"):
        assert align_scores(text, _scores(3, 4), 0.08, lambda _: [3]).status == "unsupported"
    with pytest.raises(ValueError, match="发射矩阵"):
        align_scores("你", np.full((1, 7), np.nan, dtype=np.float32), 0.04, lambda _: [3])


def test_symbols_and_fullwidth_spelling_retain_original_subtitle_text() -> None:
    zero = "".join(_bbpe(b) for b in "零".encode())
    labels = {"B": 3, "2": 4, zero: 5, "A": 6}
    text = "～Ｂ２+〇＝￥🛸❤️\u200dＡ°"
    result = align_scores(text, _scores(3, 4, 5, 6), 0.16, lambda token: [labels[token]])
    assert result.parts == ("～Ｂ２+", "〇＝￥🛸❤️\u200d", "Ａ°")
    assert "".join(result.parts) == text
    assert result.starts == (0, 0.08, 0.12)
    first = "".join(_bbpe(b) for b in "你".encode())
    mixed = align_scores("你好🛸", _scores(3, 4), 0.08, lambda s: [3 if s == first else 4])
    assert mixed.parts == ("你", "好🛸")


def test_subtitle_rows_only_clip_short_overhang_without_losing_a_word() -> None:
    result = align_scores("AB", _scores(3, 4), 0.08, lambda s: [3 if s == "A" else 4])
    assert result.subtitle_rows(0.04) == [{"w": "AB", "start": 0, "end": 0.04}]
    assert result.rows()[0]["end"] == 0.08
    separate = align_scores("A B", _scores(3, 4), 0.08, lambda s: [3 if s == "A" else 4])
    assert separate.subtitle_rows(0.04) is None
    long_word = align_scores("A", _scores(*([3] * 25)), 1, lambda _: [3])
    assert long_word.subtitle_rows(0.5) == [{"w": "A", "start": 0, "end": 0.5}]
    assert long_word.subtitle_rows(0.499) is None


@pytest.mark.parametrize("window", [True, False])
def test_alignment_follows_room_spelling_without_rewriting_the_recognition(window: bool) -> None:
    original = ASRTranscriptResult(text="原始结果", final_text=" b站小明同学 ")
    target = alignment_text(original, {"b站": "B站", "小明同学": "A"}, window=window)
    assert target == ("B站A" if window else " B站A ")
    assert original.text == "原始结果" and original.final_text == " b站小明同学 "
    aligned = align_scores(target, _scores(3, 4, 5), 0.12, lambda x: [{"B": 3, "A": 5}.get(x, 4)])
    original.aligned_words = list(aligned.words)
    result = transcript_from_payload(asdict(original))
    timing, words = asr_timing(result, "hotspot_window" if window else "full_segment", 2, 2.12, text=target)
    assert timing["precision"] == "word"
    assert "".join(str(row["w"]) for row in words) == target
    assert words[0]["start"] == 2 and words[-1]["end"] == 2.12


def test_hotspot_and_ipc_only_apply_to_the_aligned_text() -> None:
    current = ASRTranscriptResult(text="甲乙", aligned_words=[Word("甲", 0, 0.04), Word("乙", 0.08, 0.12)])
    result = transcript_from_payload(asdict(current))
    timing, words = asr_timing(result, "hotspot_window", 8.0, 8.2)
    assert timing["precision"] == "word" and len(words) == 2
    assert words[1]["start"] == pytest.approx(8.08)
    changed, words = asr_timing(result, "full_segment", 0, 1, text="甲丙")
    assert not words and changed["precision"] != "word"
    assert result.metadata["forced_alignment"]["status"] == "changed"


def test_hotspot_end_rounding_retains_the_last_word_without_exceeding_the_window() -> None:
    result = ASRTranscriptResult(text="甲乙", aligned_words=[Word("甲", 0, 1), Word("乙", 1, 2.2)])
    timing, words = asr_timing(result, "hotspot_window", 1.1, 3.3)
    assert words[-1]["end"] == 3.3 and timing["precision"] == "word"
    result.aligned_words = [Word("甲", 0, 2.2), Word("乙", 2.2, 2.2000001)]
    timing, words = asr_timing(result, "hotspot_window", 1.1, 3.3)
    assert not words and timing["precision"] != "word"


def test_alignment_checkpoint_tracks_available_optional_packages(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(optional_assets, "CTC_DEPS", ("wave",))
    before = alignment_identity()
    monkeypatch.setitem(sys.modules, "wave", None)
    assert alignment_identity() != before


def test_alignment_refuses_an_oversized_vocabulary_before_dispatch() -> None:
    with pytest.raises(ValueError, match="发射矩阵"):
        align_scores("甲", np.zeros((1, 4097), dtype=np.float32), 0.04, lambda _: [3])


def test_existing_words_and_no_speech_bypass_model_lookup(tmp_path: Path) -> None:
    result = ASRTranscriptResult(text="甲", segments=[ASRSegmentResult(0, 1, "甲", words=[Word("甲", 0, 1)])])
    for item in (result, ASRTranscriptResult(text="", result_type="no_speech")):
        original = asdict(item)
        supply_words(item, tmp_path / "missing.ts", None)
        assert asdict(item) == original


@pytest.mark.parametrize("signal", [ProcessCancelledError, ProcessShutdownError])
def test_alignment_propagates_process_interruption_without_fallback(
    tmp_path: Path, monkeypatch: MonkeyPatch, signal: type[ProcessCancelledError]
) -> None:
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    (tmp_path / "ctc_zh").mkdir()
    # 取消发生在首次检查点，无需加载分词器或模型权重。
    monkeypatch.setattr(optional_assets, "CTC_DEPS", ("onnxruntime",))
    interruption = signal("媒体命令中断")

    def interrupted() -> bool:
        raise interruption

    result = ASRTranscriptResult(text="甲")
    with cancellation_scope(interrupted), pytest.raises(signal) as raised:
        supply_words(result, tmp_path / "source.ts", None)
    assert raised.value is interruption
    assert "forced_alignment" not in result.metadata
    assert result.text == "甲"


def test_optional_assets_and_budget_are_independent_of_remote_route(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    before = alignment_identity()
    root = tmp_path / "ctc_zh"
    root.mkdir()
    for name in ("model.int8.onnx", "bbpe.model"):
        (root / name).write_bytes(b"truncated")
    assert before != alignment_identity()
    with pytest.raises(ValueError, match="大小"):
        verify_ctc(root)
    reports = []
    config = Settings(asr_primary="openai_compatible", asr_forced_alignment=True, asr_remote_route_id="ctc-fixture")
    _report_asr(config, lambda status, label, detail: reports.append((status, label)))
    assert ("WARN", "中文 CTC 权重") in reports
    before_cost = background_task_cost("asr", config.model_copy(update={"asr_forced_alignment": False}))
    assert background_task_cost("asr", config)["memory_mb"] == before_cost["memory_mb"] + 1024
    assert before_cost["gpu"] == 0


def _spoken_transcript(path: str) -> int:
    with get_session() as db:
        room = LiveRoom(input_url="2", room_id=2)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status="stopped", started_at=datetime.now(UTC))
        db.add(session)
        db.flush()
        segment = RawSegment(session_id=session.id, seq=0, file_path=path, duration_s=5, status="transcribed")
        db.add(segment)
        db.flush()
        timing = {
            "coordinate": "source_segment_seconds",
            "scope": "full_segment",
            "precision": "word",
            "speakers": [
                {"speaker": "host", "start": 0, "end": 2, "extra": "ignored"},
                {"speaker": "guest_1", "start": 2, "end": 5},
                {"speaker": "unknown", "start": 3, "end": 5},
            ],
            "sentences": [{"text": "甲", "start": 1, "end": 2}],
        }
        row = Transcript(
            segment_id=segment.id,
            final_text="甲",
            words_json=json.dumps([{"w": "甲", "start": 1, "end": 2}]),
            auxiliary_json=json.dumps({"asr_timing": timing}),
        )
        db.add(row)
        db.flush()
        return row.id


@pytest.mark.parametrize("enabled", [False, True])
def test_manual_edit_keeps_turns_but_only_the_original_spelling_keeps_word_times(
    temp_db: None, monkeypatch: MonkeyPatch, enabled: bool
) -> None:
    monkeypatch.setattr(settings, "asr_forced_alignment", enabled)
    tid = _spoken_transcript("gone.wav")
    correct_transcript(tid, "甲", reason="核对来源", learn_dictionary=False)
    with get_session() as db:
        current = db.get_one(Transcript, tid)
        assert current.words_json and json.loads(current.words_json)[0]["w"] == "甲"
        assert json.loads(current.auxiliary_json)["asr_timing"]["precision"] == "word"
    correct_transcript(tid, "乙", learn_dictionary=False)
    with get_session() as db:
        updated = db.get_one(Transcript, tid)
        assert updated.words_json is None
        data = json.loads(updated.auxiliary_json)
        assert data["corrections"][-1]["previous_timing"]["sentences"][0]["text"] == "甲"
        assert data["asr_timing"]["sentences"] == [] and data["asr_timing"]["precision"] == "segment"
        assert (
            data["asr_timing"]["speakers"]
            == stored_turns(updated.auxiliary_json)
            == [
                {"speaker": "host", "start": 0, "end": 2},
                {"speaker": "guest_1", "start": 2, "end": 5},
            ]
        )


def test_media_change_during_unavailable_alignment_rejects_correction(
    temp_db: None, monkeypatch: MonkeyPatch, pcm_wav: Path
) -> None:
    monkeypatch.setattr(settings, "asr_forced_alignment", True)
    monkeypatch.setenv("BLC_MODELS_DIR", str(pcm_wav.parent / "missing-ctc"))
    tid = _spoken_transcript(str(pcm_wav))

    def observe(frame: FrameType, event: str, arg: object) -> None:
        if event == "return" and frame.f_code is align_text.__code__:
            pcm_wav.rename(pcm_wav.with_suffix(".moved"))

    previous = sys.getprofile()
    try:
        sys.setprofile(observe)
        with pytest.raises(TranscriptRetranscribeConflict, match="原片已更换"):
            correct_transcript(tid, "乙", learn_dictionary=False)
    finally:
        sys.setprofile(previous)
    with get_session() as db:
        assert db.get_one(Transcript, tid).final_text == "甲"


def test_correction_after_media_loss_archives_prior_times_and_explains_unavailability(
    temp_db: None, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "asr_forced_alignment", True)
    with get_session() as db:
        room = LiveRoom(input_url="2", room_id=2)
        db.add(room)
        db.flush()
        session = RecordingSession(room_id=room.id, status="stopped", started_at=datetime.now(UTC))
        db.add(session)
        db.flush()
        segment = RawSegment(session_id=session.id, seq=0, file_path="gone.wav", duration_s=5, status="transcribed")
        db.add(segment)
        db.flush()
        previous = json.dumps([{"w": "甲", "start": 1, "end": 2}])
        transcript = Transcript(
            segment_id=segment.id,
            final_text="甲",
            words_json=previous,
            auxiliary_json=json.dumps({"forced_alignment": {"status": "aligned"}}),
        )
        db.add(transcript)
        db.flush()
        tid = transcript.id
    correct_transcript(tid, "乙", learn_dictionary=False)
    with get_session() as db:
        record = db.get(Transcript, tid)
        assert record and record.final_text == "乙" and record.words_json is None
        history = json.loads(record.auxiliary_json)["corrections"][-1]
        assert history["previous_words_json"] == previous and history["previous_alignment"]["status"] == "aligned"
    assert list_transcripts()[0]["alignment_label"] == "音频或模型不可用"
