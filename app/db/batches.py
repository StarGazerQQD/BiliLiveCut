# ruff: noqa: D100
from __future__ import annotations

from collections.abc import Iterable, Iterator
from itertools import islice
from typing import TypeVar

_Key = TypeVar("_Key", int, str)


def key_batches(keys: Iterable[_Key]) -> Iterator[list[_Key]]:
    """同一键最多展开四个参数，按旧版 SQLite 的 999 个参数上限拆分查询。"""
    unique = iter(dict.fromkeys(keys))
    while batch := list(islice(unique, 200)):
        yield batch
