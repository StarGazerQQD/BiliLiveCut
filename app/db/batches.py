# ruff: noqa: D100
from __future__ import annotations

from collections.abc import Iterable, Iterator
from itertools import islice
from typing import TypeVar

from sqlmodel import Session, select

from app.db.entities import AppSetting

_Key = TypeVar("_Key", int, str)


def key_batches(keys: Iterable[_Key]) -> Iterator[list[_Key]]:
    """同一键最多展开四个参数，按旧版 SQLite 的 999 个参数上限拆分查询。"""
    unique = iter(dict.fromkeys(keys))
    while batch := list(islice(unique, 200)):
        yield batch


def settings_by_key(db: Session, keys: Iterable[str]) -> dict[str, AppSetting]:
    """分批读取已有设置，缺失键不再逐条查询。"""
    return {
        row.key: row
        for batch in key_batches(keys)
        for row in db.exec(select(AppSetting).where(AppSetting.key.in_(batch)))
    }
