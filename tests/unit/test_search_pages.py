# ruff: noqa: D100
from __future__ import annotations

import pytest

from app.analysis.search_pages import PageCache, Window, identity
from app.db.search_epochs import Epoch


def test_rank_blocks_reassemble_in_original_order_and_expire() -> None:
    now = 1.0
    cache = PageCache(clock=lambda: now)
    keys = [f"来源:{i}" for i in range(1091)]
    cache.remember(b"a", keys)
    for start in (0, 505, 512, 519, 1024, 1091, 1200):
        for size in (0, 1, 100, 900):
            assert cache.get(b"a", start, size) == Window(keys[start : start + size], len(keys))
    cache.remember(b"b", [])
    assert cache.get(b"b", 0, 1) == Window([], 0)
    now = 90
    assert cache.get(b"a", 0, 1)
    now = 91
    assert cache.get(b"a", 0, 1) is None


def test_byte_limit_and_lru_are_independent_of_number_of_hits() -> None:
    cache = PageCache(budget=1600)
    cache.remember(b"a", ["one"])
    cache.remember(b"b", ["two"])
    assert cache.get(b"a", 0, 5) == Window(["one"], 1)
    cache.remember(b"c", ["three"])
    assert cache.get(b"b", 0, 5) is None
    cache.remember(b"d", ["long" * 1000])
    assert cache.get(b"d", 0, 5) is None
    assert cache.get(b"a", 0, 5) == Window(["one"], 1)


@pytest.mark.parametrize(
    "name",
    ["actor", "scope", "registered", "since", "until", "material", "creator", "known", "match", "category", "decision"],
)
def test_identity_binds_effective_filters_not_page(name: str) -> None:
    base = (Epoch("library", "watermark"), "file", "model", "query", "filters")
    a = identity(*base, {"limit": 5, "offset": 3, name: "a"})
    assert a == identity(*base, {name: "a"})
    assert a != identity(*base, {name: "b"})
    assert a != identity(*base[:4], "changed", {name: "a"})
    assert a != identity(Epoch("library", "new"), *base[1:], {name: "a"})
    assert a != identity(base[0], "rebuild", *base[2:], {name: "a"})
