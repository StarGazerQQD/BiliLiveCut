"""BiliLiveCut 原生加速统一分派层。

所有编译扩展只存在于 ``app.accelerators`` 命名空间。业务代码只调用本
模块；当前解释器缺少某个编译扩展时，按函数粒度回退到同语义 Python
参考实现，不保留旧 ``app.analysis`` 扩展接口。
"""

from __future__ import annotations

import importlib.machinery
import logging
import os
import re
import sys
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from datetime import datetime as _dt
from functools import lru_cache
from importlib.util import find_spec, module_from_spec, spec_from_loader
from math import isfinite
from pathlib import Path
from threading import Lock
from types import ModuleType
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, TypedDict

from rapidfuzz.distance import Levenshtein

from app.accelerators.python_fallback import speedups_round2 as _fallback_round2
from app.accelerators.python_fallback.speedups import as_text

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray


class ClusterItem(TypedDict, total=False):
    """矩阵 CPU 边界所需的候选字段，业务对象及数据库保持在调用方。"""

    asr_text: str | None
    keywords: list[str] | None
    start_ts: _dt | str | None


_logger = logging.getLogger(__name__)


def _find_windows_abi3_pyd() -> Path | None:
    """在 Windows Python 3.11+ 下定位 ``_rust_speedups.abi3.pyd`` 单二进制跨版本产物。"""
    if sys.platform != "win32" or sys.version_info < (3, 11):
        return None
    pkg = sys.modules.get("app.accelerators")
    search_paths = getattr(pkg, "__path__", None) or [str(Path(__file__).resolve().parent)]
    for entry in search_paths:
        candidate = Path(entry) / "_rust_speedups.abi3.pyd"
        if candidate.is_file():
            return candidate
    return None


def _load_abi3_module(binary_path: Path) -> ModuleType:
    """使用标准扩展加载器载入稳定 ABI 产物并注册至导入缓存。"""
    fullname = "app.accelerators._rust_speedups"
    loader = importlib.machinery.ExtensionFileLoader(fullname, str(binary_path))
    spec = spec_from_loader(fullname, loader)
    if spec is None:
        raise ImportError(f"无法为 {binary_path} 创建扩展模块规范")
    module = module_from_spec(spec)
    sys.modules[fullname] = module
    loaded = False
    try:
        loader.exec_module(module)
        loaded = True
    finally:
        if not loaded and sys.modules.get(fullname) is module:
            del sys.modules[fullname]
    pkg = sys.modules.get("app.accelerators")
    if pkg is not None:
        pkg._rust_speedups = module
    return module


_REQUIRED_EXPORTS = """
    fast_aho_has_match fast_ahocorasick_build fast_ahocorasick_search fast_char_bigrams
    apply_ordered_aliases unique_keyword_ids normalize_comment_batch normalize_comment_rows archive_receipts
    normalize_comment_indexed
    fast_cosine_similarity fast_meme_count fast_match_keywords danmaku_sentiment_statistics text_similarity_many
    representative_danmaku_statistics representative_danmaku_choices
    normalize_asr_text normalize_asr_with_indexes interval_conflicts match_intervals
    audio_bucket_indices bucket_audio_features bucket_danmaku_features
    consecutive_repeat_details asr_quality_statistics review_text_statistics pcm16_statistics
    pcm16_float32 pcm16_waveform_peaks PcmStreamAccumulator grayscale_frame_metrics batch_grayscale_frame_metrics
    silero_block silero_spans ctc_path kaldi_fbank_f32 OrderedWeightSum review_second_runs visual_deltas
    embedding_topk embedding_rows
    unpack_bilibili_danmaku_frames render_danmaku_ass_content audio_peak_offsets find_silence_ranges
    robust_relative_uplift danmaku_text_features danmaku_baseline_rate danmaku_center_weighted_rate
    detect_hotspot_ticks_soa group_srt_blocks cluster_similarity_matrix cluster_candidate_groups
    group_subtitle_rows render_styled_subtitle_events WordTimelineIndex join_word_tokens nano_word_ends
    render_shotcut_project_assets
    cluster_groups novelty_features novelty_from_features text_novelty set_native_max_threads get_native_max_threads
""".split()


def _native_incompatibility(module: object) -> str | None:
    if getattr(module, "BLC_API_VERSION", None) != 5:
        return "业务接口版本不匹配"
    for symbol in _REQUIRED_EXPORTS:
        if not callable(getattr(module, symbol, None)):
            return f"缺少可调用接口 {symbol}"
    if not callable(getattr(getattr(module, "WordTimelineIndex", None), "whole_words", None)):
        return "缺少可调用接口 WordTimelineIndex.whole_words"
    if not getattr(module, "BLC_CHAT_BYTES", False):
        return "缺少按字节传递弹幕的接口"
    if not getattr(module, "BLC_ARCHIVE_BYTES", False):
        return "缺少弹幕归档字节接口"
    return None


def _compatible_backend(module: ModuleType, origin: str) -> tuple[ModuleType | None, str | None]:
    """仅在首选产物可导入但接口过期时，再验证同目录的稳定 ABI 产物。"""
    while reason := _native_incompatibility(module):
        _logger.warning("忽略旧扩展 %s，%s，请重新构建", origin, reason)
        if sys.modules.get("app.accelerators._rust_speedups") is module:
            del sys.modules["app.accelerators._rust_speedups"]
        package = sys.modules.get("app.accelerators")
        if package is not None and getattr(package, "_rust_speedups", None) is module:
            del package._rust_speedups

        path = Path(origin)
        suffix = ".abi3.pyd" if sys.platform == "win32" else ".abi3.so"
        if not path.is_absolute() or path.name.lower().endswith((".abi3.pyd", ".abi3.so")):
            return None, None
        if path.parent not in {Path(entry) for entry in getattr(package, "__path__", ())}:
            return None, None
        if sys.platform != "win32" and suffix not in importlib.machinery.EXTENSION_SUFFIXES:
            return None, None
        stable = path.with_name("_rust_speedups" + suffix)
        if not stable.is_file() or (path.is_file() and stable.samefile(path)):
            return None, None
        module = _load_abi3_module(stable)
        origin = str(stable)
    _logger.info("加速模块(Rust): 已加载 %s", origin)
    return module, origin


# 统一 Rust 原生扩展（PyO3 abi3-py311 稳定 ABI）：承载全部文本匹配、精确重复检测（静态链接 libsais）、
# 音频数值/基线/SRT、Unicode ASR 规范化、词项新颖度、代表弹幕统计、灰度图像指标、弹幕 ASS 排版与有界 rayon 并行核。
_rust_origin: str | None = None
_rust_blocked = sys.modules.get("app.accelerators._rust_speedups", True) is None
try:
    _rust_spec = find_spec("app.accelerators._rust_speedups")
except ModuleNotFoundError as exc:
    if exc.name != "app.accelerators._rust_speedups":
        raise
    _rust_spec = None
    _rust_blocked = True

if _rust_spec is not None and Path(_rust_spec.origin or "").name.lower() not in {
    "_rust_speedups.pyd",
    "_rust_speedups.so",
}:
    import app.accelerators._rust_speedups as _rust_backend  # type: ignore[import]

    _rust_origin = str(_rust_spec.origin or "")
else:
    _win_abi3 = None if _rust_blocked else _find_windows_abi3_pyd()
    if _win_abi3 is not None:
        _rust_backend = _load_abi3_module(_win_abi3)
        _rust_origin = str(_win_abi3)
    else:
        _rust_backend = None
        if _rust_spec is not None:
            _logger.warning("忽略缺少 Python ABI 标识的旧 Rust 扩展，请用当前解释器重新构建")
        else:
            _logger.info("加速模块(Rust): 使用 Python 参考实现")

if _rust_backend is not None and _rust_origin is not None:
    _rust_backend, _rust_origin = _compatible_backend(_rust_backend, _rust_origin)
    if _rust_backend is None:
        _logger.info("加速模块(Rust): 使用 Python 参考实现")


def require_native_backend() -> ModuleType:
    """为必须运行原生代码的工具提供已经通过业务接口校验的扩展。"""
    if _rust_backend is None:
        raise RuntimeError("未加载兼容的 Rust 扩展，请先运行 tools/native/build_rust.py")
    return _rust_backend


def get_native_abi_info() -> dict[str, Any]:
    """返回当前加载的原生加速后端 ABI 与产物诊断信息。"""
    origin_name = Path(_rust_origin).name if _rust_origin else None
    is_abi3_named = bool(origin_name and (".abi3." in origin_name.lower()))
    return {
        "backend": "Rust" if _rust_backend is not None else "python",
        "origin": _rust_origin,
        "artifact_name": origin_name,
        "abi3_named": is_abi3_named,
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
    }


if _rust_backend is not None:
    _native_sentiment_statistics = _rust_backend.danmaku_sentiment_statistics
    fast_aho_has_match = _rust_backend.fast_aho_has_match
    fast_ahocorasick_build = _rust_backend.fast_ahocorasick_build
    fast_ahocorasick_search = _rust_backend.fast_ahocorasick_search
    fast_char_bigrams = _rust_backend.fast_char_bigrams
    fast_cosine_similarity = _rust_backend.fast_cosine_similarity
    fast_meme_count = _rust_backend.fast_meme_count
    _uncached_match_keywords = _rust_backend.fast_match_keywords
else:
    from app.accelerators.python_fallback.speedups import (  # type: ignore[no-redef]
        fast_aho_has_match,
        fast_ahocorasick_build,
        fast_ahocorasick_search,
        fast_char_bigrams,
        fast_cosine_similarity,
        fast_meme_count,
    )
    from app.accelerators.python_fallback.speedups import (
        fast_match_keywords as _uncached_match_keywords,
    )


@lru_cache(maxsize=8)
def _keyword_automaton(patterns: tuple[str, ...]) -> object:
    return fast_ahocorasick_build(patterns)


class _CacheStats(NamedTuple):
    hits: int
    misses: int
    currsize: int
    characters: int


class _RoomAutomata:
    """用一份最大合并词表的字符预算容纳多个不同房间的自动机。"""

    # 大小写转换可能将一个码点展开为两个。
    budget = 2 * (1024 * 128 + 500 * 80)

    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: OrderedDict[tuple[str, ...], tuple[int, object]] = OrderedDict()
        self._characters = self._hits = self._misses = 0

    def cache_info(self) -> _CacheStats:
        """返回同一时刻的命中和容量统计。"""
        with self._lock:
            return _CacheStats(self._hits, self._misses, len(self._entries), self._characters)

    def get(self, words: tuple[str, ...], size: int) -> object:
        """锁外构建，竞争插入时复用已有结果，按最近使用顺序淘汰。"""
        with self._lock:
            if found := self._entries.get(words):
                self._entries.move_to_end(words)
                self._hits += 1
                return found[1]
            self._misses += 1
        built = fast_ahocorasick_build(words)
        with self._lock:
            if found := self._entries.get(words):
                self._entries.move_to_end(words)
                return found[1]
            while len(self._entries) >= 16 or self._characters + size > self.budget:
                _, (removed, _) = self._entries.popitem(last=False)
                self._characters -= removed
            self._entries[words] = (size, built)
            self._characters += size
        return built


_large_keyword_automaton = _RoomAutomata()


def _cached_automaton(words: tuple[str | bytes, ...]) -> object | None:
    if len(words) > 1024 + 500 or not all(type(word) is str for word in words):
        return None
    size = sum(map(len, words))
    if size <= 8192:
        return _keyword_automaton(words)
    if size <= _large_keyword_automaton.budget:
        return _large_keyword_automaton.get(words, size)
    return None


@lru_cache(maxsize=16)
def _alias_plan(entries: tuple[tuple[str, str], ...]) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    ordered = sorted(entries, key=lambda pair: -len(pair[0]))
    keys = tuple(key for key, _ in ordered)
    patterns = (
        tuple(key.lower() for key in keys)
        if all(re.fullmatch(r"[\x00-\x7f\u3000-\u30ff\u4e00-\u9fff]+", key) for key in keys)
        else ()
    )
    return keys, tuple(value for _, value in ordered), patterns


def rewrite_aliases(text: str, aliases: dict[str, str], applied: set[str] | None) -> str:
    """按长度和原始顺序重写。复杂 Unicode 规则保留 Python 正则语义。"""
    keys, values, patterns = _alias_plan(tuple(aliases.items()))
    if _rust_backend is not None and patterns:
        matcher = _cached_automaton(patterns)
        if matcher is not None:
            try:
                result = _rust_backend.apply_ordered_aliases(matcher, text, values)
            except UnicodeEncodeError:
                result = None
            if result is not None:
                rewritten, indices = result
                if applied is not None:
                    applied.update(keys[i] for i in indices)
                return rewritten if indices else text
    for wrong, correct in zip(keys, values, strict=True):
        updated = re.sub(re.escape(wrong), lambda _, replacement=correct: replacement, text, flags=re.IGNORECASE)
        if applied is not None and updated != text:
            applied.add(wrong)
        text = updated
    return text


def distinct_keyword_hits(text: str, patterns: tuple[str, ...]) -> list[str]:
    """保留首次命中顺序和全部后缀，普通关键词接口仍返回重复命中。"""
    words = tuple(dict.fromkeys(word for word in patterns if word))
    if not text or not words:
        return []
    if _rust_backend is not None:
        matcher = _cached_automaton(words)
        if matcher is None:
            matcher = fast_ahocorasick_build(words)
        return [words[i] for i in _rust_backend.unique_keyword_ids(matcher, text)]
    return list(dict.fromkeys(fast_match_keywords(text, words)))


def fast_match_keywords(text: str | bytes, patterns: Iterable[str | bytes]) -> list[str]:
    """复用有界关键词自动机；按完整词表隔离房间和配置变更。"""
    text = as_text(text)
    if not text:
        return []
    words = tuple(patterns)
    if not words:
        return []
    automaton = _cached_automaton(words)
    if automaton is not None:
        return fast_ahocorasick_search(automaton, text)
    return _uncached_match_keywords(text, words)


def danmaku_sentiment_statistics(texts: Iterable[str | bytes], memes: Iterable[str | bytes]) -> tuple[int, int, int]:
    """复用梗词自动机并合并重复率与感叹号统计，不修改情绪公式。"""
    words = tuple(map(as_text, memes))
    automaton = _cached_automaton(words)
    if automaton is None:
        automaton = fast_ahocorasick_build(words)
    if _rust_backend is not None:
        return _native_sentiment_statistics(texts, automaton)
    counts: dict[str, int] = {}
    exclamations = 0
    hits = 0
    for text in map(as_text, texts):
        counts[text] = counts.get(text, 0) + 1
        exclamations += "!" in text or "！" in text
        hits += fast_aho_has_match(automaton, text)
    return max(counts.values(), default=0), exclamations, hits


def levenshtein_distance(a: str, b: str) -> int:
    """计算逐 Unicode 字符的精确编辑距离，保留复核阈值和原因中的比率。"""
    if not a:
        return len(b)
    if not b:
        return len(a)
    return Levenshtein.distance(a, b)


def _numeric_buffer(values: Sequence[float]) -> Any:
    """一维浮点数组保留精度和步长，其他数值序列沿用原有转换。"""
    import numpy as np

    if type(values) is np.ndarray and values.ndim == 1 and values.dtype.kind == "f" and values.itemsize in (4, 8):
        return values
    return np.ascontiguousarray(values, dtype=np.float64)


def representative_danmaku_statistics(
    messages: Iterable[str | None], reaction_words: Iterable[str], humor_words: Iterable[str]
) -> list[tuple[str, str, int, int, float, float, float]]:
    """一次生成代表弹幕排序所需的全部稳定统计。"""
    if _rust_backend is None:
        return _fallback_round2.representative_danmaku_statistics(messages, reaction_words, humor_words)
    return _rust_backend.representative_danmaku_statistics(messages, reaction_words, humor_words)


def representative_danmaku_choices(
    messages: Iterable[str | None], reaction_words: Iterable[str], humor_words: Iterable[str], limit: int
) -> list[tuple[str, int, str]]:
    """仅返回入选的原始正文、次数和角色，保留一次性输入。"""
    if limit <= 0:
        return []
    if _rust_backend is None:
        return _fallback_round2.representative_danmaku_choices(messages, reaction_words, humor_words, limit)
    return _rust_backend.representative_danmaku_choices(messages, reaction_words, humor_words, min(limit, sys.maxsize))


class WordTimeline(Protocol):
    """索引返回原始词序号，调用方保留文本及业务对象。"""

    def overlap(self, left: float, right: float) -> list[int]:
        """选择相交词。"""
        ...

    def uncovered(self, left: float, right: float, text: str) -> list[int] | None:
        """仅返回未完全覆盖句子的相交词序号。"""
        ...

    def whole_words(self, left: float, right: float) -> list[int]:
        """选择完整词，右端点零时长词归入下一窗。"""
        ...

    def contained_many(self, ranges: list[tuple[float, float]]) -> list[list[int]]:
        """按闭区间批量选择完整词。"""
        ...


def create_word_index(entries: tuple[tuple[str, float, float], ...]) -> WordTimeline:
    """对单次分析的不可变词快照建索引，遇到孤立代理码点时保留原字符串。"""
    if _rust_backend is None:
        return _fallback_round2.WordTimelineIndex(entries)
    try:
        return _rust_backend.WordTimelineIndex(entries)
    except UnicodeEncodeError:
        return _fallback_round2.WordTimelineIndex(entries)


def nano_word_ends(phrases: list[str], tokens: list[str]) -> list[int] | None:
    """词流和句子正文一致时返回独占结束位置，其余情形由调用方按时间分配。"""
    if _rust_backend is None:
        return None
    try:
        return _rust_backend.nano_word_ends(phrases, tokens)
    except UnicodeEncodeError:
        return None


def join_word_tokens(tokens: list[str]) -> str:
    """恢复转写词间空格和控制空白。"""
    if _rust_backend is None:
        return _fallback_round2.join_word_tokens(tokens)
    try:
        return _rust_backend.join_word_tokens(tokens)
    except UnicodeEncodeError:
        return _fallback_round2.join_word_tokens(tokens)


def normalize_asr_text(text: str) -> str:
    """执行保留 Unicode 语义的 ASR 规范化。"""
    if _rust_backend is None:
        return _fallback_round2.normalize_asr_text(text)
    return _rust_backend.normalize_asr_text(text)


def normalize_asr_with_indexes(text: str) -> tuple[str, list[int]]:
    """规范化 ASR 文本并返回精确原文位置。"""
    if _rust_backend is None:
        return _fallback_round2.normalize_asr_with_indexes(text)
    return _rust_backend.normalize_asr_with_indexes(text)


def match_interval_pairs(
    predictions: list[tuple[float, float]], truth: list[tuple[float, float]], threshold: float
) -> list[tuple[int, int]] | None:
    """返回一对一最大匹配。没有原生后端时由调用方保留原来的增广路径算法。"""
    if _rust_backend is None:
        return None
    return _rust_backend.match_intervals(predictions, truth, threshold)


def interval_conflicts(
    peak: float,
    start: float,
    end: float,
    selected: list[tuple[float, float, float]],
    cooldown_s: float,
    iou_threshold: float,
) -> bool:
    """检查候选与已选区间，时间对象和业务排序由调用方处理。"""
    if _rust_backend is not None:
        return bool(_rust_backend.interval_conflicts(peak, start, end, selected, cooldown_s, iou_threshold))
    return _fallback_round2.interval_conflicts(peak, start, end, selected, cooldown_s, iou_threshold)


def audio_bucket_indices(times: Sequence[float], duration_s: float, bucket_s: float, count: int) -> list[list[int]]:
    """为主机端 RMS 数组构建稳定分桶索引。"""
    if _rust_backend is not None:
        return _rust_backend.audio_bucket_indices(_numeric_buffer(times), duration_s, bucket_s, count)
    return _fallback_round2.audio_bucket_indices(times, duration_s, bucket_s, count)


def bucket_audio_features(
    times: Sequence[float], rms: Sequence[float], duration_s: float, bucket_s: float, count: int
) -> list[tuple[float, float, float, float, float] | None]:
    """一次完成音频分桶、首个峰值和静音占比统计。"""
    if _rust_backend is not None and count > 0 and bucket_s > 0 and isfinite(bucket_s):
        result = _rust_backend.bucket_audio_features(
            _numeric_buffer(times), _numeric_buffer(rms), duration_s, bucket_s, count
        )
        if result is not None:
            return result
    return _fallback_round2.bucket_audio_features(times, rms, duration_s, bucket_s, count)


def bucket_danmaku_features(
    rows: list[tuple[float, str, str]], tokens: Sequence[str], duration_s: float, bucket_s: float, count: int
) -> list[tuple[int, int, float, float, float, tuple[str, ...]]]:
    """按桶汇总弹幕条数、用户数、情绪和代表消息。"""
    if _rust_backend is not None and count > 0 and bucket_s > 0 and isfinite(bucket_s):
        try:
            result = _rust_backend.bucket_danmaku_features(rows, tokens, duration_s, bucket_s, count)
        except UnicodeEncodeError:
            return _fallback_round2.bucket_danmaku_features(rows, tokens, duration_s, bucket_s, count)
        return [
            (n, users, rep, intensity, emotion, tuple(texts)) for n, users, rep, intensity, emotion, texts in result
        ]
    return _fallback_round2.bucket_danmaku_features(rows, tokens, duration_s, bucket_s, count)


def asr_quality_statistics(
    text: str, min_length: int, dominance: float, repair: bool
) -> tuple[int, int, int, int, int, int]:
    """在同一后端内完成规范化、最高单字计数和重复检测。"""
    return (_rust_backend or _fallback_round2).asr_quality_statistics(text, min_length, dominance, repair)


def consecutive_repeat_details(text: str) -> tuple[int, int, int]:
    """检测精确字符循环；不访问模型、张量或设备。"""
    if not isinstance(text, str):
        raise TypeError("text 必须是 str")
    if len(text) < 3:
        return 0, 0, 0
    if _rust_backend is None:
        return _fallback_round2.consecutive_repeat_details(text)
    return _rust_backend.consecutive_repeat_details(text)


def review_text_statistics(text: str, hotwords: list[str] | None = None) -> tuple[int, int, str | None]:
    """返回复核所需的字符计数及首个热词冲突。"""
    if _rust_backend is None:
        return _fallback_round2.review_text_statistics(text, hotwords)
    return _rust_backend.review_text_statistics(text, hotwords)


def pcm16_float32(raw: bytes) -> bytes:
    """对一帧不可变 PCM16 进行归一化。"""
    if not isinstance(raw, bytes):
        raise TypeError("PCM16 帧必须是 bytes")
    return (_rust_backend or _fallback_round2).pcm16_float32(raw)


def pcm16_statistics(raw: bytes) -> tuple[int, int, int]:
    """在独立 CPU 内核中汇总 PCM16，不接收设备张量或执行文件 I/O。"""
    if _rust_backend is not None:
        return _rust_backend.pcm16_statistics(raw)
    return _fallback_round2.pcm16_statistics(raw)


def pcm16_waveform_peaks(raw: bytes, resolution: int) -> list[float]:
    """单遍扫描内存 PCM16 缓冲区并按分辨率提取归一化波形峰值。"""
    if _rust_backend is not None:
        return _rust_backend.pcm16_waveform_peaks(raw, resolution)
    return _fallback_round2.pcm16_waveform_peaks(raw, resolution)


def create_pcm_stream_accumulator(hop_samples: int) -> Any:
    """创建支持任意分块输入的面向过程流式 PCM16 帧能量累加器。"""
    if _rust_backend is not None:
        return _rust_backend.PcmStreamAccumulator(hop_samples)
    return _fallback_round2.PcmStreamAccumulator(hop_samples)


def embedding_topk(
    query: bytes,
    data: bytes | list[bytes],
    limit: int,
    min_score: float | None = None,
    *,
    slots: list[int] | None = None,
) -> list[tuple[int, float]]:
    """比较已归一化的中文语义向量，分数相同时保留输入顺序。"""
    if limit < 0:
        raise ValueError("向量结果上限不能为负数")
    if slots is not None and (isinstance(data, list) or any(i < 0 or i >= len(data) // 2048 for i in slots)):
        raise ValueError("检索索引偏移越界")
    if _rust_backend is not None:
        if isinstance(data, list):
            return _rust_backend.embedding_rows(query, data, limit, min_score)
        return _rust_backend.embedding_topk(query, data, limit, min_score, slots)
    return _fallback_round2.embedding_topk(query, data, limit, min_score, slots=slots)


def kaldi_fbank_f32(
    samples: NDArray[np.float32], *, high_freq: int = 0, subtract_mean: bool = False
) -> NDArray[np.float32]:
    """在当前音频块内计算 16 kHz 单声道特征，保持其他模块可延迟加载 NumPy。"""
    import numpy as np

    data = np.asarray(samples, dtype=np.float32)
    if data.ndim != 1 or data.size < 400:
        raise ValueError("声学输入需要至少 400 个单声道样本")
    if _rust_backend is None:
        from app.accelerators.python_fallback._fbank import kaldi_fbank_f32 as reference

        return reference(data, high_freq=high_freq, subtract_mean=subtract_mean)
    raw = data.base
    if not isinstance(raw, bytes) or len(raw) != data.nbytes or not data.flags.c_contiguous:
        raw = data.tobytes()
    result = _rust_backend.kaldi_fbank_f32(raw, high_freq=high_freq, subtract_mean=subtract_mean)
    return np.frombuffer(result, dtype=np.float32).reshape(-1, 80)


def visual_deltas(raw: bytes) -> list[tuple[float, float, float]]:
    """计算相邻 RGB 缩略帧的直方图、运动和高亮变化。"""
    if _rust_backend is not None:
        return _rust_backend.visual_deltas(raw)
    return _fallback_round2.visual_deltas(raw)


def grayscale_frame_metrics(pixels: bytes, width: int, height: int) -> tuple[float, float]:
    """单遍计算 8-bit 灰度裸帧的平均亮度与 3×3 拉普拉斯清晰度方差。"""
    if _rust_backend is not None:
        return _rust_backend.grayscale_frame_metrics(pixels, width, height)
    return _fallback_round2.grayscale_frame_metrics(pixels, width, height)


def batch_grayscale_frame_metrics(raw_stream: bytes, width: int, height: int) -> list[tuple[float, float]]:
    """批量计算连续 8-bit 灰度裸帧流的平均亮度与 3×3 拉普拉斯清晰度方差。"""
    if _rust_backend is not None:
        return _rust_backend.batch_grayscale_frame_metrics(raw_stream, width, height)
    return _fallback_round2.batch_grayscale_frame_metrics(raw_stream, width, height)


def unpack_bilibili_danmaku_frames(
    data: bytes,
    expand_fn: Any,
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
) -> list[tuple[int, Any]]:
    """有界拆解复合帧，可预筛持久化或开下播命令。转义内容仍需解析。"""
    if _rust_backend is not None:
        return _rust_backend.unpack_bilibili_danmaku_frames(
            data,
            expand_fn,
            depth=depth,
            max_frame_bytes=max_frame_bytes,
            max_decode_bytes=max_decode_bytes,
            max_decode_packets=max_decode_packets,
            max_decode_depth=max_decode_depth,
            filter_persistable=filter_persistable,
            live_events_only=live_events_only,
            chat_bytes=chat_bytes,
            archive_bytes=archive_bytes,
        )
    return _fallback_round2.unpack_bilibili_danmaku_frames(
        data,
        expand_fn,
        depth=depth,
        max_frame_bytes=max_frame_bytes,
        max_decode_bytes=max_decode_bytes,
        max_decode_packets=max_decode_packets,
        max_decode_depth=max_decode_depth,
        filter_persistable=filter_persistable,
        live_events_only=live_events_only,
        chat_bytes=chat_bytes,
        archive_bytes=archive_bytes,
    )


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
    """面向过程单遍生成完整 ASS 弹幕文件内容；无可见事件时返回 ``None``。"""
    if _rust_backend is not None:
        return _rust_backend.render_danmaku_ass_content(
            offsets_s,
            texts,
            duration,
            width,
            height,
            mode,
            font_size_opt,
            max_lines,
            color_hex,
            opacity,
            lifetime,
            max_text,
        )
    return _fallback_round2.render_danmaku_ass_content(
        offsets_s,
        texts,
        duration,
        width,
        height,
        mode,
        font_size_opt,
        max_lines,
        color_hex,
        opacity,
        lifetime,
        max_text,
    )


def audio_peak_offsets(
    times: Sequence[float],
    rms: Sequence[float],
    *,
    limit: int = 4,
    min_distance_s: float = 25.0,
    min_prominence: float = 0.15,
) -> list[float]:
    """选择按能量排序且彼此分离的局部峰值。"""
    if _rust_backend is not None:
        return _rust_backend.audio_peak_offsets(
            _numeric_buffer(times),
            _numeric_buffer(rms),
            limit,
            min_distance_s,
            min_prominence,
        )
    return _fallback_round2.audio_peak_offsets(times, rms, limit, min_distance_s, min_prominence)


def find_silence_ranges(
    times: Sequence[float],
    rms: Sequence[float],
    *,
    threshold_ratio: float = 0.15,
    min_silence_s: float = 0.3,
) -> list[tuple[float, float]]:
    """从 RMS 包络中提取连续静音区间。"""
    if _rust_backend is not None:
        return _rust_backend.find_silence_ranges(
            _numeric_buffer(times),
            _numeric_buffer(rms),
            threshold_ratio,
            min_silence_s,
        )
    return _fallback_round2.find_silence_ranges(times, rms, threshold_ratio, min_silence_s)


def robust_relative_uplift(current: float, history: Sequence[float]) -> float:
    """按当前场次历史计算稳健相对增幅。"""
    if _rust_backend is not None:
        values = history if isinstance(history, (list, tuple)) else _numeric_buffer(history)
        return float(_rust_backend.robust_relative_uplift(current, values))
    return _fallback_round2.robust_relative_uplift(current, history)


def danmaku_text_features(
    texts: Sequence[str],
    high_emotion_tokens: Sequence[str],
) -> tuple[float, float, float, tuple[str, ...]]:
    """汇总弹幕复读率、情绪强度和代表消息。"""
    if not texts:
        return 0.0, 0.0, 0.0, ()
    if _rust_backend is None:
        return _fallback_round2.danmaku_text_features(texts, high_emotion_tokens)
    try:
        repetition, intensity, high_emotion, representatives = _rust_backend.danmaku_text_features(
            list(texts) if isinstance(texts, str) else texts,
            list(high_emotion_tokens) if isinstance(high_emotion_tokens, str) else high_emotion_tokens,
        )
    except UnicodeEncodeError:
        # Python 字符串可含孤立代理码点；Rust UTF-8 无法表示，保留参考实现的文本语义。
        return _fallback_round2.danmaku_text_features(texts, high_emotion_tokens)
    return repetition, intensity, high_emotion, tuple(representatives)


def review_second_runs(rows: Sequence[str]) -> Iterable[tuple[int, int]]:
    """返回同秒行的起始位置与条数，参考路径逐行解析时间。"""
    if _rust_backend is not None:
        try:
            return _rust_backend.review_second_runs(rows)
        except UnicodeEncodeError:
            return ((i, 1) for i in range(len(rows)))
    return ((i, 1) for i in range(len(rows)))


def danmaku_baseline_rate(ts_seconds: Sequence[float], bucket_s: float = 10.0) -> tuple[float, int]:
    """按固定秒数分桶并返回弹幕速率中位数和样本总数。"""
    if len(ts_seconds) < 10:
        return 0.0, 0
    if _rust_backend is not None:
        return _rust_backend.danmaku_baseline_rate(ts_seconds, bucket_s)
    return _fallback_round2.danmaku_baseline_rate(list(ts_seconds), bucket_s)


def danmaku_center_weighted_rate(
    offsets_s: Sequence[float],
    values: Sequence[float],
    center_s: float,
    window_seconds: float,
    radius_s: float = 30.0,
    peak_weight: float = 3.0,
) -> float:
    """计算高光候选窗口中心分段线性加权弹幕速率。"""
    if _rust_backend is not None:
        return float(
            _rust_backend.danmaku_center_weighted_rate(
                offsets_s,
                values,
                center_s,
                window_seconds,
                radius_s,
                peak_weight,
            )
        )
    return _fallback_round2.danmaku_center_weighted_rate(
        offsets_s,
        values,
        center_s,
        window_seconds,
        radius_s,
        peak_weight,
    )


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
    """执行面向过程 SoA 列式热点 tick 扫描，仅返回超过触发阈值的 tick 特征行。"""
    columns = (
        valid_mask,
        dm_count,
        dm_users,
        dm_rep,
        dm_int,
        dm_emo,
        rep_msg_ids,
        msg_vocab_size,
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
        baseline_count,
        tick_count,
        min_baseline_buckets,
        detection_threshold,
        visual,
    )
    if _rust_backend is None:
        return _fallback_round2.detect_hotspot_ticks_soa(*columns)
    try:
        return _rust_backend.detect_hotspot_ticks_soa(*columns)
    except UnicodeEncodeError:
        # 仅在原生接口无法编码文本时，保留原始码点和视觉列交给参考实现。
        return _fallback_round2.detect_hotspot_ticks_soa(*columns)


if _rust_backend is not None:
    group_subtitle_rows = _rust_backend.group_subtitle_rows
    render_styled_subtitle_events = _rust_backend.render_styled_subtitle_events
else:
    group_subtitle_rows = _fallback_round2.group_subtitle_rows
    render_styled_subtitle_events = _fallback_round2.render_styled_subtitle_events


def group_srt_blocks(
    words: list[tuple[float, float, str]],
    max_chars: int = 14,
    min_display_ms: int = 800,
    max_display_ms: int = 5000,
    line_gap_ms: int = 200,
    *,
    duration_s: float | None = None,
) -> str:
    """把词级条目聚合为 SRT 字幕块。"""
    if _rust_backend is not None:
        return str(
            _rust_backend.group_srt_blocks(
                words,
                max_chars,
                min_display_ms,
                max_display_ms,
                line_gap_ms,
                duration_s=duration_s,
            )
        )
    return _fallback_round2.group_srt_blocks(
        words,
        max_chars,
        min_display_ms,
        max_display_ms,
        line_gap_ms,
        duration_s=duration_s,
    )


def _cluster_inputs(items: list[ClusterItem]) -> tuple[list[str], list[list[str]], list[int | None]] | None:
    texts: list[str] = []
    keywords: list[list[str]] = []
    dates: list[_dt | None] = []
    for item in items:
        texts.append(item.get("asr_text", "") or "")
        keywords.append([str(keyword) for keyword in (item.get("keywords", []) or [])])
        timestamp = item.get("start_ts")
        if isinstance(timestamp, str):
            try:
                timestamp = _dt.fromisoformat(timestamp)
            except ValueError:
                timestamp = None
        dates.append(timestamp if isinstance(timestamp, _dt) else None)
    anchor = next((value for value in dates if value is not None), None)
    timestamps: list[int | None] = []
    for value in dates:
        if value is None:
            timestamps.append(None)
            continue
        assert anchor is not None
        if value.tzinfo is not anchor.tzinfo:
            # 不同动态时区的 datetime 减法可能不满足可加性，保留逐对的 Python 时间语义。
            return None
        delta = value - anchor
        timestamps.append((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds)
    return texts, keywords, timestamps


def text_similarity_many(source: str, targets: list[str], *, threshold: float | None = None) -> list[float]:
    """批量比较正文。阈值附近按 Python 的累加顺序复核，避免浮点误差改变边界。"""
    if not source or not targets:
        return [0.0] * len(targets)
    if _rust_backend is None:
        return _fallback_round2.text_similarity_many(source, targets)
    try:
        scores = _rust_backend.text_similarity_many(source, targets)
    except UnicodeEncodeError:
        return _fallback_round2.text_similarity_many(source, targets)
    if threshold is not None:
        for i, score in enumerate(scores):
            if abs(score - threshold) <= 1e-12:
                scores[i] = _fallback_round2.text_similarity_many(source, [targets[i]])[0]
    return scores


def cluster_similarity_matrix(items: list[ClusterItem]) -> list[list[float]]:
    """计算 N×N 相似度矩阵并选择当前最快可用后端。"""
    if not items:
        return []
    if len(items) == 1:
        return [[0.0]]
    if _rust_backend is not None:
        inputs = _cluster_inputs(items)
        if inputs is None:
            return _fallback_round2.cluster_similarity_matrix(items)
        try:
            return _rust_backend.cluster_similarity_matrix(*inputs)
        except UnicodeEncodeError:
            return _fallback_round2.cluster_similarity_matrix(items)

    return _fallback_round2.cluster_similarity_matrix(items)


def cluster_candidate_groups(items: list[ClusterItem], threshold: float) -> list[tuple[int, list[int], float]]:
    """在一次 CPU 调用中计算并消费矩阵，保留根编号、顺序和簇内均值。"""
    if len(items) < 2:
        if not isfinite(threshold):
            raise ValueError("threshold must be finite")
        return []
    if _rust_backend is not None:
        inputs = _cluster_inputs(items)
        if inputs is not None:
            try:
                return _rust_backend.cluster_candidate_groups(*inputs, threshold)
            except UnicodeEncodeError:
                # 孤立代理码点无法传入 Rust，使用同语义参考实现。
                matrix = _fallback_round2.cluster_similarity_matrix(items)
                return _fallback_round2.cluster_groups(matrix, threshold)
    return cluster_groups(cluster_similarity_matrix(items), threshold)


def cluster_groups(matrix: list[list[float]], threshold: float) -> list[tuple[int, list[int], float]]:
    """以独立 CPU 内核执行并查集和簇内统计，保持原根编号与输出顺序。"""
    if _rust_backend is None:
        return _fallback_round2.cluster_groups(matrix, threshold)
    return _rust_backend.cluster_groups(matrix, threshold)


def archive_receipts(rows: list[tuple[str, str, str, str, str]]) -> list[tuple[int, int]]:
    """按事件种类、单笔编号、用户、正文和发生时间合并批内重投，返回首次位置和次数。"""
    if _rust_backend is not None:
        try:
            return _rust_backend.archive_receipts(rows)
        except UnicodeEncodeError:
            return _reference_receipts(rows)
    return _reference_receipts(rows)


def _reference_receipts(rows: list[tuple[str, str, str, str, str]]) -> list[tuple[int, int]]:
    first: dict[tuple[str, str, str, str, str], int] = {}
    counts: dict[int, int] = {}
    for index, row in enumerate(rows):
        position = first.setdefault(row, index) if row[1] else index
        counts[position] = counts.get(position, 0) + 1
    return list(counts.items())


def normalize_comment_rows(
    rows: list[tuple[object, object, object, object]], duration: float, offset: float
) -> tuple[list[tuple[float, str, str | None]], int, int, list[tuple[int, int]]] | None:
    """返回可直接使用的事件、统计和需由格式校验器处理的行位置。"""
    if _rust_backend is None:
        return None
    try:
        return _rust_backend.normalize_comment_rows(rows, duration, offset)
    except (UnicodeEncodeError, OverflowError):
        return None


def normalize_comment_indexed(
    rows: list[tuple[object, object, object, object]], duration: float, offset: float
) -> tuple[list[tuple[float, str, str | None]], int, int, list[tuple[int, int]], list[int]] | None:
    """在付费与普通事件混排时保留每条结果的原始位置。"""
    if _rust_backend is None:
        return None
    try:
        return _rust_backend.normalize_comment_indexed(rows, duration, offset)
    except (UnicodeEncodeError, OverflowError):
        return None


def normalize_comment_batch(
    rows: list[tuple[object, object, object, object]], duration: float, offset: float
) -> tuple[list[tuple[float, str, str | None]], int, int] | None:
    """复杂输入沿用逐行格式校验，保留完整错误位置。"""
    if _rust_backend is None:
        return None
    try:
        return _rust_backend.normalize_comment_batch(rows, duration, offset)
    except (UnicodeEncodeError, OverflowError):
        return None


def novelty_features(text: str) -> tuple[set[str], set[str]]:
    """抽取滚动检测可复用的词项和实体，不保留全局文本缓存。"""
    if _rust_backend is None:
        return _fallback_round2.novelty_features(text)
    return _rust_backend.novelty_features(text)


def novelty_from_features(
    left: set[str], right: set[str], entities: set[str], baseline_entities: set[str]
) -> tuple[float, float, float]:
    """计算已提取集合之间的新颖度。"""
    if _rust_backend is None:
        return _fallback_round2.novelty_from_features(left, right, entities, baseline_entities)
    return _rust_backend.novelty_from_features(left, right, entities, baseline_entities)


def text_novelty(current: str, baseline: str, *, include_entities: bool = True) -> tuple[float, float, float | None]:
    """提取文本词项并计算新颖度；证据生成可明确跳过不需要的实体统计。"""
    if _rust_backend is None:
        return _fallback_round2.text_novelty(current, baseline, include_entities=include_entities)
    return _rust_backend.text_novelty(current, baseline, include_entities=include_entities)


def _host_parallelism() -> int:
    return max(1, os.cpu_count() or 1)


def _initial_fallback_threads() -> int:
    raw = os.environ.get("BLC_NATIVE_THREADS", "").strip()
    if not raw:
        return 0
    try:
        parsed = int(raw)
    except ValueError:
        return 0
    if parsed <= 0:
        return 0
    return max(1, min(parsed, _host_parallelism()))


_fallback_max_threads: int = _initial_fallback_threads()


def set_native_max_threads(threads: int) -> int:
    """设置原生并行计算的最大工作线程数（``0`` 表示恢复跟随宿主可用核数）。"""
    global _fallback_max_threads
    if isinstance(threads, bool) or not isinstance(threads, int) or threads < 0:
        raise ValueError("threads 必须是非负整数")
    host = _host_parallelism()
    _fallback_max_threads = 0 if threads == 0 else max(1, min(threads, host))
    if _rust_backend is not None and hasattr(_rust_backend, "set_native_max_threads"):
        return int(_rust_backend.set_native_max_threads(threads))
    return host if _fallback_max_threads == 0 else _fallback_max_threads


def get_native_max_threads() -> int:
    """返回当前生效的原生并行计算线程上限。"""
    if _rust_backend is not None and hasattr(_rust_backend, "get_native_max_threads"):
        return int(_rust_backend.get_native_max_threads())
    host = _host_parallelism()
    return host if _fallback_max_threads == 0 else max(1, min(_fallback_max_threads, host))


def get_backend() -> str:
    """返回文本匹配后端：``Rust`` 或 ``python``。"""
    return "Rust" if _rust_backend is not None else "python"


def get_cython_backend() -> str:
    """返回数值、文本与字幕热点后端：``Rust`` 或 ``python``。"""
    return "Rust" if _rust_backend is not None else "python"


def get_repeat_backend() -> str:
    """返回精确重复检测后端：``Rust`` 或 ``python``。"""
    return "Rust" if _rust_backend is not None else "python"


def get_rust_backend() -> str:
    """返回并行聚类与弹幕文本后端：``Rust+rayon`` 或 ``python``。"""
    return "Rust+rayon" if _rust_backend is not None else "python"


def get_cluster_backend() -> str:
    """返回聚类矩阵实际后端。"""
    return "Rust+rayon" if _rust_backend is not None else "python"


__all__ = [
    "interval_conflicts",
    "match_interval_pairs",
    "danmaku_sentiment_statistics",
    "representative_danmaku_statistics",
    "representative_danmaku_choices",
    "novelty_features",
    "novelty_from_features",
    "audio_bucket_indices",
    "bucket_audio_features",
    "create_word_index",
    "WordTimeline",
    "join_word_tokens",
    "nano_word_ends",
    "bucket_danmaku_features",
    "batch_grayscale_frame_metrics",
    "visual_deltas",
    "embedding_topk",
    "normalize_asr_text",
    "normalize_asr_with_indexes",
    "cluster_candidate_groups",
    "levenshtein_distance",
    "cluster_groups",
    "create_pcm_stream_accumulator",
    "text_novelty",
    "pcm16_statistics",
    "pcm16_float32",
    "pcm16_waveform_peaks",
    "consecutive_repeat_details",
    "asr_quality_statistics",
    "review_text_statistics",
    "audio_peak_offsets",
    "cluster_similarity_matrix",
    "text_similarity_many",
    "danmaku_baseline_rate",
    "review_second_runs",
    "danmaku_center_weighted_rate",
    "danmaku_text_features",
    "detect_hotspot_ticks_soa",
    "fast_aho_has_match",
    "fast_ahocorasick_build",
    "fast_ahocorasick_search",
    "fast_char_bigrams",
    "fast_cosine_similarity",
    "fast_match_keywords",
    "rewrite_aliases",
    "distinct_keyword_hits",
    "normalize_comment_batch",
    "normalize_comment_indexed",
    "normalize_comment_rows",
    "archive_receipts",
    "fast_meme_count",
    "find_silence_ranges",
    "get_backend",
    "get_cluster_backend",
    "get_cython_backend",
    "get_native_max_threads",
    "get_rust_backend",
    "get_repeat_backend",
    "grayscale_frame_metrics",
    "group_srt_blocks",
    "group_subtitle_rows",
    "kaldi_fbank_f32",
    "render_danmaku_ass_content",
    "render_styled_subtitle_events",
    "require_native_backend",
    "robust_relative_uplift",
    "set_native_max_threads",
    "unpack_bilibili_danmaku_frames",
]
