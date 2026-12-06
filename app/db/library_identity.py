# ruff: noqa: D100
from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Session

from app.db.entities import AppSetting

LIBRARY_ID_KEY = "media_library:uuid:v1"


def media_library_id(db: Session, *, create: bool = False) -> str | None:
    """给新库分配可随备份迁移的身份，并发初始化时只接受先提交的 UUID。"""
    row = db.get(AppSetting, LIBRARY_ID_KEY)
    if row is None and create:
        db.execute(insert(AppSetting).values(key=LIBRARY_ID_KEY, value=uuid4().hex).on_conflict_do_nothing())
        row = db.get(AppSetting, LIBRARY_ID_KEY)
    return UUID(row.value).hex if row is not None else None
