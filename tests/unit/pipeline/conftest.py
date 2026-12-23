from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator

import httpx
import pytest

from app.core.configuration import ConfigurationChange, save_configuration
from app.notify import delivery


@pytest.fixture
def completion_messages(temp_db: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], list[str]]]:
    """保留事务与投递线程，只在企微 HTTP 边界接收完成通知。"""
    messages: list[str] = []

    def receive(url: str, **kwargs: object) -> httpx.Response:
        payload = kwargs["json"]
        assert isinstance(payload, dict)
        messages.append(payload["markdown"]["content"])
        return httpx.Response(200, json={"errcode": 0}, request=httpx.Request("POST", url))

    def drain() -> list[str]:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with delivery._lock:
                if not delivery._pending:
                    return list(messages)
            time.sleep(0.01)
        pytest.fail("通知未在 5 秒内完成投递")

    monkeypatch.setattr(httpx, "post", receive)
    save_configuration(
        ConfigurationChange(
            values={
                "notify_enabled": True,
                "notify_on_clip": True,
                "notify_on_upload": True,
                "notify_on_error": False,
                "wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fixture",
                "smtp_host": "",
                "lark_app_id": "",
            },
            clear=["dingtalk_webhook"],
        )
    )
    was_accepting = delivery._accepting
    asyncio.run(delivery.start_email_delivery())
    try:
        yield drain
    finally:
        asyncio.run(delivery.stop_email_delivery())
        if was_accepting:
            asyncio.run(delivery.start_email_delivery())
