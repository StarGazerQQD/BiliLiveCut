# ruff: noqa: D100
from __future__ import annotations

import hashlib
import json
import mmap
import os
import sqlite3
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from uuid import uuid4

from pydantic import BaseModel, Field

from app.analysis.hybrid import SearchUnavailable
from app.core.cancellation import check_cancellation
from app.core.paths import storage_root
from app.models.optional_assets import BGE_FILES, BGE_REVISION, stamp

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.db.search_epochs import Epoch
    from app.models.optional_assets import Stamp

WIDTH = 2048
FORMAT = hashlib.sha256(
    json.dumps([BGE_REVISION, BGE_FILES, "cls-l2-f32le-512/strip-448-416/prefix-v1/map-v1"], sort_keys=True).encode()
).hexdigest()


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


def current(root: Path, library: str) -> Manifest | None:
    """不接受缺失、不同媒体库或不同模型的派生文件。"""
    header = checked(root, "current.json")
    if not header.exists():
        return None
    if header.stat().st_size > 4096:
        raise ValueError("索引清单过大")
    item = Manifest.model_validate_json(header.read_bytes())
    if item.library != library or item.format_id != FORMAT:
        return None
    for suffix, expected in ((".db", item.mapping_hash), (".f32", item.flat_hash)):
        path = checked(root, item.generation + suffix)
        if checksum(path, stamp(path)) != expected:
            raise ValueError("索引校验失败")
        if suffix == ".f32" and path.stat().st_size != WIDTH * item.count:
            raise ValueError("索引行数不匹配")
    return item


class Reader(NamedTuple):
    """同一代的只读映射和连续向量。"""

    db: sqlite3.Connection
    flat: mmap.mmap | bytes

    def row(self, slot: int) -> bytes:
        """只拷贝本次授权范围内的向量。"""
        start = slot * WIDTH
        if start < 0 or start + WIDTH > len(self.flat):
            raise ValueError("检索索引偏移越界")
        return self.flat[start : start + WIDTH]


@contextmanager
def opened(root: Path, item: Manifest) -> Iterator[Reader]:
    """读者先固定代次，发布新代时不截断正在映射的文件。"""
    with ExitStack() as stack:
        path = checked(root, item.generation + ".db")
        db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        stack.callback(db.close)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        stream = stack.enter_context(checked(root, item.generation + ".f32").open("rb"))
        flat = stack.enter_context(mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)) if item.count else b""
        yield Reader(db, flat)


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

    def publish(self) -> Manifest:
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
        check_cancellation()
        os.replace(temp, checked(self.root, "current.json"))
        return item


def ready(token: Epoch | None) -> Manifest:
    """水位落后时拒绝旧结果，不能在前台遍历语料重建。"""
    if token:
        item = current(directory(token.library), token.library)
        if item and item.revision == token.revision:
            return item
    raise SearchUnavailable("本地混合检索索引尚未就绪，请稍后重试或取消混合检索")
