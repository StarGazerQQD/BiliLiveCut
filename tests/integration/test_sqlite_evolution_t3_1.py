"""数据层与 SQLite 演进回归测试：状态表独立化、FTS5 触发器检索、增量迁移回滚与统一文件锁（T3.1）。"""

from __future__ import annotations

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from typing import TYPE_CHECKING

import pytest
from loguru import logger
from sqlmodel import select

from app.analysis.history_search import fts_search_documents
from app.analysis.interaction_evidence import Interaction
from app.analysis.interaction_graph import Edge
from app.analysis.interaction_index import (
    EDGE,
    EVENT,
    INDEX,
    MEMBERS,
    EventRecord,
    IndexState,
    edge_id,
)
from app.analysis.knowledge import Scope, Statement, create_entry, stable_id
from app.core.file_locks import acquire_file_lock, exclusive_file_lock
from app.db import job_store
from app.db.entities import (
    AppSetting,
    Danmaku,
    InteractionEdgeRow,
    InteractionEventRow,
    InteractionIndexStateRow,
    InteractionMemberRow,
    LiveRoom,
    RawSegment,
    RecordingSession,
    Transcript,
    TrendItem,
    WebJobRecord,
)
from app.db.schema import (
    CURRENT_SCHEMA_VERSION,
    FTS5_VIRTUAL_TABLE,
    SCHEMA_V6_FINGERPRINT,
    _can_incrementally_migrate_v6,
    _db_path,
    assure_schema,
    migrate_schema_incremental,
    validate_schema,
)
from app.db.session import get_session, init_db
from app.jobs.contracts import JobData
from app.trends.collector import TrendRecord
from app.trends.store import _hash, save_trends

if TYPE_CHECKING:
    from pytest import MonkeyPatch


def _sample_job(job_id: str) -> JobData:
    stamp = "2026-10-01T12:00:00+00:00"
    return JobData(
        version=1,
        id=job_id,
        type="candidate_render",
        owner="alice",
        label="渲染成片",
        dedup_key="render-1",
        cancellable_while_running=True,
        payload={"candidate_id": 1, "reviewed_by": "alice"},
        status="succeeded",
        progress=100,
        message="执行完成",
        result={"ok": True},
        error=None,
        attempt=1,
        created_at=stamp,
        updated_at=stamp,
        started_at=stamp,
        finished_at=stamp,
        recovered=False,
    )


def _downgrade_current_db_to_v6_fixture(db_path: Path) -> None:
    """将新建库退化为模拟真实用户的 Schema v6 历史库（含 app_settings 大 JSON 状态）。"""
    from app.db.session import engine

    engine.dispose()
    with closing(sqlite3.connect(db_path)) as conn, conn:
        for trig in (
            "trg_fts_interaction_events_ai",
            "trg_fts_interaction_events_au",
            "trg_fts_interaction_events_ad",
            "trg_fts_transcripts_ai",
            "trg_fts_transcripts_au",
            "trg_fts_transcripts_ad",
            "trg_fts_segments_ai",
            "trg_fts_segments_au",
            "trg_fts_segments_ad",
            "trg_fts_danmaku_ai",
            "trg_fts_danmaku_au",
            "trg_fts_danmaku_ad",
            "trg_fts_knowledge_ai",
            "trg_fts_knowledge_au",
            "trg_fts_knowledge_ad",
        ):
            conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
        conn.execute(f"DROP TABLE IF EXISTS {FTS5_VIRTUAL_TABLE}")
        conn.execute("DROP TABLE IF EXISTS fts_doc_rowid")
        for tbl in (
            "web_jobs",
            "interaction_index_states",
            "interaction_events",
            "interaction_members",
            "interaction_edges",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        conn.execute(
            "UPDATE schema_meta SET schema_version = 6, schema_fingerprint = ? WHERE id = 1",
            (SCHEMA_V6_FINGERPRINT,),
        )


@pytest.mark.parametrize(
    "damage",
    [
        "DROP TABLE threshold_feedback",
        "ALTER TABLE transcripts DROP COLUMN language",
        "DROP INDEX ix_transcripts_segment_id",
        "CREATE TABLE interaction_members (id INTEGER PRIMARY KEY)",
    ],
)
def test_damaged_v6_is_rejected_before_backup_or_ddl(temp_db: None, damage: str) -> None:
    path = _db_path()
    _downgrade_current_db_to_v6_fixture(path)
    assert _can_incrementally_migrate_v6(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(damage)
        before = list(conn.iterdump())
    assert not _can_incrementally_migrate_v6(path)
    with pytest.raises(RuntimeError, match="前置校验"):
        migrate_schema_incremental(path)
    with closing(sqlite3.connect(path)) as conn:
        assert list(conn.iterdump()) == before
    assert not list(path.parent.glob("*_migrate_v6_to_v7_*.bak"))


@pytest.mark.parametrize("damage", ["job", "array", "orphan", "digest"])
def test_v6_invalid_reference_preserves_original_records(temp_db: None, damage: str) -> None:
    path = _db_path()
    _downgrade_current_db_to_v6_fixture(path)
    job = json.dumps(_sample_job("primary"))
    event = EventRecord(
        event=Interaction(
            id=stable_id("example"), kind="sc", source="archive", text="样本", actor="样本", occurred=datetime.now(UTC)
        ),
        community="room",
    )
    bad = {
        "job": ("web_job:second", job),
        "array": (f"{MEMBERS}1", "[]"),
        "orphan": (f"{MEMBERS}1", json.dumps({event.event.id: stable_id("orphan")})),
        "digest": (f"{EVENT}1:{event.event.id}:{stable_id('other')}", event.model_dump_json()),
    }
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)",
            [("web_job:primary", job), bad[damage]],
        )
        before = tuple(conn.iterdump())
    with pytest.raises(RuntimeError, match="已原子回滚"):
        migrate_schema_incremental(path)
    with closing(sqlite3.connect(path)) as conn:
        assert tuple(conn.iterdump()) == before
        assert conn.execute("SELECT schema_version FROM schema_meta").fetchone() == (6,)


def test_incremental_migration_v6_to_v7_migrates_blobs_backfills_fts_and_preserves_settings(
    temp_db: None,
    monkeypatch: MonkeyPatch,
) -> None:
    now_dt = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    with get_session() as db:
        room = LiveRoom(id=1, room_id=1001, input_url="1001", title="测试直播间")
        session = RecordingSession(id=1, room_id=1, started_at=now_dt.replace(tzinfo=None))
        seg = RawSegment(id=1, session_id=1, seq=0, file_path="raw/1.ts")
        db.add_all([room, session, seg])
        db.flush()
        db.add(Transcript(segment_id=1, final_text="这一把超级高能五杀翻盘教学"))
        db.add(Danmaku(session_id=1, room_id=1001, user="热心水友", content="主播五杀太强了"))
        db.add(AppSetting(key="performance_profile", value="eco"))
        db.add(
            AppSetting(
                key="knowledge:v1:revision:entry1:0000000000000001",
                value=json.dumps(
                    {"title": "五杀战术词条", "summary": "团战拉扯细节", "body": "高地反打", "actor": "editor"}
                ),
            )
        )

    db_path = _db_path()
    _downgrade_current_db_to_v6_fixture(db_path)

    # 在 v6 库中写入历史 web_job:* 与 interaction:v1:* 键值
    ev1 = Interaction(
        id=stable_id("ev1"),
        kind="sc",
        source="archive",
        text="感谢主播的五杀复盘讲解",
        actor="舰长甲",
        occurred=now_dt,
    )
    ev2 = Interaction(
        id=stable_id("ev2"),
        kind="speech",
        source="transcript",
        text="谢谢舰长甲的支持我们继续复盘",
        actor="主播",
        occurred=now_dt,
        revision="rev-1",
    )
    rec1 = EventRecord(event=ev1, community="comm-1")
    rec2 = EventRecord(event=ev2, community="comm-1")
    raw1, raw2 = rec1.model_dump_json(), rec2.model_dump_json()
    dig1, dig2 = stable_id(raw1), stable_id(raw2)
    state = IndexState(
        origin="orig-1",
        community="comm-1",
        indexed_at=now_dt,
        archive="available",
        covered=1,
        total_segments=1,
        missing_sequences=[],
        observations=1,
        events=2,
    )
    eid = edge_id("thanks", ev1.id, ev2.id)
    edge_v1 = Edge(
        id=eid,
        source=ev1.id,
        target=ev2.id,
        relation="thanks",
        strength="explicit",
        reason="明确致谢",
        state="pending",
        version=1,
        at=now_dt,
    )
    edge_v2 = edge_v1.model_copy(update={"version": 2, "state": "confirmed", "actor": "admin"})
    legacy_job = _sample_job("legacy-job-001")

    with closing(sqlite3.connect(db_path)) as conn, conn:
        for k, v in (
            (f"web_job:{legacy_job['id']}", json.dumps(legacy_job, ensure_ascii=False)),
            (f"{INDEX}1", state.model_dump_json()),
            (f"{EVENT}1:{ev1.id}:{dig1}", raw1),
            (f"{EVENT}1:{ev2.id}:{dig2}", raw2),
            (f"{MEMBERS}1", json.dumps({ev1.id: dig1, ev2.id: f"~{dig2}"})),
            (f"{EDGE}{eid}:0000000000000001", edge_v1.model_dump_json()),
            (f"{EDGE}{eid}:0000000000000002", edge_v2.model_dump_json()),
        ):
            conn.execute("INSERT INTO app_settings(key, value, updated_at) VALUES(?, ?, CURRENT_TIMESTAMP)", (k, v))

    # 执行启动自动增量升级 v6 -> v7
    from config.service_restart import STARTUP_PROGRESS_ENV, startup_marker

    with startup_marker() as marker:
        monkeypatch.setenv(STARTUP_PROGRESS_ENV, str(marker))
        os.utime(marker, (1, 1))
        init_db()
        assert marker.stat().st_mtime > 1
    assert validate_schema() is True
    backups = list(db_path.parent.glob("*_migrate_v6_to_v7_*.bak"))
    assert len(backups) == 1

    assert job_store.get_job("legacy-job-001") == legacy_job
    with get_session() as db:
        # 确认大 JSON 键值已从 app_settings 彻底迁出，而 performance_profile 配置完好保留
        remaining_keys = set(db.exec(select(AppSetting.key)).all())
        assert "performance_profile" in remaining_keys
        assert not any(k.startswith("web_job:") or k.startswith("interaction:v1:") for k in remaining_keys)

        assert db.get(WebJobRecord, "legacy-job-001") is not None
        assert db.get(InteractionIndexStateRow, 1) is not None
        assert len(db.exec(select(InteractionEventRow)).all()) == 2
        members = {m.event_id: m.active for m in db.exec(select(InteractionMemberRow)).all()}
        assert members == {ev1.id: True, ev2.id: False}
        edges = db.exec(select(InteractionEdgeRow).order_by(InteractionEdgeRow.version)).all()
        assert [(e.version, e.state, e.is_latest) for e in edges] == [
            (1, "pending", False),
            (2, "confirmed", True),
        ]

        # 验证 FTS5 对既有转写、弹幕、互动事件与知识库的全文检索回填
        hits = fts_search_documents(db, "五杀")
        assert {h.doc_type for h in hits} >= {"transcript", "danmaku", "interaction_event", "knowledge"}
    with closing(sqlite3.connect(db_path)) as conn:
        _assert_fts_mapping(conn)


@pytest.mark.parametrize("fail_validation", [False, True])
def test_incremental_migration_fault_atomically_rolls_back_to_v6_snapshot(
    database_log_sink: None, fail_validation: bool
) -> None:
    with get_session() as db:
        db.add(AppSetting(key="performance_profile", value="turbo"))

    db_path = _db_path()
    _downgrade_current_db_to_v6_fixture(db_path)

    with closing(sqlite3.connect(db_path)) as conn:
        before_dump = tuple(conn.iterdump())

    def boom(conn: sqlite3.Connection) -> None:
        assert conn.in_transaction
        if fail_validation:
            conn.execute("CREATE TABLE unexpected_after_migration(id INTEGER PRIMARY KEY)")
            assert conn.in_transaction
            return
        raise RuntimeError("simulated disk full mid-migration")

    with closing(sqlite3.connect(db_path)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT schema_version FROM schema_meta").fetchone() == (6,)
        with pytest.raises(RuntimeError, match="已原子回滚") as error:
            migrate_schema_incremental(db_path, inject_fault=boom)
        expected = "完整性或指纹校验未通过" if fail_validation else "simulated disk full"
        assert expected in str(error.value.__cause__)
        assert tuple(reader.iterdump()) == before_dump

    logger.complete()
    snapshots = list(db_path.parent.glob(f"{db_path.stem}_migrate_v6_to_v7_*.bak"))
    assert len(snapshots) == 1
    with closing(sqlite3.connect(snapshots[0])) as backup:
        assert tuple(backup.iterdump()) == before_dump
    with closing(sqlite3.connect(db_path)) as conn:
        after_dump = tuple(conn.iterdump())
        ver_row = conn.execute("SELECT schema_version, schema_fingerprint FROM schema_meta WHERE id=1").fetchone()
    assert ver_row == (6, SCHEMA_V6_FINGERPRINT)
    assert after_dump == before_dump


def _legacy_trend_index(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP INDEX ix_trend_items_content_hash")
        conn.execute("CREATE INDEX ix_trend_items_content_hash ON trend_items(content_hash)")


@pytest.mark.parametrize("definition", ["(title)", "(content_hash DESC)", "(content_hash) WHERE id>0"])
def test_trend_index_upgrade_preserves_unrecognized_index(temp_db: None, definition: str) -> None:
    path = _db_path()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP INDEX ix_trend_items_content_hash")
        conn.execute(f"CREATE INDEX ix_trend_items_content_hash ON trend_items{definition}")
        original = tuple(conn.iterdump())
    with pytest.raises(RuntimeError, match="同名索引定义不符"):
        init_db()
    with closing(sqlite3.connect(path)) as conn:
        assert tuple(conn.iterdump()) == original


def _duplicate_trends(version: int) -> Path:
    path = _db_path()
    _legacy_trend_index(path)
    early = datetime(2026, 1, 1, tzinfo=UTC)
    late = datetime(2026, 1, 2, tzinfo=UTC)
    key = _hash("web", "同题")
    with get_session() as db:
        db.add_all(
            [
                TrendItem(
                    id=2,
                    title="同题",
                    content_hash=key,
                    summary="旧",
                    heat=30,
                    heat_peak=91,
                    first_seen_at=late,
                    collected_at=late,
                    seen_count=4,
                    tags_json='["共用","乙"]',
                ),
                TrendItem(
                    id=5,
                    title="同题",
                    content_hash=key,
                    summary="最早",
                    heat=15,
                    first_seen_at=early,
                    collected_at=early,
                    tags_json='["甲","共用"]',
                    keywords_json='["词一"]',
                ),
                TrendItem(
                    id=9,
                    title="同题",
                    content_hash=key,
                    summary="最新",
                    heat=17,
                    heat_peak=50,
                    first_seen_at=late,
                    collected_at=late,
                    seen_count=7,
                    tags_json='["丙","甲"]',
                    keywords_json='["词二","词一"]',
                    raw_json='{"version":3}',
                    url="https://example.org/story",
                ),
                TrendItem(id=11, title="其他", content_hash="single", seen_count=5),
            ]
        )
    if version == 6:
        _downgrade_current_db_to_v6_fixture(path)
    return path


@pytest.mark.parametrize("version", [6, 7])
def test_duplicate_trends_preserve_original_snapshot_and_merge_once(temp_db: None, version: int) -> None:
    path = _duplicate_trends(version)
    with closing(sqlite3.connect(path)) as conn:
        original = tuple(conn.iterdump())
        singleton = conn.execute("SELECT * FROM trend_items WHERE id=11").fetchone()
        init_db()
        init_db()
        assert validate_schema()
        assert conn.execute("SELECT * FROM trend_items WHERE id=11").fetchone() == singleton
        assert conn.execute("SELECT id FROM trend_items ORDER BY id").fetchall() == [(2,), (11,)]
    (backup,) = path.parent.glob("*.bak")
    assert ("_migrate_v6_to_v7_" if version == 6 else "_before_trend_merge_") in backup.name
    with closing(sqlite3.connect(backup)) as archived:
        assert archived.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert tuple(archived.iterdump()) == original
    with get_session() as db:
        item = db.get(TrendItem, 2)
        assert item and (item.summary, item.seen_count, item.heat, item.heat_peak) == ("最新", 12, 17, 91)
        assert (item.raw_json, item.url) == ('{"version":3}', "https://example.org/story")
        assert (item.first_seen_at.date().isoformat(), item.collected_at.date().isoformat()) == (
            "2026-01-01",
            "2026-01-02",
        )
        assert json.loads(item.tags_json) == ["甲", "共用", "乙", "丙"]
        assert json.loads(item.keywords_json) == ["词一", "词二"]
    assert save_trends([TrendRecord(source="web", title="同题", heat=20)]) == 1
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT id, seen_count FROM trend_items ORDER BY id").fetchall() == [(2, 13), (11, 5)]


def test_trend_merge_keeps_last_nonempty_text_and_highest_observed_heat(temp_db: None) -> None:
    path = _duplicate_trends(7)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE trend_items SET summary=' ', category=NULL, url='invalid' WHERE id=9")
        conn.execute("UPDATE trend_items SET category='游戏', heat=99, url='https://example.org/old' WHERE id=5")
        conn.execute("DROP INDEX ix_trend_items_content_hash")
    init_db()
    with get_session() as db:
        item = db.get(TrendItem, 2)
        assert item and (item.summary, item.category, item.heat, item.heat_peak) == ("旧", "游戏", 17, 99)
        assert item.url == "https://example.org/old"
    assert validate_schema()


@pytest.mark.parametrize("version", [6, 7])
def test_overflowing_trend_counts_preserve_original_and_snapshot(temp_db: None, version: int) -> None:
    path = _duplicate_trends(version)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE trend_items SET seen_count=? WHERE id=5", (2**63 - 1,))
        original = tuple(conn.iterdump())
    with pytest.raises(RuntimeError, match="累计次数超出范围"):
        init_db()
    (snapshot,) = path.parent.glob("*.bak")
    for source in (path, snapshot):
        with closing(sqlite3.connect(source)) as conn:
            assert tuple(conn.iterdump()) == original


@pytest.mark.parametrize("version", [6, 7])
def test_failed_trend_snapshot_prevents_changes(temp_db: None, version: int, monkeypatch: MonkeyPatch) -> None:
    path = _duplicate_trends(version)
    with closing(sqlite3.connect(path)) as conn:
        original = tuple(conn.iterdump())

    def denied(source: Path, destination: Path) -> Path:
        assert source.parent.parent == path.parent and destination.suffix == ".bak"
        raise PermissionError("snapshot write denied")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", denied)
        with pytest.raises(RuntimeError, match="数据库备份失败"):
            init_db()
    assert not list(path.parent.glob("*.bak"))
    with closing(sqlite3.connect(path)) as conn:
        assert tuple(conn.iterdump()) == original


@pytest.mark.parametrize("version", [6, 7])
@pytest.mark.parametrize(("field", "value"), [("tags_json", "{"), ("keywords_json", "[1]")])
def test_bad_trend_terms_roll_back_all_groups(temp_db: None, version: int, field: str, value: str) -> None:
    path = _duplicate_trends(version)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE trend_items SET content_hash='zzz' WHERE id IN (5,11)")
        conn.execute(f"UPDATE trend_items SET {field}=? WHERE id=11", (value,))
        original = tuple(conn.iterdump())
    with pytest.raises(RuntimeError, match=f"11 的 {field}"):
        init_db()
    (snapshot,) = path.parent.glob("*.bak")
    for source in (path, snapshot):
        with closing(sqlite3.connect(source)) as conn:
            assert tuple(conn.iterdump()) == original


def test_in_place_migration_preserves_ownership_of_borrowed_connection(temp_db: None) -> None:
    from app.db.session import engine

    path = _duplicate_trends(6)
    with engine.connect() as reader:
        raw = reader.connection.driver_connection
        assert reader.exec_driver_sql("SELECT schema_version FROM schema_meta").scalar_one() == 6
        migrate_schema_incremental(path)
        assert reader.exec_driver_sql("SELECT schema_version FROM schema_meta").scalar_one() == CURRENT_SCHEMA_VERSION
    # 归还的连接应仍由当前池管理，关闭池后不应再能访问数据库。
    engine.dispose()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        raw.execute("SELECT 1")


@pytest.mark.parametrize("version", [6, 7])
def test_concurrent_trend_upgrade_merges_once(temp_db: None, version: int) -> None:
    path = _duplicate_trends(version)
    ready = Barrier(2, timeout=15)

    def upgrade() -> None:
        ready.wait()
        assure_schema()

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(upgrade) for _ in range(2)]
        for attempt in attempts:
            attempt.result(timeout=30)
    assert len(list(path.parent.glob("*.bak"))) == 1
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT id, seen_count FROM trend_items ORDER BY id").fetchall() == [(2, 12), (11, 5)]
    assert validate_schema()


@pytest.mark.parametrize("version", [6, 7])
def test_legacy_trend_index_upgrades_once_without_changing_singletons(temp_db: None, version: int) -> None:
    path = _db_path()
    _legacy_trend_index(path)
    with get_session() as db:
        db.add(TrendItem(id=31, title="保留原条目", content_hash="first", seen_count=9))
    if version == 6:
        _downgrade_current_db_to_v6_fixture(path)
    assert not validate_schema()
    init_db()
    init_db()
    assert validate_schema()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT id, seen_count FROM trend_items").fetchall() == [(31, 9)]
        assert conn.execute(
            """SELECT "unique", partial FROM pragma_index_list('trend_items') WHERE name='ix_trend_items_content_hash'"""
        ).fetchall() == [(1, 0)]


@pytest.mark.parametrize("version", [6, 7])
def test_transcript_index_uses_real_session_after_upgrade_and_reassignment(temp_db: None, version: int) -> None:
    with get_session() as db:
        db.add(LiveRoom(id=2, room_id=2002, input_url="2002"))
        db.add_all([RecordingSession(id=i, room_id=2) for i in (2, 3)])
        db.add(RawSegment(id=19, session_id=2, seq=0, file_path="raw/2.ts"))
        db.add(RawSegment(id=20, session_id=3, seq=1, file_path="raw/3.ts"))
        db.flush()
        db.add(Transcript(id=5, segment_id=19, final_text="synthetictranscript"))
        db.flush()
        assert len(fts_search_documents(db, "synthetictranscript", session_id=2)) == 1
    if version == 6:
        _downgrade_current_db_to_v6_fixture(_db_path())
    else:
        with closing(sqlite3.connect(_db_path())) as conn, conn:
            conn.execute("DROP TRIGGER trg_fts_segments_au")
            conn.execute(f"UPDATE {FTS5_VIRTUAL_TABLE} SET session_id='19' WHERE doc_type='transcript'")
    init_db()
    init_db()
    with get_session() as db:
        assert [h.session_id for h in fts_search_documents(db, "synthetictranscript")] == ["2"]
        tr = db.get(Transcript, 5)
        assert tr is not None
        tr.segment_id = 20
        db.flush()
        assert [h.session_id for h in fts_search_documents(db, "synthetictranscript")] == ["3"]
        segment = db.get(RawSegment, 20)
        assert segment is not None
        segment.session_id = 2
        db.flush()
        assert [h.session_id for h in fts_search_documents(db, "synthetictranscript")] == ["2"]


def test_fts_repairs_missing_interaction_trigger_and_reindexes_chat_changes(temp_db: None) -> None:
    with closing(sqlite3.connect(_db_path())) as conn, conn:
        conn.execute("DROP TRIGGER trg_fts_interaction_events_ai")
        conn.execute("DROP TRIGGER IF EXISTS trg_fts_danmaku_au")
    with get_session() as db:
        db.add(
            InteractionEventRow(
                session_id=2,
                event_id="evt",
                digest="dig",
                kind="chat",
                source="archive",
                body_text="互动资料",
                record_json="{}",
            )
        )
        db.add(Danmaku(id=8, session_id=2, room_id=2002, user="观众", content="原始弹幕"))
        db.flush()
        db.get_one(Danmaku, 8).content = "首次更新"
    init_db()
    init_db()
    with get_session() as db:
        assert len(fts_search_documents(db, "互动资料", doc_type="interaction_event")) == 1
        assert not fts_search_documents(db, "原始弹幕")
        assert len(fts_search_documents(db, "首次更新", doc_type="danmaku")) == 1
        message = db.get_one(Danmaku, 8)
        message.content = "再次更新"
        db.flush()
        assert not fts_search_documents(db, "首次更新")
        assert len(fts_search_documents(db, "再次更新", doc_type="danmaku")) == 1
        message.content = ""
        db.flush()
        assert not fts_search_documents(db, "再次更新")


def _assert_fts_mapping(conn: sqlite3.Connection) -> None:
    documents = conn.execute("SELECT doc_type,source_key,rowid FROM fts_search_index ORDER BY 1,2").fetchall()
    assert conn.execute("SELECT doc_type,source_key,fts_rowid FROM fts_doc_rowid ORDER BY 1,2").fetchall() == documents


@pytest.mark.parametrize("has_mapping", [False, True])
def test_v7_repairs_missing_fts_triggers_and_snapshots_only_before_new_table(temp_db: None, has_mapping: bool) -> None:
    path = _db_path()
    with get_session() as db:
        db.add(Danmaku(id=4, session_id=1, room_id=1, content="历史弹幕"))
    with closing(sqlite3.connect(path)) as conn, conn:
        names = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name GLOB 'trg_fts_*'").fetchall()
        for (name,) in names:
            conn.execute(f'DROP TRIGGER "{name}"')
        if not has_mapping:
            conn.execute("DROP TABLE fts_doc_rowid")
        conn.execute("UPDATE danmaku SET content='更新弹幕' WHERE id=4")
    assert not validate_schema()
    init_db()
    assert validate_schema()
    init_db()
    snapshots = list(path.parent.glob("*_before_fts_map_*.bak"))
    assert len(snapshots) == int(not has_mapping)
    if snapshots:
        with closing(sqlite3.connect(snapshots[0])) as backup:
            assert not backup.execute("SELECT 1 FROM sqlite_master WHERE name='fts_doc_rowid'").fetchone()
            assert backup.execute("SELECT content FROM danmaku").fetchone() == ("更新弹幕",)
            assert backup.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT body FROM fts_search_index WHERE doc_type='danmaku'").fetchall() == [("更新弹幕",)]
        _assert_fts_mapping(conn)
        conn.execute("DELETE FROM danmaku")
        assert not conn.execute("SELECT 1 FROM fts_search_index WHERE doc_type='danmaku'").fetchone()
        _assert_fts_mapping(conn)


@pytest.mark.parametrize("damage", ["map", "body"])
def test_strict_fts_check_and_replace_cleanup(temp_db: None, damage: str) -> None:
    from app.db.session import engine

    with engine.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA recursive_triggers").scalar_one() == 1
        if damage == "map":
            conn.exec_driver_sql("DROP TABLE fts_doc_rowid")
        else:
            conn.exec_driver_sql("DROP TRIGGER trg_fts_danmaku_ad")
            conn.exec_driver_sql(
                "CREATE TRIGGER trg_fts_danmaku_ad AFTER DELETE ON danmaku BEGIN SELECT 1 FROM fts_doc_rowid; END"
            )
    assert not validate_schema()
    init_db()
    assert validate_schema()
    with get_session() as db:
        db.add(Danmaku(id=7, session_id=1, room_id=1, content="旧内容"))
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT OR REPLACE INTO danmaku (id, session_id, room_id, ts, msg_type, content, value) "
            "SELECT id, session_id, room_id, ts, msg_type, '新内容', value FROM danmaku WHERE id=7"
        )
        assert conn.exec_driver_sql("SELECT body FROM fts_search_index WHERE doc_type='danmaku'").scalars().all() == [
            "新内容"
        ]
        _assert_fts_mapping(conn.connection.driver_connection)


def test_failed_mapping_backfill_rolls_back_ddl_and_preserves_snapshot(temp_db: None) -> None:
    path = _duplicate_trends(7)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TRIGGER trg_fts_knowledge_ai")
        conn.execute("DROP TABLE fts_doc_rowid")
        conn.execute(
            "INSERT INTO app_settings(key,value,updated_at) VALUES ('knowledge:v1:revision:bad','{',CURRENT_TIMESTAMP)"
        )
        before = list(conn.iterdump())
    from sqlalchemy.exc import OperationalError

    with pytest.raises(OperationalError, match="malformed JSON"):
        init_db()
    (snapshot,) = path.parent.glob("*_before_fts_map_*.bak")
    assert list(path.parent.glob("*.bak")) == [snapshot]
    for source in (path, snapshot):
        with closing(sqlite3.connect(source)) as conn:
            assert list(conn.iterdump()) == before


@pytest.mark.parametrize("foreign", ["TABLE", "VIEW"])
def test_v7_rejects_foreign_fts_mapping_without_rewriting_it(temp_db: None, foreign: str) -> None:
    with closing(sqlite3.connect(_db_path())) as conn, conn:
        conn.execute("DROP TABLE fts_doc_rowid")
        if foreign == "TABLE":
            conn.execute("CREATE TABLE fts_doc_rowid(personal_data TEXT)")
            conn.execute("INSERT INTO fts_doc_rowid VALUES ('保留')")
        else:
            conn.execute("CREATE VIEW fts_doc_rowid AS SELECT '保留'")
    with pytest.raises(RuntimeError):
        init_db()
    assert not list(_db_path().parent.glob("*_before_fts_map_*.bak"))
    with closing(sqlite3.connect(_db_path())) as conn:
        assert conn.execute("SELECT * FROM fts_doc_rowid").fetchall() == [("保留",)]


def test_fts_updates_and_deletes_isolate_equal_source_ids_after_vacuum(temp_db: None) -> None:
    with get_session() as db:
        db.add(Danmaku(id=6, session_id=1, room_id=1, content="同步弹幕"))
        db.add(
            InteractionEventRow(
                id=6,
                session_id=1,
                event_id="evt",
                digest="dig",
                kind="chat",
                source="archive",
                body_text="同步互动",
                record_json="{}",
            )
        )
        db.add(RawSegment(id=7, session_id=1, seq=0, file_path="raw/1.ts"))
        db.flush()
        db.add(Transcript(id=6, segment_id=7, final_text="同步转写"))
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.execute("VACUUM")
    with get_session() as db:
        assert {hit.doc_type for hit in fts_search_documents(db, "同步")} == {
            "danmaku",
            "interaction_event",
            "transcript",
        }
        interaction = db.get_one(InteractionEventRow, 6)
        interaction.id = 9
        interaction.body_text = "更正互动"
        db.delete(db.get_one(RawSegment, 7))
        db.flush()
        assert [hit.doc_type for hit in fts_search_documents(db, "同步")] == ["danmaku"]
        assert [hit.source_key for hit in fts_search_documents(db, "更正互动")] == ["9"]
        db.delete(interaction)
        db.add(RawSegment(id=7, session_id=2, seq=0, file_path="raw/2.ts"))
        db.flush()
        assert not fts_search_documents(db, "更正互动")
        assert [hit.session_id for hit in fts_search_documents(db, "同步转写")] == ["2"]
    with closing(sqlite3.connect(_db_path())) as conn:
        _assert_fts_mapping(conn)


def test_chat_deletion_work_does_not_scale_with_unrelated_fts_rows(temp_db: None) -> None:
    def delete_cost(conn: sqlite3.Connection) -> int:
        steps = 0

        def count_steps() -> int:
            nonlocal steps
            steps += 1
            return 0

        conn.execute("BEGIN IMMEDIATE")
        conn.set_progress_handler(count_steps, 100)
        try:
            conn.execute("DELETE FROM danmaku WHERE session_id=1")
        finally:
            conn.set_progress_handler(None, 0)
        assert conn.execute("SELECT count(*) FROM fts_search_index WHERE session_id='1'").fetchone() == (0,)
        conn.rollback()
        return steps

    with get_session() as db:
        db.add_all(Danmaku(session_id=1, room_id=1, content="目标弹幕") for _ in range(32))
    with closing(sqlite3.connect(_db_path())) as conn:
        small = delete_cost(conn)
        conn.executemany(
            "INSERT INTO danmaku(session_id,room_id,ts,msg_type,content,value) "
            "VALUES (2,2,CURRENT_TIMESTAMP,'danmaku',?,1)",
            [("其他弹幕",)] * 2048,
        )
        conn.commit()
        large = delete_cost(conn)
        assert conn.execute("SELECT count(*) FROM fts_search_index WHERE session_id='2'").fetchone() == (2048,)
        assert conn.execute("SELECT count(*) FROM fts_search_index WHERE session_id='1'").fetchone() == (32,)
        _assert_fts_mapping(conn)
        assert 0 < large < small * 4


def test_fts5_triggers_keep_realtime_writes_and_deletes_synchronized(temp_db: None) -> None:
    with get_session() as db:
        room = LiveRoom(id=2, room_id=2002, input_url="2002")
        sess = RecordingSession(id=2, room_id=2)
        seg = RawSegment(id=2, session_id=2, seq=0, file_path="raw/2.ts")
        db.add_all([room, sess, seg])
        db.flush()
        tr = Transcript(segment_id=2, final_text="初回限定特典开箱直播")
        dm = Danmaku(session_id=2, room_id=2002, user="欧皇观众", content="恭喜抽到隐藏款特典")
        db.add_all([tr, dm])
        db.flush()
        tr_id = tr.id

        assert len(fts_search_documents(db, "限定特典", doc_type="transcript")) == 1
        assert len(fts_search_documents(db, "隐藏款特典", doc_type="danmaku")) == 1

        # 更新转写正文后旧词消失、新词立即可检
        tr.final_text = "最终决战无伤通关实录"
        db.add(tr)
        db.flush()
        assert fts_search_documents(db, "限定特典", doc_type="transcript") == []
        assert len(fts_search_documents(db, "无伤通关", doc_type="transcript")) == 1

        # 删除后索引同步移除
        assert tr_id is not None
        db.delete(tr)
        db.flush()
        assert fts_search_documents(db, "无伤通关", doc_type="transcript") == []


@pytest.mark.parametrize("version", [6, 7])
def test_knowledge_revision_fts_round_trip(temp_db: None, version: int) -> None:
    with get_session() as db:
        create_entry(
            db,
            Scope(kind="global", key="global"),
            Statement(topic="exampletopic", body="examplebody"),
            [],
            actor="test",
        )
        hits = fts_search_documents(db, "examplebody", doc_type="knowledge")
        assert len(hits) == 1 and "exampletopic" in hits[0].body
        key = hits[0].source_key
    if version == 6:
        _downgrade_current_db_to_v6_fixture(_db_path())
    else:
        with closing(sqlite3.connect(_db_path())) as conn, conn:
            conn.execute("DROP TRIGGER trg_fts_knowledge_ad")
            conn.execute(f"UPDATE {FTS5_VIRTUAL_TABLE} SET body='' WHERE doc_type='knowledge'")
    init_db()
    init_db()
    with get_session() as db:
        assert len(fts_search_documents(db, "exampletopic")) == 1
        row = db.exec(select(AppSetting).where(AppSetting.key == key)).one()
        row.value = json.dumps({"body": "legacybody"})
        db.flush()
        assert not fts_search_documents(db, "examplebody")
        assert len(fts_search_documents(db, "legacybody")) == 1
        db.delete(row)
        db.flush()
        assert not fts_search_documents(db, "legacybody")


def test_unified_file_locks_reject_concurrent_handle_contention(tmp_path: Path) -> None:
    lock_file = tmp_path / "shared.lock"
    release = acquire_file_lock(lock_file, timeout=0.0)
    try:
        with pytest.raises(TimeoutError):
            with exclusive_file_lock(lock_file, timeout=0.02):
                pass
    finally:
        release()
        release()  # 幂等释放

    with exclusive_file_lock(lock_file, timeout=0.1):
        assert lock_file.is_file()
    assert CURRENT_SCHEMA_VERSION == 7
