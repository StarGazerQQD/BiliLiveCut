# ruff: noqa: D100
from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np
import pytest

from app.accelerators import dispatcher
from app.accelerators.python_fallback import speedups_round2 as reference
from app.analysis.hybrid import SearchUnavailable, fuse, rank

if TYPE_CHECKING:
    from pathlib import Path


def test_rrf_fuses_before_paging_and_deduplicates() -> None:
    assert fuse(["A", "A", "B"], ["B", "C", "B"]) == ["B", "A", "C"]
    assert fuse([], []) == []


@pytest.mark.parametrize("size", [0, 1, 99, 100, 101, 10000])
def test_late_lexical_hit_is_fused_before_slicing(size: int) -> None:
    lexical = [f"source-{i:05d}" for i in range(size)]
    overlap = lexical[-1:] * 3
    ranked = fuse(lexical + overlap, overlap + ["semantic"])
    assert len(ranked) == size + 1
    if size:
        assert ranked[0] == lexical[-1]
    assert len(set(ranked)) == len(ranked)


def test_rank_threshold_and_duplicate_chunks() -> None:
    from app.analysis.hybrid import _chunks

    assert [len(s) for _, s in _chunks([("key", "文" * 865)])] == [448, 448, 33]
    query = np.zeros(512, dtype="<f4")
    query[0] = 1
    rows = np.zeros((3, 512), dtype="<f4")
    rows[:, 0] = [0.5, np.nextafter(np.float32(0.5), np.float32(0)), 0.5]
    rows[:, 1] = np.sqrt(1 - rows[:, 0] ** 2)
    for module in (reference, dispatcher):
        assert [i for i, score in module.embedding_topk(query.tobytes(), rows.tobytes(), 3) if score >= 0.5] == [0, 2]


def test_hybrid_rank_requires_opt_in_assets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    with pytest.raises(SearchUnavailable, match="安装"):
        rank("今天", [], [])


def test_topk_checked_float32_and_ties() -> None:
    rng = np.random.default_rng(512)
    rows = rng.normal(size=(300, 512)).astype("<f4")
    rows /= np.linalg.norm(rows, axis=1, keepdims=True)
    rows[2] = rows[0]
    query = rows[0].tobytes()
    best = reference.embedding_topk(query, rows.tobytes(), 20)
    actual = dispatcher.embedding_topk(query, rows.tobytes(), 20)
    assert [i for i, _ in best] == [i for i, _ in actual]
    assert [i for i, _ in actual[:2]] == [0, 2]
    assert [v for _, v in actual] == pytest.approx([v for _, v in best], abs=1e-6)
    for module in (reference, dispatcher):
        assert module.embedding_topk(query, b"", 2) == []
        with pytest.raises(ValueError):
            module.embedding_topk(query, b"x", 2)
        rows[0, 0] = np.nan
        with pytest.raises(ValueError):
            module.embedding_topk(query, rows.tobytes(), 2)
