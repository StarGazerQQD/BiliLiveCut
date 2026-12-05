from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from app.analysis.llm_providers import active_providers
from app.models.configuration import save_model_configuration
from scripts.evaluate_cloud_evidence import compare, fixture, reserve, summary
from tests.integration.test_structured_llm import catalog, response


def test_ledger_preserves_uncertain_requests_and_rejects_changed_input(tmp_path: Path) -> None:
    path = tmp_path / "evaluation.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE requests(label TEXT PRIMARY KEY,digest TEXT,result TEXT)")
        assert reserve(db, "shared/text/0", "input-v1", 1)
    with closing(sqlite3.connect(path)) as db:
        assert not reserve(db, "shared/text/0", "input-v1", 1)
        with pytest.raises(ValueError, match="已有评测输入"):
            reserve(db, "shared/text/0", "input-v2", 1)
        with pytest.raises(ValueError, match="额度"):
            reserve(db, "shared/text/1", "other", 1)
        report = summary(db)
        assert report["reserved_requests"] == report["unconfirmed"] == 1
        assert report["groups"]["shared/text"]["estimated_usd_per_verified"] is None


def test_real_sdk_benchmark_records_grounding_and_failed_requests_once(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = catalog(base_url="https://api.deepseek.com")
    config.routes[0].model = "deepseek-pro"
    save_model_configuration(config)
    route = active_providers("analysis")[0]
    calls = []

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if len(calls) == 2:
            return httpx.Response(429, json={"error": {"message": "test rate limit"}})
        return httpx.Response(
            200,
            json=response(
                fixture(0)[1].model_dump_json(),
                usage={
                    "prompt_tokens": 100,
                    "prompt_cache_hit_tokens": 80,
                    "prompt_cache_miss_tokens": 20,
                    "completion_tokens": 4,
                },
            ),
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE requests(label TEXT PRIMARY KEY,digest TEXT,result TEXT)")
        asyncio.run(compare(db, route, 8, [0.1, 1.0, 2.0]))
        report = summary(db)
    assert len(calls) == report["reserved_requests"] == 2
    original = report["groups"]["original/text"]
    assert original["verified"] == 1 and original["miss_tokens_per_verified"] == 20
    assert original["estimated_usd_per_verified"] == pytest.approx(0.000036)
    assert report["groups"]["shared/text"]["errors"] == [429]
