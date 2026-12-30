"""转写时间窗裁剪回归测试。"""

from __future__ import annotations

import json

import pytest

from app.accelerators.dispatcher import create_word_index, join_word_tokens
from app.accelerators.python_fallback import speedups_round2
from app.analysis.transcript_windows import extract_transcript_window
from app.analysis.transcription.models import ASRSegmentResult, ASRTranscriptResult, Word
from app.analysis.transcription.timing import asr_timing, stored_sentences


def test_word_index_distinguishes_touching_and_contained_words() -> None:
    entries = (("c", 2.0, 2.0), ("a", 0.0, 3.0), ("b", 1.0, 2.0), ("话", 0.0, 1.0))
    for index in (create_word_index(entries), speedups_round2.WordTimelineIndex(entries)):
        assert index.contained_many([(1.0, 2.0), (2.0, 2.0), (0.0, 1.0)]) == [[0, 2], [0], [3]]
        assert index.overlap(1.0, 2.0) == [1, 2]
        assert index.overlap(1.0, 1.0) == [1]
        assert index.whole_words(1, 2) == [2]
        assert index.whole_words(2, 2) == []
        assert index.whole_words(2, 3) == [0]
        assert index.whole_words(0, 3) == [0, 1, 2, 3]
        assert index.uncovered(1.0, 2.0, "a\x1c b") is None
        assert index.uncovered(1.0, 2.0, "a") == [1, 2]
        assert index.uncovered(1.0, 2.0, "a\ud800b") == [1, 2]
        assert index.uncovered(4.0, 5.0, "\udfff") == []


def test_whole_words_preserve_original_order_and_touching_duplicates() -> None:
    from app.analysis.transcript_windows import TranscriptWindowCache

    raw = json.dumps(
        [
            {"w": str(i), "start": start, "end": end}
            for i, (start, end) in enumerate([(2, 2), (1, 2), (0, 1.5), (1, 1), (1, 2), (1.7, 3)])
        ]
    )
    for cache in (None, TranscriptWindowCache()):
        result = extract_transcript_window(
            "", raw, start_s=1, end_s=2, duration_s=3, whole_words_only=True, word_cache=cache
        )
        assert [w["w"] for w in result.words] == ["1", "3", "4"]


def test_full_text_precision_shares_the_original_timeline_with_evidence() -> None:
    from app.analysis.transcript_windows import TranscriptWindowCache, full_text_precision

    raw = json.dumps([{"w": "甲", "start": 0, "end": 1}, {"w": "乙", "start": 1, "end": 3}])
    cache = TranscriptWindowCache()
    assert full_text_precision("甲", raw, [], 0, 2, word_cache=cache) == "word"
    assert cache.get(raw).timeline.overlap(0, 2) == [0, 1]
    assert cache.get(raw).timeline.whole_words(0, 2) == [0]
    with pytest.raises(ValueError, match="不能与 JSON"):
        full_text_precision("甲", None, [], 0, 2, word_cache=cache, decoded_words=[])


def test_surrogates_keep_receipt_identity_and_review_row_order() -> None:
    from app.accelerators.dispatcher import archive_receipts, review_second_runs

    paid = ("gift", "42", "user", "礼物\ud801", "2026")
    unknown = ("gift", "", "user", "礼物\ud801", "2026")
    assert archive_receipts([paid, unknown, paid, unknown]) == [(0, 2), (1, 1), (3, 1)]
    assert list(review_second_runs(["2026-01-01 00:00:00", "\ud801"])) == [(0, 1), (1, 1)]


def test_token_join_and_decoded_validation() -> None:
    for tokens in [["a", "b", "字", "c", "\t", "\r", "\n", "d"], ["\ud802", "词"], ["", "\x1c", "🎶"]]:
        assert join_word_tokens(tokens) == speedups_round2.join_word_tokens(tokens)
    for bad in [
        [{"w": "错", "start": 2, "end": 1}],
        [{"w": "错", "start": 0, "end": 1, "extra": 1}],
        [{"w": "错", "start": "nan", "end": 1}],
    ]:
        with pytest.raises(ValueError, match="第 0 项"):
            extract_transcript_window("", None, start_s=0, end_s=3, duration_s=3, decoded_words=bad)


def test_partial_window_keeps_crossing_word_when_neighbor_also_contains_it() -> None:
    result = ASRTranscriptResult(
        text="甲乙丙",
        segments=[
            ASRSegmentResult(
                i, i + 1, token, words=[Word(token, left, right)], metadata={"timestamp_source": "provider"}
            )
            for i, (token, left, right) in enumerate([("甲", 0.3, 1.1), ("乙", 1.2, 1.8), ("丙", 2.1, 2.8)])
        ],
    )
    timing, words = asr_timing(result, "full_segment", 0, 3)
    spans = stored_sentences(json.dumps({"asr_timing": timing}))
    window = extract_transcript_window(
        result.text, json.dumps(words), start_s=0, end_s=2, duration_s=3, sentences=spans, whole_words_only=True
    )
    assert window.precise and window.text == "甲乙"
    assert window.words == words[:2] and not window.sentences


@pytest.mark.parametrize("missing_words", [False, True])
@pytest.mark.parametrize("boundary", [2.0, 2.1])
def test_corrected_text_keeps_cross_sentence_timing_with_optional_untimed_tail(
    missing_words: bool, boundary: float
) -> None:
    source = {"timestamp_source": "provider"}
    segments = [
        ASRSegmentResult(
            0,
            2,
            "主播玩欧神。",
            words=[Word("主播玩", 0.1, 1), Word("欧神", 1.5, boundary), Word("。", boundary, boundary)],
            metadata=source,
        ),
        ASRSegmentResult(2, 5, "今天开心", words=[Word("今天", 2.2, 2.8), Word("开心", 3.1, 4.5)], metadata=source),
    ]
    if missing_words:
        segments.append(ASRSegmentResult(5, 6, "尾句", metadata=source))
    result = ASRTranscriptResult(text="".join(segment.text for segment in segments), segments=segments)
    edited = result.text.replace("欧神", "原神")
    timing, words = asr_timing(result, "full_segment", 0, 6, text=edited)
    spans = stored_sentences(json.dumps({"asr_timing": timing}))
    assert timing["precision"] == "segment"
    for start, end, expected in [(0, 3, words[:4]), (1.8, 5, words[2:]), (0, 6, words)]:
        window = extract_transcript_window(
            edited, json.dumps(words), start_s=start, end_s=end, duration_s=6, sentences=spans, whole_words_only=True
        )
        tail = missing_words and end == 6
        assert window.words == expected
        assert window.sentences == (spans[-1:] if tail else [])
        assert window.text == "".join(str(item["w"]) for item in expected) + ("尾句" if tail else "")
        assert window.precise == (not tail)


@pytest.mark.parametrize("whole", [True, False])
def test_physical_end_includes_only_the_terminal_point_word(whole: bool) -> None:
    from app.analysis.transcript_windows import TranscriptWindowCache, full_text_precision

    words = [{"w": "你好", "start": 0.5, "end": 4.8}, {"w": "。", "start": 5, "end": 5}]
    raw = json.dumps(words + [{"w": "越界", "start": 5, "end": 5.1}])
    for cache in (None, TranscriptWindowCache()):
        window = extract_transcript_window(
            "你好。", raw, start_s=0, end_s=5, duration_s=5, whole_words_only=whole, word_cache=cache
        )
        assert window.words == words and window.text == "你好。"
        assert full_text_precision("你好。", raw, [], 0, 5, word_cache=cache) == "word"
        assert not extract_transcript_window("", raw, start_s=5, end_s=7, duration_s=5, word_cache=cache).words


@pytest.mark.parametrize("boundary", [2.0, 2.1])
@pytest.mark.parametrize("tail_start", [2.0, 3.5])
def test_untimed_neighbor_cannot_replace_the_previous_sentence_words(boundary: float, tail_start: float) -> None:
    result = ASRTranscriptResult(
        text="原文。尾句",
        segments=[
            ASRSegmentResult(
                0,
                2,
                "原文。",
                words=[Word("原文", 0.1, boundary), Word("。", boundary, boundary)],
                metadata={"timestamp_source": "provider"},
            ),
            ASRSegmentResult(tail_start, 6, "尾句", metadata={"timestamp_source": "provider"}),
        ],
    )
    timing, words = asr_timing(result, "full_segment", 0, 6, text="改字。尾句")
    spans = stored_sentences(json.dumps({"asr_timing": timing}))
    for end in (3, 6):
        window = extract_transcript_window(
            "改字。尾句", json.dumps(words), start_s=0, end_s=end, duration_s=6, sentences=spans, whole_words_only=True
        )
        assert window.words == words
        assert window.sentences == (spans[1:] if end == 6 else [])
        assert window.text == ("原文。尾句" if end == 6 else "原文。")
        assert window.precise == (end <= tail_start)
    chunks = [
        extract_transcript_window(
            "改字。尾句", json.dumps(words), start_s=left, end_s=right, duration_s=6, sentences=spans
        )
        for left, right in ((0, boundary), (boundary, 6))
    ]
    assert chunks[0].text == "原文"
    assert chunks[1].text == "。" + ("尾句" if boundary <= tail_start else "")
    assert chunks[0].words + chunks[1].words == words


@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize("with_residue", [False, True])
def test_partial_incomplete_sentence_drops_stray_words_without_losing_valid_neighbors(
    whole: bool, with_residue: bool
) -> None:
    from app.analysis.transcript_windows import TranscriptWindowCache

    valid = {"w": "前", "start": 0, "end": 1}
    residue = [{"w": "甲", "start": 1, "end": 2}, {"w": "。", "start": 3, "end": 3}]
    raw = json.dumps([valid, *residue] if with_residue else [valid])
    for cache in (None, TranscriptWindowCache()):
        for start, end, precise in ((0, 1, True), (0, 2, False), (1, 2, False), (1.5, 3, False), (2, 3, False)):
            window = extract_transcript_window(
                "前甲乙。",
                raw,
                start_s=start,
                end_s=end,
                duration_s=3,
                whole_words_only=whole,
                word_cache=cache,
                sentences=[{"text": "前", "start": 0, "end": 1}, {"text": "甲乙。", "start": 1, "end": 3}],
            )
            assert window.precise is precise and not window.sentences
            assert window.text == ("前" if start == 0 else "")
            assert window.words == ([valid] if start == 0 else [])


@pytest.mark.parametrize("next_start", [2.0, 2.5])
@pytest.mark.parametrize("whole", [False, True])
def test_missing_sentence_keeps_its_boundary_mark_out_of_next_words(next_start: float, whole: bool) -> None:
    from app.analysis.transcript_windows import TranscriptWindowCache

    valid = {"w": "丙", "start": next_start, "end": 3}
    raw = json.dumps(
        [{"w": "甲", "start": 0, "end": 1}, {"w": "。", "start": 2, "end": 2}, valid, {"w": "丁", "start": 3, "end": 4}]
    )
    for cache in (None, TranscriptWindowCache()):
        for start, end, text, precise in [(2, 3, "丙", False), (2, 4, "丙丁", False), (3, 4, "丁", True)]:
            window = extract_transcript_window(
                "甲乙。丙丁",
                raw,
                start_s=start,
                end_s=end,
                duration_s=4,
                word_cache=cache,
                whole_words_only=whole,
                sentences=[{"text": "甲乙。", "start": 0, "end": 2}, {"text": "丙丁", "start": next_start, "end": 4}],
            )
            assert window.text == text and window.precise is precise
            assert not window.sentences and "。" not in [w["w"] for w in window.words]


def test_missing_middle_word_keeps_only_one_terminal_mark_on_sentence_fallback() -> None:
    window = extract_transcript_window(
        "甲乙。",
        None,
        start_s=0,
        end_s=2,
        duration_s=2,
        decoded_words=[{"w": "甲", "start": 0, "end": 1}, {"w": "。", "start": 2, "end": 2}],
        sentences=[{"text": "甲乙。", "start": 0, "end": 2}],
    )
    assert window.text == "甲乙。" and not window.precise and not window.words


def test_window_coordinates_and_provider_only_sentence_evidence() -> None:
    result = ASRTranscriptResult(
        text="第一句。下一句。",
        segments=[
            ASRSegmentResult(0, 4, "第一句。", metadata={"timestamp_source": "provider"}),
            ASRSegmentResult(4, 7, "下一句。", words=[Word("下一句。", 4, 7)]),
            ASRSegmentResult(0, 8, "解码块估时", metadata={"timestamp_source": "estimated_chunk"}),
        ],
    )
    window, words = asr_timing(result, "hotspot_window", 20, 28)
    assert window["sentences"] == [{"text": "第一句。", "start": 20, "end": 24}]
    assert window["precision"] == "sentence"
    assert words == [{"w": "下一句。", "start": 24, "end": 27}]
    assert stored_sentences(json.dumps({"asr_timing": window})) == []
    full, words = asr_timing(result, "full_segment", 0, 8)
    spans = stored_sentences(json.dumps({"asr_timing": full}))
    partial = extract_transcript_window(
        result.text, json.dumps(words), start_s=0, end_s=7, duration_s=8, sentences=spans
    )
    assert partial.text == result.text and not partial.precise
    assert partial.sentences == [{"text": "第一句。", "start": 0, "end": 4}]
    clipped = extract_transcript_window(result.text, None, start_s=1, end_s=4, duration_s=8, sentences=spans)
    assert not clipped.text and not clipped.sentences
    changed, _ = asr_timing(result, "full_segment", 0, 8, text="不同的人工正文")
    assert changed["precision"] == "segment"


def test_refined_text_preserves_precise_partial_window_with_uneven_speech() -> None:
    words = json.dumps([{"w": "开头密集讲话" * 20, "start": 0, "end": 10}, {"w": "结尾一句", "start": 90, "end": 95}])
    refined = "开头密集讲话，" * 20 + "结尾一句。"
    partial = extract_transcript_window("raw", words, start_s=50, end_s=100, duration_s=100, semantic_text=refined)
    assert partial.text == "结尾一句" and partial.precise
    complete = extract_transcript_window("raw", words, start_s=0, end_s=100, duration_s=100, semantic_text=refined)
    assert complete.text == refined and len(complete.words) == 2
    assert not complete.precise


def test_extract_transcript_window_uses_word_timestamps() -> None:
    """有词级时间戳时只保留与目标窗重叠的词。"""
    result = extract_transcript_window(
        "前文目标后文",
        json.dumps(
            [
                {"w": "前文", "start": 5, "end": 8},
                {"w": "目标", "start": 61, "end": 64},
                {"w": "边界外", "start": 90, "end": 91},
                {"w": "后文", "start": 180, "end": 185},
            ],
            ensure_ascii=False,
        ),
        start_s=60,
        end_s=90,
        duration_s=300,
    )

    assert result.text == "目标"
    assert result.precise is True
    assert [word["w"] for word in result.words] == ["目标"]


@pytest.mark.parametrize("semantic_text", [None, "开场很快说完的全部整理正文"])
def test_extract_transcript_window_does_not_invent_localization_without_timestamps(semantic_text: str | None) -> None:
    result = extract_transcript_window(
        "甲乙丙丁戊己庚辛壬癸",
        None,
        start_s=20,
        end_s=40,
        duration_s=100,
        semantic_text=semantic_text,
    )

    assert result.text == ""
    assert result.precise is False
    assert result.words == []


@pytest.mark.parametrize("semantic_text", [None, "整理正文"])
def test_complete_segment_without_timestamps_keeps_all_available_text(semantic_text: str | None) -> None:
    result = extract_transcript_window(
        "完整原文", None, start_s=0, end_s=100, duration_s=100, semantic_text=semantic_text
    )
    assert result.text == (semantic_text or "完整原文")
    assert not result.precise and not result.words


def test_extract_transcript_window_keeps_precise_empty_window_empty() -> None:
    """已有有效词时间戳时，窗口内无词不得回退并误取后文。"""
    result = extract_transcript_window(
        "候选结束后发生的另一件事",
        json.dumps(
            [{"w": "候选结束后发生的另一件事", "start": 120, "end": 125}],
            ensure_ascii=False,
        ),
        start_s=10,
        end_s=20,
        duration_s=300,
    )

    assert result.text == ""
    assert result.precise is True
    assert result.words == []


def test_extract_transcript_window_rejects_old_word_field() -> None:
    """旧 word 字段不得被当作当前 w 字段继续读取。"""
    with pytest.raises(ValueError, match="w/start/end"):
        extract_transcript_window(
            "旧字段",
            json.dumps([{"word": "旧字段", "start": 0, "end": 1}], ensure_ascii=False),
            start_s=0,
            end_s=1,
            duration_s=1,
        )
