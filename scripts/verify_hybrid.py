# ruff: noqa: D100
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.analysis.history_search import search_archive
from app.analysis.hybrid import SearchUnavailable, rank
from app.analysis.interaction_index import refresh
from app.analysis.knowledge import Scope, Statement, create_entry, decide, scope_for
from app.analysis.knowledge_search import search
from app.analysis.semantic_index import build_index
from app.analysis.vector_store import directory
from app.core.cancellation import OperationCancelledError, cancellation_scope
from app.db.session import get_session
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
