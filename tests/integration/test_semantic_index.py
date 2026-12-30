# ruff: noqa: D100
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.analysis.hybrid import SearchUnavailable
from app.analysis.knowledge import Scope, Statement, create_entry, decide
from app.analysis.semantic_index import _parts
from app.analysis.vector_search import verify
from app.db.search_epochs import ensure_epoch, epoch
from app.db.session import get_session, init_db

if TYPE_CHECKING:
    from pathlib import Path


def test_committed_revision_changes_epoch_rollback_does_not(temp_db: None) -> None:
    initial = ensure_epoch()
    init_db()
    assert ensure_epoch() == initial
    with get_session() as db:
        entry = create_entry(
            db, Scope(kind="global", key="global"), Statement(topic="星河", body="文" * 900), [], actor="local-admin"
        )
    changed = ensure_epoch()
    assert changed.library == initial.library and changed.revision != initial.revision
    assert [p.ordinal for p in _parts()] == [0, 1, 2]
    with pytest.raises(SearchUnavailable):
        verify(initial)
    with get_session() as db:
        decide(db, entry.entry, 1, "withdraw", "local-admin")
        assert epoch(db) != changed
        db.rollback()
    verify(changed)
    with get_session() as db:
        decide(db, entry.entry, 1, "withdraw", "local-admin")
    assert not list(_parts())
    with pytest.raises(SearchUnavailable):
        verify(changed)


def test_unrelated_comment_only_invalidates_shared_fts_rank(temp_db: None) -> None:
    from app.db.entities import Danmaku
    from app.db.search_epochs import lexical_revision

    token = ensure_epoch()
    with get_session() as db:
        before = lexical_revision(db)
        db.add(Danmaku(session_id=1, room_id=1, content="共享排名统计"))
    with get_session() as db:
        assert lexical_revision(db) != before
        assert epoch(db) == token


def test_epoch_retires_only_owned_triggers_and_quotes_names(temp_db: None) -> None:
    initial = ensure_epoch()
    with get_session() as db:
        db.connection().exec_driver_sql(
            'CREATE TRIGGER "blc_search_v1_old""name" AFTER INSERT ON app_settings BEGIN SELECT 1; END'
        )
        db.connection().exec_driver_sql("CREATE TRIGGER other_search AFTER INSERT ON app_settings BEGIN SELECT 1; END")
        assert epoch(db) is None
    current = ensure_epoch()
    assert current != initial and ensure_epoch() == current
    with get_session() as db:
        assert (
            db.connection()
            .exec_driver_sql("SELECT name FROM sqlite_master WHERE type='trigger' AND name='other_search'")
            .scalar_one()
            == "other_search"
        )


def test_trigger_loss_requires_fresh_epoch(temp_db: None) -> None:
    initial = ensure_epoch()
    with get_session() as db:
        db.connection().exec_driver_sql("DROP TRIGGER blc_search_v1_app_settings_update")
        assert epoch(db) is None
    assert ensure_epoch() != initial


def test_changed_tracking_definition_rebuilds_and_rotates_both_epochs(temp_db: None) -> None:
    from app.db.search_epochs import lexical_revision

    initial = ensure_epoch()
    with get_session() as db:
        before = lexical_revision(db)
        conn = db.connection()
        conn.exec_driver_sql("DROP TRIGGER blc_search_v1_app_settings_insert")
        conn.exec_driver_sql(
            "CREATE TRIGGER blc_search_v1_app_settings_insert AFTER INSERT ON app_settings BEGIN SELECT 1; END"
        )
        assert epoch(db) is None
    fixed = ensure_epoch()
    assert initial.library == fixed.library and initial.revision != fixed.revision
    assert ensure_epoch() == fixed
    with get_session() as db:
        assert lexical_revision(db) != before
        create_entry(
            db, Scope(kind="global", key="global"), Statement(topic="星空", body="月亮"), [], actor="local-admin"
        )
    assert ensure_epoch() != fixed


def test_cancel_tracking_install_rolls_back_and_restores_timeout(temp_db: None) -> None:
    from app.core.cancellation import OperationCancelledError, cancellation_scope

    calls = 0

    def cancel_after_lock() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 3

    with cancellation_scope(cancel_after_lock), pytest.raises(OperationCancelledError):
        ensure_epoch()
    with get_session() as db:
        conn = db.connection()
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 30000
        assert not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name GLOB 'blc_search_v1_*'").first()
        assert epoch(db) is None
    assert ensure_epoch().revision


def test_corrupt_and_hardlinked_files_cannot_supply_cached_rows(temp_db: None, tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    from app.analysis.index_maintenance import reusable
    from app.analysis.vector_store import DamagedIndex, Writer, checked, current, directory, opened

    token = ensure_epoch()
    root = directory(token.library)
    root.mkdir(parents=True)
    writer = Writer(root, token, None)
    with closing(sqlite3.connect(writer.mapping)) as db:
        db.execute("CREATE TABLE parts(slot INTEGER)")
    writer.data.touch()
    item = writer.publish()
    with opened(root, item) as reader:
        assert reader.db.execute("SELECT count(*) FROM parts").fetchone() == (0,)
    link = tmp_path / "second-link"
    link.hardlink_to(writer.data)
    with pytest.raises(ValueError):
        checked(root, writer.data.name)
    link.unlink()
    with writer.mapping.open("r+b") as stream:
        stream.truncate(12)
    with pytest.raises(DamagedIndex):
        current(root, token.library)
    assert reusable(root, token.library) is None
    with (root / "current.json").open("r+b") as stream:
        stream.truncate(1)
    assert reusable(root, token.library) is None


def test_retired_generation_remains_readable_and_stale_query_reports_new_source(temp_db: None) -> None:
    import sqlite3
    from contextlib import closing

    from app.analysis.index_maintenance import collect, mark
    from app.analysis.vector_search import _semantic
    from app.analysis.vector_store import WIDTH, Writer, directory, opened

    token = ensure_epoch()
    root = directory(token.library)
    root.mkdir(parents=True)
    writer = Writer(root, token, None)
    mark(root, writer.generation, token.library)
    with closing(sqlite3.connect(writer.mapping)) as db:
        db.execute("CREATE TABLE parts(slot INTEGER)")
    writer.data.write_bytes(bytes(WIDTH))
    writer.count = 1
    item = writer.publish()
    with opened(root, item) as reader:
        collect(root, token.library, set())
        assert reader.row(0) == bytes(WIDTH)
        assert reader.db.execute("SELECT count(*) FROM parts").fetchone() == (0,)
    collect(root, token.library, set())
    assert not writer.mapping.exists() and not writer.data.exists()
    with pytest.raises(FileNotFoundError):
        _semantic(token, item, "星星", list, False)
    with get_session() as db:
        create_entry(
            db, Scope(kind="global", key="global"), Statement(topic="星星", body="新文"), [], actor="local-admin"
        )
    with pytest.raises(SearchUnavailable, match="来源已更新"):
        _semantic(token, item, "星星", list, False)


@pytest.mark.parametrize("busy", [1, 5])
def test_busy_manifest_preserves_reusable_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, busy: int
) -> None:
    import os

    from app.analysis.vector_store import Writer, current
    from app.db.search_epochs import Epoch

    token = Epoch("a" * 32, "b" * 32)
    original = Writer(tmp_path, token, None)
    original.mapping.touch()
    original.data.touch()
    last = original.publish()
    writer = Writer(tmp_path, token, None)
    writer.mapping.touch()
    writer.data.touch()
    replace = os.replace
    attempts = 0

    def replace_busy(src: Path, dst: Path) -> None:
        nonlocal attempts
        if dst.name == "current.json":
            attempts += 1
            if attempts <= busy:
                error = PermissionError("sharing violation")
                error.winerror = 32
                raise error
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", replace_busy)
        if busy == 1:
            item = writer.publish()
            assert attempts == 2 and current(tmp_path, token.library) == item
            assert current(tmp_path, token.library, pending=True) is None
        else:
            with pytest.raises(PermissionError):
                writer.publish()
            assert attempts == 5 and current(tmp_path, token.library) == last
            staged = current(tmp_path, token.library, pending=True)
            assert staged and staged.generation == writer.generation


def test_manual_fts_repair_invalidates_rank_but_reuses_vectors(temp_db: None) -> None:
    from app.analysis.knowledge_search import rebuild_index, search
    from app.db.search_epochs import lexical_revision

    with get_session() as db:
        create_entry(
            db, Scope(kind="global", key="global"), Statement(topic="潮汐", body="潮水观测"), [], actor="local-admin"
        )
    token = ensure_epoch()
    with get_session() as db:
        db.connection().exec_driver_sql("DELETE FROM fts_search_index WHERE doc_type='knowledge'")
        assert search(db, "local-admin", query="潮汐").total == 0
        before = lexical_revision(db)
    with get_session() as db:
        assert rebuild_index(db) == 1
        assert search(db, "local-admin", query="潮汐").total == 1
        assert search(db, "local-admin", query="潮水观测").total == 1
        assert epoch(db) == token
        assert lexical_revision(db) != before


def test_invalid_history_query_rejected_even_without_model(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.history_search import InvalidArchiveQuery, search_archive

    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path / "empty"))
    with get_session() as db, pytest.raises(InvalidArchiveQuery, match="空字符"):
        search_archive(db, "\x00", hybrid=True)


def test_legacy_scan_detects_concurrent_commit_without_tracking(temp_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.analysis.vector_search import watch_scan
    from app.core.config import get_settings

    monkeypatch.setenv("HYBRID_INDEX_ENABLED", "false")
    get_settings.cache_clear()
    with watch_scan(True) as check:
        check()
        with get_session() as db:
            create_entry(
                db, Scope(kind="global", key="global"), Statement(topic="临时", body="变化"), [], actor="local-admin"
            )
        with pytest.raises(SearchUnavailable):
            check()


def test_scope_change_committed_during_read_rejects_old_results(temp_db: None) -> None:
    initial = ensure_epoch()
    with get_session() as reader:
        reader.connection().exec_driver_sql("BEGIN")
        assert epoch(reader) == initial
        with get_session() as writer:
            writer.connection().exec_driver_sql(
                "INSERT INTO app_settings(key,value,updated_at) VALUES('source_room:1','{}',CURRENT_TIMESTAMP)"
            )
        assert epoch(reader) == initial
        with pytest.raises(SearchUnavailable):
            verify(initial)


def test_cleanup_requires_owner_and_respects_live_generations(tmp_path: Path) -> None:
    from app.analysis.index_maintenance import collect, mark

    library = "a" * 32
    live, expired, unknown = ("b" * 32, "c" * 32, "d" * 32)
    for name in (live, expired, unknown):
        (tmp_path / (name + ".f32")).touch()
    mark(tmp_path, live, library)
    mark(tmp_path, expired, library)
    collect(tmp_path, library, {live})
    assert (tmp_path / (live + ".f32")).exists()
    assert (tmp_path / (unknown + ".f32")).exists()
    assert not (tmp_path / (expired + ".f32")).exists()


def test_paged_search_preserves_authorization_duplicates_and_late_hits(tmp_path: Path) -> None:
    import sqlite3
    import struct
    from contextlib import closing

    from app.analysis.vector_search import exact_sources
    from app.analysis.vector_store import WIDTH, DamagedIndex, Reader

    file = tmp_path / "scores.f32"
    query = struct.pack("<f", 1.0) + bytes(WIDTH - 4)
    with file.open("wb") as stream:
        stream.write(struct.pack("<f", float("nan")))
        stream.seek(8191 * WIDTH)
        stream.write(struct.pack("<f", 0.5) + bytes(WIDTH - 4))
        stream.write(query)
    with (
        closing(sqlite3.connect(":memory:")) as db,
        file.open("rb") as stream,
        closing(Reader(db, stream, file.stat().st_size)) as reader,
    ):
        rows = [("z", 8191)] * 2047 + [("b", 8192), ("a", 8191), ("z", 8192)]
        assert exact_sources(query, iter(rows), reader) == ["b", "z", "a"]
        assert dict(reader.scores(query, [8192, 8191, 8192], 0.5)) == {0: 1.0, 1: 0.5, 2: 1.0}
        with pytest.raises(ValueError, match="非有限值"):
            list(reader.scores(query, [0], 0.5))
        with pytest.raises(ValueError, match="越界"):
            list(reader.scores(query, [-1], 0.5))
        with pytest.raises(DamagedIndex):
            list(Reader(db, stream, reader.length + WIDTH).scores(query, [8193], 0.5))


def test_sliding_windows_bound_memory_and_keep_slot_alignment(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    from app.analysis.vector_store import WIDTH, Reader

    file = tmp_path / "windows.f32"
    with file.open("wb") as f:
        for n in range(6):
            f.seek(n * 16 * 1024 * 1024)
            f.write(bytes([n]) * WIDTH)
    with (
        closing(sqlite3.connect(":memory:")) as db,
        file.open("rb") as stream,
        closing(Reader(db, stream, file.stat().st_size)) as reader,
    ):
        for n in (0, 1, 2, 3, 4, 5, 0):
            assert reader.row(n * 8192) == bytes([n]) * WIDTH
            assert len(reader._windows) <= 4
        with pytest.raises(ValueError):
            reader.row(5 * 8192 + 1)


def test_source_notifications_follow_outer_commit_and_worker_lifetime(temp_db: None) -> None:
    import asyncio

    from app.core.configuration_policy import configuration_policy
    from app.db.entities import AppSetting
    from app.db.search_epochs import listen_for_sources

    def write() -> None:
        with get_session() as db:
            create_entry(
                db, Scope(kind="global", key="global"), Statement(topic="消息", body="更新"), [], actor="local-admin"
            )

    async def observe() -> None:
        wake = asyncio.Event()
        with listen_for_sources(wake):
            with get_session() as db:
                with db.begin_nested():
                    db.add(AppSetting(key="source_room:90", value="{}"))
                db.rollback()
            with get_session() as db:
                db.add(AppSetting(key="unrelated", value="{}"))
            await asyncio.sleep(0)
            assert not wake.is_set()
            await asyncio.to_thread(write)
            await asyncio.wait_for(wake.wait(), timeout=3)
            wake.clear()
        await asyncio.to_thread(write)
        await asyncio.sleep(0)
        assert not wake.is_set()

    asyncio.run(observe())
    assert configuration_policy("hybrid_index_enabled").effect == "next_poll"


def test_idle_worker_without_assets_leaves_database_unchanged(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.search_worker import SearchWorker

    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    SearchWorker()._refresh()
    with get_session() as db:
        assert epoch(db) is None
