# ruff: noqa: D100
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.analysis.vector_search import exact_sources

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable


@dataclass(frozen=True)
class Partition:
    """评测专用，只接收一个已授权域的来源和向量，标签只在此域内有效。"""

    identity: bytes
    sources: tuple[str, ...]
    rows: tuple[bytes, ...]

    def __post_init__(self) -> None:
        """检查行宽和授权来源的一一映射。"""
        if len(self.sources) != len(self.rows) or any(len(v) != 2048 for v in self.rows):
            raise ValueError("向量与来源映射不一致")

    def rank(self, needle: bytes, labels: Iterable[int] | None = None) -> list[str]:
        """对选中的片段重算内积，无候选限制时产生精确基准。"""

        def key(label: int) -> tuple[str, int]:
            if not 0 <= label < len(self.rows):
                raise ValueError("候选标签越界")
            return self.sources[label], label

        selected = range(len(self.rows)) if labels is None else labels
        return exact_sources(needle, (key(i) for i in selected), self.rows.__getitem__)


@dataclass(frozen=True)
class CandidateIndex:
    """只允许相同修订、作用域和标签顺序的同一分区调用候选器。"""

    identity: bytes
    query: Callable[[bytes, int], list[int]]

    def route(self, part: Partition, needle: bytes, *, stable: bool, minimum: int = 2048) -> tuple[str, list[str]]:
        """窄域、动态条件、权限或代次变化强制精确，候选不足时扩大或重扫。"""
        size = len(part.rows)
        if not stable or self.identity != part.identity or size < minimum:
            return "exact", part.rank(needle)
        count = min(size, 400)
        while True:
            labels = self.query(needle, count)
            if len(labels) != count or len(set(labels)) != count:
                raise ValueError("候选数量或唯一性异常")
            hits = part.rank(needle, labels)
            if len(hits) == 100 or count == size:
                return "candidate", hits
            if count >= 1600:
                return "expanded_exact", part.rank(needle)
            count = min(count * 2, size)


def recall(truth: list[str], result: list[str]) -> float | None:
    """统计不同来源的 Recall@100，空基准单列。"""
    expected = set(truth[:100])
    return len(expected.intersection(result[:100])) / len(expected) if expected else None
