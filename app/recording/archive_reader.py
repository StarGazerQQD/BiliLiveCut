# ruff: noqa: D100
from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Annotated, Literal, TypeVar

from pydantic import AwareDatetime, BaseModel, Field, Json, TypeAdapter, ValidationError

# 归档 JSON 对象的最大字节数，末尾换行符另占一个字节。
MAX_ARCHIVE_ROW_BYTES = 4 * 1024 * 1024


class _Identity(BaseModel):
    session_id: int
    platform: str
    source_id: str
    received_at: AwareDatetime


class ArchiveRecord(_Identity):
    """兼容无版本号的旧互动档案。"""

    kind: Literal["session", "raw", "normalized"]
    payload: dict[str, object]


class Receipt(ArchiveRecord):
    """导入文件要求明确的版本号和续写身份。"""

    version: Literal[1]
    storage_identity: str | None = None


class _Notice(BaseModel):
    cmd: Literal["ONLINE_RANK_COUNT", "ONLINE_RANK_V2", "LIKE_INFO_V3_UPDATE", "LIKE_INFO_V3_CLICK", "WATCHED_CHANGE"]


class Broadcast(_Identity):
    """仅对已知无关广播忽略嵌套内容，保留身份校验和物理行号。"""

    kind: Literal["raw"]
    version: Literal[1]
    storage_identity: str | None = None
    payload: _Notice


IMPORT_ROWS = TypeAdapter(list[Json[Annotated[Broadcast | Receipt, Field(union_mode="left_to_right")]]])
INDEX_ROWS = TypeAdapter(list[Json[Annotated[Broadcast | ArchiveRecord, Field(union_mode="left_to_right")]]])
_Record = TypeVar("_Record", bound=ArchiveRecord)


def records(
    lines: Iterable[bytes | str], adapter: TypeAdapter[list[Broadcast | _Record]]
) -> Iterator[tuple[int, bytes | str, Broadcast | _Record | None]]:
    """批量校验独立 JSON 行。遇到错误的批次交回调用者依序校验，保留首个错误。"""
    batch: list[bytes | str] = []
    size = first = 0

    def decode() -> Iterator[tuple[int, bytes | str, Broadcast | _Record | None]]:
        try:
            parsed = adapter.validate_python(batch)
        except ValidationError:
            for i, source in enumerate(batch, first):
                yield i, source, None
        else:
            for i, (source, row) in enumerate(zip(batch, parsed, strict=True), first):
                yield i, source, row

    for number, line in enumerate(lines, 1):
        if batch and (len(batch) >= 256 or size + len(line) > 4 * 1024 * 1024):
            yield from decode()
            batch.clear()
            size = 0
        if not batch:
            first = number
        batch.append(line)
        size += len(line)
    if batch:
        yield from decode()
