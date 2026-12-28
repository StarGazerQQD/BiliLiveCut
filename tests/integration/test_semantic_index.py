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


def test_trigger_loss_requires_fresh_epoch(temp_db: None) -> None:
    initial = ensure_epoch()
    with get_session() as db:
        db.connection().exec_driver_sql("DROP TRIGGER blc_search_v1_app_settings_update")
        assert epoch(db) is None
    assert ensure_epoch() != initial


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


def test_sliding_mmap_windows_bound_memory_and_keep_slot_alignment(tmp_path: Path) -> None:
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


def test_idle_worker_without_assets_leaves_database_unchanged(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.search_worker import SearchWorker

    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    SearchWorker()._refresh()
    with get_session() as db:
        assert epoch(db) is None
