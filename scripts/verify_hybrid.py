# ruff: noqa: D100
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.analysis.hybrid import rank
from app.analysis.interaction_index import refresh
from app.analysis.knowledge import Scope, Statement, create_entry, decide, scope_for
from app.analysis.semantic_index import build_index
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
