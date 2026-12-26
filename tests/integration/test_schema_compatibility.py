from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from loguru import logger


def test_temp_db_closes_its_own_pool_after_engine_swap(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import create_engine

    from app.db import session

    connections: list[sqlite3.Connection] = []

    def verify_closed() -> None:
        for connection in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connection.execute("SELECT 1")

    # 先登记验证，使其晚于 temp_db 的清理执行，保留真实连接引用以排除垃圾回收的影响。
    request.addfinalizer(verify_closed)
    request.getfixturevalue("temp_db")
    with session.engine.connect() as first, session.engine.connect() as second:
        connections.extend([first.connection.driver_connection, second.connection.driver_connection])
        assert connections[0] is not connections[1]
    alternate = create_engine("sqlite://")
    request.addfinalizer(alternate.dispose)
    monkeypatch.setattr(session, "engine", alternate)


def test_sqlite_directory_handling_respects_driver_and_uri(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.engine import make_url

    from app.db.session import _prepare_sqlite_directory

    monkeypatch.chdir(tmp_path)
    for url in ("sqlite://", "sqlite:///:memory:", "sqlite+pysqlite:///file:cache/nested?mode=memory&uri=true"):
        _prepare_sqlite_directory(make_url(url))
    assert not list(tmp_path.iterdir())
    _prepare_sqlite_directory(make_url("sqlite+pysqlite:///nested/data.db?timeout=2"))
    assert (tmp_path / "nested").is_dir()
    assert not list((tmp_path / "nested").iterdir())


@pytest.mark.parametrize(
    "url",
    ["sqlite://", "sqlite:///:memory:", "sqlite:///file::memory:?uri=true", "sqlite:///file:db?mode=memory&uri=true"],
)
def test_initializing_memory_twice_validates_existing_tables(
    temp_db: None, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    from sqlalchemy.engine import make_url
    from sqlalchemy.pool import SingletonThreadPool

    from app.db import schema, session
    from app.db.telemetry import install_database_telemetry

    engine = session._create_engine(make_url(url))
    assert isinstance(engine.pool, SingletonThreadPool)
    install_database_telemetry(engine)
    monkeypatch.setattr(session, "engine", engine)
    try:
        session.init_db()
        session.init_db()
        assert schema.validate_schema()
        with pytest.raises(RuntimeError, match="内存数据库"):
            schema._db_path()
        with engine.begin() as db:
            db.exec_driver_sql("DROP TABLE schema_meta")
        with pytest.raises(RuntimeError, match="不兼容"):
            session.init_db()
    finally:
        engine.dispose()


def test_file_uri_protects_existing_database(temp_db: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from sqlalchemy import create_engine

    from app.db import schema, session
    from app.db.telemetry import install_database_telemetry

    path = tmp_path / "空 格.db"
    engine = create_engine(f"sqlite:///{path.as_uri()}?uri=true")
    install_database_telemetry(engine)
    monkeypatch.setattr(session, "engine", engine)
    try:
        assert schema._db_path() == path
        session.init_db()
        session.init_db()
        assert schema.validate_schema()
        with engine.begin() as db:
            db.exec_driver_sql("DROP TABLE schema_meta")
        before = _dump(path)
        with pytest.raises(RuntimeError, match="不兼容"):
            session.init_db()
        assert _dump(path) == before
    finally:
        engine.dispose()


def test_reset_without_backup_discards_orphan_sidecars(tmp_path: Path) -> None:
    from app.db.schema import _replace_database

    path = tmp_path / "orphan.db"
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").write_bytes(b"orphan")
    _replace_database(path, backup=False)
    assert list(tmp_path.iterdir()) == [path]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_foreign_key_inspection_failure_rejects_schema(temp_db: None) -> None:
    from sqlalchemy import event
    from sqlalchemy.exc import SQLAlchemyError

    from app.db.schema import validate_schema
    from app.db.session import engine

    def unavailable(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        if statement.startswith("PRAGMA foreign_key_list('clip_variants')"):
            raise SQLAlchemyError("foreign key metadata unavailable")

    event.listen(engine, "before_cursor_execute", unavailable)
    try:
        assert not validate_schema()
    finally:
        event.remove(engine, "before_cursor_execute", unavailable)
    assert validate_schema()


@pytest.mark.parametrize("damage", ["schema", "broken", "wal"])
def test_cli_reset_backs_up_and_reopens_new_database(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    from click.testing import CliRunner

    from app.cli import app
    from app.core.config import settings
    from app.db.schema import _db_path, validate_schema
    from app.db.session import database_log_generation, engine

    monkeypatch.setattr(settings, "storage_root", str(tmp_path))
    path = _db_path()
    previous = database_log_generation()
    if damage == "broken":
        engine.dispose()
        path.write_bytes(b"invalid database")
    else:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA wal_autocheckpoint=0")
            conn.exec_driver_sql("CREATE TABLE previous_data(v INTEGER)")
            conn.exec_driver_sql("INSERT INTO previous_data VALUES (42)")
            if damage == "schema":
                conn.exec_driver_sql("DROP TABLE schema_meta")
        assert Path(f"{path}-wal").stat().st_size > 0

    result = CliRunner().invoke(app, ["db-reset"], input="y\n")
    assert result.exit_code == 0, (result.output, result.exception)
    assert result.output.count("确认重置数据库?") == 1
    (saved,) = tmp_path.glob("test_reset_*.bak")
    if damage == "broken":
        assert saved.read_bytes() == b"invalid database"
    else:
        with closing(sqlite3.connect(saved)) as old:
            assert old.execute("SELECT v FROM previous_data").fetchall() == [(42,)]
    assert validate_schema()
    assert database_log_generation() not in (None, previous)
    with engine.begin() as conn:
        assert not conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE name='previous_data'").all()
        conn.exec_driver_sql("CREATE TABLE new_data(v INTEGER)")
    with closing(sqlite3.connect(path)) as new:
        assert new.execute("SELECT * FROM new_data").fetchall() == []


def test_cli_reset_decline_or_active_connection_keeps_database(
    database_log_sink: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from app.cli import app
    from app.core.config import settings
    from app.db.schema import _db_path
    from app.db.session import engine

    monkeypatch.setattr(settings, "storage_root", str(tmp_path))
    path = _db_path()
    before = _dump(path)
    assert CliRunner().invoke(app, ["db-reset"], input="n\n").exit_code == 0
    with engine.connect():
        assert CliRunner().invoke(app, ["db-reset", "--yes"]).exit_code == 1
    logger.complete()
    assert _dump(path) == before and not list(tmp_path.glob("*.bak"))


def _dump(path: Path) -> tuple[str, ...]:
    with closing(sqlite3.connect(path)) as connection:
        return tuple(connection.iterdump())


def test_schema_six_retains_the_released_model_fingerprint() -> None:
    from app.db.schema import CURRENT_SCHEMA_VERSION, SCHEMA_V6_FINGERPRINT, compute_schema_fingerprint

    assert CURRENT_SCHEMA_VERSION == 7
    assert SCHEMA_V6_FINGERPRINT == "6e4a6f1ccec875bba432b620f38d87444ee98d0d44d61a39cb113486def71525"
    assert compute_schema_fingerprint() == "3ecaae0c832c946486bcc3b0133021d5d1367ffcec49ef32ff29c36d1f3bf048"


@pytest.mark.parametrize(
    "version", ["0.1.20.0-alpha", "0.1.20.1-alpha", "0.1.20.2-alpha", "0.1.20.3-alpha", "9.0.0-alpha"]
)
def test_application_upgrade_opens_same_format_without_rewriting_data(
    temp_db: None, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    import app
    from app.core.config import settings
    from app.db import job_store
    from app.db.entities import AppSetting, LiveRoom
    from app.db.schema import SchemaMeta, _db_path, compute_schema_fingerprint
    from app.db.session import get_session, init_db
    from tests.integration.test_job_transactions import _job

    with get_session() as db:
        room = LiveRoom(room_id=991, input_url="https://live.bilibili.com/991", title="保留的房间")
        db.add(room)
        db.add(AppSetting(key="compatibility-fixture", value="保留的配置"))
        meta = db.get(SchemaMeta, 1)
        assert meta is not None
        created_by, fingerprint = meta.app_version, meta.schema_fingerprint
    job = job_store.register(_job())
    path = _db_path()
    before = _dump(path)
    url = settings.database_url

    monkeypatch.setattr(app, "__version__", version)
    init_db()
    init_db()

    assert settings.database_url == url and _db_path() == path
    assert _dump(path) == before
    assert job_store.get_job(job["id"]) == job
    assert compute_schema_fingerprint() == fingerprint
    with get_session() as db:
        meta = db.get(SchemaMeta, 1)
        assert meta is not None and meta.app_version == created_by
        assert db.get(LiveRoom, room.id).title == "保留的房间"


@pytest.mark.parametrize("damage", ["version", "fingerprint", "table", "column"])
def test_upgrade_rejects_incompatible_database_and_preserves_all_contents(
    database_log_sink: None, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    import app
    from app.db.schema import _db_path
    from app.db.session import engine, init_db

    with engine.begin() as connection:
        if damage == "version":
            connection.exec_driver_sql("UPDATE schema_meta SET schema_version=5")
        elif damage == "fingerprint":
            connection.exec_driver_sql("UPDATE schema_meta SET schema_fingerprint='incompatible'")
        elif damage == "table":
            connection.exec_driver_sql("CREATE TABLE retained_history (id INTEGER PRIMARY KEY)")
        else:
            connection.exec_driver_sql("ALTER TABLE live_rooms ADD COLUMN retained_field TEXT")
    path = _db_path()
    before = _dump(path)
    monkeypatch.setattr(app, "__version__", "0.1.20.0-alpha")

    with pytest.raises(RuntimeError, match="不会自动迁移、删除或覆盖"):
        init_db()
    logger.error("初始化失败后仍保留文件诊断")
    logger.complete()

    assert _db_path() == path and _dump(path) == before
    assert not list(path.parent.glob("*.bak"))
    assert list(path.parent.glob("*.db")) == [path]


def test_database_logs_resume_after_successful_revalidation(database_log_sink: None) -> None:
    from sqlmodel import select

    from app.db.entities import SystemLog
    from app.db.session import get_session, init_db

    init_db()
    logger.warning("校验成功后可以保存日志")
    logger.complete()
    with get_session() as db:
        rows = db.exec(select(SystemLog).where(SystemLog.message == "校验成功后可以保存日志")).all()
        assert len(rows) == 1


@pytest.mark.parametrize("replace_engine", [False, True])
def test_queued_database_log_cannot_cross_initialization_or_engine(
    database_log_sink: None, monkeypatch: pytest.MonkeyPatch, replace_engine: bool
) -> None:
    from sqlmodel import create_engine

    from app.db import session
    from app.db.schema import _db_path

    logger.complete()
    before = _dump(_db_path())
    replacement = create_engine(session.engine.url) if replace_engine else None
    try:
        with session._database_log_lock:
            logger.warning("旧数据库代次的排队日志")
            if replacement is not None:
                monkeypatch.setattr(session, "engine", replacement)
                assert session.database_log_generation() is None
            else:
                session.init_db()
        logger.complete()
        assert _dump(_db_path()) == before
    finally:
        if replacement is not None:
            replacement.dispose()
