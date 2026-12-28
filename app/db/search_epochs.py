# ruff: noqa: D100
from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple
from uuid import UUID, uuid4

from app.db.library_identity import LIBRARY_ID_KEY
from app.db.session import get_session

if TYPE_CHECKING:
    from sqlmodel import Session

_WATERMARK = "hybrid:source-epoch:v1"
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
    return statements


_EXPECTED = _triggers()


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
    if len(rows) != 2:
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
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        current = epoch(db)
        if current:
            return current
        installed = _installed(db)
        for name, statement in _EXPECTED.items():
            if name in installed:
                if installed[name] != statement:
                    raise ValueError("派生索引变更记录器定义不匹配")
            else:
                conn.exec_driver_sql(statement)
        conn.exec_driver_sql(
            "INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,CURRENT_TIMESTAMP) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            (_WATERMARK, uuid4().hex),
        )
        current = epoch(db)
        if not current:
            raise ValueError("无法建立媒体库检索水位")
        return current
