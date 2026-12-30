"""BiliLiveCut 第二轮加速 — 纯 Python 参考实现.

当 Cython 扩展不可用时使用本模块。即使纯 Python,也比原始代码快 3-10x:
- cluster_similarity_matrix: 预提取 bigram/kw,避免 O(N**2) 内部重复构造
- group_srt_blocks: 单遍聚合 + 手动 fmt,避免 Python f-string/divmod 热点
- danmaku_baseline_rate: 纯计算抽离,避免 datetime 对象热循环
"""

from __future__ import annotations

import math
import re
import sys
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Sequence
from statistics import median
from typing import NamedTuple

from app.accelerators.python_fallback.speedups import fast_char_bigrams, fast_cosine_similarity


class WordTimelineIndex:
    """按原始序号返回相交或完整包含的词，兼容乱序和嵌套时间范围。"""

    def __init__(self, entries: tuple[tuple[str, float, float], ...]) -> None:
        if any(not math.isfinite(a) or not math.isfinite(b) or b < a for _, a, b in entries):
            raise ValueError("词时间范围无效")
        self.entries = entries
        self.order = sorted(range(len(entries)), key=lambda i: entries[i][1])
        self.starts = [entries[i][1] for i in self.order]
        self.ends: list[float] = []
        for i in self.order:
            self.ends.append(max(self.ends[-1] if self.ends else -math.inf, entries[i][2]))

    def overlap(self, left: float, right: float) -> list[int]:
        """零时长词遵循左闭右开区间。"""
        indices = self.order[bisect_left(self.ends, left) : bisect_left(self.starts, right)]
        return sorted(
            i for i in indices if self.entries[i][2] > left or left <= self.entries[i][1] == self.entries[i][2]
        )

    def uncovered(self, left: float, right: float, text: str) -> list[int] | None:
        """句内词与句子忽略空白后相同则无需替换。"""
        indices = self.overlap(left, right)
        actual = "".join(self.entries[i][0] for i in indices)
        return None if "".join(actual.split()) == "".join(text.split()) else indices

    def whole_words(self, left: float, right: float) -> list[int]:
        """仅保留左闭右开窗口内的完整词。"""
        return sorted(
            i
            for i in self.order[bisect_left(self.starts, left) : bisect_left(self.starts, right)]
            if self.entries[i][2] <= right
        )

    def contained_many(self, ranges: list[tuple[float, float]]) -> list[list[int]]:
        """供应商句时间使用闭区间，允许零时长词位于右端点。"""
        return [
            sorted(
                i
                for i in self.order[bisect_left(self.starts, a) : bisect_right(self.starts, b)]
                if self.entries[i][2] <= b
            )
            for a, b in ranges
        ]


def join_word_tokens(tokens: list[str]) -> str:
    """仅在两个 ASCII 字母数字之间补空格。"""
    result = ""
    for token in tokens:
        if not token:
            continue
        if result and result[-1].isascii() and result[-1].isalnum() and token[0].isascii() and token[0].isalnum():
            result += " "
        result += token
    return re.sub(r"[\t\r\f\v]+", " ", result).strip()


def normalize_asr_text(text: str) -> str:
    """保留 Unicode 字母数字并执行完整 casefold。"""
    return "".join(character.casefold() for character in text if character.isalnum())


_DANMAKU_SPACE_PATTERN = re.compile(r"\s+")
_DANMAKU_REACTION_PATTERN = re.compile(r"^[?？!！6wW哈啊哦草艹绷]+$")
_DANMAKU_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{2,}")


def representative_danmaku_statistics(
    messages: Iterable[str | None], reaction_words: Iterable[str], humor_words: Iterable[str]
) -> list[tuple[str, str, int, int, float, float, float]]:
    """每条规范化正文只计算一次代表弹幕评分。"""
    reaction_words = frozenset(reaction_words)
    humor_words = tuple(humor_words)
    unique: dict[str, tuple[str, int, int]] = {}
    for index, content in enumerate(messages):
        text = _DANMAKU_SPACE_PATTERN.sub(" ", str(content or "")).strip()
        if not text or len(text) > 120:
            continue
        key = text.casefold()
        previous = unique.get(key)
        unique[key] = (text, 1, index) if previous is None else (previous[0], previous[1] + 1, previous[2])
    result: list[tuple[str, str, int, int, float, float, float]] = []
    for key, (text, count, index) in unique.items():
        normalized = key.replace("？", "?").replace("！", "!")
        reaction = (
            1.0
            if normalized in reaction_words
            else (
                min(1.0, 0.55 + len(normalized) / 24.0)
                if len(normalized) <= 12 and _DANMAKU_REACTION_PATTERN.fullmatch(normalized)
                else 0.0
            )
        )
        semantic = Counter(char for char in text if char.isalnum() or "\u4e00" <= char <= "\u9fff")
        size = sum(semantic.values())
        information = 0.0
        if size >= 4 and not (reaction > 0.0 and size <= 8):
            information = max(
                0.0,
                min(
                    1.0,
                    min(1.0, size / 24.0) * 0.45
                    + len(semantic) / size * 0.35
                    + min(1.0, len(_DANMAKU_TOKEN_PATTERN.findall(text)) / 4.0) * 0.20
                    - max(semantic.values()) / size * 0.15,
                ),
            )
        hits = sum(token in text for token in humor_words)
        humor = max(0.0, min(1.0, 0.45 + hits * 0.15 + information * 0.40)) if hits else 0.0
        result.append((key, text, count, index, reaction, information, humor))
    return result


class _DanmakuStat(NamedTuple):
    key: str
    text: str
    count: int
    first_index: int
    reaction: float
    information: float
    humor: float


def representative_danmaku_choices(
    messages: Iterable[str | None], reaction_words: Iterable[str], humor_words: Iterable[str], limit: int
) -> list[tuple[str, int, str]]:
    """按角色优先选取不同消息，剩余名额按次数和信息量补足。"""
    if limit <= 0:
        return []
    stats = [_DanmakuStat(*row) for row in representative_danmaku_statistics(messages, reaction_words, humor_words)]
    chosen: list[tuple[str, int, str]] = []
    for role in ("reaction", "information", "humorous"):
        if role == "reaction":
            best = min(
                (s for s in stats if s.reaction > 0),
                key=lambda s: (-s.count, -s.reaction, s.first_index, s.key),
                default=None,
            )
        elif role == "information":
            best = min(
                (s for s in stats if s.information > 0),
                key=lambda s: (-s.information, -s.count, s.first_index, s.key),
                default=None,
            )
        else:
            best = min(
                (s for s in stats if s.humor > 0),
                key=lambda s: (-s.humor, -s.information, -s.count, s.first_index, s.key),
                default=None,
            )
        if best is not None:
            chosen.append((best.text, best.count, role))
            stats.remove(best)
            if len(chosen) == limit:
                return chosen
    stats.sort(key=lambda s: (-s.count, -s.information, s.first_index, s.key))
    for item in stats[: limit - len(chosen)]:
        chosen.append((item.text, item.count, "reaction" if item.reaction > 0 else "information"))
    return chosen


def normalize_asr_with_indexes(text: str) -> tuple[str, list[int]]:
    """保留展开后的每个字符到原始码点位置的映射。"""
    characters: list[str] = []
    indexes: list[int] = []
    for index, character in enumerate(text):
        if character.isalnum():
            folded = character.casefold()
            characters.append(folded)
            indexes.extend([index] * len(folded))
    return "".join(characters), indexes


def interval_conflicts(
    peak: float,
    start: float,
    end: float,
    selected: list[tuple[float, float, float]],
    cooldown_s: float,
    iou_threshold: float,
) -> bool:
    """检查已换算为 UTC 秒数的区间，保持原贪心筛选条件。"""
    for other_peak, other_start, other_end in selected:
        intersection = max(0.0, min(end, other_end) - max(start, other_start))
        union = max(0.0, max(end, other_end) - min(start, other_start))
        overlap = intersection / union if union else 0.0
        if abs(peak - other_peak) < cooldown_s or overlap >= iou_threshold:
            return True
    return False


def audio_bucket_indices(times: Sequence[float], duration_s: float, bucket_s: float, count: int) -> list[list[int]]:
    """分配样本下标，保留原顺序、边界排除及 Python 浮点整除语义。"""
    groups: list[list[int]] = [[] for _ in range(max(0, count))]
    if count <= 0:
        return groups
    for position, raw in enumerate(times):
        offset = float(raw)
        if offset < 0.0 or offset >= duration_s:
            continue
        index = min(int(offset // bucket_s), count - 1)
        groups[index].append(position)
    return groups


def bucket_audio_features(
    times: Sequence[float], rms: Sequence[float], duration_s: float, bucket_s: float, count: int
) -> list[tuple[float, float, float, float, float] | None]:
    """按输入顺序保留首个峰值，并保留 NumPy 对特殊数值的处理。"""
    import numpy as np

    size = min(len(times), len(rms))
    offsets = np.asarray(times[:size], dtype=np.float64)
    levels = np.asarray(rms[:size], dtype=np.float64)
    result: list[tuple[float, float, float, float, float] | None] = []
    for indexes in audio_bucket_indices(offsets, duration_s, bucket_s, count):
        if not indexes:
            result.append(None)
            continue
        values = levels[indexes]
        i = int(np.argmax(values))
        peak = float(values[i])
        result.append(
            (
                float(np.mean(values)),
                peak,
                float(offsets[indexes[i]]),
                float(np.mean(values < 0.15)),
                max(0.0, peak - float(np.median(values))),
            )
        )
    return result


def bucket_danmaku_features(
    rows: list[tuple[float, str, str]], tokens: Sequence[str], duration_s: float, bucket_s: float, count: int
) -> list[tuple[int, int, float, float, float, tuple[str, ...]]]:
    """空白文本仍计入总条数，有效文本才参与情绪和复读统计。"""
    groups = audio_bucket_indices([row[0] for row in rows], duration_s, bucket_s, count)
    result = []
    for indexes in groups:
        users = {rows[i][1] for i in indexes if rows[i][1]}
        texts = [value for i in indexes if (value := " ".join(rows[i][2].split()))]
        result.append((len(indexes), len(users), *danmaku_text_features(texts, tokens)))
    return result


def pcm16_float32(raw: bytes) -> bytes:
    """将小端 PCM16 音频帧转换为本机字节序 float32。"""
    import numpy as np

    if len(raw) % 2:
        raise ValueError("无效的 PCM16 帧长度")
    return np.multiply(np.frombuffer(raw, dtype="<i2"), np.float32(1 / 32768), dtype=np.float32).tobytes()


def pcm16_statistics(raw: bytes) -> tuple[int, int, int]:
    """汇总小端 PCM16 字节的样本数、精确整数平方和与绝对峰值。"""
    if not isinstance(raw, bytes):
        raise TypeError("PCM16 输入必须是 bytes")
    if len(raw) % 2:
        raise ValueError("ASR WAV 含不完整采样")
    samples = array("h", raw)
    if sys.byteorder != "little":
        samples.byteswap()
    return len(samples), sum(value * value for value in samples), max((abs(value) for value in samples), default=0)


def audio_peak_offsets(
    times: Sequence[float],
    rms: Sequence[float],
    limit: int = 4,
    min_distance_s: float = 25.0,
    min_prominence: float = 0.15,
) -> list[float]:
    """选择按能量排序且彼此分离的局部峰值。"""
    size = min(len(times), len(rms))
    if size == 0 or limit <= 0:
        return []

    offsets = [float(times[index]) for index in range(size)]
    values = [float(rms[index]) for index in range(size)]
    global_index = max(range(size), key=values.__getitem__)
    baseline = float(median(values))
    threshold = baseline + max(0.0, min_prominence) * max(1.0 - baseline, 0.0)
    candidates = [global_index]
    for index in range(1, size - 1):
        value = values[index]
        if index != global_index and value >= threshold and value >= values[index - 1] and value > values[index + 1]:
            candidates.append(index)

    selected: list[int] = []
    minimum_distance = max(0.0, min_distance_s)
    for index in sorted(candidates, key=lambda item: (-values[item], item)):
        offset = offsets[index]
        if any(abs(offset - offsets[chosen]) < minimum_distance for chosen in selected):
            continue
        selected.append(index)
        if len(selected) >= limit:
            break
    return sorted(offsets[index] for index in selected)


def find_silence_ranges(
    times: Sequence[float],
    rms: Sequence[float],
    threshold_ratio: float = 0.15,
    min_silence_s: float = 0.3,
) -> list[tuple[float, float]]:
    """从 RMS 包络中提取满足最短持续时间的连续静音区间。"""
    size = min(len(times), len(rms))
    if size == 0:
        return []

    hop_s = float(times[1]) - float(times[0]) if size > 1 else 0.1
    silences: list[tuple[float, float]] = []
    start_index: int | None = None
    for index in range(size):
        is_quiet = float(rms[index]) < threshold_ratio
        if is_quiet and start_index is None:
            start_index = index
        elif not is_quiet and start_index is not None:
            if (index - start_index) * hop_s >= min_silence_s:
                silences.append((float(times[start_index]), float(times[index - 1])))
            start_index = None
    if start_index is not None and (size - start_index) * hop_s >= min_silence_s:
        silences.append((float(times[start_index]), float(times[size - 1])))
    return silences


def robust_relative_uplift(current: float, history: Sequence[float]) -> float:
    """按当前场次历史的中位数与 MAD 计算稳健相对增幅。"""
    clean = [float(value) for value in history if math.isfinite(value)]
    if not clean or not math.isfinite(current):
        return 0.0
    baseline = float(median(clean))
    if current <= baseline:
        return 0.0
    mad = float(median([abs(value - baseline) for value in clean]))
    scale = max(1e-3, abs(baseline) * 0.10)
    ratio_score = math.log2((current + scale) / (baseline + scale)) / 3.0
    relative_score = ((current - baseline) / (abs(baseline) + scale)) / 2.0
    robust_score = 0.0 if mad <= 1e-9 else ((current - baseline) / (1.4826 * mad)) / 6.0
    return max(0.0, min(1.0, max(ratio_score, relative_score, robust_score)))


def danmaku_text_features(
    texts: Sequence[str],
    high_emotion_tokens: Sequence[str],
) -> tuple[float, float, float, tuple[str, ...]]:
    """汇总弹幕复读率、情绪强度、高情绪命中率与代表消息。"""
    if not texts:
        return 0.0, 0.0, 0.0, ()
    counts = Counter(texts)
    total = len(texts)
    repetition = max(counts.values()) / total
    punctuation_hits = sum(1 for text in texts if any(token in text for token in ("!", "！", "?", "？")))
    high_emotion_hits = sum(any(token in text for token in high_emotion_tokens) for text in texts)
    punctuation_rate = punctuation_hits / total
    high_emotion = high_emotion_hits / total
    intensity = max(0.0, min(1.0, punctuation_rate * 0.45 + high_emotion * 0.55))
    representatives = tuple(text for text, _count in counts.most_common(3))
    return max(0.0, min(1.0, repetition)), intensity, max(0.0, min(1.0, high_emotion)), representatives


def text_similarity_many(source: str, targets: list[str]) -> list[float]:
    """按原词频插入顺序计算一对多文本相似度，保留阈值附近的浮点结果。"""
    left = Counter(fast_char_bigrams(source))

    def similarity(text: str) -> float:
        right = Counter(fast_char_bigrams(text))
        if not left or not right:
            return 0.0
        total = max(len(left), len(right), 2)
        shared, unique = math.log(1 + total / 2), math.log(1 + total / 1.5)
        return fast_cosine_similarity(
            {k: v * (shared if k in right else unique) for k, v in left.items()},
            {k: v * (shared if k in left else unique) for k, v in right.items()},
        )

    return [similarity(text) for text in targets]


def cluster_similarity_matrix(items: list[dict]) -> list[list[float]]:
    """计算 NxN 相似度矩阵(对称,对角=1.0)。

    预提取 bigram/kw,每对仅需一次 fast_cosine_similarity 调用,
    比原始 cluster_session_candidates 避免 O(N**2) 次事件重建。
    """
    from datetime import datetime as _dt

    n = len(items)
    if n < 2:
        return [[0.0] * n for _ in range(n)]

    bigram_vecs: list[Counter[str]] = []
    kw_sets: list[set[str]] = []
    texts: list[str] = []
    tss: list[_dt | None] = []

    for item in items:
        t = item.get("asr_text", "") or ""
        texts.append(t)
        bigram_vecs.append(Counter(fast_char_bigrams(t)))
        kw_sets.append(set(item.get("keywords", []) or []))
        ts = item.get("start_ts")
        if isinstance(ts, str):
            try:
                ts = _dt.fromisoformat(ts)
            except ValueError:
                ts = None
        elif not isinstance(ts, _dt):
            ts = None
        tss.append(ts)

    matrix: list[list[float]] = [[0.0] * n for _ in range(n)]

    for i in range(n):
        matrix[i][i] = 1.0
        for j in range(i + 1, n):
            sim = _pairwise_sim(
                texts[i],
                bigram_vecs[i],
                kw_sets[i],
                tss[i],
                texts[j],
                bigram_vecs[j],
                kw_sets[j],
                tss[j],
            )
            matrix[i][j] = sim
            matrix[j][i] = sim

    return matrix


def _pairwise_sim(
    ta: str,
    va: Counter[str],
    ka: set[str],
    tsa,
    tb: str,
    vb: Counter[str],
    kb: set[str],
    tsb,
) -> float:
    """快速两两事件相似度 — 使用预计算的 bigram Counter 和 kw set。"""
    sim_text = 0.0
    if ta and tb and va and vb:
        total_docs = max(len(va), len(vb), 2)
        wa: dict[str, float] = {}
        wb: dict[str, float] = {}
        all_keys = set(va.keys()) | set(vb.keys())
        for k in all_keys:
            df = 1.0 if k in va and k in vb else 0.5
            idf = math.log(1.0 + total_docs / (df + 1.0))
            wa[k] = va.get(k, 0) * idf
            wb[k] = vb.get(k, 0) * idf
        sim_text = fast_cosine_similarity(wa, wb)

    sim_kw = 0.0
    if ka and kb:
        inter = len(ka & kb)
        union = len(ka | kb)
        if union > 0:
            sim_kw = float(inter) / float(union)

    time_sim = 0.0
    if tsa is not None and tsb is not None:
        from datetime import datetime as _dt

        if isinstance(tsa, _dt) and isinstance(tsb, _dt):
            diff_s = abs((tsa - tsb).total_seconds())
            if diff_s < 3600:
                time_sim = max(0.0, 1.0 - diff_s / 3600.0)

    return round(sim_text * 0.55 + sim_kw * 0.25 + time_sim * 0.20, 4)


def danmaku_baseline_rate(ts_seconds: list[float], bucket_s: float = 10.0) -> tuple[float, int]:
    """对已排序时间戳按 bucket_s 秒分桶,返回中位数速率和总数。

    纯计算函数,不含 DB 查询;调用方负责查询 DB 并传入 float 时间戳。
    """
    n = len(ts_seconds)
    if n < 10:
        return 0.0, 0

    t0 = ts_seconds[0]
    buckets: dict[int, int] = {}
    for t in ts_seconds:
        idx = int((t - t0) / bucket_s)
        buckets[idx] = buckets.get(idx, 0) + 1

    rates = [float(v) / bucket_s for v in buckets.values()]
    rates.sort()

    nr = len(rates)
    median = rates[nr // 2] if nr % 2 == 1 else (rates[nr // 2 - 1] + rates[nr // 2]) / 2.0
    return float(median), n


def group_srt_blocks(
    words: list[tuple[float, float, str]],
    max_chars: int = 14,
    min_display_ms: int = 800,
    max_display_ms: int = 5000,
    line_gap_ms: int = 200,
    *,
    duration_s: float | None = None,
) -> str:
    """按同一断句和时间边界规则生成 SRT 字幕块。"""
    rows = group_subtitle_rows(words, max_chars, min_display_ms, max_display_ms, line_gap_ms, duration_s=duration_s)
    if duration_s is None:
        return "\n".join(f"{i}\n{_fmt_time(s)} --> {_fmt_time(e)}\n{text}\n" for i, (s, e, text) in enumerate(rows, 1))
    return "\n".join(
        f"{i}\n{_fmt_milliseconds(round(s * 1000))} --> {_fmt_milliseconds(round(e * 1000))}\n{text}\n"
        for i, (s, e, text) in enumerate(rows, 1)
    )


def group_subtitle_rows(
    words: list[tuple[float, float, str]],
    max_chars: int,
    min_display_ms: int,
    max_display_ms: int,
    line_gap_ms: int,
    *,
    duration_s: float | None,
) -> list[tuple[float, float, str]]:
    """将词级条目聚合为起止秒和正文，指定时长时限制到下一句和片尾。"""
    if min_display_ms < 0 or max_display_ms < 0:
        raise ValueError("字幕显示时长不能为负数")
    if not words:
        return []

    bs: list[float] = []  # blocks_start
    be: list[float] = []  # blocks_end
    bt: list[str] = []  # blocks_text

    cur_start = words[0][0]
    cur_end = words[0][1]
    cur_text = ""
    line_gap_s = line_gap_ms / 1000.0
    if duration_s is not None and not math.isfinite(duration_s):
        raise ValueError("字幕时长必须为有限值")

    for start, end, text in words:
        if not math.isfinite(start) or not math.isfinite(end):
            raise ValueError("字幕时间必须为有限值")
        separate = bool(
            cur_text
            and text
            and cur_text[-1].isascii()
            and cur_text[-1].isalnum()
            and text[0].isascii()
            and text[0].isalnum()
        )
        if cur_text and (len(cur_text) + len(text) + int(separate) > max_chars or start - cur_end >= line_gap_s):
            bs.append(cur_start)
            be.append(cur_end)
            bt.append(cur_text)
            cur_text = ""
            cur_start = start
        elif separate:
            cur_text += " "
        cur_text += text
        cur_end = end

    if cur_text:
        bs.append(cur_start)
        be.append(cur_end)
        bt.append(cur_text)

    rows: list[tuple[float, float, str]] = []
    limit = None if duration_s is None else round(duration_s * 1000)
    for i in range(len(bs)):
        s, e = bs[i], be[i]
        dur_ms = (e - s) * 1000.0
        if dur_ms < min_display_ms:
            e = s + min_display_ms / 1000.0
        elif dur_ms > max_display_ms:
            e = s + max_display_ms / 1000.0
        if limit is None:
            rows.append((s, e, bt[i]))
        else:
            start_ms = _time_milliseconds(s)
            end_ms = min(_time_milliseconds(e), limit, _time_milliseconds(bs[i + 1]) if i + 1 < len(bs) else limit)
            if start_ms < end_ms:
                content = bt[i].rstrip() if i + 1 == len(bs) else bt[i]
                rows.append((start_ms / 1000, end_ms / 1000, content))

    return rows


def _time_milliseconds(t: float) -> int:
    """保留原分段取整顺序，避免直接乘 1000 改变边界毫秒。"""
    h = int(t // 3600)
    t -= h * 3600
    m = int(t // 60)
    t -= m * 60
    s = int(t)
    return ((h * 60 + m) * 60 + s) * 1000 + int((t - s) * 1000)


def _fmt_milliseconds(value: int) -> str:
    """格式化已经约束好边界的整数毫秒。"""
    seconds, fraction = divmod(value, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{fraction:03}"


def _fmt_time(t: float) -> str:
    """浮点秒 -> SRT HH:MM:SS,mmm (手动计算,比 divmod+f-string 快 ~3x)。"""
    h = int(t // 3600)
    t -= h * 3600
    m = int(t // 60)
    t -= m * 60
    s = int(t)
    ms = int((t - s) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


_NOVELTY_WORD_PATTERN = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{2,}")


def _lexical_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in _NOVELTY_WORD_PATTERN.findall(text.lower()):
        if re.fullmatch(r"[\u4e00-\u9fff]+", raw):
            tokens.update(raw[index : index + 2] for index in range(max(1, len(raw) - 1)))
        else:
            tokens.add(raw)
    return tokens


def _entity_tokens(text: str) -> set[str]:
    return {
        token.lower()
        for token in _NOVELTY_WORD_PATTERN.findall(text)
        if any(char.isdigit() or char.isascii() and char.isalpha() for char in token) or 2 <= len(token) <= 8
    }


def novelty_features(text: str) -> tuple[set[str], set[str]]:
    """抽取可在同一检测周期内复用的词项和实体集合。"""
    return _lexical_tokens(text), _entity_tokens(text)


def novelty_from_features(
    left: set[str], right: set[str], entities: set[str], baseline_entities: set[str]
) -> tuple[float, float, float]:
    """消费已提取集合并保留原新颖度、主题变化和实体变化公式。"""
    common = len(left & right)
    union_size = len(left) + len(right) - common
    return (
        (len(left) - common) / len(left) if left else 0.0,
        1.0 - common / union_size if union_size else 0.0,
        len(entities - baseline_entities) / len(entities) if entities else 0.0,
    )


def text_novelty(current: str, baseline: str, *, include_entities: bool = True) -> tuple[float, float, float | None]:
    """按原 Unicode 小写及词项规则计算语义新颖度、主题变化和可选实体变化。"""
    left, right = _lexical_tokens(current), _lexical_tokens(baseline)
    novelty = len(left - right) / len(left) if left else 0.0
    union = left | right
    change = 1.0 - (len(left & right) / len(union) if union else 1.0)
    entity_change: float | None = None
    if include_entities:
        left, right = _entity_tokens(current), _entity_tokens(baseline)
        entity_change = len(left - right) / len(left) if left else 0.0
    return novelty, change, entity_change


def cluster_groups(matrix: list[list[float]], threshold: float) -> list[tuple[int, list[int], float]]:
    """按原并查集顺序返回非单例簇、根编号及按索引顺序累加的簇内均值。"""
    size = len(matrix)
    if not math.isfinite(threshold) or any(
        len(row) != size or any(not math.isfinite(value) for value in row) for row in matrix
    ):
        raise ValueError("cluster matrix must be square and finite; threshold must be finite")
    parent = list(range(size))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for i in range(size):
        for j in range(i + 1, size):
            if matrix[i][j] >= threshold:
                a, b = find(i), find(j)
                if a != b:
                    parent[b] = a
    groups: dict[int, list[int]] = {}
    for i in range(size):
        groups.setdefault(find(i), []).append(i)
    result: list[tuple[int, list[int], float]] = []
    for root, indices in groups.items():
        if len(indices) < 2:
            continue
        total = 0.0
        count = 0
        for a in indices:
            for b in indices:
                if a < b:
                    total += matrix[a][b]
                    count += 1
        result.append((root, indices, total / count))
    return result


def _repeat_z(symbols: list[str]) -> list[int]:
    """在线性时间内计算各后缀与前缀的公共长度。"""
    size = len(symbols)
    matches = [0] * size
    left = right = 0
    for index in range(1, size):
        if index < right:
            matches[index] = min(right - index, matches[index - left])
        length = matches[index]
        while index + length < size and symbols[length] == symbols[index + length]:
            length += 1
        matches[index] = length
        if index + length > right:
            left, right = index, index + length
    return matches


def asr_quality_statistics(
    text: str, min_length: int, dominance: float, repair: bool
) -> tuple[int, int, int, int, int, int]:
    """计算退化判定的基础数据，按需定位原始字符串中的修复边界。"""
    normalized, indices = normalize_asr_with_indexes(text) if repair else (normalize_asr_text(text), [])
    length = len(normalized)
    if not length or length < min_length:
        return length, 0, 0, 0, 0, 0
    dominant = max(Counter(normalized).values())
    if not repair and dominant / length >= dominance:
        return length, dominant, 0, 0, 0, 0
    start, unit, repeats = consecutive_repeat_details(normalized)
    coverage = unit * repeats
    keep = remove = 0
    if repair and repeats >= 3 and unit:
        keep = indices[start + 2 * unit - 1] + 1
        remove = indices[start + coverage - 1] + 1
    return length, dominant, coverage, repeats, keep, remove


def consecutive_repeat_details(text: str) -> tuple[int, int, int]:
    """分治检测任意长度的连续重复，O(N log N) 时间、O(N) 空间。"""
    symbols = list(text)
    size = len(symbols)
    best = (0, 0, 0)
    best_coverage = 0
    pending = [(0, size)]
    while pending:
        offset, end = pending.pop()
        length = end - offset
        if length < 3 or length < best_coverage:
            continue
        section = symbols[offset:end]
        middle = length // 2
        right_length = length - middle
        left = section[:middle]
        right = section[middle:]
        reversed_left = left[::-1]
        # 空字符串是独立的哨兵符号，不会与任何 Unicode 单字符相等。
        left_suffix = _repeat_z(reversed_left)
        right_prefix = _repeat_z(right)
        forward = _repeat_z(right + [""] + section)
        backward = _repeat_z(reversed_left + [""] + section[::-1])
        for unit in range(1, length // 3 + 1):
            suffix = left_suffix[unit] if unit < middle else 0
            # 两种跨中点锚点：middle-unit / middle，以及 middle / middle+unit。
            for start, stop in (
                (middle - unit - suffix, middle + forward[right_length + 1 + middle - unit]),
                (middle - backward[middle + 1 + right_length - unit], middle + unit + right_prefix[unit]),
            ):
                repeats = (stop - start) // unit
                coverage = repeats * unit
                absolute_start = offset + start
                if repeats >= 3 and (
                    coverage > best_coverage
                    or coverage == best_coverage
                    and (unit, absolute_start) < (best[1], best[0])
                ):
                    best = (absolute_start, unit, repeats)
                    best_coverage = coverage
                    if coverage == size:
                        return best
        # 每层处理的总字符数是 O(N)，候选区间只做常数次计算，不展开全部子串。
        pending.append((offset + middle, end))
        pending.append((offset, offset + middle))
    return best


def review_text_statistics(text: str, hotwords: list[str] | None = None) -> tuple[int, int, str | None]:
    """保留复核文本统计的 Python 参考语义；权重与置信度留在业务层。"""
    unique = len(set(text)) if len(text) >= 4 else 0
    garbled = sum(1 for character in text if ord(character) < 32 or 126 < ord(character) < 0x4E00)
    conflict = None
    for word in hotwords or []:
        for length in range(1, len(word) + 1):
            prefix = word[:length]
            if prefix in text and word not in text:
                conflict = word
                break
        if conflict is not None:
            break
    return unique, garbled, conflict


def pcm16_waveform_peaks(raw: bytes, resolution: int) -> list[float]:
    """按指定分辨率分桶提取小端 PCM16 归一化波形峰值（4 位小数偶数舍入）。"""
    if resolution <= 0:
        return []
    sample_count = len(raw) // 2
    if sample_count < resolution:
        return [0.0] * resolution
    samples = array("h", raw[: sample_count * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    peaks: list[float] = []
    for i in range(resolution):
        start = i * sample_count // resolution
        end = (i + 1) * sample_count // resolution
        max_val = max((abs(v) for v in samples[start:end]), default=0)
        peaks.append(round(max_val / 32768.0, 4))
    return peaks


class PcmStreamAccumulator:
    """纯 Python 流式 PCM16 帧 RMS 累加参考实现，支持任意奇偶字节分块输入。"""

    def __init__(self, hop_samples: int) -> None:
        if hop_samples <= 0:
            raise ValueError("hop_samples 必须大于 0")
        self._hop = int(hop_samples)
        self._pending: bytes = b""
        self._cur_sq = 0
        self._cur_cnt = 0
        self._total = 0
        self._rms_f32 = array("f")
        self._finished = False

    def feed(self, chunk: bytes) -> None:
        """喂入一段原始 s16le 字节流并增量累加帧平方和。"""
        if self._finished:
            raise ValueError("PcmStreamAccumulator 已完成，不能继续写入")
        if not chunk:
            return
        data = self._pending + chunk if self._pending else chunk
        if len(data) % 2:
            self._pending = data[-1:]
            data = data[:-1]
        else:
            self._pending = b""
        if not data:
            return
        samples = array("h", data)
        if sys.byteorder != "little":
            samples.byteswap()
        idx = 0
        n = len(samples)
        hop = self._hop
        while idx < n:
            need = hop - self._cur_cnt
            take = min(n - idx, need)
            sub = samples[idx : idx + take]
            self._cur_sq += sum(v * v for v in sub)
            self._cur_cnt += take
            self._total += take
            idx += take
            if self._cur_cnt == hop:
                mean_sq = self._cur_sq / (hop * 1073741824.0)
                self._rms_f32.append(math.sqrt(float(array("f", [mean_sq])[0]) + 1e-12))
                self._cur_sq = 0
                self._cur_cnt = 0

    def finish(self) -> tuple[int, bytes]:
        """结束流式输入并返回总采样数及紧凑小端 float32 帧 RMS 字节。"""
        if self._finished:
            raise ValueError("PcmStreamAccumulator.finish() 不可重复调用")
        self._finished = True
        if self._pending:
            raise ValueError("解码得到不完整的 PCM16 采样")
        if 0 < self._total < self._hop and len(self._rms_f32) == 0:
            mean_sq = self._cur_sq / (self._cur_cnt * 1073741824.0)
            self._rms_f32.append(math.sqrt(float(array("f", [mean_sq])[0]) + 1e-12))
        out = array("f", self._rms_f32)
        if sys.byteorder != "little":
            out.byteswap()
        return self._total, out.tobytes()


def grayscale_frame_metrics(pixels: bytes, width: int, height: int) -> tuple[float, float]:
    """计算单帧 8-bit 灰度裸图的平均亮度与 3×3 拉普拉斯方差（Reflect-101 边界）。"""
    import numpy as np

    if width <= 0 or height <= 0:
        raise ValueError("width 与 height 必须大于 0")
    expected = width * height
    if len(pixels) != expected:
        raise ValueError(f"灰度帧字节长度不匹配：期望 {expected}，实际 {len(pixels)}")
    arr = np.frombuffer(pixels, dtype=np.uint8).reshape(height, width).astype(np.int64)
    y_idx = [1 if height > 1 else 0, *range(height), height - 2 if height > 1 else 0]
    x_idx = [1 if width > 1 else 0, *range(width), width - 2 if width > 1 else 0]
    p = arr[y_idx, :][:, x_idx]
    lap = (
        p[0:height, 1 : width + 1]
        + p[2 : height + 2, 1 : width + 1]
        + p[1 : height + 1, 0:width]
        + p[1 : height + 1, 2 : width + 2]
        - 4 * p[1 : height + 1, 1 : width + 1]
    )
    total = float(expected)
    brightness = float(arr.sum()) / total
    mean_lap = float(lap.sum()) / total
    variance = max(0.0, float((lap * lap).sum()) / total - mean_lap * mean_lap)
    return brightness, variance


def batch_grayscale_frame_metrics(raw_stream: bytes, width: int, height: int) -> list[tuple[float, float]]:
    """批量计算连续 8-bit 灰度裸帧流的亮度与 3×3 拉普拉斯方差。"""
    if width <= 0 or height <= 0:
        raise ValueError("width 与 height 必须大于 0")
    frame_bytes = width * height
    if len(raw_stream) % frame_bytes != 0:
        raise ValueError(f"裸帧流总字节 {len(raw_stream)} 不是单帧大小 {frame_bytes} 的整数倍")
    if not raw_stream:
        return []
    return [
        grayscale_frame_metrics(raw_stream[offset : offset + frame_bytes], width, height)
        for offset in range(0, len(raw_stream), frame_bytes)
    ]


def danmaku_center_weighted_rate(
    offsets_s: Sequence[float],
    values: Sequence[float],
    center_s: float,
    window_seconds: float,
    radius_s: float = 30.0,
    peak_weight: float = 3.0,
) -> float:
    """计算高光候选窗口中心分段线性加权弹幕速率。"""
    if window_seconds <= 0.0 or not math.isfinite(window_seconds):
        return 0.0
    size = min(len(offsets_s), len(values))
    if size == 0:
        return 0.0
    weighted_sum = 0.0
    span = peak_weight - 1.0
    for i in range(size):
        dist = abs(float(offsets_s[i]) - center_s)
        w = 1.0 + span * (1.0 - dist / radius_s) if radius_s > 0.0 and dist <= radius_s else 1.0
        weighted_sum += float(values[i]) * w
    return weighted_sum / window_seconds


_SOA_BIT_DM_COUNT = 1 << 0
_SOA_BIT_DM_USERS = 1 << 1
_SOA_BIT_DM_REP = 1 << 2
_SOA_BIT_DM_INT = 1 << 3
_SOA_BIT_DM_EMO = 1 << 4
_SOA_BIT_AUD_MEAN = 1 << 5
_SOA_BIT_AUD_PEAK = 1 << 6
_SOA_BIT_AUD_CHG = 1 << 7
_SOA_BIT_AUD_SIL = 1 << 8
_SOA_BIT_AUD_LOC = 1 << 9
_SOA_BIT_SV_INT = 1 << 10
_SOA_BIT_ASR_TEXT = 1 << 11
_SOA_BIT_ASR_KW = 1 << 12
_SOA_BIT_ASR_RATE = 1 << 13
_SOA_BIT_TREND = 1 << 14

_SOA_HEAT_WEIGHTS = (0.38, 0.32, 0.15, 0.10, 0.05)
_SOA_CLIP_WEIGHTS = (0.25, 0.20, 0.15, 0.30, 0.10)
_SOA_SEM_WEIGHTS = (0.70, 0.15, 0.15)


def _clamp01(value: float) -> float:
    return 0.0 if value < 0.0 else (1.0 if value > 1.0 else value)


def _soa_dynamic_weighted(scores: Sequence[float | None], weights: Sequence[float]) -> tuple[float, float]:
    total_w = 0.0
    avail_w = 0.0
    weighted = 0.0
    for opt_s, raw_w in zip(scores, weights, strict=True):
        w = max(0.0, raw_w)
        total_w += w
        if opt_s is not None and math.isfinite(opt_s) and w > 0.0:
            avail_w += w
            weighted += _clamp01(opt_s) * w
    if total_w <= 0.0 or avail_w <= 0.0:
        return 0.0, 0.0
    return _clamp01(weighted / avail_w), _clamp01(avail_w / total_w)


def _soa_weighted_dm_avg(
    indices: Sequence[int],
    valid_mask: Sequence[int],
    bit: int,
    values: Sequence[float],
    counts: Sequence[float],
) -> float:
    weighted = 0.0
    total = 0.0
    for idx in indices:
        if not (valid_mask[idx] & bit):
            continue
        w = max(1.0, counts[idx])
        weighted += values[idx] * w
        total += w
    return weighted / total if total > 0.0 else 0.0


def embedding_topk(
    query: bytes,
    data: bytes | list[bytes],
    limit: int,
    min_score: float | None = None,
    *,
    slots: list[int] | None = None,
) -> list[tuple[int, float]]:
    """按与原生后端一致的顺序累加 512 维单位向量。"""
    import numpy as np

    if isinstance(data, list):
        if slots is not None or any(len(row) != 2048 for row in data):
            raise ValueError("向量长度或槽位无效")
        data = b"".join(data)
    if len(query) != 2048 or len(data) % 2048 or limit < 0 or (min_score is not None and not np.isfinite(min_score)):
        raise ValueError("向量长度或结果上限无效")
    rows = np.frombuffer(data, dtype="<f4").reshape(-1, 512)
    if slots is not None:
        if any(i < 0 or i >= len(rows) for i in slots):
            raise ValueError("检索索引偏移越界")
        rows = rows[slots]
    values = (rows * np.frombuffer(query, dtype="<f4")).reshape(len(rows), 64, 8).sum(axis=1)
    scores = np.add.accumulate(values, axis=1)[:, -1]
    if not np.isfinite(scores).all():
        raise ValueError("向量包含非有限值")
    scores = np.clip(scores, -1, 1)
    keep = np.flatnonzero(scores.astype(np.float64) >= min_score) if min_score is not None else np.arange(len(scores))
    return [(int(i), float(scores[i])) for i in keep[np.argsort(-scores[keep], kind="stable")[:limit]]]


def visual_deltas(raw: bytes) -> list[tuple[float, float, float]]:
    """每个 160×90 RGB 帧与前一帧比较，首帧只用于初始化。"""
    import numpy as np

    size = 160 * 90
    if len(raw) % (3 * size):
        raise ValueError("RGB 帧流不完整")
    previous = None
    output = []
    for image in np.frombuffer(raw, dtype=np.uint8).reshape(-1, size, 3):
        r, g, b = image.T
        bins = np.bincount((r >> 6) * 16 + (g >> 6) * 4 + (b >> 6), minlength=64)
        light = int(np.count_nonzero((r >= 215) & (g >= 155) & ((b <= 105) | ((b >= 210) & (g >= 210)))))
        if previous is not None:
            last, histogram, bright = previous
            output.append(
                (
                    float(np.abs(bins - histogram).sum()) / (2 * size),
                    float(np.abs(image.astype(np.int16) - last).sum()) / (3 * 255 * size),
                    abs(light - bright) / size,
                )
            )
        previous = (image, bins, light)
    return output


def detect_hotspot_ticks_soa(
    valid_mask: Sequence[int],
    dm_count: Sequence[float],
    dm_users: Sequence[float],
    dm_rep: Sequence[float],
    dm_int: Sequence[float],
    dm_emo: Sequence[float],
    rep_msg_ids: Sequence[Sequence[int]],
    msg_vocab_size: int,
    aud_mean: Sequence[float],
    aud_peak: Sequence[float],
    aud_chg: Sequence[float],
    aud_sil: Sequence[float],
    aud_loc: Sequence[float],
    sv_int: Sequence[float],
    asr_texts: Sequence[str | None],
    asr_kw: Sequence[float],
    asr_rate: Sequence[float],
    trend: Sequence[float],
    baseline_count: int,
    tick_count: int,
    min_baseline_buckets: int,
    detection_threshold: float,
    visual: Sequence[float | None] | None = None,
) -> list[
    tuple[
        tuple[int, int],
        tuple[float | None, float | None, float | None, float | None, float | None],
        tuple[float, float, float, float, float],
        tuple[float, float, float],
    ]
]:
    """面向过程 SoA 列式热点扫描参考实现（与 Rust `hotspot_soa.rs` 严格同语义）。"""
    _ = msg_vocab_size
    n = len(valid_mask)
    if visual is not None and (len(visual) != n or any(s is not None and not 0 <= s <= 1 for s in visual)):
        raise ValueError("视觉分数列长度或值无效")
    if tick_count <= 0:
        raise ValueError("tick_count 必须大于 0")
    columns = (
        dm_count,
        dm_users,
        dm_rep,
        dm_int,
        dm_emo,
        rep_msg_ids,
        aud_mean,
        aud_peak,
        aud_chg,
        aud_sil,
        aud_loc,
        sv_int,
        asr_texts,
        asr_kw,
        asr_rate,
        trend,
    )
    if any(len(col) != n for col in columns):
        raise ValueError("SoA 列长度不一致")
    if n <= min_baseline_buckets:
        return []

    masks = list(valid_mask)
    for bit, column in (
        (_SOA_BIT_DM_COUNT, dm_count),
        (_SOA_BIT_DM_USERS, dm_users),
        (_SOA_BIT_DM_REP, dm_rep),
        (_SOA_BIT_DM_INT, dm_int),
        (_SOA_BIT_DM_EMO, dm_emo),
        (_SOA_BIT_AUD_MEAN, aud_mean),
        (_SOA_BIT_AUD_PEAK, aud_peak),
        (_SOA_BIT_AUD_CHG, aud_chg),
        (_SOA_BIT_AUD_SIL, aud_sil),
        (_SOA_BIT_AUD_LOC, aud_loc),
        (_SOA_BIT_ASR_KW, asr_kw),
        (_SOA_BIT_ASR_RATE, asr_rate),
    ):
        for i, value in enumerate(column):
            if masks[i] & bit and not math.isfinite(value):
                masks[i] &= ~bit
    valid_mask = masks
    bucket_lex: list[set[str]] = []
    bucket_ent: list[set[str]] = []
    asr_nonempty: list[bool] = []
    for i in range(n):
        if not (valid_mask[i] & _SOA_BIT_ASR_TEXT) or asr_texts[i] is None:
            bucket_lex.append(set())
            bucket_ent.append(set())
            asr_nonempty.append(False)
            continue
        stripped = (asr_texts[i] or "").strip()
        if not stripped:
            bucket_lex.append(set())
            bucket_ent.append(set())
            asr_nonempty.append(False)
            continue
        lex, ent = novelty_features(stripped)
        bucket_lex.append(lex)
        bucket_ent.append(ent)
        asr_nonempty.append(True)

    out: list[
        tuple[
            tuple[int, int],
            tuple[float | None, float | None, float | None, float | None, float | None],
            tuple[float, float, float, float, float],
            tuple[float, float, float],
        ]
    ] = []
    for index in range(min_baseline_buckets, n, tick_count):
        cur_end = min(index + tick_count, n)
        if cur_end <= index:
            break
        base_start = max(0, index - baseline_count)
        base_len = index - base_start
        if base_len < min_baseline_buckets:
            continue
        cur_len = cur_end - index

        observed_cur = [i for i in range(index, cur_end) if valid_mask[i] & _SOA_BIT_DM_COUNT]
        if not observed_cur:
            dm_score: float | None = None
        else:
            scale = float(len(observed_cur))
            history_base = [j for j in range(base_start, index) if valid_mask[j] & _SOA_BIT_DM_COUNT]
            users_cur = [dm_users[i] for i in observed_cur if valid_mask[i] & _SOA_BIT_DM_USERS]
            burst = 0.0
            if len(history_base) >= min_baseline_buckets:
                cur_dm_sum = sum(dm_count[i] for i in observed_cur)
                count_hist = [dm_count[j] * scale for j in history_base]
                user_hist = [dm_users[j] * len(users_cur) for j in history_base if valid_mask[j] & _SOA_BIT_DM_USERS]
                vel_score = 0.0
                if base_len >= cur_len and all(
                    valid_mask[k] & _SOA_BIT_DM_COUNT for k in range(index - cur_len, cur_end)
                ):
                    prior = sum(dm_count[k] for k in range(index - cur_len, index))
                    delta = cur_dm_sum - prior
                    vel_score = _clamp01((max(0.0, delta) / max(1.0, prior)) / 2.0)
                burst = max(
                    robust_relative_uplift(cur_dm_sum, count_hist),
                    robust_relative_uplift(sum(users_cur), user_hist)
                    if users_cur and len(user_hist) >= min_baseline_buckets
                    else 0.0,
                    vel_score,
                )
            rep = _soa_weighted_dm_avg(observed_cur, valid_mask, _SOA_BIT_DM_REP, dm_rep, dm_count)
            inten = _soa_weighted_dm_avg(observed_cur, valid_mask, _SOA_BIT_DM_INT, dm_int, dm_count)
            emo = _soa_weighted_dm_avg(observed_cur, valid_mask, _SOA_BIT_DM_EMO, dm_emo, dm_count)
            dm_score = _clamp01(burst * 0.70 + ((rep + inten + emo) / 3.0) * 0.30)

        cur_aud_means = [aud_mean[i] for i in range(index, cur_end) if valid_mask[i] & _SOA_BIT_AUD_MEAN]
        if not cur_aud_means:
            audio_score: float | None = None
        else:
            base_means = [aud_mean[j] for j in range(base_start, index) if valid_mask[j] & _SOA_BIT_AUD_MEAN]
            if not base_means:
                audio_score = 0.0
            else:
                cur_mean = sum(cur_aud_means) / len(cur_aud_means)
                cur_peak = max(aud_peak[i] if valid_mask[i] & _SOA_BIT_AUD_PEAK else 0.0 for i in range(index, cur_end))
                cur_chg = max(aud_chg[i] if valid_mask[i] & _SOA_BIT_AUD_CHG else 0.0 for i in range(index, cur_end))
                cur_loc = max(aud_loc[i] if valid_mask[i] & _SOA_BIT_AUD_LOC else 0.0 for i in range(index, cur_end))
                base_peaks = [aud_peak[j] for j in range(base_start, index) if valid_mask[j] & _SOA_BIT_AUD_PEAK]
                base_chgs = [aud_chg[j] for j in range(base_start, index) if valid_mask[j] & _SOA_BIT_AUD_CHG]
                base_locs = [aud_loc[j] for j in range(base_start, index) if valid_mask[j] & _SOA_BIT_AUD_LOC]
                cur_sil = [aud_sil[i] for i in range(index, cur_end) if valid_mask[i] & _SOA_BIT_AUD_SIL]
                base_sil = [
                    aud_sil[j]
                    for j in range(base_start, index)
                    if (valid_mask[j] & _SOA_BIT_AUD_SIL) and math.isfinite(aud_sil[j])
                ]
                sil_change = (
                    _clamp01(abs((sum(cur_sil) / len(cur_sil)) - float(median(base_sil))) * 2.0)
                    if cur_sil and base_sil
                    else 0.0
                )
                audio_score = _clamp01(
                    robust_relative_uplift(cur_mean, base_means) * 0.25
                    + robust_relative_uplift(cur_peak, base_peaks) * 0.30
                    + robust_relative_uplift(cur_chg, base_chgs) * 0.20
                    + robust_relative_uplift(cur_loc, base_locs) * 0.15
                    + sil_change * 0.10
                )

        sv_vals = [
            sv_int[i] for i in range(index, cur_end) if valid_mask[i] & _SOA_BIT_SV_INT and math.isfinite(sv_int[i])
        ]
        sv_score: float | None = max(sv_vals) if sv_vals else None

        sem_novelty = 0.0
        topic_chg = 0.0
        ent_chg = 0.0
        if not any(valid_mask[i] & _SOA_BIT_ASR_TEXT for i in range(index, cur_end)):
            asr_score: float | None = None
        else:
            sem_novelty, topic_chg, ent_chg = novelty_from_features(
                set().union(*(bucket_lex[i] for i in range(index, cur_end))),
                set().union(*(bucket_lex[j] for j in range(base_start, index))),
                set().union(*(bucket_ent[i] for i in range(index, cur_end))),
                set().union(*(bucket_ent[j] for j in range(base_start, index))),
            )
            if not any(asr_nonempty[i] for i in range(index, cur_end)):
                asr_score = 0.0
            else:
                kw_score = max(asr_kw[i] if valid_mask[i] & _SOA_BIT_ASR_KW else 0.0 for i in range(index, cur_end))
                cur_rate = (
                    sum(asr_rate[i] if valid_mask[i] & _SOA_BIT_ASR_RATE else 0.0 for i in range(index, cur_end))
                    / cur_len
                )
                base_rates = [asr_rate[j] for j in range(base_start, index) if valid_mask[j] & _SOA_BIT_ASR_RATE]
                rate_uplift = robust_relative_uplift(cur_rate, base_rates)
                asr_score = _clamp01(
                    sem_novelty * 0.25 + kw_score * 0.25 + ent_chg * 0.15 + topic_chg * 0.20 + rate_uplift * 0.15
                )

        tr_vals = [
            trend[i] for i in range(index, cur_end) if valid_mask[i] & _SOA_BIT_TREND and math.isfinite(trend[i])
        ]
        tr_score: float | None = max(tr_vals) if tr_vals else None

        modalities = tuple(
            score if score is not None and math.isfinite(score) else None
            for score in (dm_score, audio_score, sv_score, asr_score, tr_score)
        )
        _, _, _, asr_score, tr_score = modalities
        vision = None
        if visual is not None:
            vision = max((v for v in visual[index:cur_end] if v is not None and v > 0), default=None)
        scores = modalities if vision is None else (*modalities, vision)
        heat_score, evidence_coverage = _soa_dynamic_weighted(
            scores, _SOA_HEAT_WEIGHTS if vision is None else (*_SOA_HEAT_WEIGHTS, 0.30)
        )
        clip_score, _ = _soa_dynamic_weighted(
            scores, _SOA_CLIP_WEIGHTS if vision is None else (*_SOA_CLIP_WEIGHTS, 0.20)
        )

        dm_sem_score: float | None = None
        if observed_cur:
            msgs = [mid for i in observed_cur for mid in rep_msg_ids[i]]
            if msgs:
                uniq_ratio = len(set(msgs)) / len(msgs)
                inten = _soa_weighted_dm_avg(observed_cur, valid_mask, _SOA_BIT_DM_INT, dm_int, dm_count)
                dm_sem_score = _clamp01(uniq_ratio * 0.40 + inten * 0.60)

        semantic_confidence, _ = _soa_dynamic_weighted((asr_score, tr_score, dm_sem_score), _SOA_SEM_WEIGHTS)
        strongest = max((s for s in scores if s is not None), default=0.0)
        trigger_score = max(heat_score, clip_score, strongest * 0.70)
        if trigger_score >= detection_threshold:
            out.append(
                (
                    (index, cur_end),
                    modalities,
                    (heat_score, clip_score, semantic_confidence, evidence_coverage, trigger_score),
                    (sem_novelty, topic_chg, ent_chg),
                )
            )
    return out


_BILI_PERSISTABLE_MARKERS = (
    b"DANMU_MSG",
    b"SEND_GIFT",
    b"SUPER_CHAT_MESSAGE",
    b"INTERACT_WORD",
)


def unpack_bilibili_danmaku_frames(
    data: bytes,
    expand_fn,
    *,
    depth: int = 0,
    max_frame_bytes: int = 8 * 1024 * 1024,
    max_decode_bytes: int = 16 * 1024 * 1024,
    max_decode_packets: int = 10_000,
    max_decode_depth: int = 8,
    filter_persistable: bool = False,
    live_events_only: bool = False,
    chat_bytes: bool = False,
    archive_bytes: bool = False,
) -> list[tuple[int, int | str | bytes | tuple[bytes, bool] | None]]:
    """面向过程拆解 B 站直播弹幕协议复合帧（Python 参考实现，严格保留防炸弹预算）。"""
    import struct

    if len(data) > max_frame_bytes:
        raise ValueError("弹幕帧超过大小限制")
    header_struct = struct.Struct(">IHHII")
    remaining_bytes = max_decode_bytes
    packets = 0
    out: list[tuple[int, int | str | bytes | tuple[bytes, bool] | None]] = []

    def walk(buf: bytes, cur_depth: int) -> None:
        nonlocal remaining_bytes, packets
        if cur_depth > max_decode_depth:
            return
        if len(buf) > remaining_bytes:
            raise ValueError("弹幕解码数据超过累计大小限制")
        remaining_bytes -= len(buf)
        offset = 0
        n = len(buf)
        while offset + 16 <= n:
            plen, hlen, ver, op, _seq = header_struct.unpack_from(buf, offset)
            if plen < 16 or hlen < 16 or hlen > plen or offset + plen > n:
                break
            packets += 1
            if packets > max_decode_packets:
                raise ValueError("弹幕帧包含过多协议消息")
            body = buf[offset + hlen : offset + plen]
            offset += plen
            if op == 3:
                popularity = int.from_bytes(body[:4], "big") if len(body) >= 4 else 0
                out.append((3, popularity))
            elif op == 8:
                try:
                    out.append((8, body.decode("utf-8", errors="strict")))
                except UnicodeDecodeError:
                    out.append((8, None))
            elif op == 5:
                if ver in (2, 3):
                    if cur_depth >= max_decode_depth:
                        continue
                    expanded = expand_fn(body, ver, remaining_bytes)
                    if expanded is None:
                        continue
                    walk(expanded, cur_depth + 1)
                else:
                    if b"\\u" not in body:
                        if live_events_only and b"LIVE" not in body and b"PREPARING" not in body:
                            continue
                        if filter_persistable and not any(m in body for m in _BILI_PERSISTABLE_MARKERS):
                            continue
                    try:
                        text = body.decode("utf-8", errors="strict")
                    except UnicodeDecodeError:
                        continue
                    if archive_bytes and not filter_persistable and not live_events_only:
                        candidate = b"\\u" in body or any(m in body for m in _BILI_PERSISTABLE_MARKERS)
                        out.append((5, (body, candidate)))
                        continue
                    use_bytes = (
                        chat_bytes
                        and filter_persistable
                        and not live_events_only
                        and body.startswith((b'{"cmd":"DANMU_MSG', b'{"cmd": "DANMU_MSG'))
                    )
                    out.append((5, body if use_bytes else text))

    walk(data, depth)
    return out


_ASS_ESCAPE_TABLE = str.maketrans({"\\": "＼", "{": "｛", "}": "｝"})


def _ass_plain_text_fallback(value: str | None, max_text: int) -> str:
    import unicodedata

    if not value:
        return ""
    collapsed = " ".join(value.split())
    cleaned = "".join(ch for ch in collapsed if not unicodedata.category(ch).startswith("C"))
    escaped = cleaned.translate(_ASS_ESCAPE_TABLE)
    return escaped if max_text <= 0 or len(escaped) <= max_text else escaped[: max_text - 1] + "…"


def _ass_timestamp_fallback(seconds: float) -> str:
    return _ass_ticks(max(0, round(seconds * 100)))


def _ass_ticks(ticks: int) -> str:
    hours, rem = divmod(ticks, 360000)
    minutes, rem = divmod(rem, 6000)
    secs, centis = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def render_styled_subtitle_events(
    words: list[tuple[float, float, str]],
    max_chars: int,
    min_display_ms: int,
    max_display_ms: int,
    line_gap_ms: int,
    *,
    duration_s: float | None,
) -> str:
    """使用剪辑相对时间生成只含普通文本的 ASS 事件。"""
    rows = group_subtitle_rows(words, max_chars, min_display_ms, max_display_ms, line_gap_ms, duration_s=duration_s)
    events: list[str] = []
    for start, end, text in rows:
        left, right = round(start * 100), round(end * 100)
        text = _ass_plain_text_fallback(text, 0)
        if text and right > left:
            events.append(f"Dialogue: 0,{_ass_ticks(left)},{_ass_ticks(right)},Default,,0,0,0,,{text}\n")
    return "".join(events)


class _AssMotion(NamedTuple):
    start: int
    end: int
    x1: float
    x2: float
    width: float

    def left(self, tick: int) -> float:
        return self.x1 + (self.x2 - self.x1) * (tick - self.start) / (self.end - self.start)

    def follows(self, previous: _AssMotion) -> bool:
        if self.start < previous.start or self.end < previous.end:
            return False
        # 匀速轨迹的间距是线性函数，只需核对重叠首尾。预留描边与坐标舍入误差。
        gap = previous.width + 2.02
        return self.x1 >= previous.left(self.start) + gap and self.left(previous.end) >= previous.x2 + gap


def render_danmaku_ass_content(
    offsets_s: Sequence[float],
    texts: Sequence[str | None],
    duration: float,
    width: int,
    height: int,
    mode: str,
    font_size_opt: int,
    max_lines: int,
    color_hex: str,
    opacity: float,
    lifetime: float,
    max_text: int = 120,
) -> str | None:
    """面向过程单遍生成 ASS 弹幕文件内容（Python 参考实现）。"""
    if not 0 < duration <= 900:
        raise ValueError("弹幕剪辑时长必须在 0~900 秒内")
    if not 1 <= width <= 16384 or not 1 <= height <= 16384:
        raise ValueError("弹幕烧录需要有效的画面分辨率")
    if mode not in {"scroll", "top", "bottom"}:
        raise ValueError("弹幕模式无效")
    if not 12 <= font_size_opt <= 120 or not 1 <= max_lines <= 20:
        raise ValueError("弹幕字号或行数超出范围")
    if len(color_hex) != 6 or any(ch not in "0123456789abcdefABCDEF" for ch in color_hex):
        raise ValueError("弹幕颜色必须是六位 RGB 十六进制值")
    if not 0 <= opacity <= 1:
        raise ValueError("弹幕不透明度必须在 0~1 之间")
    if not 2 <= lifetime <= 20:
        raise ValueError("弹幕显示时长必须在 2~20 秒之间")
    if max_text <= 0:
        raise ValueError("弹幕字数上限必须为正数")
    n = min(len(offsets_s), len(texts))
    if any(not math.isfinite(offsets_s[i]) for i in range(n)):
        raise ValueError("弹幕时间必须为有限值")
    if n == 0:
        return None
    font_size = font_size_opt * height / 1080
    line_height = font_size * 1.4
    margin = height * 0.03
    lines = min(max_lines, max(1, int((height * 0.8 - margin) / line_height)))
    lanes: list[_AssMotion | None] = [None] * lines
    color = color_hex.upper()
    alpha = round((1 - opacity) * 255)
    primary = f"&H{alpha:02X}{color[4:6]}{color[2:4]}{color[:2]}"
    outline = f"&H{alpha:02X}000000"
    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {width}\nPlayResY: {height}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Danmaku,Microsoft YaHei,{font_size:.2f},{primary},{primary},{outline},{outline},"
        "0,0,0,0,100,100,0,0,1,1,0,7,0,0,0,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    capacity = max(1, int(width * 0.94 / font_size))
    events: list[str] = []
    for i in range(n):
        text = _ass_plain_text_fallback(texts[i], max_text)
        if not text:
            continue
        at = float(offsets_s[i])
        end = min(duration, at + lifetime)
        begin = max(0.0, at)
        if begin >= end:
            continue
        start_tick, end_tick = round(begin * 100), round(end * 100)
        if start_tick >= end_tick:
            continue
        text_width = font_size * (len(text) + 1)
        velocity = (width + text_width) / lifetime
        x1 = width - (begin - at) * velocity
        x2 = width - (end - at) * velocity
        motion = _AssMotion(start_tick, end_tick, x1, x2, text_width)
        lane = next((idx for idx, prev in enumerate(lanes) if prev is None or prev.end <= start_tick), None)
        if lane is None and mode == "scroll":
            lane = next((idx for idx, prev in enumerate(lanes) if prev is not None and motion.follows(prev)), None)
        if lane is None:
            continue
        lanes[lane] = motion
        y = margin + lane * line_height
        if mode == "scroll":
            tag = f"\\an7\\move({x1:.2f},{y:.2f},{x2:.2f},{y:.2f})"
        else:
            if len(text) > capacity:
                text = text[: capacity - 1] + "…"
            if mode == "bottom":
                y = height * 0.8 - (lane + 1) * line_height
            tag = f"\\an8\\pos({width / 2:.2f},{y:.2f})"
        start_str = _ass_timestamp_fallback(begin)
        end_str = _ass_timestamp_fallback(end)
        events.append(f"Dialogue: 0,{start_str},{end_str},Danmaku,,0,0,0,,{{{tag}\\q2}}{text}\n")
    if not events:
        return None
    return header + "".join(events)
