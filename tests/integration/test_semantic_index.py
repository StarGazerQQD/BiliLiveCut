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


def test_trigger_loss_requires_fresh_epoch(temp_db: None) -> None:
    initial = ensure_epoch()
    with get_session() as db:
        db.connection().exec_driver_sql("DROP TRIGGER blc_search_v1_app_settings_update")
        assert epoch(db) is None
    assert ensure_epoch() != initial


def test_idle_worker_without_assets_leaves_database_unchanged(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.analysis.search_worker import SearchWorker

    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path))
    SearchWorker()._refresh()
    with get_session() as db:
        assert epoch(db) is None
