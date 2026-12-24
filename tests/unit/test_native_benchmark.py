import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.accelerators import dispatcher
from app.accelerators.python_fallback import speedups_round2
from scripts._native_benchmark import _percentiles, measure


def test_benchmark_nearest_rank_and_invalid_room_count() -> None:
    assert _percentiles(list(range(100, 0, -1))) == {"p50_ms": 0.00005, "p95_ms": 0.000095, "p99_ms": 0.000099}
    with pytest.raises(ValueError, match="房间"):
        asyncio.run(measure("pcm", 1, 2, 100))


def test_bulk_analysis_preserves_counts_and_releases_gil() -> None:
    rows = ["高能！", "高能！", "普通", "a\0b"] * 1024
    tokens = ["高能", "普通", "能", "a\0b"]
    matcher = dispatcher.fast_ahocorasick_build(tokens)
    text = "a\0b高能短语 ßİ𐐀" * 1024
    if dispatcher.get_backend() == "Rust":
        profile = dispatcher.require_native_backend()._profile_detach
        profile(True)
        try:
            assert dispatcher.danmaku_sentiment_statistics(rows, tokens) == (2048, 2048, 4096)
        finally:
            assert profile(False) > 0
    assert dispatcher.fast_ahocorasick_search(matcher, text) == ["a\0b", "高能", "能"] * 1024
    assert dispatcher.normalize_asr_with_indexes(text) == speedups_round2.normalize_asr_with_indexes(text)
    for words in (tokens, ["", "e", "f", "g"]):
        assert dispatcher.danmaku_text_features(rows, words) == speedups_round2.danmaku_text_features(rows, words)


def test_pcm_benchmark_accounts_for_worker_time_only() -> None:
    if dispatcher.get_backend() == "Rust":
        profile = dispatcher.require_native_backend()._profile_detach
        assert profile(True) is None
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(asyncio.run, measure("pcm", 2, 2, 100)).result()
    finally:
        if dispatcher.get_backend() == "Rust":
            assert profile(False) == 0
    assert result["calls"] == 200
    assert result["peak_rss_bytes"] > 0
    assert result["cache_hits"] == result["cache_misses"] == 0
    if dispatcher.get_backend() == "Rust":
        assert 0 < result["detached_ratio"] <= 1
    else:
        assert result["detached_ratio"] is None
