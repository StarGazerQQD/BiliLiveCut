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


@pytest.mark.parametrize("parallel", [False, True])
def test_selected_rows_filter_after_validation_and_keep_batch_positions(parallel: bool) -> None:
    query = np.eye(1, 512, dtype="<f4").tobytes()
    rows = np.zeros((4, 512), dtype="<f4")
    rows[:, 0] = [0.50, 0.125, np.nan, 0.75]
    slots = [1, 0, 3, 0] * (256 if parallel else 1)
    expected = sorted([(i, float(rows[s, 0])) for i, s in enumerate(slots) if s != 1], key=lambda pair: -pair[1])
    for module in (dispatcher, reference):
        assert module.embedding_topk(query, rows.tobytes(), len(slots), 0.5, slots=slots) == expected
        assert module.embedding_topk(query, [rows[i].tobytes() for i in slots], 2, 0.5) == expected[:2]
        for invalid in ([2], [-1], [4], [2**100]):
            with pytest.raises(ValueError):
                module.embedding_topk(query, rows.tobytes(), 0, 1.0, slots=invalid)
        with pytest.raises(ValueError):
            module.embedding_topk(query, [b"", query * 2], 1)
        with pytest.raises(ValueError):
            module.embedding_topk(query, query, 1, float("nan"))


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
