# ruff: noqa: D100
from __future__ import annotations

import numpy as np
import pytest

from scripts.vector_candidates import CandidateIndex, Partition, recall


def test_exact_source_ranking_is_stable_across_batches() -> None:
    vector = np.eye(1, 512, dtype="<f4").tobytes()
    names = ("same",) * 2048 + tuple(f"source-{i:03}" for i in reversed(range(110)))
    part = Partition(b"a", names, (vector,) * len(names))
    assert part.rank(vector) == sorted(set(names))[:100]
    assert part.rank(vector, [2047, 2048]) == ["same", "source-109"]
    for i in (-1, len(names)):
        with pytest.raises(ValueError):
            part.rank(vector, [i])


def test_stale_or_filtered_candidates_never_enter_current_scope() -> None:
    vector = np.eye(1, 512, dtype="<f4").tobytes()
    part = Partition(b"a", ("visible",), (vector,))
    stale = CandidateIndex(b"b", lambda *_: pytest.fail("不应调用过期索引"))
    assert stale.route(part, vector, stable=True, minimum=1) == ("exact", ["visible"])
    same = CandidateIndex(part.identity, stale.query)
    assert same.route(part, vector, stable=False, minimum=1) == ("exact", ["visible"])
    assert same.route(part, vector, stable=True) == ("exact", ["visible"])


def test_source_recall_counts_unique_sources_and_excludes_empty() -> None:
    assert recall([], []) is None
    assert recall(["a", "b"], ["a", "a"]) == 0.5
    assert recall(["a", "b"], ["b", "a"]) == 1.0


def test_more_than_four_hundred_duplicate_chunks_expand_then_rerank() -> None:
    vector = np.eye(1, 512, dtype="<f4").tobytes()
    keys = ("a",) * 405 + tuple(f"b{i:03}" for i in range(115))
    part = Partition(b"one", keys, (vector,) * len(keys))
    index = CandidateIndex(part.identity, lambda _, k: list(range(k)))
    mode, result = index.route(part, vector, stable=True, minimum=1)
    assert mode == "candidate" and len(result) == 100 and result == part.rank(vector)
