"""ASR 文本质量分类与局部解码循环修复。

质量结果决定语义证据是 available 还是 degraded，并可触发备用 ASR；它不再
决定热点事实是否存在，也不会阻止音频、弹幕或 SenseVoice 继续分析。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.accelerators.dispatcher import asr_quality_statistics, normalize_asr_with_indexes

_MIN_LENGTH = 12
_DOMINANCE = 0.72


@dataclass(frozen=True, slots=True)
class TranscriptQuality:
    """转写质量判断结果。

    :param usable: 是否允许进入后续流水线。
    :param reason: 拒绝原因；可用时为 ``None``。
    :param repetition_ratio: 最长连续重复片段占规范化文本的比例。
    :param normalized_length: 去除空白和标点后的字符数。
    """

    usable: bool
    reason: str | None
    repetition_ratio: float
    normalized_length: int


@dataclass(frozen=True, slots=True)
class RepetitionRepair:
    """一次局部 ASR 解码循环修复结果。"""

    text: str
    changed: bool
    removed_characters: int
    original_ratio: float


def transcript_quality_payload(quality: TranscriptQuality) -> dict[str, object]:
    """把质量判断转换为可持久化的稳定证据元数据。"""
    return {
        "state": "available" if quality.usable else "degraded",
        "usable": quality.usable,
        "reason": quality.reason,
        "repetition_ratio": round(quality.repetition_ratio, 6),
        "normalized_length": quality.normalized_length,
    }


def repair_local_decode_loop(text: str, *, max_ratio: float = 0.35) -> RepetitionRepair:
    """折叠占比较小的局部连续复读，同时保留两次自然强调。

    整段退化或覆盖比例较高的结果不会被修补，仍由上层切换备用 ASR。
    仅修复精确的连续字符重复，不对语义相近的正常复述做模糊替换。
    """
    return repair_with_quality(text, max_ratio=max_ratio)[0]


def repair_with_quality(text: str, *, max_ratio: float = 0.35) -> tuple[RepetitionRepair, TranscriptQuality]:
    """返回实际采用正文的质量，避免修复后重复扫描同一正文。"""
    original, keep, remove = _measure(text, repair=True)
    ratio = original.repetition_ratio
    repaired = text
    removed = 0
    if original.reason == "degenerate_repetition" and ratio <= max_ratio:
        for attempt in range(3):
            if remove <= keep:
                break
            removed += remove - keep
            repaired = repaired[:keep] + repaired[remove:]
            current, keep, remove = _measure(repaired, repair=attempt < 2)
            if current.usable:
                return RepetitionRepair(repaired, True, removed, ratio), current
    return RepetitionRepair(text, False, 0, ratio), original


def _normalize_with_indexes(text: str) -> tuple[str, list[int]]:
    """规范化文本并保留规范化字符到原文下标的映射。"""
    return normalize_asr_with_indexes(text)


def assess_transcript_quality(text: str) -> TranscriptQuality:
    """拒绝空文本和模型解码循环产生的明显重复文本。

    局部解码循环按重复次数与绝对覆盖长度识别；整段退化再结合覆盖比例判断。
    阈值刻意保留正常口语中的短暂复述、语气强调和短口头禅。该门禁用于决定
    是否回退其他 ASR，以及是否允许调用 LLM。

    :param text: 待检查的 ASR 文本。
    :returns: 结构化质量结果。
    """
    return _measure(text, repair=False)[0]


def _measure(text: str, *, repair: bool) -> tuple[TranscriptQuality, int, int]:
    length, dominant, repeat_coverage, repeat_count, keep, remove = asr_quality_statistics(
        text, _MIN_LENGTH, _DOMINANCE, repair
    )
    if length == 0:
        return TranscriptQuality(False, "empty_output", 0.0, 0), 0, 0
    if length < _MIN_LENGTH:
        return TranscriptQuality(True, None, 0.0, length), 0, 0
    if repeat_count < 4:
        keep = remove = 0
    dominant_ratio = dominant / length
    if dominant_ratio >= _DOMINANCE:
        return TranscriptQuality(False, "degenerate_repetition", dominant_ratio, length), keep, remove
    repetition_ratio = repeat_coverage / length
    local_decode_loop = repeat_count >= 4 and repeat_coverage >= 16
    clearly_repeated = repeat_count >= 4 and repeat_coverage >= 12 and repetition_ratio >= 0.45
    long_repeated_block = repeat_count >= 3 and repeat_coverage >= 18 and repetition_ratio >= 0.60
    if local_decode_loop or clearly_repeated or long_repeated_block:
        return TranscriptQuality(False, "degenerate_repetition", repetition_ratio, length), keep, remove

    return TranscriptQuality(True, None, repetition_ratio, length), 0, 0
