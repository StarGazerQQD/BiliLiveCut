# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar
from uuid import uuid4

from pydantic import BaseModel, Field

from app.accelerators.dispatcher import embedding_topk
from app.analysis.hybrid import SearchUnavailable
from app.core.cancellation import check_cancellation
from app.core.paths import storage_root
from app.models.optional_assets import BGE_FILES, BGE_REVISION, stamp

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import BinaryIO

    from app.db.search_epochs import Epoch
    from app.models.optional_assets import Stamp

_T = TypeVar("_T")
WIDTH = 2048
FORMAT = hashlib.sha256(
    json.dumps([BGE_REVISION, BGE_FILES, "cls-l2-f32le-512/strip-448-416/prefix-v1/map-v1"], sort_keys=True).encode()
).hexdigest()


class DamagedIndex(ValueError):
    """派生文件内容异常，可以重新计算。路径与权限异常必须单独处理。"""


class Manifest(BaseModel):
    """仅原子替换此文件。两份大文件发布后均为只读。"""

    generation: str = Field(pattern="^[a-f0-9]{32}$")
    library: str
    revision: str
    format_id: str
    count: int = Field(ge=0)
    encoded: int = Field(ge=0)
    mapping_hash: str
    flat_hash: str


def directory(library: str) -> Path:
    """目录名只接受数据库内核验过的媒体库 UUID。"""
    from uuid import UUID

    root = storage_root() / "search-cache" / UUID(library).hex
    if root.resolve() != root:
        raise ValueError("混合索引目录不能是链接")
    return root


def checked(root: Path, name: str) -> Path:
    """拒绝跨目录、软链接、硬链接及非普通文件。"""
    path = root / name
    if path.parent != root or path.resolve() != path or path.is_symlink():
        raise ValueError("索引路径无效")
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("索引文件无效")
    return path


@lru_cache(maxsize=12)
def checksum(path: Path, identity: Stamp) -> str:
    """每个文件身份只校验一次完整内容，变动或换代后重新验证。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(1024 * 1024):
            check_cancellation()
            digest.update(data)
    if stamp(path) != identity:
        raise ValueError("索引在校验期间发生变化")
    return digest.hexdigest()


def _manifest_io(action: Callable[[], _T]) -> _T:
    for attempt in range(4):
        check_cancellation()
        try:
            return action()
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in {5, 32, 33}:
                raise
            time.sleep(0.01 * 2**attempt)
    check_cancellation()
    return action()


def current(root: Path, library: str, *, pending: bool = False) -> Manifest | None:
    """不接受缺失、不同媒体库或不同模型的派生文件。"""
    header = checked(root, "pending.json" if pending else "current.json")
    if not header.exists():
        return None
    if header.stat().st_size > 4096:
        raise DamagedIndex("索引清单过大")
    item = Manifest.model_validate_json(_manifest_io(header.read_bytes))
    if item.library != library or item.format_id != FORMAT:
        return None
    _validated(root, item)
    return item


def _validated(root: Path, item: Manifest) -> list[Stamp]:
    identities = []
    for suffix, expected in ((".db", item.mapping_hash), (".f32", item.flat_hash)):
        path = checked(root, item.generation + suffix)
        identity = stamp(path)
        if checksum(path, identity) != expected:
            raise DamagedIndex("索引校验失败")
        if suffix == ".f32" and identity[2] != WIDTH * item.count:
            raise DamagedIndex("索引行数不匹配")
        identities.append(identity)
    return identities


_PAGE_ROWS = 16 * 1024 * 1024 // WIDTH


class Reader:
    """同一代的只读映射和连续向量。"""

    def __init__(self, db: sqlite3.Connection, stream: BinaryIO, length: int) -> None:
        self.db = db
        self.stream = stream
        self.length = length
        self._windows: dict[int, bytes] = {}

    def close(self) -> None:
        """及时释放当前代的只读页。"""
        self._windows.clear()

    def _read(self, offset: int, size: int) -> bytes:
        self.stream.seek(offset)
        data = self.stream.read(size)
        if len(data) != size:
            raise DamagedIndex("检索向量读取不完整")
        return data

    def _slot(self, slot: int) -> tuple[int, int]:
        if slot < 0 or slot >= self.length // WIDTH:
            raise ValueError("检索索引偏移越界")
        return divmod(slot, _PAGE_ROWS)

    def _page(self, page: int) -> bytes:
        window = self._windows.pop(page, None)
        if window is None:
            if len(self._windows) >= 4:
                self._windows.pop(next(iter(self._windows)))
            offset = page * _PAGE_ROWS * WIDTH
            window = self._read(offset, min(_PAGE_ROWS * WIDTH, self.length - offset))
        self._windows[page] = window
        return window

    def row(self, slot: int) -> bytes:
        """为索引重建复制指定向量。"""
        page, local = self._slot(slot)
        return self._page(page)[local * WIDTH : (local + 1) * WIDTH]

    def scores(self, query: bytes, slots: list[int], minimum: float) -> Iterator[tuple[int, float]]:
        """按页聚拢授权槽位，返回原批次的行号，保留重复槽位。"""
        groups: dict[int, list[int]] = {}
        for i, slot in enumerate(slots):
            page, _ = self._slot(slot)
            groups.setdefault(page, []).append(i)
        for page, indices in groups.items():
            check_cancellation()
            # 稀疏查询只读取所需行，避免在多个远隔页面之间反复搬运整页。
            if page not in self._windows and len(indices) < 256:
                rows = [self._read(slots[i] * WIDTH, WIDTH) for i in indices]
                hits = embedding_topk(query, rows, len(indices), minimum)
            else:
                local = [slots[i] % _PAGE_ROWS for i in indices]
                hits = embedding_topk(query, self._page(page), len(indices), minimum, slots=local)
            for i, score in hits:
                yield indices[i], score


def _unchanged(stream: BinaryIO, initial: os.stat_result) -> bool:
    info = os.fstat(stream.fileno())
    # POSIX 回收旧代文件时会更新 ctime，已打开的描述符仍指向原内容。
    return (
        os.path.samestat(info, initial)
        and info.st_size == initial.st_size
        and info.st_mtime_ns == initial.st_mtime_ns
        and (info.st_nlink == 0 or (info.st_nlink == 1 and info.st_ctime_ns == initial.st_ctime_ns))
    )


@contextmanager
def opened(root: Path, item: Manifest) -> Iterator[Reader]:
    """读者先固定代次，发布新代时不截断正在映射的文件。"""
    with ExitStack() as stack:
        before = _validated(root, item)
        path = checked(root, item.generation + ".db")
        mapping = stack.enter_context(path.open("rb"))
        db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        stack.callback(db.close)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        data = checked(root, item.generation + ".f32")
        stream = stack.enter_context(data.open("rb"))
        mapped, flat = os.fstat(mapping.fileno()), os.fstat(stream.fileno())
        if (
            before != [stamp(path), stamp(data)]
            or not os.path.samestat(mapped, path.stat())
            or not os.path.samestat(flat, data.stat())
        ):
            raise DamagedIndex("打开时检索文件发生变化")
        reader = Reader(db, stream, before[1][2])
        stack.callback(reader.close)
        yield reader
        if not _unchanged(mapping, mapped) or not _unchanged(stream, flat):
            raise DamagedIndex("检索期间索引文件发生变化")


class Writer:
    """逐批去重，以旧代已核验向量为只读输入。"""

    def __init__(self, root: Path, token: Epoch, old: Reader | None) -> None:
        self.root = root
        self.token = token
        self.old = old
        self.generation = uuid4().hex
        self.data = checked(root, self.generation + ".f32")
        self.mapping = checked(root, self.generation + ".db")
        self.count = self.encoded = 0

    def publish(self, *, pending: bool = False) -> Manifest:
        """在全部文件关闭并校验之后切换读者入口。"""
        item = Manifest(
            generation=self.generation,
            library=self.token.library,
            revision=self.token.revision,
            format_id=FORMAT,
            count=self.count,
            encoded=self.encoded,
            mapping_hash=checksum(self.mapping, stamp(self.mapping)),
            flat_hash=checksum(self.data, stamp(self.data)),
        )
        temp = checked(self.root, self.generation + ".tmp")
        with temp.open("xb") as stream:
            stream.write(item.model_dump_json().encode())
            stream.flush()
            os.fsync(stream.fileno())
        # 即使读者一直占用当前清单，下轮构建也能校验并复用已完成的分块。
        staged = checked(self.root, "pending.json")
        _manifest_io(lambda: os.replace(temp, staged))
        if not pending:
            _manifest_io(lambda: os.replace(staged, checked(self.root, "current.json")))
        return item


def ready(token: Epoch | None) -> Manifest:
    """水位落后时拒绝旧结果，不能在前台遍历语料重建。"""
    if token:
        item = current(directory(token.library), token.library)
        if item and item.revision == token.revision:
            return item
    raise SearchUnavailable("本地混合检索索引尚未就绪，请稍后重试或取消混合检索")
