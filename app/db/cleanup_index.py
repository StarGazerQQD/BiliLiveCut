# ruff: noqa: D100
from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import tuple_
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Session, col, delete, select

from app.db.entities import AppSetting

_PENDING = "cleanup_pending:v1:"
_PAGE = 128


def enqueue_cleanup(db: Session, key: str) -> None:
    """随业务事务登记待核查文件，重新保存时使旧清理批次的凭据失效。"""
    token = uuid4().hex
    with db.no_autoflush:
        db.execute(
            insert(AppSetting)
            .values(key=_PENDING + key, value=token)
            .on_conflict_do_update(index_elements=[AppSetting.key], set_={"value": token})
        )


def _seed_history(db: Session, prefix: str) -> None:
    """旧库按主键分批补登记，扫完后只依赖业务写入，不再遍历历史。"""
    seed = db.get(AppSetting, "cleanup_seed:v1:" + prefix)
    if seed is None:
        seed = AppSetting(key="cleanup_seed:v1:" + prefix)
    if seed.value == "done":
        return
    keys = db.exec(
        select(AppSetting.key)
        .where(AppSetting.key_prefix(prefix), AppSetting.key > seed.value)
        .order_by(AppSetting.key)
        .limit(_PAGE)
    ).all()
    if keys:
        db.execute(
            insert(AppSetting).on_conflict_do_nothing(), [{"key": _PENDING + key, "value": uuid4().hex} for key in keys]
        )
    seed.value = keys[-1] if len(keys) == _PAGE else "done"
    db.add(seed)


def cleanup_batch(prefix: str, cutoff: float) -> tuple[list[AppSetting], dict[str, str]]:
    """按待处理键轮转读取一页，避免未到期或长期占用的文件挡住后续工作。"""
    from app.db.session import get_session

    with get_session(operation="managed_cleanup_page") as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        _seed_history(db, prefix)
        cursor = db.get(AppSetting, "cleanup_after:v1:" + prefix)
        after = cursor.value if cursor else ""
        query = select(AppSetting).where(AppSetting.key_prefix(_PENDING + prefix)).order_by(AppSetting.key)
        hints = db.exec(query.where(AppSetting.key > after).limit(_PAGE)).all()
        if not hints and after:
            hints = db.exec(query.limit(_PAGE)).all()
        next_key = hints[-1].key if len(hints) == _PAGE else ""
        if next_key != after:
            cursor = cursor or AppSetting(key="cleanup_after:v1:" + prefix)
            cursor.value = next_key
            db.add(cursor)
        if not hints:
            return [], {}
        tokens = {hint.key.removeprefix(_PENDING): hint.value for hint in hints}
        rows = db.exec(
            select(AppSetting).where(
                col(AppSetting.key).in_(tokens.keys()),
                AppSetting.updated_at <= datetime.fromtimestamp(cutoff, UTC),
            )
        ).all()
        return list(rows), tokens


def finish_cleanup(completed: dict[str, str]) -> None:
    """只移除本次完成的索引项，保留原始执行记录、渲染断点及并发更新。"""
    if not completed:
        return
    from app.db.session import get_session

    with get_session(operation="managed_cleanup_finish") as db:
        db.exec(
            delete(AppSetting).where(
                tuple_(col(AppSetting.key), col(AppSetting.value)).in_(
                    [(_PENDING + key, token) for key, token in completed.items()]
                )
            )
        )
