from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from app.analysis.llm_providers import active_providers
from app.core.config import settings
from app.models.configuration import save_model_configuration
from scripts.evaluate_cloud_evidence import COLORS, _color_card, compare, fixture, reserve, summary
from tests.integration.test_structured_llm import catalog, response


def test_evaluation_color_cards_preserve_every_rgb_pixel() -> None:
    pixels = [bytes(rgb) for rgb in ((255, 0, 0), (0, 0, 255), (0, 128, 0), (255, 255, 0))]
    for color, rgb in zip(COLORS, pixels, strict=True):
        png = _color_card(color)
        decoded = subprocess.run(
            [settings.ffmpeg_path, "-v", "error", "-i", "pipe:0", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"],
            input=png,
            check=True,
            capture_output=True,
            timeout=10,
        )
        assert decoded.stdout == rgb * (128 * 128)
    with pytest.raises(ValueError, match="色卡"):
        _color_card("unknown")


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


def test_missing_encoder_stops_vision_before_any_request(
    temp_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = catalog(base_url="https://api.deepseek.com")
    config.routes[0].model = "deepseek-flash"
    save_model_configuration(config)
    route = active_providers("analysis")[0]
    monkeypatch.setattr(settings, "ffmpeg_path", str(tmp_path / "missing-ffmpeg"))

    async def unexpected_request(_transport: httpx.AsyncHTTPTransport, _request: httpx.Request) -> httpx.Response:
        pytest.fail("色卡未准备好时不得发出请求")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected_request)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE requests(label TEXT PRIMARY KEY,digest TEXT,result TEXT)")
        with pytest.raises(FileNotFoundError):
            asyncio.run(compare(db, route, 16, [0.1, 1.0, 2.0]))
        assert summary(db)["reserved_requests"] == 0


def test_invalid_proxy_stops_evaluation_before_reservation(temp_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import model_network

    config = catalog(base_url="https://api.deepseek.com")
    config.routes[0].model = "deepseek-pro"
    save_model_configuration(config)
    route = active_providers("analysis")[0]
    monkeypatch.setattr(model_network, "system_proxies", lambda: {"https": "socks4://localhost:7777"})
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE requests(label TEXT PRIMARY KEY,digest TEXT,result TEXT)")
        with pytest.raises(model_network.ModelProxyError, match="代理"):
            asyncio.run(compare(db, route, 8, None))
        assert summary(db)["reserved_requests"] == 0


def test_interrupted_benchmark_closes_reservation(temp_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    config = catalog(base_url="https://api.deepseek.com")
    config.routes[0].model = "deepseek-pro"
    save_model_configuration(config)

    class PartialBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"{"
            raise httpx.ReadError("受控断流")

    async def send(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=PartialBody(), request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE requests(label TEXT PRIMARY KEY,digest TEXT,result TEXT)")
        asyncio.run(compare(db, active_providers("analysis")[0], 8, None))
        rows = db.execute("SELECT result FROM requests").fetchall()
        assert len(rows) == 1 and json.loads(rows[0][0])["failure"] == "connection_error"


def test_real_sdk_benchmark_records_grounding_and_failed_requests_once(
    temp_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = catalog(base_url="https://api.deepseek.com")
    config.routes[0].model = "deepseek-pro"
    monkeypatch.setattr(settings, "ffmpeg_path", "missing-ffmpeg-for-text-only")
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
