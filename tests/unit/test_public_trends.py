from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest
from sqlmodel import select

from app.core.config import settings
from app.db.entities import AppSetting
from app.db.session import get_session
from app.trends.collector import collect_and_save, collect_trends
from app.trends.store import recent_trends
from app.web.services.trends import trends_overview

if TYPE_CHECKING:
    from pytest import MonkeyPatch


@pytest.mark.parametrize("source", ["popular", "ranking", "rss"])
def test_public_topics_stay_local_and_records_merge_without_model(
    temp_db: None, monkeypatch: MonkeyPatch, source: str
) -> None:
    monkeypatch.setattr(settings, "trend_enabled", True)
    monkeypatch.setattr(settings, "trend_source", source)
    monkeypatch.setattr(settings, "trend_region_id", 1008)
    hits = []

    def send(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        hits.append(request.url.host)
        assert "authorization" not in request.headers and "cookie" not in request.headers
        assert request.method == "GET" and not request.content
        if source == "rss":
            assert str(request.url) == "https://rsshub.app/bilibili/ranking/1008"
            return httpx.Response(
                200,
                content=(
                    "<rss><channel><item><title>主题【游戏】</title>"
                    "<link>https://www.bilibili.com/video/BV1234567890?p=1</link></item>"
                    "<item><title>主题</title><link>https://www.bilibili.com.invalid/video/BV1234567890</link></item>"
                    "</channel></rss>"
                ).encode(),
            )
        assert request.url.host == "api.bilibili.com"
        assert dict(request.url.params) == (
            {"pn": "1", "ps": "12"} if source == "popular" else {"rid": "1008", "type": "all"}
        )
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "list": [
                        {"title": "主题【游戏】", "bvid": "BV1234567890"},
                        {"title": "无关", "bvid": "BV1234567891"},
                    ]
                },
            },
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    collect_and_save("主题")
    collect_and_save("主题")
    assert len(hits) == 2
    items = recent_trends()
    assert len(items) == 1 and items[0].seen_count == 2
    assert items[0].url == "https://www.bilibili.com/video/BV1234567890"
    assert trends_overview()["keywords"][0]["keyword"] == "游戏"
    assert not trends_overview()["web_search"]
    with get_session() as db:
        assert not db.exec(select(AppSetting).where(AppSetting.key.startswith("model_request:v1:"))).all()


@pytest.mark.parametrize(
    "status,data",
    [(302, b""), (403, b""), (200, b"<html/>"), (200, b"<!DOCTYPE rss><rss/>"), (200, b"x" * (4 * 1024 * 1024 + 1))],
    ids=["redirect", "denied", "html", "dtd", "limit"],
)
def test_public_failure_cannot_send_another_request(monkeypatch: MonkeyPatch, status: int, data: bytes) -> None:
    monkeypatch.setattr(settings, "trend_enabled", True)
    monkeypatch.setattr(settings, "trend_source", "rss")
    calls = []

    def send(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(status, headers={"location": "https://other.invalid/"}, content=data)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    with pytest.raises(RuntimeError, match="未调用模型"):
        collect_trends()
    assert calls == ["rsshub.app"]


def test_ranking_business_denial_is_visible_without_raw_server_text(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "trend_enabled", True)
    monkeypatch.setattr(settings, "trend_source", "ranking")

    def send(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": -352, "message": "外部错误原文"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    with pytest.raises(RuntimeError, match="-352") as raised:
        collect_trends()
    assert "外部错误原文" not in str(raised.value)
