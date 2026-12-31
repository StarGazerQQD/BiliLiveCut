# ruff: noqa: D100
from __future__ import annotations

import json
import math
from bisect import bisect_right
from operator import itemgetter
from typing import TypedDict

_TURN_END = itemgetter("end")
LABELS = {"host": "主播", "game_audio": "游戏配音", **{f"guest_{n}": f"说话人{n}" for n in range(1, 9)}}


class Turn(TypedDict):
    """只允许片内时间与固定角色。"""

    start: float
    end: float
    speaker: str


def clip_turns(raw: object, start: float, end: float, offset: float = 0.0) -> list[Turn]:
    """先平移到目标时间轴，再裁剪。丢弃歧义、未知标签及额外属性。"""
    if not isinstance(raw, list):
        return []
    result: list[Turn] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        role, a, b = item.get("speaker"), item.get("start"), item.get("end")
        if not isinstance(role, str) or role not in LABELS:
            continue
        if not all(type(t) in (float, int) and 0 <= t <= 1e9 for t in (a, b)):
            continue
        left, right = max(start, a + offset), min(end, b + offset)
        if left >= right or not math.isfinite(right):
            continue
        if result and left < result[-1]["end"]:
            return []
        result.append({"start": left, "end": right, "speaker": role})
    return result


def stored_turns(auxiliary_json: str | None) -> list[Turn]:
    """只读取原片时间坐标，兼容历史空记录。"""
    if not auxiliary_json or '"speakers"' not in auxiliary_json:
        return []
    try:
        data = json.loads(auxiliary_json)
    except ValueError:
        return []
    timing = data.get("asr_timing") if isinstance(data, dict) else None
    if not isinstance(timing, dict) or timing.get("coordinate") != "source_segment_seconds":
        return []
    return clip_turns(timing.get("speakers"), 0, math.inf)


def speaker_at(turns: list[Turn], start: float, end: float) -> str | None:
    """跨说话人或覆盖不足一半的词句不标注。"""
    if end <= start:
        return None
    role = None
    covered = 0.0
    # clip_turns 已排除重叠，结束时间严格递增。排除恰好在词首结束的区间。
    first = bisect_right(turns, start, key=_TURN_END)
    for index in range(first, len(turns)):
        turn = turns[index]
        if turn["start"] >= end:
            break
        overlap = min(turn["end"], end) - max(turn["start"], start)
        if overlap > 0:
            if role and role != turn["speaker"]:
                return None
            role = turn["speaker"]
            covered += overlap
    return role if covered >= (end - start) / 2 else None
