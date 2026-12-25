"""按媒体时间窗提取转写正文与词级条目。"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from sys import float_info
from typing import TYPE_CHECKING, Literal

from app.accelerators.dispatcher import WordTimeline, create_word_index, join_word_tokens

if TYPE_CHECKING:
    from app.analysis.transcription.timing import SentenceSpan


@dataclass(frozen=True, slots=True)
class TranscriptWindow:
    """一段已经按媒体时间裁剪的转写。

    :param text: 与时间窗对应的正文。
    :param words: 落入时间窗的原始词级条目。
    :param precise: 是否使用词级时间戳完成精确裁剪。
    """

    text: str
    words: list[dict[str, object]]
    precise: bool
    sentences: list[SentenceSpan] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class TimedTranscriptPart:
    """带绝对媒体时间的单个录制分段转写。"""

    start_ts: datetime
    end_ts: datetime
    text: str
    words_json: str | None = None
    semantic_text: str | None = None
    sentences: Sequence[SentenceSpan] = ()


@dataclass(frozen=True, slots=True)
class _WordIndex:
    """保留输入顺序的只读词快照及起点、前缀最远终点索引。"""

    words: tuple[tuple[str, float, float], ...]
    timeline: WordTimeline
    compact_text: str

    @classmethod
    def build(cls, words_json: str | None, decoded_words: object | None = None) -> _WordIndex:
        """校验原始输入一次，构建只读快照。"""
        words = tuple(_decode_words(words_json, decoded_words))
        return cls(words, create_word_index(words), "".join("".join(token.split()) for token, _, _ in words))

    def select(self, start: float, end: float, *, whole: bool = False) -> list[dict[str, object]]:
        """每次返回独立的词对象。"""
        indices = self.timeline.whole_words(start, end) if whole else self.timeline.overlap(start, end)
        return [_word_dict(self.words[i]) for i in indices]

    def uncovered(self, start: float, end: float, text: str) -> list[int] | None:
        """句子含有无法编码为 UTF-8 的字符时保留 Python 比对语义。"""
        try:
            return self.timeline.uncovered(start, end, text)
        except UnicodeEncodeError:
            indices = self.timeline.overlap(start, end)
            return None if _same_tokens("".join(self.words[i][0] for i in indices), text) else indices


class TranscriptWindowCache:
    """仅在一次多峰分析中复用索引，以完整 JSON 内容区分更新后的转写。"""

    def __init__(self) -> None:
        self._indexes: dict[str | None, _WordIndex] = {}

    def get(self, words_json: str | None) -> _WordIndex:
        """相同词快照只解析一次；返回值不会暴露可变的缓存数据。"""
        index = self._indexes.get(words_json)
        if index is None:
            index = _WordIndex.build(words_json)
            self._indexes[words_json] = index
        return index


def _sentences_to_check(
    index: _WordIndex | None, sentences: Sequence[SentenceSpan], text: str
) -> Sequence[SentenceSpan]:
    """按原始词序判断覆盖，避免改字后的正文触发相邻句重复替换。"""
    if not sentences or not index or not index.words:
        return sentences
    if index.compact_text == "".join(text.split()) or index.compact_text == "".join(
        "".join(sentence["text"].split()) for sentence in sentences
    ):
        return ()

    # 部分语音块没有词时间。跨句词和句界零时长标点按整组校验，未覆盖时仍只回退到窗内完整句。
    remaining: list[SentenceSpan] = []
    first = 0
    for last, sentence in enumerate(sentences):
        boundary = sentence["end"]
        if last + 1 < len(sentences) and any(
            index.words[i][1] < boundary or index.words[i][2] == boundary
            for i in index.timeline.overlap(boundary, math.nextafter(boundary, math.inf))
        ):
            continue
        if first == last:
            remaining.append(sentence)
        else:
            group = sentences[first : last + 1]
            if index.uncovered(group[0]["start"], boundary, "".join(item["text"] for item in group)) is not None:
                remaining.extend(group)
        first = last + 1
    return remaining


def extract_transcript_window(
    text: str,
    words_json: str | None,
    *,
    start_s: float,
    end_s: float,
    duration_s: float,
    semantic_text: str | None = None,
    word_cache: TranscriptWindowCache | None = None,
    whole_words_only: bool = False,
    sentences: Sequence[SentenceSpan] = (),
    decoded_words: object | None = None,
) -> TranscriptWindow:
    """只返回与指定片内时间窗重叠的转写内容。

    优先使用 ASR 词级时间戳，词条不全的语句只在整句位于窗口内时引用。
    仅有段级信息的正文须由窗口完整覆盖分段。

    :param text: 原始片段的完整转写正文。
    :param words_json: 词级时间戳 JSON。
    :param start_s: 时间窗起点，相对原始片段起点的秒数。
    :param end_s: 时间窗终点，相对原始片段起点的秒数。
    :param duration_s: 原始片段时长。
    :param whole_words_only: 仅保留起止时间都位于窗口内的词。
    :returns: 裁剪后的正文、词级条目及精确性标记。
    """
    duration = max(0.0, _finite_float(duration_s, 0.0))
    start = max(0.0, _finite_float(start_s, 0.0))
    end = max(start, _finite_float(end_s, start))
    if duration > 0:
        start = min(start, duration)
        end = min(end, duration)

    if decoded_words is not None and (word_cache is not None or words_json is not None):
        raise ValueError("已解析词条不能与 JSON 或 JSON 缓存同时使用")
    index = None
    if word_cache is None and not sentences:
        words = _decode_words(words_json, decoded_words)
        has_words = bool(words)
        selected = [
            _word_dict(word)
            for word in words
            if _word_overlaps(word, start, end) and (not whole_words_only or start <= word[1] and word[2] <= end)
        ]
    else:
        index = word_cache.get(words_json) if word_cache is not None else _WordIndex.build(words_json, decoded_words)
        has_words = bool(index.words)
        selected = index.select(start, end, whole=whole_words_only)
    # 句内缺少词时间时只引用完整位于窗口内的句子，避免越界引入前后文。
    selected_sentences: list[SentenceSpan] = []
    replaced: set[tuple[object, object, object]] = set()
    for sentence in _sentences_to_check(index, sentences, text):
        if start <= sentence["start"] < sentence["end"] <= end:
            assert index is not None
            covered = index.uncovered(sentence["start"], sentence["end"], sentence["text"])
            if covered is None:
                continue
            selected_sentences.append(sentence)
            replaced.update(index.words[i] for i in covered)
    if replaced:
        selected = [word for word in selected if (word["w"], word["start"], word["end"]) not in replaced]
    complete = duration > 0 and start <= 0 and end >= duration
    if semantic_text is not None and complete:
        # 整理正文没有词对齐信息：有词时间戳的局部窗口保留精确原文，
        # 只有完整分段使用整理正文。原始词仍用于语速与字幕。
        return TranscriptWindow(
            text=semantic_text.strip(),
            words=selected,
            precise=bool(selected)
            and not selected_sentences
            and _same_tokens(_join_word_tokens(selected), semantic_text),
            sentences=selected_sentences,
        )
    if has_words:
        if selected_sentences:
            tokens = selected + [
                {"w": sentence["text"], "start": sentence["start"], "end": sentence["end"]}
                for sentence in selected_sentences
            ]
            return TranscriptWindow(
                text=_join_word_tokens(sorted(tokens, key=lambda token: float(token["start"]))),
                words=selected,
                precise=False,
                sentences=selected_sentences,
            )
        return TranscriptWindow(
            text=_join_word_tokens(selected),
            words=selected,
            precise=True,
        )

    return TranscriptWindow(
        text=text.strip() if complete else "\n".join(sentence["text"] for sentence in selected_sentences),
        words=[],
        precise=False,
        sentences=selected_sentences,
    )


def _same_tokens(left: str, right: str) -> bool:
    return "".join(left.split()) == "".join(right.split())


def full_text_precision(
    text: str,
    words_json: str | None,
    sentences: Sequence[SentenceSpan],
    start: float,
    end: float | None,
    *,
    decoded_words: object | None = None,
    word_cache: TranscriptWindowCache | None = None,
) -> Literal["word", "sentence", "segment", "unknown"]:
    """按完整正文实际覆盖的最低精度分级；局部有词时间不代表整段精确。"""
    if not text.strip():
        return "unknown"
    window = extract_transcript_window(
        text,
        words_json,
        start_s=start,
        end_s=end if end is not None else float_info.max,
        duration_s=end or 0.0,
        decoded_words=decoded_words,
        word_cache=word_cache,
        sentences=sentences,
        whole_words_only=True,
    )
    if window.words and window.precise and _same_tokens(window.text, text):
        return "word"
    if window.sentences:
        timed_text = window.text if window.words else "".join(sentence["text"] for sentence in window.sentences)
        if _same_tokens(timed_text, text):
            return "sentence"
    return "segment" if end is not None and end > start else "unknown"


def extract_session_transcript_window(
    parts: Sequence[TimedTranscriptPart],
    *,
    start_ts: datetime,
    end_ts: datetime,
    word_cache: TranscriptWindowCache | None = None,
) -> TranscriptWindow:
    """跨连续录制分段提取一个绝对时间窗内的转写。

    词级时间戳会被换算为相对整个目标窗口的秒数，便于语速计算和后续
    时间轴展示。缺少词级时间戳时，只纳入被完整覆盖的分段正文。
    """
    normalized_start = _coerce_datetime_like(start_ts, start_ts)
    normalized_end = _coerce_datetime_like(end_ts, start_ts)
    if normalized_end <= normalized_start:
        return TranscriptWindow(text="", words=[], precise=False)

    texts: list[str] = []
    words: list[dict[str, object]] = []
    sentences: list[SentenceSpan] = []
    precise = True
    matched = False
    for part in sorted(parts, key=lambda item: _datetime_epoch(item.start_ts)):
        part_start = _coerce_datetime_like(part.start_ts, normalized_start)
        part_end = _coerce_datetime_like(part.end_ts, normalized_start)
        overlap_start = max(normalized_start, part_start)
        overlap_end = min(normalized_end, part_end)
        if overlap_end <= overlap_start:
            continue
        matched = True
        duration = max(0.0, (part_end - part_start).total_seconds())
        local_start = (overlap_start - part_start).total_seconds()
        local_end = (overlap_end - part_start).total_seconds()
        window = extract_transcript_window(
            part.text,
            part.words_json,
            start_s=local_start,
            end_s=local_end,
            duration_s=duration,
            semantic_text=part.semantic_text,
            word_cache=word_cache,
            sentences=part.sentences,
        )
        if window.text:
            texts.append(window.text)
        if not window.precise:
            precise = False
        shift = (part_start - normalized_start).total_seconds()
        for sentence in window.sentences:
            sentences.append(
                {"start": sentence["start"] + shift, "end": sentence["end"] + shift, "text": sentence["text"]}
            )
        for word in window.words:
            shifted = dict(word)
            shifted["start"] = float(word["start"]) + shift
            shifted["end"] = float(word["end"]) + shift
            words.append(shifted)

    return TranscriptWindow(
        text="\n".join(texts).strip(),
        words=words,
        precise=matched and precise,
        sentences=sentences,
    )


def _coerce_datetime_like(value: datetime, reference: datetime) -> datetime:
    """把 UTC 时间统一成与参考值相同的时区表示。"""
    if reference.tzinfo is None:
        return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo is not None else value
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC).astimezone(reference.tzinfo)
    return value.astimezone(reference.tzinfo)


def _datetime_epoch(value: datetime) -> float:
    """返回统一为 UTC 的排序键。"""
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).timestamp()


def _word_dict(word: tuple[str, float, float]) -> dict[str, object]:
    return {"w": word[0], "start": word[1], "end": word[2]}


def _decode_words(words_json: str | None, decoded_words: object | None = None) -> list[tuple[str, float, float]]:
    """解析当前唯一的 ``[{w,start,end}]`` 词级时间戳格式。"""
    raw = decoded_words
    if raw is None:
        if not words_json:
            return []
        try:
            raw = json.loads(words_json)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError("词时间戳不是有效 JSON") from exc
    if not isinstance(raw, list):
        raise ValueError("词时间戳必须是 JSON 数组")

    decoded: list[tuple[str, float, float]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or len(item) != 3 or "w" not in item or "start" not in item or "end" not in item:
            raise ValueError(f"词时间戳第 {index} 项必须且只能包含 w/start/end")
        if not isinstance(item["w"], str):
            raise ValueError(f"词时间戳第 {index} 项的 w 必须是字符串")
        try:
            start = float(item["start"])
            end = float(item["end"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"词时间戳第 {index} 项的 start/end 必须是数值") from exc
        if not math.isfinite(start) or not math.isfinite(end) or end < start:
            raise ValueError(f"词时间戳第 {index} 项的时间范围无效")
        decoded.append((item["w"], start, end))
    return decoded


def _word_overlaps(word: tuple[str, float, float], start_s: float, end_s: float) -> bool:
    """判断一个词级条目是否与目标时间窗重叠。"""
    _, word_start, word_end = word
    if word_end == word_start:
        return start_s <= word_start < end_s
    return word_end > start_s and word_start < end_s


def _join_word_tokens(words: list[dict[str, object]]) -> str:
    """从当前 ``w`` 字段恢复中英文词间距。"""
    return join_word_tokens([str(word["w"]) for word in words])


def _finite_float(value: float, fallback: float) -> float:
    """把非有限浮点值替换为安全回退值。"""
    number = float(value)
    return number if math.isfinite(number) else fallback
