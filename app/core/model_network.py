# ruff: noqa: D100
from __future__ import annotations

import os
import re
import ssl
from ipaddress import IPv6Address, ip_address
from typing import TYPE_CHECKING
from urllib import request
from urllib.parse import urlsplit
from urllib.request import getproxies_environment

import httpx

if TYPE_CHECKING:
    from app.core.config import Settings


class ModelProxyError(httpx.ProxyError):
    """系统代理无法用于模型请求，禁止静默直连。"""


def model_host(value: str) -> str:
    """直连清单仅接受完整主机名和 IP，拒绝端口、通配符与地址前缀。"""
    name = value.strip().removesuffix(".").lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
        if ":" not in name:
            raise ValueError("方括号仅用于 IPv6 地址")
    try:
        return str(ip_address(name))
    except ValueError:
        if len(name) > 253 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in name.split(".")
        ):
            raise ValueError("请仅填写模型主机名或 IP，多项用英文逗号分隔") from None
        return name


def proxy_url(value: str, *, custom: bool) -> str:
    """校验模型代理，配置中心仅保存无凭据的 HTTP(S) 地址。"""
    try:
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.port == 0
            or (custom and (url.username is not None or not url.port))
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
            or "\\" in value
            or any(ord(c) < 33 or ord(c) == 127 for c in value)
        ):
            raise ValueError
        model_host(url.hostname)
    except ValueError:
        raise ValueError("模型代理地址无效，请使用无凭据、含端口的 HTTP(S) 代理地址") from None
    return value.removesuffix("/")


def system_proxies() -> dict[str, str]:
    """单独读取系统代理，防止仅有 NO_PROXY 时标准库跳过系统设置。"""
    reader = getattr(request, "getproxies_registry", None) or getattr(request, "getproxies_macosx_sysconf", None)
    return reader() if reader else {}


def model_proxy(endpoint: str, config: Settings) -> str | None:
    """仅按模型目标选择代理，不修改进程环境，也不通过 DNS 推测内网归属。"""
    target = urlsplit(endpoint)
    host = (target.hostname or "").lower().removesuffix(".")
    if config.llm_proxy_mode == "direct" or host == "localhost" or host.endswith(".localhost"):
        return None
    try:
        address = ip_address(host)
    except ValueError:
        pass
    else:
        if address.is_loopback or (
            isinstance(address, IPv6Address) and address.ipv4_mapped and address.ipv4_mapped.is_loopback
        ):
            return None
        host = str(address)
    if host and host in config.llm_proxy_bypass_hosts.split(","):
        return None
    if config.llm_proxy_mode == "custom":
        return proxy_url(config.llm_proxy_url, custom=True)
    env = getproxies_environment()
    candidate = env.get(target.scheme) or env.get("all")
    if not candidate:
        platform = system_proxies()
        candidate = platform.get(target.scheme) or platform.get("all")
    if not candidate:
        return None
    try:
        return proxy_url(candidate if "://" in candidate else "http://" + candidate, custom=False)
    except ValueError:
        raise ModelProxyError("当前代理配置不可用，请在模型网络设置中指定 HTTP(S) 代理。") from None


def model_verify() -> ssl.SSLContext | bool:
    """关闭 HTTPX 自动代理后仍使用部署环境指定的 CA。"""
    if os.getenv("SSL_CERT_FILE") or os.getenv("SSL_CERT_DIR"):
        return httpx.create_ssl_context(trust_env=True)
    return True
