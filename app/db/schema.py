"""当前数据库 Schema 的创建与严格校验。

核心原则:

* Schema 由当前 SQLModel/SQLAlchemy 模型确定性创建;
* 使用 SHA-256 指纹 + 数据库格式版本双重验证一致性;
* 数据库不存在时创建，符合条件的本地 Schema 6 文件先备份并在事务内升级;
* 任何校验失败均阻止应用启动。

应用版本仅记录创建来源，不决定格式兼容性；不提供不兼容格式的自动迁移。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from loguru import logger
from sqlalchemy import DateTime, inspect
from sqlalchemy.engine import URL, Connection, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Field, Session, SQLModel, create_engine

from app.db.sqlite_path import sqlite_file
from config.service_restart import STARTUP_PROGRESS_ENV, mark_startup_progress

_startup_marker: ContextVar[Path | None] = ContextVar("schema_startup", default=None)


@contextmanager
def _sqlite_progress(raw: sqlite3.Connection, stage: str) -> Iterator[Callable[[], int]]:
    """仅凭实际执行的 SQLite 指令或备份页通知监管者，不用定时器掩盖停滞。"""
    path = _startup_marker.get()
    started = time.monotonic()
    next_update = started
    next_log = started + 10

    def pulse() -> int:
        nonlocal next_update, next_log
        now = time.monotonic()
        if path and now >= next_update:
            mark_startup_progress(path)
            next_update = now + 5
            if now >= next_log:
                logger.bind(_skip_db=True).info("数据库{}仍在进行，已用 {:.0f} 秒", stage, now - started)
                next_log = now + 10
        return 0

    if path:
        raw.set_progress_handler(pulse, 100_000)
    try:
        yield pulse
    finally:
        if path:
            raw.set_progress_handler(None, 0)


def _get_engine():
    """获取当前数据库引擎 (动态导入以支持测试中的模块重载)。"""
    from app.db.session import engine as _engine

    return _engine


def _get_settings():
    """获取当前配置 (动态导入以支持测试中修改 env var)。"""
    from app.core.config import settings as _settings

    return _settings


# ── 常量 ──────────────────────────────────────────────────

CURRENT_SCHEMA_VERSION = 7
SCHEMA_V6_FINGERPRINT = "6e4a6f1ccec875bba432b620f38d87444ee98d0d44d61a39cb113486def71525"
FTS5_VIRTUAL_TABLE = "fts_search_index"
_FTS_MAP = "fts_doc_rowid"
_MAP_DEFINITION = f"""{_FTS_MAP}(
    doc_type TEXT NOT NULL, source_key TEXT NOT NULL, fts_rowid INTEGER NOT NULL,
    PRIMARY KEY(doc_type, source_key)
) WITHOUT ROWID"""
_MANAGED_FTS_TABLES = frozenset(
    {
        FTS5_VIRTUAL_TABLE,
        _FTS_MAP,
        f"{FTS5_VIRTUAL_TABLE}_data",
        f"{FTS5_VIRTUAL_TABLE}_idx",
        f"{FTS5_VIRTUAL_TABLE}_content",
        f"{FTS5_VIRTUAL_TABLE}_docsize",
        f"{FTS5_VIRTUAL_TABLE}_config",
    }
)


def _exec_raw_sql(conn: object, sql: str) -> None:
    if hasattr(conn, "exec_driver_sql"):
        conn.exec_driver_sql(sql)  # type: ignore[attr-defined]
    else:
        conn.execute(sql)  # type: ignore[attr-defined]


_INDEX_DANMAKU = f"""INSERT INTO {FTS5_VIRTUAL_TABLE}(doc_type, source_key, session_id, body, actor)
    SELECT 'danmaku', CAST(id AS TEXT), CAST(session_id AS TEXT), content, coalesce(user, '')
    FROM danmaku WHERE coalesce(content, '') != ''"""
_INDEX_INTERACTIONS = f"""INSERT INTO {FTS5_VIRTUAL_TABLE}(doc_type, source_key, session_id, body, actor)
    SELECT 'interaction_event', CAST(id AS TEXT), CAST(session_id AS TEXT), body_text, actor
    FROM interaction_events"""
_INDEX_TRANSCRIPTS = f"""INSERT INTO {FTS5_VIRTUAL_TABLE}(doc_type, source_key, session_id, body, actor)
    SELECT 'transcript', CAST(t.id AS TEXT), CAST(s.session_id AS TEXT), t.final_text, ''
    FROM transcripts t JOIN raw_segments s ON s.id = t.segment_id WHERE coalesce(t.final_text, '') != ''"""
_INDEX_KNOWLEDGE = f"""INSERT INTO {FTS5_VIRTUAL_TABLE}(doc_type, source_key, session_id, body, actor)
    SELECT 'knowledge', key, '',
           coalesce(json_extract(value, '$.statement.topic'), json_extract(value, '$.title'), '') || char(10) ||
           coalesce(json_extract(value, '$.summary'), '') || char(10) ||
           coalesce(json_extract(value, '$.statement.body'), json_extract(value, '$.body'), '') || char(10) ||
           coalesce(json_extract(value, '$.statement.vocabulary.term'), '') || char(10) ||
           coalesce(json_extract(value, '$.statement.vocabulary.variant'), ''),
           coalesce(json_extract(value, '$.actor'), '')
      FROM app_settings WHERE key GLOB 'knowledge:v1:revision:*'"""


_MAP_ROWS = f"""INSERT INTO {_FTS_MAP}(doc_type, source_key, fts_rowid)
    SELECT doc_type, source_key, rowid FROM {FTS5_VIRTUAL_TABLE}"""
# 来源主键和 transcripts.segment_id 均唯一。无正文时前一条语句插入零行，不能沿用旧行号。
_MAP_INSERT = f"{_MAP_ROWS} WHERE rowid = last_insert_rowid() AND changes() = 1"


def _delete_fts(kind: str, key: str = "CAST(old.id AS TEXT)") -> str:
    """仅使用触发器定义中的固定表达式，按复合主键定位并核对文档身份。"""
    identity = f"doc_type = '{kind}' AND source_key = {key}"
    return f"""DELETE FROM {FTS5_VIRTUAL_TABLE}
        WHERE rowid = (SELECT fts_rowid FROM {_FTS_MAP} WHERE {identity}) AND {identity};
        DELETE FROM {_FTS_MAP} WHERE {identity};"""


_DELETE_SEGMENT_FTS = _delete_fts("transcript", "(SELECT CAST(id AS TEXT) FROM transcripts WHERE segment_id = old.id)")


def _rebuild_fts_partition(conn: Connection, kind: str, insert: str) -> int:
    conn.exec_driver_sql(f"DELETE FROM {_FTS_MAP} WHERE doc_type = ?", (kind,))
    conn.exec_driver_sql(f"DELETE FROM {FTS5_VIRTUAL_TABLE} WHERE doc_type = ?", (kind,))
    conn.exec_driver_sql(insert)
    conn.exec_driver_sql(f"{_MAP_ROWS} WHERE doc_type = ?", (kind,))
    return conn.exec_driver_sql("SELECT changes()").scalar_one()


def rebuild_knowledge_index(conn: Connection) -> int:
    """在调用方事务内重建共享知识库索引，其他文档分区保持不变。"""
    if not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    return _rebuild_fts_partition(conn, "knowledge", _INDEX_KNOWLEDGE)


def _snapshot_database(conn: Connection, path: Path, destination: Path) -> None:
    """持有写锁时从独立读连接备份已提交状态，校验通过后才公开快照。"""
    try:
        main = conn.exec_driver_sql("SELECT file FROM pragma_database_list WHERE name='main'").scalar_one()
        if not main or path.is_symlink() or not path.is_file() or not path.samefile(main):
            raise RuntimeError("数据库文件身份不符，无法备份，已停止升级")
        with TemporaryDirectory(dir=path.parent) as staging:
            candidate = Path(staging) / destination.name
            candidate.touch(mode=0o600, exist_ok=False)
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(candidate)) as backup:
                with _sqlite_progress(backup, "备份及校验") as pulse:
                    fewest_remaining: int | None = None

                    def copied(status: int, remaining: int, total: int) -> None:
                        nonlocal fewest_remaining
                        if status in (sqlite3.SQLITE_OK, sqlite3.SQLITE_DONE) and (
                            fewest_remaining is None or remaining < fewest_remaining
                        ):
                            fewest_remaining = remaining
                            pulse()

                    source.backup(backup, pages=1024, progress=copied)
                    backup.execute("PRAGMA journal_mode=DELETE")
                    if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise RuntimeError("数据库备份完整性校验失败，已停止升级")
            if destination.exists() or destination.is_symlink():
                raise FileExistsError(destination)
            candidate.rename(destination)
    except (OSError, sqlite3.Error) as exc:
        raise RuntimeError(f"数据库备份失败，已停止升级: {destination}") from exc
    logger.info("数据库升级前已生成并校验快照: {}", destination)


_FTS_REVISIONS = {
    "danmaku": (("trg_fts_danmaku_ai", "trg_fts_danmaku_au", "trg_fts_danmaku_ad"), _INDEX_DANMAKU),
    "interaction_event": (
        ("trg_fts_interaction_events_ai", "trg_fts_interaction_events_au", "trg_fts_interaction_events_ad"),
        _INDEX_INTERACTIONS,
    ),
    "knowledge": (
        ("trg_fts_knowledge_ai", "trg_fts_knowledge_au", "trg_fts_knowledge_ad"),
        _INDEX_KNOWLEDGE,
    ),
    "transcript": (
        (
            "trg_fts_transcripts_ai",
            "trg_fts_transcripts_au",
            "trg_fts_transcripts_ad",
            "trg_fts_segments_ai",
            "trg_fts_segments_au",
            "trg_fts_segments_ad",
        ),
        _INDEX_TRANSCRIPTS,
    ),
}


def _installed_fts(conn: Connection) -> set[str] | None:
    if not _has_fts_map(conn):
        return None
    # SQLite 写入 sqlite_master 时移除 IF NOT EXISTS，触发器正文与建库语句一致。
    expected = {
        sql.replace("CREATE TRIGGER IF NOT EXISTS ", "CREATE TRIGGER ", 1)
        for sql in _fts_statements()
        if sql.startswith("CREATE TRIGGER ")
    }
    return {
        name
        for name, sql in conn.exec_driver_sql("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
        if sql in expected
    }


def _complete_fts(names: set[str] | None) -> bool:
    return names is not None and all(names.issuperset(required) for required, _ in _FTS_REVISIONS.values())


def legacy_indexes_pending(conn: Connection) -> bool:
    """在兼容结构已核验后识别启动时需补齐的旧索引。"""
    return not _complete_fts(_installed_fts(conn)) or ("content_hash",) not in _unique_keys(conn, "trend_items")


def _upgrade_legacy_indexes() -> None:
    """在同一写事务内升级旧 v7 的网感和全文索引。"""
    with logger.contextualize(_skip_db=True), _schema_connection(None) as conn:
        if not legacy_indexes_pending(conn):
            return
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        names = _installed_fts(conn)
        needs_trend = ("content_hash",) not in _unique_keys(conn, "trend_items")
        if needs_trend and not validate_schema(conn, allow_legacy_trend_index=True):
            raise RuntimeError("等待写锁期间数据库状态已改变，已停止升级")
        snapshot = None
        if names is None:
            path = _db_path()
            snapshot = path.with_name(f"{path.stem}_before_fts_map_{uuid4().hex}.bak")
            _snapshot_database(conn, path, snapshot)
        if needs_trend:
            _ensure_trend_index(conn, snapshot=snapshot)
        if names is None:
            conn.exec_driver_sql(f"CREATE TABLE {_MAP_DEFINITION}")
            # 旧库首次升级统一回填，避免逐个分区扫描全库。
            conn.exec_driver_sql(f"DELETE FROM {FTS5_VIRTUAL_TABLE}")
            for _, insert in _FTS_REVISIONS.values():
                conn.exec_driver_sql(insert)
            conn.exec_driver_sql(_MAP_ROWS)
        for kind, (required, insert) in _FTS_REVISIONS.items():
            if names is not None and names.issuperset(required):
                continue
            for trigger in required:
                conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS {trigger}")
            if names is not None:
                _rebuild_fts_partition(conn, kind, insert)
        if not _complete_fts(names):
            ensure_fts5_schema(conn)
        if not validate_schema(conn):
            raise RuntimeError("网感资料库或全文索引升级后校验失败，已停止升级")
        conn.commit()


def _fts_statements() -> tuple[str, ...]:
    return (
        f"""CREATE VIRTUAL TABLE IF NOT EXISTS {FTS5_VIRTUAL_TABLE} USING fts5(
                doc_type UNINDEXED,
                source_key UNINDEXED,
                session_id UNINDEXED,
                body,
                actor,
                tokenize='trigram'
            )""",
        f"CREATE TABLE IF NOT EXISTS {_MAP_DEFINITION}",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_interaction_events_ai
            AFTER INSERT ON interaction_events BEGIN
                INSERT INTO {FTS5_VIRTUAL_TABLE}(doc_type, source_key, session_id, body, actor)
                VALUES(
                    'interaction_event', CAST(new.id AS TEXT),
                    CAST(new.session_id AS TEXT), new.body_text, new.actor
                );
                {_MAP_INSERT};
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_interaction_events_au
            AFTER UPDATE ON interaction_events BEGIN
                {_delete_fts("interaction_event")}
                INSERT INTO {FTS5_VIRTUAL_TABLE}(doc_type, source_key, session_id, body, actor)
                VALUES(
                    'interaction_event', CAST(new.id AS TEXT),
                    CAST(new.session_id AS TEXT), new.body_text, new.actor
                );
                {_MAP_INSERT};
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_interaction_events_ad
            AFTER DELETE ON interaction_events BEGIN
                {_delete_fts("interaction_event")}
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_transcripts_ai
            AFTER INSERT ON transcripts BEGIN
                {_INDEX_TRANSCRIPTS} AND t.id = new.id;
                {_MAP_INSERT};
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_transcripts_au
            AFTER UPDATE OF final_text, segment_id, id ON transcripts BEGIN
                {_delete_fts("transcript")}
                {_INDEX_TRANSCRIPTS} AND t.id = new.id;
                {_MAP_INSERT};
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_segments_ai
            AFTER INSERT ON raw_segments BEGIN
                {_INDEX_TRANSCRIPTS} AND t.segment_id = new.id;
                {_MAP_INSERT};
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_segments_au
            AFTER UPDATE OF session_id, id ON raw_segments BEGIN
                {_DELETE_SEGMENT_FTS}
                {_INDEX_TRANSCRIPTS} AND t.segment_id = new.id;
                {_MAP_INSERT};
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_segments_ad
            AFTER DELETE ON raw_segments WHEN EXISTS(SELECT 1 FROM transcripts WHERE segment_id = old.id) BEGIN
                {_DELETE_SEGMENT_FTS}
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_transcripts_ad
            AFTER DELETE ON transcripts BEGIN
                {_delete_fts("transcript")}
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_danmaku_ai
            AFTER INSERT ON danmaku WHEN coalesce(new.content, '') != '' BEGIN
                INSERT INTO {FTS5_VIRTUAL_TABLE}(doc_type, source_key, session_id, body, actor)
                VALUES(
                    'danmaku', CAST(new.id AS TEXT),
                    CAST(new.session_id AS TEXT), coalesce(new.content, ''), coalesce(new.user, '')
                );
                {_MAP_INSERT};
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_danmaku_au
            AFTER UPDATE OF id, session_id, content, user ON danmaku BEGIN
                {_delete_fts("danmaku")}
                {_INDEX_DANMAKU} AND id = new.id;
                {_MAP_INSERT};
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_danmaku_ad
            AFTER DELETE ON danmaku BEGIN
                {_delete_fts("danmaku")}
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_knowledge_ai
            AFTER INSERT ON app_settings WHEN new.key GLOB 'knowledge:v1:revision:*' BEGIN
                {_INDEX_KNOWLEDGE} AND key = new.key;
                {_MAP_INSERT};
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_knowledge_au
            AFTER UPDATE OF key, value ON app_settings
            WHEN old.key GLOB 'knowledge:v1:revision:*' OR new.key GLOB 'knowledge:v1:revision:*' BEGIN
                {_delete_fts("knowledge", "old.key")}
                {_INDEX_KNOWLEDGE} AND key = new.key;
                {_MAP_INSERT};
            END""",
        f"""CREATE TRIGGER IF NOT EXISTS trg_fts_knowledge_ad
            AFTER DELETE ON app_settings WHEN old.key GLOB 'knowledge:v1:revision:*' BEGIN
                {_delete_fts("knowledge", "old.key")}
            END""",
    )


def ensure_fts5_schema(conn: object) -> None:
    """创建持久化 FTS5 trigram 全文索引与实时同步触发器（覆盖转写、弹幕、互动事件与知识库）。"""
    for sql in _fts_statements():
        _exec_raw_sql(conn, sql)


# ── Schema 元信息表 ──────────────────────────────────────


class SchemaMeta(SQLModel, table=True):
    """记录格式版本与指纹，app_version 保留数据库创建时的应用版本。"""

    __tablename__ = "schema_meta"

    id: int = Field(default=1, primary_key=True)
    schema_version: int = Field(default=CURRENT_SCHEMA_VERSION)
    schema_fingerprint: str = Field(default="")
    app_version: str = Field(default="")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC), sa_type=DateTime(timezone=False))


# ── Schema 指纹 ───────────────────────────────────────────


def compute_schema_fingerprint() -> str:
    """计算当前 SQLModel 模型定义的 Expected Schema 指纹 (SHA-256)。

    指纹包含:
    - 表名 (排序)
    - 每表的字段名、类型、nullable、默认值 (排序)
    - 主键
    - 唯一约束 (逻辑定义, 非 SQLite 自动索引名)
    - 外键

    :returns: SHA-256 十六进制字符串。
    """
    return _compute_model_schema_fingerprint()


def _compute_model_schema_fingerprint() -> str:
    """按当前模型计算唯一受支持的 Schema 指纹。"""
    from app.db import entities  # noqa: F401 — 确保所有模型已注册

    tables_info: dict[str, dict] = {}
    for table in sorted(SQLModel.metadata.sorted_tables, key=lambda t: t.name):
        tname = table.name
        # 列信息
        columns: list[dict] = []
        for col in sorted(table.columns, key=lambda c: c.name):
            col_info = {
                "name": col.name,
                "type": str(col.type),
                "nullable": col.nullable,
                "default": _serializable_default(col.default),
                "primary_key": col.primary_key,
            }
            columns.append(col_info)

        # 唯一约束 (从表约束中提取, 排序以保证稳定)
        constraints: list[dict] = []
        for c in table.constraints:
            if hasattr(c, "columns"):
                constraints.append(
                    {
                        "type": type(c).__name__,
                        "columns": sorted([col.name for col in c.columns]),
                    }
                )
        constraints.sort(key=lambda item: (item["type"], item["columns"]))

        # 外键
        foreign_keys: list[dict] = []
        for fk in sorted(table.foreign_keys, key=lambda fk: fk.parent.name):
            foreign_keys.append(
                {
                    "column": fk.parent.name,
                    "ref_table": fk.column.table.name,
                    "ref_column": fk.column.name,
                }
            )

        tables_info[tname] = {
            "columns": columns,
            "constraints": constraints,
            "foreign_keys": foreign_keys,
        }

    # 生成规范的 JSON (排序键以保证确定性)
    canonical = json.dumps(tables_info, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@contextmanager
def _schema_connection(connection: Connection | None) -> Iterator[Connection]:
    """迁移校验复用未提交的连接，普通诊断自行管理连接。"""
    if connection is not None:
        yield connection
        return
    with _get_engine().connect() as conn:
        with _sqlite_progress(conn.connection.driver_connection, "结构校验或迁移"):
            yield conn


def compute_actual_schema_fingerprint(connection: Connection | None = None) -> str:
    """从真实数据库结构计算 Actual Schema 指纹 (V0.1.13)。

    使用 PRAGMA 命令读取实际数据库结构, 生成与
    compute_schema_fingerprint 兼容的描述格式。

    :returns: SHA-256 十六进制字符串。
    """
    tables_info: dict[str, dict] = {}

    with _schema_connection(connection) as conn:
        # 读取所有用户表
        tables = conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()

        for (tname,) in sorted(tables):
            if tname in _MANAGED_FTS_TABLES:
                continue
            # PRAGMA table_info
            cols_raw = conn.exec_driver_sql(f"PRAGMA table_info({tname})").fetchall()

            columns: list[dict] = []
            for col in cols_raw:
                columns.append(
                    {
                        "name": col[1],
                        "type": col[2] or "TEXT",
                        "nullable": bool(not col[3]),
                        "default": str(col[4]) if col[4] is not None else None,
                        "primary_key": bool(col[5]),
                    }
                )

            # PRAGMA index_list (跳过 sqlite_autoindex)
            idxs_raw = conn.exec_driver_sql(f"PRAGMA index_list({tname})").fetchall()

            constraints: list[dict] = []
            for idx in idxs_raw:
                idx_name = idx[1]
                if idx_name.startswith("sqlite_autoindex_"):
                    continue
                is_unique = bool(idx[2])
                # PRAGMA index_info for column names
                idx_cols = conn.exec_driver_sql(f"PRAGMA index_info({idx_name})").fetchall()
                col_names = [ic[2] for ic in idx_cols if len(ic) > 2] if idx_cols else []
                constraints.append(
                    {
                        "name": idx_name,
                        "type": "UniqueConstraint" if is_unique else "Index",
                        "columns": sorted(col_names),
                    }
                )

            # PRAGMA foreign_key_list
            fks_raw = conn.exec_driver_sql(f"PRAGMA foreign_key_list({tname})").fetchall()

            foreign_keys: list[dict] = []
            for fk in fks_raw:
                foreign_keys.append(
                    {
                        "column": fk[3],
                        "ref_table": fk[2],
                        "ref_column": fk[4],
                    }
                )

            # 聚合唯一约束 (PRAGMA index_list + unique=1)
            # 合并回 columns 信息
            for idx in idxs_raw:
                if idx[1].startswith("sqlite_autoindex_"):
                    # 这是 SQLite 内部唯一索引 (对应模型定义中的 UniqueConstraint)
                    is_unique = bool(idx[2])
                    if is_unique:
                        idx_cols_raw = conn.exec_driver_sql(f"PRAGMA index_info({idx[1]})").fetchall()
                        col_names = sorted([ic[2] for ic in idx_cols_raw if len(ic) > 2])
                        constraints.append(
                            {
                                "name": "UNIQUE",
                                "type": "UniqueConstraint",
                                "columns": col_names,
                            }
                        )

            tables_info[tname] = {
                "columns": columns,
                "constraints": constraints,
                "foreign_keys": foreign_keys,
            }

    canonical = json.dumps(tables_info, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _serializable_default(default) -> str | None:
    """将 SQLAlchemy 默认值序列化为可比较的字符串。"""
    if default is None:
        return None
    value = default.arg if hasattr(default, "arg") else default
    if callable(value):
        module = getattr(value, "__module__", type(value).__module__)
        qualname = getattr(value, "__qualname__", type(value).__qualname__)
        return f"callable:{module}.{qualname}"
    if value is None or isinstance(value, (bool, int, float, str)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return f"{type(value).__module__}.{type(value).__qualname__}:{value}"


# ── 数据库创建 ────────────────────────────────────────────


def create_schema(db: Session) -> None:
    """使用当前 SQLModel 模型创建全部数据库表。

    过程是确定性的:
    1. SQLModel.metadata.create_all — 创建全部表 (含约束和索引)
    2. 写入 schema_meta 记录
    3. 写入 Schema 指纹

    :param db: 活动的数据库会话。
    """
    from app.db import entities  # noqa: F401

    # 创建全部表与持久化 FTS5 全文索引
    SQLModel.metadata.create_all(db.connection())
    ensure_fts5_schema(db.connection())
    from app.db.library_identity import media_library_id

    media_library_id(db, create=True)

    # 计算指纹
    fingerprint = compute_schema_fingerprint()

    # 写入元信息
    meta = SchemaMeta(
        id=1,
        schema_version=CURRENT_SCHEMA_VERSION,
        schema_fingerprint=fingerprint,
        app_version=_app_version_str(),
        created_at=datetime.now(UTC),
    )
    db.add(meta)
    db.flush()

    logger.info(
        "Schema 创建完成: version={} fingerprint={}",
        CURRENT_SCHEMA_VERSION,
        fingerprint[:16],
    )


# ── Schema 校验 ───────────────────────────────────────────


def validate_schema(connection: Connection | None = None, *, allow_legacy_trend_index: bool = False) -> bool:
    """校验数据库是否精确符合当前程序 Schema。

    校验项:
    1. schema_meta 表存在
    2. schema_version 匹配
    3. schema_fingerprint 匹配
    4. 关键表和字段存在
    5. 关键唯一索引存在
    6. 外键约束开启
    7. PRAGMA integrity_check 通过

    :returns: True 表示可启动；False 表示应拒绝启动。
    """
    try:
        # 1. 检查 schema_meta 是否存在
        with _schema_connection(connection) as conn:
            table_check = conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_meta'"
            ).fetchone()
            if not table_check:
                logger.error("数据库缺少当前版本要求的 schema_meta 表")
                return False

        # 2. 读取元信息
        with Session(connection if connection is not None else _get_engine()) as db:
            meta = db.get(SchemaMeta, 1)
            if meta is None:
                logger.error("schema_meta 中无记录")
                return False

            stored_version = meta.schema_version
            stored_fingerprint = meta.schema_fingerprint

        # 3. 版本比较
        if stored_version != CURRENT_SCHEMA_VERSION:
            logger.error(
                "Schema 版本不匹配: 数据库={} 程序={}",
                stored_version,
                CURRENT_SCHEMA_VERSION,
            )
            return False

        # 4. 指纹比较
        current_fp = compute_schema_fingerprint()
        if stored_fingerprint != current_fp:
            logger.error(
                "Schema 指纹不匹配\n  数据库: {}\n  程序:   {}",
                stored_fingerprint[:16],
                current_fp[:16],
            )
            return False

        # 5. 校验关键索引
        if not _verify_critical_indexes(connection):
            logger.error("关键索引校验失败")
            return False
        if not allow_legacy_trend_index:
            with _schema_connection(connection) as conn:
                if ("content_hash",) not in _unique_keys(conn, "trend_items"):
                    logger.error("网感资料库缺少 content_hash 唯一索引")
                    return False

        # 6. 校验外键
        if not _verify_foreign_keys(connection):
            logger.error("外键约束校验失败")
            return False

        # 7. 完整性检查
        with _schema_connection(connection) as conn:
            result = conn.exec_driver_sql("PRAGMA integrity_check").fetchone()
            if result and result[0] != "ok":
                logger.error("数据库完整性检查失败: {}", result[0])
                return False

        # 8. 验证实际数据库与当前模型具有完全一致的表和列
        actual_fp = compute_actual_schema_fingerprint(connection)
        ok, msg = _verify_actual_structure(connection, allow_legacy_fts=allow_legacy_trend_index)
        if not ok:
            logger.error("实际数据库结构不匹配: {}", msg)
            return False

        logger.info(
            "Schema 校验完全通过 (expected={} actual={})",
            current_fp[:16],
            actual_fp[:16],
        )

        # 9. 外键一致性检查
        with _schema_connection(connection) as conn_fk:
            result_fk = conn_fk.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
        if result_fk:
            logger.error("PRAGMA foreign_key_check 失败: {} 个不一致的外键", len(result_fk))
            return False

        logger.info(
            "Schema 校验通过: version={}",
            CURRENT_SCHEMA_VERSION,
        )
        return True

    except Exception as exc:
        logger.error("Schema 校验异常: {}", exc)
        return False


class _MigrationSourceChanged(RuntimeError):
    """候选旧库在执行增量迁移前已不再满足前置条件。"""


def assure_schema() -> None:
    """确保数据库 Schema 可用 — 创建或精确校验。

    - 数据库不存在 → 创建全部表并写入 schema_meta
    - 数据库已存在 → 严格校验; 不兼容则抛出 RuntimeError

    :raises RuntimeError: Schema 不兼容时。
    """
    marker = os.environ.pop(STARTUP_PROGRESS_ENV, None)
    token = _startup_marker.set(Path(marker) if marker else None)
    try:
        _assure_schema()
    finally:
        _startup_marker.reset(token)


def _assure_schema() -> None:
    db_path = sqlite_file(_get_engine().url)
    if db_path is None:
        with _schema_connection(None) as conn:
            db_exists = (
                conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT 1").first()
                is not None
            )
    else:
        db_exists = db_path.exists()
    label = db_path or ":memory:"

    if not db_exists:
        logger.info("数据库不存在, 创建新 Schema: {}", label)
        with Session(_get_engine()) as db:
            try:
                create_schema(db)
                db.commit()
            except Exception:
                db.rollback()
                raise
        # 创建后立即校验
        if not validate_schema():
            raise RuntimeError(
                f"新创建的数据库 Schema 校验失败。请停止服务并保留数据库和日志以供排查。\n数据库路径: {label}"
            )
        logger.info("数据库创建并校验成功: {}", label)
        return

    from app.db.library_identity import media_library_id

    if db_path is not None and _stored_version() == 6 and _can_incrementally_migrate_v6(db_path):
        try:
            migrate_schema_incremental(db_path)
        except _MigrationSourceChanged:
            # 另一启动者可能已提交迁移。只接受完整通过当前版本校验的结果。
            if not validate_schema():
                raise
    elif validate_schema(allow_legacy_trend_index=True):
        _upgrade_legacy_indexes()
    else:
        raise RuntimeError(
            "\n当前数据库 Schema 与程序不兼容。\n"
            f"\n数据库版本: {_stored_version()}"
            f"\n程序要求版本: {CURRENT_SCHEMA_VERSION}"
            "\n\n不兼容的数据库格式不会自动迁移、删除或覆盖。"
            "\n请停止服务并备份数据库及关联媒体，在副本上核查受支持的转换方案；"
            "也可显式配置独立的新数据库路径。不要改写版本或指纹绕过校验。"
            f"\n\n数据库路径:\n{label}\n"
        )
    with Session(_get_engine()) as db:
        media_library_id(db, create=True)
        db.commit()


# ── 辅助函数 ──────────────────────────────────────────────


def _db_path() -> Path:
    """获取数据库文件路径。"""
    path = sqlite_file(_get_engine().url)
    if path is None:
        raise RuntimeError("内存数据库没有可用于备份或迁移的文件")
    return path


def _app_version_str() -> str:
    """获取当前应用版本字符串。"""
    try:
        from app import __version__

        return __version__
    except ImportError:
        return "unknown"


def _stored_version() -> int:
    """读取数据库中存储的 schema_version。"""
    try:
        with Session(_get_engine()) as db:
            meta = db.get(SchemaMeta, 1)
            return meta.schema_version if meta else -1
    except Exception:
        return -1


def _verify_critical_indexes(connection: Connection | None = None) -> bool:
    """按精确列集合校验当前 Schema 的全部关键唯一约束。

    SQLite 会为表级 ``UniqueConstraint`` 生成不稳定的自动索引名，因此这里只
    比较约束的唯一性和列集合，不依赖索引名，也不接受“同表任意唯一索引”冒充
    当前业务约束。

    :returns: True 表示全部关键唯一约束精确存在。
    """
    expected_unique = {
        "segment_tasks": {
            frozenset({"segment_id"}): "SegmentTask.segment_id 唯一",
            frozenset({"pipeline_key"}): "SegmentTask.pipeline_key 唯一",
        },
        "highlight_candidates": {
            frozenset({"dedup_hash"}): "HighlightCandidate.dedup_hash 唯一",
        },
        "highlight_events": {
            frozenset({"candidate_id"}): "HighlightEvent.candidate_id 唯一",
        },
        "transcripts": {
            frozenset({"segment_id"}): "Transcript.segment_id 唯一",
        },
        "highlight_topics": {
            frozenset({"event_id", "topic_id"}): "HighlightTopic(event_id, topic_id) 唯一",
        },
        "upload_tasks": {
            frozenset({"clip_id", "uploader"}): "UploadTask(clip_id, uploader) 唯一",
        },
        "upload_attempts": {
            frozenset({"upload_task_id", "publish_generation"}): (
                "UploadAttempt(upload_task_id, publish_generation) 唯一"
            ),
        },
        "clip_variants": {
            frozenset({"event_id", "variant_type", "render_config_hash"}): "ClipVariant 三维唯一",
        },
    }
    expected_unique["hotspot_events"] = {
        frozenset({"event_key"}): "HotspotEvent.event_key 唯一",
        frozenset({"candidate_id"}): "HotspotEvent.candidate_id 唯一",
    }
    expected_unique["interaction_events"] = {
        frozenset({"session_id", "event_id", "digest"}): "InteractionEventRow 三元组唯一",
    }

    all_ok = True
    try:
        with _schema_connection(connection) as conn:
            for table, constraints in expected_unique.items():
                rows = conn.exec_driver_sql(f"PRAGMA index_list('{table}')").fetchall()
                actual_unique: set[frozenset[str]] = set()
                for row in rows:
                    if not bool(row[2]):
                        continue
                    index_name = str(row[1])
                    index_columns = conn.exec_driver_sql(f"PRAGMA index_info('{index_name}')").fetchall()
                    actual_unique.add(frozenset(str(column[2]) for column in index_columns))
                for expected_columns, description in constraints.items():
                    if expected_columns not in actual_unique:
                        logger.error(
                            "关键唯一约束缺失: {} table={} columns={}",
                            description,
                            table,
                            sorted(expected_columns),
                        )
                        all_ok = False
                    else:
                        logger.debug("唯一约束存在: {} ({})", description, table)
            rows = conn.exec_driver_sql("PRAGMA index_list('hotspot_events')").fetchall()
            indexed_columns = {
                tuple(str(column[2]) for column in conn.exec_driver_sql(f"PRAGMA index_info('{row[1]}')").fetchall())
                for row in rows
            }
            required = ("session_id", "status", "peak_ts")
            if required not in indexed_columns:
                logger.error("关键热点索引缺失: hotspot_events{}", required)
                all_ok = False
    except Exception as exc:
        logger.error("索引验证异常: {}", exc)
        return False

    return all_ok


def _has_fts_map(conn: Connection) -> bool:
    """只允许本项目的派生表，不接管同名对象或带额外触发器的表。"""
    rows = conn.exec_driver_sql(
        "SELECT type, sql FROM sqlite_master WHERE name=? COLLATE NOCASE "
        "OR (type='trigger' AND tbl_name=? COLLATE NOCASE)",
        (_FTS_MAP, _FTS_MAP),
    ).all()
    if not rows:
        return False
    if rows != [("table", f"CREATE TABLE {_MAP_DEFINITION}")]:
        raise ValueError("全文索引映射表结构不符")
    return True


def _verify_actual_structure(
    connection: Connection | None = None, *, allow_legacy_fts: bool = False
) -> tuple[bool, str]:
    """验证实际数据库与当前模型具有完全一致的表和列。

    从 SQLModel metadata 获取预期结构, 与 PRAGMA 读取的实际结构比较。
    不比较 SQLite 自动生成的名字, 只验证表/列/约束的逻辑存在。

    :returns: (ok, error_message) — ok=True 表示实际结构精确匹配。
    """
    try:
        expected = {}  # table -> set of column names
        for table in SQLModel.metadata.sorted_tables:
            expected[table.name] = {col.name for col in table.columns}

        with _schema_connection(connection) as conn:
            tables = conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            raw_actual_tables = {row[0] for row in tables}
            if FTS5_VIRTUAL_TABLE not in raw_actual_tables:
                return False, f"缺少全文索引虚拟表: {FTS5_VIRTUAL_TABLE}"
            installed = _installed_fts(conn)
            if not allow_legacy_fts and not _complete_fts(installed):
                return False, "全文索引映射表缺失" if installed is None else "全文索引触发器缺失或定义不符"
            actual_tables = raw_actual_tables - _MANAGED_FTS_TABLES

        # 检查预期表都存在
        missing_tables = set(expected) - actual_tables
        if missing_tables:
            return False, f"缺少表: {missing_tables}"
        unexpected_tables = actual_tables - set(expected)
        if unexpected_tables:
            return False, f"存在未定义表: {unexpected_tables}"

        # 检查每个表的列
        with _schema_connection(connection) as conn:
            for tname, expected_cols in expected.items():
                actual_cols_raw = conn.exec_driver_sql(f"PRAGMA table_info({tname})").fetchall()
                actual_cols = {row[1] for row in actual_cols_raw}
                missing_cols = expected_cols - actual_cols
                if missing_cols:
                    return False, f"表 {tname} 缺少列: {missing_cols}"
                unexpected_cols = actual_cols - expected_cols
                if unexpected_cols:
                    return False, f"表 {tname} 存在未定义列: {unexpected_cols}"

        return True, "OK"
    except Exception as exc:
        return False, f"结构验证异常: {exc}"


def _verify_foreign_keys(connection: Connection | None = None) -> bool:
    """按列精确校验当前 Schema 的关键外键。"""
    fk_checks = [
        ("clip_variants", "event_id", "highlight_events", "id", "ClipVariant.event_id -> HighlightEvent"),
        ("highlight_topics", "event_id", "highlight_events", "id", "HighlightTopic.event_id -> HighlightEvent"),
        ("highlight_topics", "topic_id", "topics", "id", "HighlightTopic.topic_id -> Topic"),
        ("upload_tasks", "clip_id", "final_clips", "id", "UploadTask.clip_id -> FinalClip"),
        (
            "upload_attempts",
            "upload_task_id",
            "upload_tasks",
            "id",
            "UploadAttempt.upload_task_id -> UploadTask",
        ),
        ("upload_attempts", "clip_id", "final_clips", "id", "UploadAttempt.clip_id -> FinalClip"),
    ]
    fk_checks.extend(
        [
            (
                "hotspot_events",
                "session_id",
                "recording_sessions",
                "id",
                "HotspotEvent.session_id -> RecordingSession",
            ),
            (
                "hotspot_events",
                "candidate_id",
                "highlight_candidates",
                "id",
                "HotspotEvent.candidate_id -> HighlightCandidate",
            ),
            (
                "hotspot_events",
                "merged_into_id",
                "hotspot_events",
                "id",
                "HotspotEvent.merged_into_id -> HotspotEvent",
            ),
        ]
    )

    all_ok = True
    try:
        with _schema_connection(connection) as conn:
            for table, column, ref_table, ref_column, desc in fk_checks:
                fk_rows = conn.exec_driver_sql(f"PRAGMA foreign_key_list('{table}')").fetchall()
                found = any(row[2] == ref_table and row[3] == column and row[4] == ref_column for row in fk_rows)
                if not found:
                    logger.warning("外键缺失: {}", desc)
                    all_ok = False
                else:
                    logger.debug("外键存在: {}", desc)
    except (SQLAlchemyError, sqlite3.Error) as exc:
        logger.error("外键验证异常: {}", exc)
        return False

    return all_ok


# ── 版本化增量迁移器（带自动备份快照与失败原子回滚） ────────────────


_V7_NEW_TABLES = {
    "web_jobs",
    "interaction_index_states",
    "interaction_events",
    "interaction_members",
    "interaction_edges",
}


def _unique_keys(conn: Connection, name: str) -> set[tuple[str, ...]]:
    return {
        tuple(col[0] for col in conn.exec_driver_sql("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (idx,)))
        for (idx,) in conn.exec_driver_sql(
            'SELECT name FROM pragma_index_list(?) WHERE "unique" AND NOT partial', (name,)
        )
    }


def _ensure_trend_index(conn: Connection, *, snapshot: Path | None) -> None:
    """持有 SQLite 写锁后复查，仅替换原版单列普通索引。"""
    if ("content_hash",) in _unique_keys(conn, "trend_items"):
        return
    name = "ix_trend_items_content_hash"
    existing = conn.exec_driver_sql(
        """SELECT "unique", origin, partial FROM pragma_index_list('trend_items') WHERE name=?""", (name,)
    ).first()
    if existing is not None:
        columns = conn.exec_driver_sql(
            """SELECT name, "desc", coll FROM pragma_index_xinfo(?) WHERE "key" ORDER BY seqno""", (name,)
        ).all()
        if existing != (0, "c", 0) or columns != [("content_hash", 0, "BINARY")]:
            raise RuntimeError("网感资料库同名索引定义不符，已停止升级，请先检查索引")
    duplicates = (
        conn.exec_driver_sql(
            "SELECT content_hash FROM trend_items GROUP BY content_hash HAVING count(*) > 1 ORDER BY content_hash"
        )
        .scalars()
        .all()
    )
    if duplicates:
        from app.db._trend_migration import merge_duplicate_trends

        if snapshot is None:
            path = _db_path()
            snapshot = path.with_name(f"{path.stem}_before_trend_merge_{uuid4().hex}.bak")
            _snapshot_database(conn, path, snapshot)
        logger.info("网感资料库准备合并 {} 组重复记录，原库快照: {}", len(duplicates), snapshot)
        merge_duplicate_trends(conn, duplicates)
    if existing is not None:
        conn.exec_driver_sql("DROP INDEX ix_trend_items_content_hash")
    conn.exec_driver_sql("CREATE UNIQUE INDEX ix_trend_items_content_hash ON trend_items(content_hash)")
    if ("content_hash",) not in _unique_keys(conn, "trend_items"):
        raise RuntimeError("网感资料库唯一索引校验失败")


def _v6_structure_error(conn: Connection) -> str | None:
    """对照 v6 沿用的实体定义校验源库，不能让 create_all 补建缺失的业务表。"""
    from app.db import entities  # noqa: F401

    expected = [t for t in SQLModel.metadata.sorted_tables if t.name not in _V7_NEW_TABLES]
    drift = {t.name for t in expected} ^ set(inspect(conn).get_table_names())
    if drift:
        return f"表集合不符 {sorted(drift)}"
    # 使用同一方言生成参考结构，忽略不同安装环境可能增加的普通查询索引。
    reference = create_engine("sqlite://")
    try:
        with reference.begin() as ref:
            SQLModel.metadata.create_all(ref, tables=expected)
            actual_schema, ref_schema = inspect(conn), inspect(ref)
            for table in expected:
                name = table.name
                for pragma in ("table_xinfo", "foreign_key_list"):
                    query = f"SELECT * FROM pragma_{pragma}(?)"
                    actual = set(conn.exec_driver_sql(query, (name,)))
                    wanted = set(ref.exec_driver_sql(query, (name,)))
                    if actual != wanted:
                        return f"{name} 的 {pragma} 不符，缺失或变更 {wanted - actual}"
                actual_keys = _unique_keys(conn, name)
                expected_keys = _unique_keys(ref, name)
                # 旧版只按普通索引查询内容指纹，迁移事务会补齐这一项。
                if name == "trend_items" and ("content_hash",) not in actual_keys:
                    expected_keys.discard(("content_hash",))
                if actual_keys != expected_keys:
                    return f"{name} 的唯一约束不符"
                if actual_schema.get_check_constraints(name) != ref_schema.get_check_constraints(name):
                    return f"{name} 的检查约束不符"
    finally:
        reference.dispose()
    if conn.exec_driver_sql("PRAGMA foreign_key_check").fetchone():
        return "存在外键完整性错误"
    return None


def _can_incrementally_migrate_v6(db_path: Path, connection: Connection | None = None) -> bool:
    """检查本地文件身份、v6 元数据、迁移目标表和 SQLite 完整性。"""
    path = sqlite_file(_get_engine().url)
    if path is None or not db_path.is_file() or db_path.is_symlink() or not db_path.samefile(path):
        return False
    try:
        with _schema_connection(connection) as conn:
            has_meta = conn.exec_driver_sql(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"
            ).fetchone()
            if not has_meta:
                return False
            row = conn.exec_driver_sql(
                "SELECT schema_version, schema_fingerprint FROM schema_meta WHERE id=1"
            ).fetchone()
            if row is None or row[0] != 6 or row[1] != SCHEMA_V6_FINGERPRINT:
                return False
            error = _v6_structure_error(conn)
            if error:
                logger.bind(_skip_db=True).error("拒绝升级 Schema 6，{}", error)
                return False
            integrity = conn.exec_driver_sql("PRAGMA integrity_check").fetchone()
            return bool(integrity and integrity[0] == "ok")
    except (SQLAlchemyError, sqlite3.Error) as exc:
        raise RuntimeError(f"读取迁移前数据库结构失败: {db_path}") from exc


def _migrate_v6_to_v7_data(conn: sqlite3.Connection) -> None:
    """在单事务内将 v6 的 web_job:* 与 interaction:v1:* 键值平滑迁入关系表并回填 FTS5。"""
    from app.analysis.interaction_graph import Edge
    from app.analysis.interaction_index import (
        EDGE,
        EVENT,
        INDEX,
        MEMBERS,
        EventRecord,
        IndexState,
        build_event_row_params,
    )
    from app.analysis.knowledge import stable_id
    from app.jobs.contracts import decode_job

    # 1. 迁移 web_job:* -> web_jobs（保留损坏记录检测与原顺序）
    job_rows = conn.execute(
        "SELECT key, value FROM app_settings WHERE key GLOB 'web_job:*' ORDER BY rowid ASC"
    ).fetchall()
    for key, raw_val in job_rows:
        job = decode_job(raw_val)
        if key != f"web_job:{job['id']}":
            raise ValueError("迁移作业编号与历史记录键不一致")
        conn.execute(
            """INSERT INTO web_jobs(
                   job_id, owner, job_type, status, dedup_key, attempt, updated_at, payload_json
               ) VALUES(?,?,?,?,?,?,?,?)""",
            (
                job["id"],
                job["owner"],
                job["type"],
                job["status"],
                job["dedup_key"] or "",
                job["attempt"],
                job["updated_at"],
                raw_val,
            ),
        )
        conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))

    # 2. 迁移 interaction:v1:index:* -> interaction_index_states
    idx_rows = conn.execute(
        "SELECT key, value, updated_at FROM app_settings WHERE key GLOB ?",
        (INDEX + "*",),
    ).fetchall()
    for key, raw_val, updated_at in idx_rows:
        sid_str = key.removeprefix(INDEX)
        if not sid_str.isdecimal():
            raise ValueError("互动索引场次编号无效")
        st = IndexState.model_validate_json(raw_val)
        conn.execute(
            """INSERT INTO interaction_index_states(
                   session_id, origin, community, state_json, updated_at
               ) VALUES(?,?,?,?,?)""",
            (int(sid_str), st.origin, st.community, raw_val, updated_at),
        )
        conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))

    # 3. 迁移 interaction:v1:event:* -> interaction_events（触发器自动同步写入 fts_search_index）
    ev_rows = conn.execute(
        "SELECT key, value FROM app_settings WHERE key GLOB ?",
        (EVENT + "*",),
    ).fetchall()
    for key, raw_val in ev_rows:
        rest = key.removeprefix(EVENT)
        parts = rest.split(":", 2)
        if len(parts) != 3 or not parts[0].isdecimal():
            raise ValueError("互动事件键无效")
        sid = int(parts[0])
        digest = parts[2]
        rec = EventRecord.model_validate_json(raw_val)
        if parts[1] != rec.event.id or stable_id(raw_val) != digest:
            raise ValueError("互动事件编号或摘要与原记录不一致")
        conn.execute(
            """INSERT INTO interaction_events(
                   session_id, event_id, digest, kind, source, actor, uid, upstream,
                   revision, stamp, record_ord, offset_ord, body_text, record_json
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            build_event_row_params(sid, rec, record_json=raw_val, digest=digest),
        )
        conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))

    # 4. 迁移 interaction:v1:members:* -> interaction_members
    mem_rows = conn.execute(
        "SELECT key, value FROM app_settings WHERE key GLOB ?",
        (MEMBERS + "*",),
    ).fetchall()
    for key, raw_val in mem_rows:
        sid_str = key.removeprefix(MEMBERS)
        if not sid_str.isdecimal():
            raise ValueError("互动成员场次编号无效")
        sid = int(sid_str)
        members = json.loads(raw_val)
        if not isinstance(members, dict):
            raise ValueError("互动成员清单无效")
        for eid, raw_dig in members.items():
            if not isinstance(raw_dig, str):
                raise ValueError("互动成员摘要无效")
            clean_dig = raw_dig.removeprefix("~")
            source = conn.execute(
                "SELECT 1 FROM interaction_events WHERE session_id=? AND event_id=? AND digest=?",
                (sid, eid, clean_dig),
            ).fetchone()
            if source is None:
                raise ValueError("互动成员缺少匹配的事件记录")
            conn.execute(
                """INSERT INTO interaction_members(session_id, event_id, digest, active)
                   VALUES(?,?,?,?)""",
                (sid, eid, clean_dig, int(not raw_dig.startswith("~"))),
            )
        conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))

    # 5. 迁移 interaction:v1:edge:* -> interaction_edges
    edge_rows = conn.execute(
        "SELECT key, value FROM app_settings WHERE key GLOB ? ORDER BY key ASC",
        (EDGE + "*",),
    ).fetchall()
    for key, raw_val in edge_rows:
        edge = Edge.model_validate_json(raw_val)
        edge_key, separator, version = key.removeprefix(EDGE).rpartition(":")
        if not separator or edge_key != edge.id or not version.isdecimal() or int(version) != edge.version:
            raise ValueError("互动关系编号或版本与历史记录键不一致")
        conn.execute(
            "UPDATE interaction_edges SET is_latest = 0 WHERE edge_id = ? AND is_latest = 1",
            (edge.id,),
        )
        conn.execute(
            """INSERT INTO interaction_edges(
                   edge_id, version, source_event_id, target_event_id,
                   relation, state, at_iso, is_latest, edge_json
               ) VALUES(?,?,?,?,?,?,?,1,?)""",
            (
                edge.id,
                edge.version,
                edge.source,
                edge.target,
                edge.relation,
                edge.state,
                edge.at.isoformat(),
                raw_val,
            ),
        )
        conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))

    # 6. 回填既有转写、弹幕与知识库修订至 FTS5 全文索引
    conn.execute(_INDEX_TRANSCRIPTS)
    conn.execute(_INDEX_DANMAKU)
    conn.execute(_INDEX_KNOWLEDGE)
    conn.execute(f"{_MAP_ROWS} WHERE doc_type != 'interaction_event'")


def migrate_schema_incremental(
    db_path: Path | None = None,
    *,
    inject_fault: Callable[[sqlite3.Connection], None] | None = None,
) -> Path:
    """将受支持的旧版数据库（v6 -> v7）增量升级，升级前自动生成一致性备份快照，失败时原子回滚。"""
    from app.db import entities  # noqa: F401

    target_path = _db_path() if db_path is None else db_path
    if not _can_incrementally_migrate_v6(target_path):
        raise _MigrationSourceChanged(f"数据库不符合 v6 -> v{CURRENT_SCHEMA_VERSION} 增量迁移前置校验: {target_path}")

    # 原地升级不替换数据库文件。保留共享池，避免并发校验者把借出的连接归还到已弃用的池。
    snapshot_path = target_path.with_name(
        f"{target_path.stem}_migrate_v6_to_v{CURRENT_SCHEMA_VERSION}_{uuid4().hex[:8]}.bak"
    )
    # 迁移及校验的诊断照常发往文件和控制台，避免异步写回尚未通过校验的库。
    with logger.contextualize(_skip_db=True), _schema_connection(None) as conn:
        # 在第一条 DDL 前显式开启写事务，读者仍可使用原库，无需替换打开的文件。
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        if not _can_incrementally_migrate_v6(target_path, conn):
            raise _MigrationSourceChanged(f"等待写锁期间数据库状态已改变: {target_path}")
        raw_conn = conn.connection.driver_connection
        if not isinstance(raw_conn, sqlite3.Connection):
            raise RuntimeError("增量迁移需要 SQLite 连接")
        _snapshot_database(conn, target_path, snapshot_path)

        try:
            SQLModel.metadata.create_all(conn)
            _ensure_trend_index(conn, snapshot=snapshot_path)
            ensure_fts5_schema(conn)
            _migrate_v6_to_v7_data(raw_conn)
            if inject_fault is not None:
                inject_fault(raw_conn)
            conn.exec_driver_sql(
                "UPDATE schema_meta SET schema_version = ?, schema_fingerprint = ? WHERE id = 1",
                (CURRENT_SCHEMA_VERSION, compute_schema_fingerprint()),
            )
            if not validate_schema(conn):
                raise RuntimeError("增量迁移后 Schema 完整性或指纹校验未通过")
            conn.commit()
        except (SQLAlchemyError, sqlite3.Error, ValueError, RuntimeError, OSError) as exc:
            conn.rollback()
            logger.error("Schema v6 -> v{} 增量迁移失败，已回滚，快照保留于 {}", CURRENT_SCHEMA_VERSION, snapshot_path)
            raise RuntimeError(f"Schema 增量迁移失败并已原子回滚至原库状态: {exc}") from exc

    logger.info("Schema 增量迁移完成: v6 -> v{} (备份保留于 {})", CURRENT_SCHEMA_VERSION, snapshot_path)
    return snapshot_path


# ── db reset 命令 ─────────────────────────────────────────


def _checkpoint_before_reset(path: Path) -> None:
    """合并已提交的 WAL，拒绝活跃读写者。物理损坏时仅保留原件。"""
    with closing(sqlite3.connect(path, timeout=0)) as connection:
        try:
            if connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise RuntimeError("数据库 WAL 仍在使用")
            if connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise RuntimeError("数据库仍在使用，未能关闭 WAL")
            connection.execute("BEGIN EXCLUSIVE")
            connection.rollback()
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorcode", None) not in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT):
                raise
            logger.warning("旧数据库无法解析，将保留原始文件: {}", exc)


def _replace_database(path: Path, *, backup: bool) -> None:
    """先在同卷建库，再备份旧库并隔离残留日志，最后原子替换。"""
    sidecars = [Path(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
    if any(item.is_symlink() or (item.exists() and not item.is_file()) for item in [path, *sidecars]):
        raise RuntimeError("拒绝重置符号链接或非常规数据库文件")
    with TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / "new.db"
        fresh = create_engine(URL.create("sqlite", database=str(staged)))
        try:
            with Session(fresh) as db:
                create_schema(db)
                db.commit()
        finally:
            fresh.dispose()
        if path.exists():
            _checkpoint_before_reset(path)
        backup_path = path.with_name(f"{path.stem}_reset_{uuid4().hex}.bak")
        if backup and path.exists():
            shutil.copy2(path, backup_path)
            logger.info("数据库已备份至: {}", backup_path)
        with ExitStack() as restore:
            for item in sidecars:
                if item.exists():
                    destination = path.parent if backup else Path(directory)
                    saved = destination / (backup_path.name + item.name[len(path.name) :])
                    item.replace(saved)
                    restore.callback(saved.replace, item)
            staged.replace(path)
            restore.pop_all()


def reset_database(*, yes: bool = False, backup: bool = True) -> bool:
    """删除数据库并重新创建 (仅供开发/CI 使用)。

    安全措施:
    1. 显示数据库绝对路径
    2. 要求明确确认
    3. 默认生成备份副本
    4. 拒绝路径逃逸和符号链接

    :param yes: 跳过确认 (仅 CI)
    :param backup: 删除前备份
    :returns: True 表示成功
    """
    from app.db.job_store import acquire_execution
    from app.db.service_ownership import ServiceOwnership
    from app.db.session import database_replacement
    from config.launcher_settings import runtime_app_root

    engine = _get_engine()
    url = engine.url
    if (
        url.get_backend_name() != "sqlite"
        or not url.database
        or url.database == ":memory:"
        or url.database.startswith("file:")
        or "uri" in url.query
        or url != make_url(_get_settings().database_url)
        or _db_path().is_symlink()
    ):
        logger.error("仅允许重置配置与引擎一致的本地 SQLite 文件")
        return False
    db_path = _db_path().resolve()

    # 安全检查: 数据库必须在配置目录内
    config_root = Path(_get_settings().storage_root).resolve()
    try:
        db_path.relative_to(config_root)
    except ValueError:
        logger.error(
            "拒绝删除非托管路径的数据库: {} (不在 {} 下)",
            db_path,
            config_root,
        )
        return False

    if not yes:
        print(f"\n警告: 将删除数据库: {db_path}\n")
        confirm = input("输入 'yes' 确认: ")
        if confirm.strip().lower() != "yes":
            print("已取消。")
            return False

    try:
        with ExitStack() as locks:
            owner = ServiceOwnership(runtime_app_root(), engine)
            locks.callback(owner.release)
            locks.callback(acquire_execution())
            with database_replacement():
                _replace_database(db_path, backup=backup)
        logger.info("数据库已重建: {}", db_path)
    except (OSError, RuntimeError, sqlite3.Error, SQLAlchemyError) as exc:
        logger.bind(_skip_db=True).error("重建数据库失败: {}", exc)
        return False

    return True
