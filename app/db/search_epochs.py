# ruff: noqa: D100
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from threading import Lock
from typing import TYPE_CHECKING, NamedTuple
from uuid import UUID, uuid4

from app.core.cancellation import check_cancellation
from app.db.library_identity import LIBRARY_ID_KEY
from app.db.session import get_session

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlmodel import Session

_WATERMARK = "hybrid:source-epoch:v1"
_LEXICAL = "hybrid:lexical-epoch:v1"
_TABLES = (
    "app_settings",
    "interaction_events",
    "interaction_members",
    "interaction_index_states",
    "interaction_edges",
    "live_rooms",
    "recording_sessions",
)
_PREFIXES = (
    "knowledge:v1:revision:",
    "evidence_transcript:v1:",
    "session_metadata:",
    "source_identity:v1:",
    "session_storage_owner:v1:",
)
_FIELDS = {
    "live_rooms": ("id", "platform", "room_id", "input_url", "uploader_name"),
    "recording_sessions": ("id", "room_id", "started_at"),
    "interaction_members": ("session_id", "event_id", "digest", "active"),
    "interaction_index_states": ("session_id", "origin", "community"),
}


_listeners: dict[asyncio.Event, asyncio.AbstractEventLoop] = {}
_listener_lock = Lock()


@contextmanager
def listen_for_sources(wake: asyncio.Event) -> Iterator[None]:
    """每次工作循环独立订阅，退出后不再向旧事件循环投递。"""
    with _listener_lock:
        _listeners[wake] = asyncio.get_running_loop()
    try:
        yield
    finally:
        with _listener_lock:
            del _listeners[wake]


def notify_sources() -> None:
    """仅提示后台核对，查询和发布仍以数据库水位为准。"""
    with _listener_lock:
        for wake, loop in _listeners.items():
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                if not loop.is_closed():
                    raise


def tracks_source(table: str, key: str) -> bool:
    """过滤普通作业、运行日志和仅影响词面排序的写入。"""
    if table == "app_settings":
        return key.startswith((*_PREFIXES, "source_room:"))
    return table in _TABLES


class Epoch(NamedTuple):
    """媒体库身份与随权威变动在同一事务内更新的水位。"""

    library: str
    revision: str


def _triggers() -> dict[str, str]:
    statements = {}
    for table in _TABLES:
        for operation, refs in (("INSERT", ("new",)), ("DELETE", ("old",)), ("UPDATE", ("old", "new"))):
            name = f"blc_search_v1_{table}_{operation.lower()}"
            clause = ""
            if table == "app_settings":
                clause = " WHEN " + " OR ".join(f"{ref}.key GLOB '{prefix}*'" for ref in refs for prefix in _PREFIXES)
                if operation == "UPDATE":
                    clause = (
                        " WHEN ("
                        + clause.removeprefix(" WHEN ")
                        + """) AND
                    (new.key IS NOT old.key OR CASE WHEN new.key GLOB 'session_metadata:*'
                    AND json_valid(new.value) AND json_valid(old.value)
                    THEN json_extract(new.value,'$.uploader_id') IS NOT json_extract(old.value,'$.uploader_id')
                    ELSE new.value IS NOT old.value END)"""
                    )
            elif operation == "UPDATE" and table in _FIELDS:
                clause = " WHEN " + " OR ".join(f"old.{k} IS NOT new.{k}" for k in _FIELDS[table])
            statements[name] = (
                f"CREATE TRIGGER {name} AFTER {operation} ON {table}{clause} BEGIN "
                f"UPDATE app_settings SET value=lower(hex(randomblob(16))), updated_at=CURRENT_TIMESTAMP "
                f"WHERE key='{_WATERMARK}'; END"
            )
            if table == "app_settings":
                room_name = f"blc_search_v1_source_room_{operation.lower()}"
                changes = " OR ".join(f"{ref}.key GLOB 'source_room:*'" for ref in refs)
                statements[room_name] = (
                    f"CREATE TRIGGER {room_name} AFTER {operation} ON app_settings WHEN {changes} BEGIN "
                    f"UPDATE app_settings SET value=lower(hex(randomblob(16))), updated_at=CURRENT_TIMESTAMP "
                    f"WHERE key='{_WATERMARK}'; END"
                )
    # 共享 FTS5 的其他文档也会改变 BM25 统计，但无须重新生成知识和互动向量。
    for table, fields in (
        ("danmaku", "id,session_id,content,user"),
        ("transcripts", "id,segment_id,final_text"),
        ("raw_segments", "session_id,id"),
    ):
        for op in ("INSERT", "UPDATE", "DELETE"):
            name = f"blc_search_v1_lexical_{table}_{op.lower()}"
            command = f"UPDATE OF {fields}" if op == "UPDATE" else op
            statements[name] = (
                f"CREATE TRIGGER {name} AFTER {command} ON {table} BEGIN "
                f"UPDATE app_settings SET value=lower(hex(randomblob(16))),updated_at=CURRENT_TIMESTAMP "
                f"WHERE key='{_LEXICAL}'; END"
            )
    return statements


_EXPECTED = _triggers()


def lexical_revision(db: Session) -> str | None:
    """读取同一事务中影响词面排名的其他文档版本。"""
    return (
        db.connection().exec_driver_sql("SELECT value FROM app_settings WHERE key=?", (_LEXICAL,)).scalar_one_or_none()
    )


def invalidate_lexical(db: Session) -> None:
    """手动修复全文索引不经过原始表触发器，在同一事务作废词面排序。"""
    db.connection().exec_driver_sql(
        "UPDATE app_settings SET value=?, updated_at=CURRENT_TIMESTAMP WHERE key=?", (uuid4().hex, _LEXICAL)
    )


def _installed(db: Session) -> dict[str, str]:
    return dict(
        db.connection()
        .exec_driver_sql("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'blc_search_v1_*'")
        .all()
    )


def epoch(db: Session) -> Epoch | None:
    """只在所有跟踪器完整时承认水位，避免离线导入复用过期结果。"""
    if _installed(db) != _EXPECTED:
        return None
    rows = dict(
        db.connection()
        .exec_driver_sql("SELECT key,value FROM app_settings WHERE key IN (?,?)", (LIBRARY_ID_KEY, _WATERMARK))
        .all()
    )
    if len(rows) != 2 or not lexical_revision(db):
        return None
    try:
        revision = UUID(rows[_WATERMARK]).hex
    except ValueError:
        return None
    return Epoch(UUID(rows[LIBRARY_ID_KEY]).hex, revision)


def ensure_epoch() -> Epoch:
    """仅由后台启用。沿用配置表，不修改表结构或在查询事务内写主库。"""
    with get_session() as db:
        current = epoch(db)
        if current:
            return current
    with get_session(operation="install_search_tracking") as db:
        conn = db.connection()
        check_cancellation()
        timeout = int(conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
        try:
            conn.exec_driver_sql("PRAGMA busy_timeout=250")
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        finally:
            conn.exec_driver_sql(f"PRAGMA busy_timeout={timeout}")
        check_cancellation()
        current = epoch(db)
        if current:
            return current
        installed = _installed(db)
        for name in sorted(installed.keys() - _EXPECTED.keys()):
            # 仅处理本版本检索前缀，库中读出的标识符必须由方言引用。
            quoted = conn.dialect.identifier_preparer.quote_identifier(name)
            conn.exec_driver_sql(f"DROP TRIGGER main.{quoted}")
        for name, statement in _EXPECTED.items():
            if installed.get(name) == statement:
                continue
            if name in installed:
                # 名称仅来自程序定义的触发器清单，替换与水位更新共用同一事务。
                conn.exec_driver_sql(f'DROP TRIGGER main."{name}"')
            conn.exec_driver_sql(statement)
        conn.exec_driver_sql(
            "INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,CURRENT_TIMESTAMP) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            [(_WATERMARK, uuid4().hex), (_LEXICAL, uuid4().hex)],
        )
        current = epoch(db)
        if not current:
            raise ValueError("无法建立媒体库检索水位")
        check_cancellation()
        return current
