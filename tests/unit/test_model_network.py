from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from app.analysis import llm
from app.analysis.llm_providers import LLMProvider
from app.core import model_network
from app.core.config import Settings, settings
from app.core.model_network import model_proxy, system_proxies

if TYPE_CHECKING:
    from pytest import MonkeyPatch


def test_no_proxy_only_does_not_mask_windows_static_proxy(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        model_network.request, "getproxies_registry", lambda: {"https": "http://localhost:1234"}, raising=False
    )
    monkeypatch.setattr(model_network, "system_proxies", system_proxies)
    monkeypatch.setattr(model_network, "getproxies_environment", lambda: {"no": "127.0.0.1,localhost,::1"})
    config = Settings(_env_file=None, llm_proxy_bypass_hosts="LAN.local, [fd00::1]")
    for host in ["127.1.2.3", "localhost.", "[::1]", "[::ffff:127.0.0.1]", "lan.local", "[fd00::1]"]:
        assert model_proxy(f"https://{host}:8888/v1", config) is None
    assert model_proxy("https://api.openai.com/v1", config) == "http://localhost:1234"
    assert model_proxy("https://lan.local.example/v1", config) == "http://localhost:1234"
    monkeypatch.setattr(model_network, "getproxies_environment", lambda: {"all": "proxy.local:3128"})
    assert model_proxy("https://example.invalid", config) == "http://proxy.local:3128"
    assert model_proxy("https://example.invalid", Settings(_env_file=None, llm_proxy_mode="direct")) is None


def test_custom_proxy_overrides_environment_but_preserves_local_bypass(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(model_network, "getproxies_environment", lambda: {"https": "http://env:8989"})
    config = Settings(_env_file=None, llm_proxy_mode="custom", llm_proxy_url="http://custom:8989/")
    assert model_proxy("https://remote.invalid/v1", config) == "http://custom:8989"
    assert model_proxy("https://localhost:8080/v1", config) is None


@pytest.mark.parametrize(
    "bad", ["", "http://user:pass@host:9", "http://malformed:0", "http://proxy:80/p", "socks://host:80"]
)
def test_custom_proxy_rejects_invalid_destination(bad: str) -> None:
    with pytest.raises(ValidationError, match="代理地址"):
        Settings(_env_file=None, llm_proxy_mode="custom", llm_proxy_url=bad)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_proxy_bypass_hosts="*")


async def test_sync_and_structured_requests_follow_proxy_but_loopback_is_direct(
    temp_db: None, monkeypatch: MonkeyPatch
) -> None:
    received: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            received.append(self.path)
            body = json.dumps(
                {"choices": [{"message": {"content": "ok", "role": "assistant"}, "finish_reason": "stop", "index": 0}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        endpoint = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(model_network, "system_proxies", lambda: {"http": endpoint})
        try:
            for base in ("http://model.invalid", endpoint):
                provider = LLMProvider("network", "test", base + "/v1", "test", "test")
                assert llm._complete(provider, "test", 32) == "ok"
                result = await llm._fetch_structured_response(
                    provider,
                    [{"role": "user", "content": "test"}],
                    None,
                    32,
                    5,
                    None,
                    model_proxy(provider.base_url, settings),
                )
                assert result["choices"]
            assert received == ["http://model.invalid/v1/chat/completions"] * 2 + ["/v1/chat/completions"] * 2
        finally:
            llm.close_clients()
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
