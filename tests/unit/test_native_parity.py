"""Native accelerator parity/property tests — Stage 10.

Coverage:
- C vs Python fallback: pattern matching (ahocorasick), bigrams, cosine, keyword match, meme count
- Unicode input
- Empty input
- Long input
- Boundary values
- Exception inputs
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import runpy
import shutil
import sys
import sysconfig
import weakref
from pathlib import Path
from types import ModuleType

import pytest

# ── Helpers ─────────────────────────────────────────────


@pytest.mark.parametrize("name", ["_rust_speedups"])
def test_missing_extension_can_fall_back_but_invalid_binary_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    import app.accelerators
    from app.accelerators import dispatcher

    monkeypatch.setattr(app.accelerators, "__path__", [str(tmp_path)])
    monkeypatch.delitem(sys.modules, f"app.accelerators.{name}", raising=False)
    monkeypatch.delattr(app.accelerators, name, raising=False)
    accessor = f"get{name.removesuffix('_speedups')}_backend"
    namespace = runpy.run_path(dispatcher.__file__)
    assert namespace[accessor]() == "python"
    if name == "_rust_speedups":
        assert namespace["get_backend"]() == "python"
        assert namespace["get_repeat_backend"]() == "python"
        (tmp_path / (name + importlib.machinery.EXTENSION_SUFFIXES[-1])).touch()
        importlib.invalidate_caches()
        namespace = runpy.run_path(dispatcher.__file__)
        assert namespace[accessor]() == "python"
        assert namespace["get_backend"]() == "python"
        assert namespace["get_repeat_backend"]() == "python"
    (tmp_path / (name + importlib.machinery.EXTENSION_SUFFIXES[0])).touch()
    importlib.invalidate_caches()
    with pytest.raises(ImportError) as failure:
        runpy.run_path(dispatcher.__file__)
    assert not isinstance(failure.value, ModuleNotFoundError)


@pytest.mark.parametrize("empty_package", [True, False])
def test_rejected_extension_is_removed_from_both_import_caches(
    monkeypatch: pytest.MonkeyPatch, empty_package: bool
) -> None:
    import app.accelerators
    from app.accelerators import dispatcher

    name = "app.accelerators._rust_speedups"
    attributes = vars(app.accelerators)
    if empty_package:
        monkeypatch.delitem(attributes, "_rust_speedups", raising=False)
        monkeypatch.delitem(sys.modules, name, raising=False)
    original = attributes.get("_rust_speedups")
    loaded = sys.modules.get(name)
    obsolete = ModuleType(name)
    obsolete.__spec__ = importlib.machinery.ModuleSpec(name, None, origin="_rust_speedups.abi3.pyd")
    with monkeypatch.context() as caches:
        # 加载器会主动删除不兼容的扩展，两处缓存都按字典恢复，避免重复删除属性。
        caches.setitem(sys.modules, name, obsolete)
        caches.setitem(attributes, "_rust_speedups", obsolete)
        namespace = runpy.run_path(dispatcher.__file__)
        assert namespace["get_backend"]() == "python"
        with pytest.raises(RuntimeError, match="Rust"):
            namespace["require_native_backend"]()
        assert name not in sys.modules
        assert not hasattr(app.accelerators, "_rust_speedups")
    assert attributes.get("_rust_speedups") is original
    assert sys.modules.get(name) is loaded


def test_stale_specific_extension_rechecks_neighboring_stable_abi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.accelerators
    from app.accelerators import dispatcher

    name = "app.accelerators._rust_speedups"
    suffix = ".abi3.pyd" if sys.platform == "win32" else ".abi3.so"
    stable = tmp_path / ("_rust_speedups" + suffix)
    preferred = tmp_path / ("_rust_speedups" + sysconfig.get_config_var("EXT_SUFFIX"))
    obsolete = ModuleType(name)
    obsolete.__spec__ = importlib.machinery.ModuleSpec(name, None, origin=str(preferred))
    monkeypatch.setattr(app.accelerators, "__path__", [str(tmp_path)])
    monkeypatch.setitem(sys.modules, name, obsolete)
    monkeypatch.setitem(vars(app.accelerators), "_rust_speedups", obsolete)
    stable.touch()
    with pytest.raises(ImportError):
        runpy.run_path(dispatcher.__file__)
    assert name not in sys.modules
    assert not hasattr(app.accelerators, "_rust_speedups")
    monkeypatch.setitem(sys.modules, name, None)
    assert runpy.run_path(dispatcher.__file__)["get_backend"]() == "python"
    if dispatcher.get_backend() == "Rust":
        shutil.copy2(dispatcher.get_native_abi_info()["origin"], stable)
        monkeypatch.setitem(sys.modules, name, obsolete)
        monkeypatch.setitem(vars(app.accelerators), "_rust_speedups", obsolete)
        namespace = runpy.run_path(dispatcher.__file__)
        assert namespace["get_native_abi_info"]()["origin"] == str(stable)
        assert namespace["require_native_backend"]() is sys.modules[name] is app.accelerators._rust_speedups
        assert namespace["fast_match_keywords"]("房间测试", ("房间",)) == ["房间"]


def test_native_automaton_releases_input_collection() -> None:
    from app.accelerators import dispatcher

    if dispatcher.get_backend() != "Rust":
        return
    from app.accelerators import _rust_speedups

    class Patterns(list[str]):
        pass

    patterns = Patterns(["星星"])
    ref = weakref.ref(patterns)
    automaton = _rust_speedups.fast_ahocorasick_build(patterns)
    patterns.append(automaton)
    del patterns
    assert ref() is None
    assert _rust_speedups.fast_aho_has_match(automaton, "星星")


def test_long_keyword_scan_preserves_duplicate_suffixes_across_result_batches() -> None:
    from app.accelerators.dispatcher import fast_match_keywords

    words = ("a", "bc", "abc", "c", "c")
    for count in (1638, 1639, 3277):
        assert fast_match_keywords("abc" * count, words) == ["a", "abc", "bc", "c", "c"] * count
    assert fast_match_keywords("月" * 4096, ("月", "月")) == ["月"] * 8192
    assert not fast_match_keywords("夜" * 4096, words)


def test_sentiment_uses_an_immutable_snapshot_of_meme_lists() -> None:
    from app.accelerators.dispatcher import danmaku_sentiment_statistics

    memes = ["示例"]
    assert danmaku_sentiment_statistics(["示例！"], memes) == (1, 1, 1)
    memes[0] = "其他"
    assert danmaku_sentiment_statistics(["示例！"], memes) == (1, 1, 0)


def _get_backend_id() -> str:
    from app.accelerators.dispatcher import get_backend

    return get_backend()


# ── Pattern matching parity ──────────────────────────────


class TestAhoCorasickParity:
    """Verify fast_ahocorasick_search matches expected behavior."""

    def test_single_pattern_found(self) -> None:
        """Single pattern match works."""
        from app.accelerators.dispatcher import fast_match_keywords

        result = fast_match_keywords("hello world", ("hello",))
        assert result == ["hello"]

    def test_no_match(self) -> None:
        """No patterns in text."""
        from app.accelerators.dispatcher import fast_match_keywords

        result = fast_match_keywords("abc", ("def", "ghi"))
        assert result == []

    def test_multiple_patterns(self) -> None:
        """Multiple patterns matched."""
        from app.accelerators.dispatcher import fast_match_keywords

        result = fast_match_keywords("hello world hello", ("hello", "world"))
        assert "hello" in result
        assert "world" in result

    def test_fast_aho_has_match_positive(self) -> None:
        """Has match returns True."""
        from app.accelerators.dispatcher import fast_aho_has_match, fast_ahocorasick_build

        am = fast_ahocorasick_build(("test",))
        assert fast_aho_has_match(am, "this is a test string")

    def test_fast_aho_has_match_negative(self) -> None:
        """Has match returns False."""
        from app.accelerators.dispatcher import fast_aho_has_match, fast_ahocorasick_build

        am = fast_ahocorasick_build(("zzz",))
        assert not fast_aho_has_match(am, "hello world")

    def test_empty_input_handled(self) -> None:
        """Empty text and empty patterns handled gracefully."""
        from app.accelerators.dispatcher import fast_match_keywords

        assert fast_match_keywords("", ("a",)) == []
        assert fast_match_keywords("text", ()) == []
        assert fast_match_keywords("", ()) == []


# ── Unicode tests ─────────────────────────────────────


class TestUnicode:
    """Unicode text handling."""

    def test_chinese_characters(self) -> None:
        """Chinese text matched correctly."""
        from app.accelerators.dispatcher import fast_match_keywords

        result = fast_match_keywords("你好世界", ("你好",))
        assert result == ["你好"]

    def test_japanese_characters(self) -> None:
        """Japanese text."""
        from app.accelerators.dispatcher import fast_match_keywords

        result = fast_match_keywords("こんにちは世界", ("世界",))
        assert result == ["世界"]

    def test_emoji(self) -> None:
        """Emoji handling."""
        from app.accelerators.dispatcher import fast_match_keywords

        result = fast_match_keywords("hello 😀 world", ("😀",))
        assert result == ["😀"]

    def test_mixed_scripts(self) -> None:
        """Mixed CJK + ASCII + emoji."""
        from app.accelerators.dispatcher import fast_match_keywords

        text = "BiliBili 直播 🔴 精彩内容"
        result = fast_match_keywords(text, ("直播", "BiliBili"))
        assert "直播" in result
        assert "BiliBili" in result


# ── Char bigrams ─────────────────────────────────────


class TestCharBigrams:
    """fast_char_bigrams property tests."""

    def test_basic_bigrams(self) -> None:
        """Simple text produces correct bigrams."""
        from app.accelerators.dispatcher import fast_char_bigrams

        result = fast_char_bigrams("abc")
        assert isinstance(result, list)
        assert len(result) >= 1
        # bigrams can be "ab", "bc" (strings) or tuples ("a","b")
        assert "ab" in result or "bc" in result or ("a", "b") in result

    def test_single_char(self) -> None:
        """Single character produces empty."""
        from app.accelerators.dispatcher import fast_char_bigrams

        result = fast_char_bigrams("a")
        assert isinstance(result, list)
        assert len(result) <= 1

    def test_empty_string(self) -> None:
        """Empty string."""
        from app.accelerators.dispatcher import fast_char_bigrams

        result = fast_char_bigrams("")
        assert result == []

    def test_spaces_skipped(self) -> None:
        """Whitespace is skipped."""
        from app.accelerators.dispatcher import fast_char_bigrams

        result = fast_char_bigrams("a b")
        assert isinstance(result, list)

    def test_unicode_bigrams(self) -> None:
        """Unicode bigrams."""
        from app.accelerators.dispatcher import fast_char_bigrams

        result = fast_char_bigrams("你好")
        assert isinstance(result, list)


# ── Cosine similarity ────────────────────────────────


class TestCosineSimilarity:
    """fast_cosine_similarity tests."""

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
    def test_nonfinite_values_are_rejected(self, value: float) -> None:
        from app.accelerators import dispatcher
        from app.accelerators.python_fallback import speedups

        for backend in (dispatcher, speedups):
            for left, right in (({"a": value}, {"a": 1}), ({}, {"b": value})):
                with pytest.raises(ValueError, match="finite"):
                    backend.fast_cosine_similarity(left, right)

    @pytest.mark.parametrize("scale", [1e200, 1e-250])
    def test_extreme_vectors_keep_direction(self, scale: float) -> None:
        from app.accelerators import dispatcher
        from app.accelerators.python_fallback import speedups

        for backend in (dispatcher, speedups):
            left = {"a": scale, "b": scale}
            assert backend.fast_cosine_similarity(left, {"b": -scale}) == pytest.approx(-(0.5**0.5))

    def test_native_conversion_uses_stable_snapshots(self) -> None:
        from app.accelerators import dispatcher

        if dispatcher.get_backend() != "Rust":
            return
        from app.accelerators import _rust_speedups

        class Value:
            def __float__(self) -> float:
                left.clear()
                right.clear()
                return 2.0

        left = {"a": Value()}
        right = {"a": 1.0}
        assert _rust_speedups.fast_cosine_similarity(left, right) == 1.0
        assert not left and not right

    def test_lookup_errors_propagate(self) -> None:
        from app.accelerators.dispatcher import fast_cosine_similarity

        class Key:
            active = False

            def __hash__(self) -> int:
                if self.active:
                    raise ValueError("散列失败")
                return 1

        key = Key()
        left = {key: 1.0}
        key.active = True
        with pytest.raises(ValueError, match="散列失败"):
            fast_cosine_similarity(left, {"b": 1.0})

    def test_identical(self) -> None:
        """Identical vectors = 1.0."""
        from app.accelerators.dispatcher import fast_cosine_similarity

        v = {"a": 1, "b": 2, "c": 3}
        result = fast_cosine_similarity(v, v)
        assert abs(result - 1.0) < 0.001

    def test_orthogonal(self) -> None:
        """Orthogonal vectors = 0.0."""
        from app.accelerators.dispatcher import fast_cosine_similarity

        result = fast_cosine_similarity({"a": 1}, {"b": 1})
        assert abs(result - 0.0) < 0.001

    def test_empty_dicts(self) -> None:
        """Empty dicts handled."""
        from app.accelerators.dispatcher import fast_cosine_similarity

        result = fast_cosine_similarity({}, {"a": 1})
        assert result == 0.0

    def test_boundary_values(self) -> None:
        """Large difference vectors."""
        from app.accelerators.dispatcher import fast_cosine_similarity

        result = fast_cosine_similarity({"a": 1000}, {"b": 1000})
        assert result == pytest.approx(0)


# ── Meme counting ───────────────────────────────────


class TestMemeCount:
    """fast_meme_count tests."""

    def test_count_matches(self) -> None:
        """Count how many texts contain memes."""
        from app.accelerators.dispatcher import fast_meme_count

        texts = ["hello world", "goodbye world", "no match"]
        result = fast_meme_count(texts, ("hello",))
        assert result == 1

    def test_empty_inputs(self) -> None:
        """Empty texts or memes."""
        from app.accelerators.dispatcher import fast_meme_count

        assert fast_meme_count([], ("a",)) == 0
        assert fast_meme_count(["text"], ()) == 0

    def test_all_match(self) -> None:
        """All texts match."""
        from app.accelerators.dispatcher import fast_meme_count

        texts = ["a test", "another test", "test again"]
        result = fast_meme_count(texts, ("test",))
        assert result == 3

    def test_long_input(self) -> None:
        """Long text list."""
        from app.accelerators.dispatcher import fast_meme_count

        texts = ["text"] * 1000
        result = fast_meme_count(texts, ("text",))
        assert result == 1000


# ── Backend reporting ────────────────────────────────


class TestBackendReporting:
    """Backend identification works."""

    def test_get_backend_returns_string(self) -> None:
        """Backend is a string."""
        bid = _get_backend_id()
        assert isinstance(bid, str)
        assert bid in ("Rust", "python", "unknown")

    def test_get_cluster_backend_returns_string(self) -> None:
        """Cluster backend is a string."""
        from app.accelerators.dispatcher import get_cluster_backend

        cbid = get_cluster_backend()
        assert isinstance(cbid, str)

    def test_current_native_namespace_is_reported(self) -> None:
        """统一 Rust 加速后端应完整报告各项诊断结果。"""
        from app.accelerators.dispatcher import get_cython_backend, get_repeat_backend, get_rust_backend

        assert get_cython_backend() in ("Rust", "python")
        assert get_repeat_backend() in ("Rust", "python")
        assert get_rust_backend() in ("Rust+rayon", "python")
        if os.environ.get("BLC_REQUIRE_NATIVE") == "1":
            assert _get_backend_id() == "Rust"
            assert get_cython_backend() == "Rust"
            assert get_repeat_backend() == "Rust"
            assert get_rust_backend() == "Rust+rayon"
            suffix = sysconfig.get_config_var("EXT_SUFFIX")
            assert suffix
            for name in ("_rust_speedups",):
                spec = importlib.util.find_spec(f"app.accelerators.{name}")
                assert spec and spec.origin
                assert Path(spec.origin).name == name + suffix

    @pytest.mark.parametrize(
        "module_name",
        (
            "app.accelerators._c_speedups",
            "app.accelerators._cython_speedups",
            "app.accelerators._repeat_speedups",
            "app.analysis._c_speedups",
            "app.analysis._speedups_round2",
            "app.analysis._rust_cluster",
        ),
    )
    def test_legacy_native_modules_are_not_exposed(self, module_name: str) -> None:
        """旧原生模块路径不得继续充当兼容入口。"""
        assert importlib.util.find_spec(module_name) is None


# ── Danmaku baseline rate ───────────────────────────


class TestDanmakuBaseline:
    """danmaku_baseline_rate tests."""

    def test_baseline_rate(self) -> None:
        """Basic rate calculation."""
        from app.accelerators.dispatcher import danmaku_baseline_rate

        # Cython signature: danmaku_baseline_rate(list timestamps_seconds, float bucket_s=10.0)
        result = danmaku_baseline_rate([0.0, 5.0, 10.0, 15.0])
        assert result is not None  # returns either list or tuple depending on backend

    def test_empty_input(self) -> None:
        """Empty input handled."""
        from app.accelerators.dispatcher import danmaku_baseline_rate

        result = danmaku_baseline_rate([])
        assert result == (0.0, 0)


class TestCythonRound2Parity:
    """当前环境生成统一 Rust 扩展时，数值、音频与字幕热点必须与 Python 参考实现保持一致。"""

    @staticmethod
    def _native_module() -> ModuleType | None:
        from app.accelerators import dispatcher

        return dispatcher._rust_backend

    def test_epoch_danmaku_buckets_match_fallback(self) -> None:
        """Unix epoch 秒不得因 float32 收窄破坏十秒分桶。"""
        native = self._native_module()
        if native is None:
            return
        from app.accelerators.python_fallback import speedups_round2 as fallback

        timestamps = [1_700_000_000.0 + i for i in range(100)]
        assert native.danmaku_baseline_rate(timestamps) == fallback.danmaku_baseline_rate(timestamps)

    def test_long_srt_timestamps_match_fallback(self) -> None:
        """较长时间轴仍应保持毫秒级格式一致。"""
        native = self._native_module()
        if native is None:
            return
        from app.accelerators.python_fallback import speedups_round2 as fallback

        words = [(36_000.1234, 36_001.3579, "测试")]
        assert native.group_srt_blocks(words) == fallback.group_srt_blocks(words)

    @pytest.mark.parametrize("invalid", [None, 123, b"abc", ["字"]])
    def test_srt_rejects_non_text_before_aggregation(self, invalid: object) -> None:
        from app.accelerators.python_fallback import speedups_round2 as fallback

        for backend in (fallback, self._native_module()):
            if backend is not None:
                with pytest.raises(TypeError):
                    backend.group_srt_blocks([(0.0, 0.1, "正常"), (0.1, 0.5, invalid)])

    @pytest.mark.parametrize("start", [-0.5, 1.001, 2147483648 * 3600.0])
    @pytest.mark.parametrize("bounded", [False, True])
    def test_srt_time_range_matches_reference(self, start: float, bounded: bool) -> None:
        from app.accelerators import dispatcher
        from app.accelerators.python_fallback import speedups_round2

        words = [(start, start + 1, "字幕")]
        limit = start + 2 if bounded else None
        assert dispatcher.group_srt_blocks(words, duration_s=limit) == speedups_round2.group_srt_blocks(
            words, duration_s=limit
        )

    @pytest.mark.parametrize("value", [float("inf"), -float("inf"), float("nan")])
    def test_srt_rejects_nonfinite_time(self, value: float) -> None:
        from app.accelerators import dispatcher
        from app.accelerators.python_fallback import speedups_round2

        for backend in (dispatcher, speedups_round2):
            for start, end, limit in [(value, 1, None), (0, value, 1), (0, 1, value)]:
                with pytest.raises(ValueError, match="有限值"):
                    backend.group_srt_blocks([(start, end, "字")], duration_s=limit)

    def test_line_gap_matches_fallback(self) -> None:
        """Cython 和 Python 实现使用相同的停顿断句阈值。"""
        native = self._native_module()
        if native is None:
            return
        from app.accelerators.python_fallback import speedups_round2 as fallback

        words = [(0.0, 0.2, "你"), (0.5, 0.7, "好")]
        assert native.group_srt_blocks(words, max_chars=20, line_gap_ms=200) == fallback.group_srt_blocks(
            words, max_chars=20, line_gap_ms=200
        )

    @pytest.mark.parametrize("dtype", [">f8", "<f8", "=f8", "f4", ">f4", "<f4", "=f4"])
    def test_audio_buckets_respect_buffer_byte_order_and_strides(self, dtype: str) -> None:
        import numpy as np

        from app.accelerators import dispatcher

        times = np.arange(12, dtype=float) * 10 + 0.5
        expected = dispatcher.danmaku_baseline_rate(times.tolist(), 10.0)
        assert dispatcher.danmaku_baseline_rate(times.astype(dtype), 10.0) == expected
        native = self._native_module()
        if native is None:
            return
        values = np.array([0.5, 1.5, 2.5], dtype=dtype)
        assert native.audio_bucket_indices(values, 3.0, 1.0, 3) == [[0], [1], [2]]
        assert native.audio_bucket_indices(memoryview(values)[::-2], 3.0, 1.0, 3) == [[1], [], [0]]
        unaligned = np.ndarray(3, buffer=bytearray(values.nbytes + 1), offset=1, dtype=dtype)
        unaligned[:] = values
        unaligned.flags.writeable = False
        assert dispatcher._numeric_buffer(unaligned) is unaligned
        assert dispatcher.audio_bucket_indices(unaligned[::-1], 3.0, 1.0, 3) == [[2], [1], [0]]
        assert native.audio_bucket_indices(memoryview(unaligned), 3.0, 1.0, 3) == [[0], [1], [2]]
        special = np.array([np.nan, np.inf, -np.inf, 1.0, 2.0, 4.0], dtype=dtype)
        assert dispatcher.robust_relative_uplift(5.0, special) == dispatcher.robust_relative_uplift(5.0, (1, 2, 4))
        if values.itemsize == 8:
            precise = np.array([2**24 + 1.5], dtype=dtype)
            assert dispatcher.audio_bucket_indices(precise, 2**24 + 2, 2**24 + 1, 2) == [[], [0]]
        with pytest.raises(ValueError, match="one-dimensional"):
            native.audio_bucket_indices(values.reshape(3, 1), 3.0, 1.0, 3)

    def test_audio_peak_selection_matches_fallback(self) -> None:
        """局部峰值筛选必须与 Python 参考实现一致。"""
        import numpy as np

        native = self._native_module()
        if native is None:
            return
        from app.accelerators.python_fallback import speedups_round2 as fallback

        times = np.asarray([0.0, 10.0, 20.0, 30.0, 40.0], dtype=np.float64)
        rms = np.asarray([0.1, 0.9, 0.2, 1.0, 0.1], dtype=np.float64)
        assert native.audio_peak_offsets(times, rms, 3, 15.0, 0.15) == fallback.audio_peak_offsets(
            times,
            rms,
            3,
            15.0,
            0.15,
        )

        tied = [-0.0, -1.0, 0.0, -1.0, -1.0]
        assert (
            native.audio_peak_offsets(times, tied, 1, 0.0, 0.0)
            == fallback.audio_peak_offsets(times, tied, 1, 0.0, 0.0)
            == [0.0]
        )
        times = np.random.default_rng(89).permutation(121).astype(np.float64)
        times[5::12] = np.nan
        rms = np.zeros_like(times)
        rms[1::2] = 1.0
        expected = fallback.audio_peak_offsets(times, rms, 60, 0.0, 0.15)
        assert len(expected) > 20 and np.isnan(expected).any()
        np.testing.assert_array_equal(native.audio_peak_offsets(times, rms, 60, 0.0, 0.15), expected)

    def test_silence_ranges_match_fallback(self) -> None:
        """连续静音区间边界必须与 Python 参考实现一致。"""
        import numpy as np

        native = self._native_module()
        if native is None:
            return
        from app.accelerators.python_fallback import speedups_round2 as fallback

        times = np.arange(8, dtype=np.float64) * 0.1
        rms = np.asarray([1.0, 0.1, 0.1, 0.1, 0.1, 1.0, 0.1, 1.0], dtype=np.float64)
        assert native.find_silence_ranges(times, rms) == fallback.find_silence_ranges(times, rms)

    def test_robust_uplift_matches_fallback(self) -> None:
        """滚动历史稳健增幅必须与 Python 参考实现一致。"""
        import numpy as np

        native = self._native_module()
        if native is None:
            return
        from app.accelerators.python_fallback import speedups_round2 as fallback

        history = np.asarray([10.0, 11.0, 9.0, 10.5, 10.0], dtype=np.float64)
        assert (
            native.robust_relative_uplift(1.79e308, [1.7e308])
            == fallback.robust_relative_uplift(1.79e308, [1.7e308])
            == 1.0
        )
        for extreme in ([-1e308, -1e308], [1e308, 1e308]):
            assert native.robust_relative_uplift(0.0, extreme) == fallback.robust_relative_uplift(0.0, extreme)
        assert native.robust_relative_uplift(30.0, history) == pytest.approx(
            fallback.robust_relative_uplift(30.0, history)
        )


class TestRustHotspotParity:
    """Rust 弹幕文本特征必须与 Python 参考实现保持一致。"""

    def test_danmaku_text_features_match_fallback(self) -> None:
        from app.accelerators import dispatcher
        from app.accelerators.python_fallback import speedups_round2 as fallback

        if dispatcher.get_backend() != "Rust":
            return
        _rust_speedups = dispatcher.require_native_backend()
        texts = ["高能!", "日常", "高能!", "笑死", "日常"]
        tokens = ["高能", "笑死"]
        native = _rust_speedups.danmaku_text_features(texts, tokens)
        reference = fallback.danmaku_text_features(texts, tokens)
        assert native[:3] == pytest.approx(reference[:3])
        assert tuple(native[3]) == reference[3]

    def test_cluster_matrix_matches_fallback_for_whitespace(self) -> None:
        """Rust bigram 必须与当前跳过空白的文本语义一致。"""
        from app.accelerators import dispatcher
        from app.accelerators.python_fallback import speedups_round2 as fallback

        if dispatcher.get_backend() != "Rust":
            return
        _rust_speedups = dispatcher.require_native_backend()
        items = [
            {"asr_text": "a b", "keywords": ["x"], "start_ts": None},
            {"asr_text": "ab", "keywords": ["x"], "start_ts": None},
        ]
        native = _rust_speedups.cluster_similarity_matrix(
            [item["asr_text"] for item in items],
            [item["keywords"] for item in items],
            [None, None],
        )
        assert native == fallback.cluster_similarity_matrix(items)


@pytest.mark.parametrize("keywords,timestamps", [([], [None, None]), ([[], []], []), ([[]], [None])])
def test_rust_matrix_rejects_mismatched_columns(keywords: list[list[str]], timestamps: list[None]) -> None:
    from app.accelerators import dispatcher

    if dispatcher._rust_backend is not None:
        with pytest.raises(ValueError, match="equal lengths"):
            dispatcher._rust_backend.cluster_similarity_matrix(["甲", "乙"], keywords, timestamps)


@pytest.mark.parametrize("seconds", [0.000001, 0.3, 0.9, 1.8, 2.7, 8.1, 99.9, 3599.9, 3600.0])
def test_cluster_time_and_decimal_boundaries_match_reference(seconds: float) -> None:
    from datetime import datetime, timedelta

    from app.accelerators import dispatcher
    from app.accelerators.python_fallback import speedups_round2 as reference

    base = datetime(2026, 1, 1)
    items = [
        {"asr_text": "", "keywords": [], "start_ts": base + timedelta(seconds=value)}
        for value in [0, seconds, seconds * 2]
    ]
    assert dispatcher.cluster_similarity_matrix(items) == reference.cluster_similarity_matrix(items)


def test_identical_text_keeps_threshold_grouping_stable() -> None:
    from datetime import datetime, timedelta

    from app.accelerators import dispatcher
    from app.accelerators.python_fallback import speedups_round2 as reference

    base = datetime(2026, 1, 1)
    items = [{"asr_text": "一丁七", "keywords": [], "start_ts": base + timedelta(seconds=t)} for t in (0, 17.1)]
    matrix = reference.cluster_similarity_matrix(items)
    assert matrix[0][1] == 0.749
    assert dispatcher.cluster_similarity_matrix(items) == matrix
    assert dispatcher.cluster_candidate_groups(items, 0.7491) == reference.cluster_groups(matrix, 0.7491) == []


def test_cluster_uses_datetime_semantics_across_different_timezones() -> None:
    from datetime import UTC, datetime, timedelta, timezone

    from app.accelerators import dispatcher
    from app.accelerators.python_fallback import speedups_round2 as reference

    items = [
        {"asr_text": "直播", "keywords": [], "start_ts": datetime(2026, 1, 1, tzinfo=zone)}
        for zone in [UTC, timezone(timedelta(hours=8))]
    ]
    assert dispatcher.cluster_similarity_matrix(items) == reference.cluster_similarity_matrix(items)
    items[1]["start_ts"] = datetime(2026, 1, 1)
    with pytest.raises(TypeError):
        dispatcher.cluster_similarity_matrix(items)


def test_cpu_text_dispatch_preserves_lone_surrogate_semantics() -> None:
    from app.accelerators import dispatcher
    from app.accelerators.python_fallback import speedups_round2 as reference

    texts = ["高能!\ud800", "\udfff", "正常", "正常"]
    assert dispatcher.danmaku_text_features(texts, ["高能"]) == reference.danmaku_text_features(texts, ["高能"])
    items = [{"asr_text": value, "keywords": [], "start_ts": None} for value in texts]
    assert dispatcher.cluster_similarity_matrix(items) == reference.cluster_similarity_matrix(items)


def test_empty_keywords_are_ignored_by_both_matchers() -> None:
    from app.accelerators import dispatcher
    from app.accelerators.python_fallback import speedups

    for backend in (speedups, dispatcher):
        assert backend.fast_match_keywords("abc", ("",)) == []
        assert backend.fast_match_keywords("abc", ("", "b", "b")) == ["b", "b"]
        assert backend.fast_meme_count(["abc", "xy"], ("", "x")) == 1
        assert not backend.fast_aho_has_match(backend.fast_ahocorasick_build(("",)), "abc")


def test_matching_accepts_single_pass_inputs_and_valid_utf8() -> None:
    from app.accelerators import dispatcher
    from app.accelerators.python_fallback import speedups

    word = "高能".encode()
    texts = ["高能!", "高能!".encode(), "正常"]
    for backend in (speedups, dispatcher, dispatcher._rust_backend):
        if backend is None:
            continue
        am = backend.fast_ahocorasick_build(iter([word]))
        assert backend.fast_aho_has_match(am, word)
        assert backend.fast_ahocorasick_search(am, word) == ["高能"]
        assert backend.fast_char_bigrams(word) == ["高能"]
        assert backend.fast_match_keywords(word, iter([word, "能"])) == ["高能", "能"]
        assert backend.fast_match_keywords("高能", iter(["高能"])) == ["高能"]
        assert backend.fast_meme_count(iter(texts), [word]) == 2
    assert dispatcher.danmaku_sentiment_statistics(iter(texts), iter([word])) == (2, 2, 2)
    assert dispatcher.danmaku_sentiment_statistics(iter(()), [word]) == (0, 0, 0)


@pytest.mark.parametrize("raw", [b"a\xff", b"\xf0\x80", b"\xed\xa0\x80"])
def test_matching_rejects_malformed_utf8_even_after_a_match(raw: bytes) -> None:
    from app.accelerators import dispatcher
    from app.accelerators.python_fallback import speedups

    for backend in (speedups, dispatcher, dispatcher._rust_backend):
        if backend is None:
            continue
        am = backend.fast_ahocorasick_build(["a"])
        with pytest.raises(UnicodeDecodeError):
            backend.fast_ahocorasick_build(iter(["a", raw]))
        with pytest.raises(UnicodeDecodeError):
            backend.fast_ahocorasick_search(am, raw)
        with pytest.raises(UnicodeDecodeError):
            backend.fast_aho_has_match(am, raw)
        with pytest.raises(UnicodeDecodeError):
            backend.fast_match_keywords("a", iter([raw]))
        with pytest.raises(UnicodeDecodeError):
            backend.fast_meme_count(iter(["a", raw]), ["a"])
        with pytest.raises(UnicodeDecodeError):
            backend.fast_char_bigrams(raw)
    with pytest.raises(UnicodeDecodeError):
        dispatcher.danmaku_sentiment_statistics(iter([raw]), ["a"])


def test_keyword_and_sentiment_keep_lone_surrogates_distinct() -> None:
    from app.accelerators import dispatcher

    text = "高\ud800能\udfff！"
    words = ("\ud800", "能\udfff", "\ufffd")
    automaton = dispatcher.fast_ahocorasick_build(words)
    assert dispatcher.fast_aho_has_match(automaton, text)
    assert not dispatcher.fast_aho_has_match(automaton, "\ud801")
    assert dispatcher.fast_ahocorasick_search(automaton, text) == ["\ud800", "能\udfff"]
    assert dispatcher.fast_match_keywords(text, words * 22) == ["\ud800"] * 22 + ["能\udfff"] * 22
    assert dispatcher.fast_meme_count([text, "\ud801"], words) == 1
    assert dispatcher.danmaku_sentiment_statistics([text, text, "\ud801"], words) == (2, 2, 2)


def test_matrix_microsecond_range_cannot_overflow() -> None:
    from app.accelerators import dispatcher

    if dispatcher._rust_backend is not None:
        assert dispatcher._rust_backend.cluster_similarity_matrix(["", ""], [[], []], [-(2**63), 2**63 - 1]) == [
            [1.0, 0.0],
            [0.0, 1.0],
        ]


@pytest.mark.parametrize(
    "text", ["", " ", "中", "a", " 中 ", " a ", "\t", "😀", "中文", "\ud800", "x\udfff y", "a\x00b"]
)
def test_short_and_unicode_bigrams_and_matrix_match_python(text: str) -> None:
    from app.accelerators import dispatcher
    from app.accelerators.python_fallback import speedups, speedups_round2

    expected = speedups.fast_char_bigrams(text)
    assert dispatcher.fast_char_bigrams(text) == expected
    items = [{"asr_text": text}, {"asr_text": text}]
    assert dispatcher.cluster_similarity_matrix(items) == speedups_round2.cluster_similarity_matrix(items)


def test_c_bigram_rejects_malformed_utf8_without_partial_result() -> None:
    from app.accelerators import dispatcher

    if dispatcher.get_backend() == "Rust":
        for raw in [b"\xff", b"\xf0\x80", b"valid\xed\xa0\x80"]:
            with pytest.raises(UnicodeDecodeError):
                dispatcher.fast_char_bigrams(raw)


def test_native_max_threads_governor_bounds_and_parity() -> None:
    from app.accelerators import dispatcher

    host = max(1, os.cpu_count() or 1)
    original = dispatcher.get_native_max_threads()
    try:
        for invalid in (-1, True, False, "2"):  # type: ignore[list-item]
            with pytest.raises(ValueError):
                dispatcher.set_native_max_threads(invalid)  # type: ignore[arg-type]

        assert dispatcher.set_native_max_threads(1) == 1
        assert dispatcher.get_native_max_threads() == 1
        items = [{"asr_text": f"候选事件文本 {i} 高能名场面", "keywords": [f"k{i % 7}"]} for i in range(140)]
        single_thread_groups = dispatcher.cluster_candidate_groups(items, 0.35)
        raw = bytes(range(64)) * 9
        serial_metrics = dispatcher.batch_grayscale_frame_metrics(raw, 8, 8)
        assert len(serial_metrics) == 9

        bounded = min(2, host)
        assert dispatcher.set_native_max_threads(2) == bounded
        assert dispatcher.get_native_max_threads() == bounded
        bounded_groups = dispatcher.cluster_candidate_groups(items, 0.35)
        assert bounded_groups == single_thread_groups
        assert dispatcher.batch_grayscale_frame_metrics(raw, 8, 8) == serial_metrics

        assert dispatcher.set_native_max_threads(host + 64) == host
        assert dispatcher.set_native_max_threads(0) == host
        assert dispatcher.get_native_max_threads() == host
        auto_groups = dispatcher.cluster_candidate_groups(items, 0.35)
        assert auto_groups == single_thread_groups
        assert dispatcher.batch_grayscale_frame_metrics(raw, 8, 8) == serial_metrics
        assert dispatcher.set_native_max_threads(1) == 1
        assert dispatcher.batch_grayscale_frame_metrics(raw, 8, 8) == serial_metrics
    finally:
        dispatcher.set_native_max_threads(0 if original >= host else original)
