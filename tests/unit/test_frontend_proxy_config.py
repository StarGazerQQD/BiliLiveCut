from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from app.core.config import Settings
from app.core.configuration_policy import configuration_policy


def test_trusted_frontend_proxies_are_explicit_deployment_configuration() -> None:
    assert Settings(_env_file=None).frontend_trusted_proxy_ips == ""
    config = Settings(_env_file=None, frontend_trusted_proxy_ips="127.0.0.1, ::1, 192.0.2.0/24")
    assert config.frontend_trusted_proxy_ips == "127.0.0.1/32,::1/128,192.0.2.0/24"
    assert configuration_policy("frontend_trusted_proxy_ips").mode == "restart"


@pytest.mark.parametrize("value", ["*", "proxy.example", "127.0.0.1,", "192.0.2.0/99"])
def test_invalid_trusted_proxy_network_is_rejected(value: str) -> None:
    with pytest.raises(ValidationError, match="frontend_trusted_proxy_ips"):
        Settings(_env_file=None, frontend_trusted_proxy_ips=value)


def test_compose_builds_both_images_from_the_same_export() -> None:
    root = Path(__file__).resolve().parents[2]
    services = yaml.safe_load((root / "packaging/docker/compose.yaml").read_text(encoding="utf-8"))["services"]
    workflow = yaml.safe_load((root / ".github/workflows/docker.yml").read_text(encoding="utf-8"))
    commands = [s.get("run", "") for s in workflow["jobs"]["docker-test"]["steps"]]
    for name, dockerfile in (("app", "packaging/docker/Dockerfile"), ("frontend", "frontend/Dockerfile")):
        assert services[name]["build"] == {"context": "${BLC_DOCKER_CONTEXT:-../..}", "dockerfile": dockerfile}
        assert any(
            'context="$RUNNER_TEMP/docker-context"' in command
            and f'--file "$context/{dockerfile}" "$context"' in command
            for command in commands
        )


def test_compose_forwards_only_the_proxy_setting_and_uses_one_header_policy() -> None:
    root = Path(__file__).resolve().parents[2]
    compose = yaml.safe_load((root / "packaging/docker/compose.yaml").read_text(encoding="utf-8"))
    frontend = compose["services"]["frontend"]
    assert "env_file" not in frontend
    assert frontend["environment"] == {"FRONTEND_TRUSTED_PROXY_IPS": "${FRONTEND_TRUSTED_PROXY_IPS:-}"}
    nginx = (root / "frontend/nginx.conf").read_text(encoding="utf-8")
    common, routes = nginx.split("    location ", 1)
    assert "listen 8080;" in common and "include /etc/nginx/blc/ipv6.conf;" in common
    init = (root / "frontend/15-trusted-proxy.sh").read_text(encoding="utf-8")
    listeners = init.split("peers=", 1)[0]
    assert ": > ipv6.conf" in listeners
    assert "if [ -f /proc/net/if_inet6 ]; then" in listeners
    assert "'listen [::]:8080 ipv6only=on;' > ipv6.conf" in listeners
    assert "real_ip_header X-Forwarded-For;" in common
    assert "geo $realip_remote_addr $blc_trusted_tls_proxy" in common
    assert 'map "$blc_trusted_tls_proxy:$http_x_forwarded_proto" $blc_request_scheme' in common
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in common
    assert "proxy_set_header X-Forwarded-Proto $blc_request_scheme;" in common
    assert "proxy_set_header" not in routes
