# ruff: noqa: D100
from __future__ import annotations

import asyncio
import errno
import os
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.analysis.history_search import search_archive
from app.analysis.hybrid import SearchUnavailable, rank
from app.analysis.interaction_index import refresh
from app.analysis.knowledge import Scope, Statement, create_entry, decide, scope_for
from app.analysis.knowledge_search import search
from app.analysis.search_worker import SearchWorker
from app.analysis.semantic_index import build_index
from app.analysis.vector_store import current, directory
from app.core.cancellation import OperationCancelledError, cancellation_scope
from app.core.config import get_settings
from app.db.search_epochs import ensure_epoch
from app.db.session import get_session, init_db
from app.web.routers.interactions import router as history
from app.web.routers.knowledge import router as knowledge
from tests.conftest import temp_db as temp_db
from tests.integration.test_interactions import START, _room, _session

if TYPE_CHECKING:
    from pathlib import Path


def test_real_hybrid_endpoints(temp_db: None, tmp_path: Path) -> None:
    """显式运行的离线实模验收，模型缺失时失败，不在默认测试中下载权重。"""
    sid = _session(tmp_path, _room(), START, ["星河大赛解说。", "星河大赛闭幕。"])
    refresh(sid)
    with get_session() as db:
        statement = Statement(topic="星河大赛", body="主持人介绍赛制。" * 100)
        public = create_entry(db, Scope(kind="global", key="global"), statement, [], actor="local-admin")
        private = scope_for(db, "user", None, "another", initialize=True)
        create_entry(db, private, statement, [], actor="another")
    first = build_index()
    assert first.encoded == first.count > 0 and build_index() == first
    api = FastAPI()
    api.include_router(knowledge, prefix="/api")
    api.include_router(history, prefix="/api")
    params = {"q": "星河大赛", "hybrid": True}
    with TestClient(api) as client:
        response = client.get("/api/history/search", params=params | {"session_id": sid})
        assert response.status_code == 200 and response.json()["total"] == 2
        assert all(item["sessions"] == [sid] for item in response.json()["items"])
        data = client.get("/api/knowledge", params=params)
        assert data.status_code == 200 and data.json()["total"] == 1
        assert [item["entry"] for item in data.json()["items"]] == [public.entry]
        with get_session() as db:
            decide(db, public.entry, 1, "withdraw", "local-admin")
        assert client.get("/api/knowledge", params=params).status_code == 503
        changed = build_index()
        assert changed.generation != first.generation and changed.encoded == 0
        assert client.get("/api/knowledge", params=params).json() == {"total": 0, "items": []}
        assert client.get("/api/knowledge", params=params | {"decision": "withdrawn"}).json()["total"] == 1
    with cancellation_scope(lambda: True), pytest.raises(OperationCancelledError):
        rank("星河大赛", [], [])
    assert rank("星河大赛", [], []) == []


def test_real_paging_isolated_per_actor_and_archive(temp_db: None, tmp_path: Path) -> None:
    """实测不同用户、筛选及历史搜索的分页与一次性结果一致。"""
    sid = _session(tmp_path, _room(), START, ["星河大赛开幕。", "星河大赛直播。", "星河大赛颁奖。"])
    refresh(sid)
    with get_session() as db:
        for n in range(7):
            scope = (
                scope_for(db, "user", None, "other", initialize=True) if n == 6 else Scope(kind="global", key="global")
            )
            create_entry(db, scope, Statement(topic="星河大赛", body=f"第{n}届比赛。"), [], actor="other")
    build_index()
    with get_session() as db:
        args = dict(query="星河大赛", hybrid=True)
        first = search(db, "local-admin", limit=2, **args)
        rest = search(db, "local-admin", limit=5, offset=2, **args)
        assert first.total == rest.total == 6
        assert len({r.entry for r in first.items + rest.items}) == 6
        assert first.items + rest.items == search(db, "local-admin", **args).items
        assert search(db, "other", **args).total == 7
        assert search(db, "other", decision="confirmed", **args).total == 0
        left = search_archive(db, session_id=sid, limit=1, **args)
        right = search_archive(db, session_id=sid, limit=2, offset=1, **args)
        assert left.total == right.total == 3
        assert left.items + right.items == search_archive(db, session_id=sid, **args).items
        assert search_archive(db, session_id=sid + 1, **args).total == 0


def test_real_index_refresh_corruption_and_interrupted_publish(temp_db: None) -> None:
    """用事务在构建中变更来源，再查新旧权限及分块复用。"""
    scope = Scope(kind="global", key="global")
    with get_session() as db:
        item = create_entry(db, scope, Statement(topic="甲", body="潮汐观测报告"), [], actor="local-admin")
    first = build_index()
    root = directory(first.library)
    with get_session() as db:
        decide(db, item.entry, 1, "correct", "local-admin", Statement(topic="甲", body="潮汐预测结果"))
    changed = False

    def change_during_build() -> bool:
        nonlocal changed
        if not changed and len(list(root.glob("*.f32"))) > 1:
            changed = True
            with get_session() as db:
                create_entry(db, scope, Statement(topic="乙", body="风向研究结果"), [], actor="local-admin")
        return False

    with cancellation_scope(change_during_build), pytest.raises(SearchUnavailable, match="构建期间"):
        build_index()
    assert changed and (root / "pending.json").exists()
    with get_session() as db, pytest.raises(SearchUnavailable):
        search(db, "local-admin", query="结果", hybrid=True)
    final = build_index()
    assert final.count == 2 and final.encoded == 1
    assert not (root / "pending.json").exists() and len(list(root.glob("*.f32"))) == 1
    for suffix in (".f32", ".db"):
        (root / (final.generation + suffix)).unlink()
        with get_session() as db, pytest.raises(SearchUnavailable):
            search(db, "local-admin", query="结果", hybrid=True)
        final = build_index()
        assert final.encoded == 2
    with get_session() as db:
        page = search(db, "local-admin", query="结果", hybrid=True)
        assert page.total == 2 and {i.statement.body for i in page.items} == {"潮汐预测结果", "风向研究结果"}


async def test_real_worker_restart_and_legacy_switch(temp_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """旧库启动、新建索引、重新启动及关闭后台维护均使用实际服务。"""
    with get_session() as db:
        create_entry(
            db, Scope(kind="global", key="global"), Statement(topic="夜空", body="观察北斗星"), [], actor="local-admin"
        )
        assert search(db, "local-admin", query="北斗星").total == 1
    worker = SearchWorker()
    await worker.start()
    await worker.start()
    try:
        async with asyncio.timeout(30):
            while True:
                with get_session() as db:
                    try:
                        page = search(db, "local-admin", query="北斗星", hybrid=True)
                    except SearchUnavailable:
                        page = None
                if page is not None:
                    break
                await asyncio.sleep(0.1)
        assert page.total == 1
    finally:
        worker.request_stop()
        await worker.stop()
    generation = build_index()
    init_db()
    await worker.start()
    await worker.stop()
    assert build_index() == generation
    with monkeypatch.context() as ctx:
        ctx.setenv("HYBRID_INDEX_ENABLED", "false")
        get_settings.cache_clear()
        with get_session() as db:
            assert search(db, "local-admin", query="北斗星", hybrid=True) == page
    get_settings.cache_clear()


def test_cancel_and_disk_full_leave_previous_manifest(temp_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """在真实构建中取消，随后只在文件系统原子替换的边界注入磁盘写满。"""
    with get_session() as db:
        entry = create_entry(
            db, Scope(kind="global", key="global"), Statement(topic="初稿", body="流星雨"), [], actor="local-admin"
        )
    first = build_index()
    root = directory(first.library)
    with get_session() as db:
        decide(db, entry.entry, 1, "correct", "local-admin", Statement(topic="修订", body="流星雨预测"))
    with cancellation_scope(lambda: len(list(root.glob("*.f32"))) > 1), pytest.raises(OperationCancelledError):
        build_index()
    assert current(root, first.library) == first
    replace = os.replace

    def disk_full(src: Path, dest: Path) -> None:
        if dest == root / "current.json":
            raise OSError(errno.ENOSPC, "磁盘空间不足")
        replace(src, dest)

    with monkeypatch.context() as ctx:
        ctx.setattr(os, "replace", disk_full)
        with pytest.raises(OSError) as error:
            build_index()
        assert error.value.errno == errno.ENOSPC
    assert current(root, first.library) == first and len(list(root.glob("*.owner"))) == 1
    with get_session() as db:
        assert search(db, "local-admin", query="预测").total == 1
        with pytest.raises(SearchUnavailable):
            search(db, "local-admin", query="预测", hybrid=True)
    assert build_index().revision == ensure_epoch().revision
    with get_session() as db:
        assert search(db, "local-admin", query="预测", hybrid=True).total == 1


def test_stale_generation_and_lost_model_reject_cached_page(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """缓存预热后破坏派生文件并移走模型入口，普通搜索仍可使用。"""
    with get_session() as db:
        create_entry(
            db, Scope(kind="global", key="global"), Statement(topic="潮汐", body="潮水观测"), [], actor="local-admin"
        )
    item = build_index()
    with get_session() as db:
        assert search(db, "local-admin", query="潮汐", hybrid=True).total == 1
    root = directory(item.library)
    with (root / (item.generation + ".f32")).open("r+b") as f:
        f.truncate(2)
    with get_session() as db, pytest.raises(SearchUnavailable):
        search(db, "local-admin", query="潮汐", hybrid=True)
    assert build_index().generation != item.generation
    with get_session() as db:
        assert search(db, "local-admin", query="潮汐", hybrid=True).total == 1
    monkeypatch.setenv("BLC_MODELS_DIR", str(tmp_path / "missing"))
    with get_session() as db:
        assert search(db, "local-admin", query="潮汐").total == 1
        with pytest.raises(SearchUnavailable):
            search(db, "local-admin", query="潮汐", hybrid=True)
