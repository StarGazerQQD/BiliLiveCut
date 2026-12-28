# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
import sys
from collections import OrderedDict
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, NamedTuple

from app.core.cancellation import check_cancellation

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.db.search_epochs import Epoch


def identity(token: Epoch, generation: str, algorithm: str, query: str, filters: str, args: dict[str, object]) -> bytes:
    """只保留请求摘要。SQL 条件也参与身份，覆盖没有绑定值的布尔选项。"""
    params = {k: v for k, v in args.items() if k not in {"limit", "offset"}}
    return hashlib.sha256(
        json.dumps(
            [token, generation, algorithm, query, filters, params], sort_keys=True, separators=(",", ":")
        ).encode()
    ).digest()


class Window(NamedTuple):
    """只将当前页的来源主键交给权威查询。"""

    hits: list[str]
    total: int


_BLOCK = 512


class _Ranking(NamedTuple):
    blocks: tuple[bytes, ...]
    total: int
    size: int
    until: float

    def read(self, offset: int, limit: int) -> Window:
        end = min(offset + limit, self.total)
        start = offset // _BLOCK
        values = []
        for block in self.blocks[start : (end + _BLOCK - 1) // _BLOCK]:
            values.extend(json.loads(block))
        local = offset % _BLOCK
        return Window(values[local : local + limit], self.total)


class PageCache:
    """进程内有界排序快照，命中不延长寿命，不保存正文与查询文本。"""

    def __init__(
        self, *, budget: int = 128 * 1024 * 1024, ttl: float = 90, clock: Callable[[], float] = monotonic
    ) -> None:
        self._budget = budget
        self._ttl = ttl
        self._clock = clock
        self._bytes = 0
        self._items: OrderedDict[bytes, _Ranking] = OrderedDict()
        self._lock = Lock()

    def get(self, key: bytes, offset: int, limit: int) -> Window | None:
        """短锁只保护索引，释放后再解码所需块。"""
        with self._lock:
            now = self._clock()
            for expired in [k for k, item in self._items.items() if item.until <= now]:
                self._bytes -= self._items.pop(expired).size
            item = self._items.get(key)
            if item is None:
                return None
            self._items.move_to_end(key)
        return item.read(offset, limit)

    def remember(self, key: bytes, keys: list[str]) -> None:
        """过大的单次查询仍正常返回，只放弃缓存本次排序。"""
        blocks = []
        size = 512 + sys.getsizeof(key)
        for i in range(0, len(keys), _BLOCK):
            check_cancellation()
            block = json.dumps(keys[i : i + _BLOCK], separators=(",", ":"), ensure_ascii=False).encode()
            size += sys.getsizeof(block) + 8
            if size > self._budget:
                return
            blocks.append(block)
        if size > self._budget:
            return
        with self._lock:
            if key in self._items:
                self._bytes -= self._items.pop(key).size
            while len(self._items) >= 64 or self._bytes + size > self._budget:
                self._bytes -= self._items.popitem(last=False)[1].size
            self._items[key] = _Ranking(tuple(blocks), len(keys), size, self._clock() + self._ttl)
            self._bytes += size


pages = PageCache()
