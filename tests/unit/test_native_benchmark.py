import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.accelerators import dispatcher
from scripts._native_benchmark import _percentiles, measure


def test_benchmark_nearest_rank_and_invalid_room_count() -> None:
    assert _percentiles(list(range(100, 0, -1))) == {"p50_ms": 0.00005, "p95_ms": 0.000095, "p99_ms": 0.000099}
    with pytest.raises(ValueError, match="房间"):
        asyncio.run(measure("pcm", 1, 2, 100))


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
