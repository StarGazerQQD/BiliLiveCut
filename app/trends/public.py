# ruff: noqa: D100
from __future__ import annotations

import io
import json
import re
import xml.etree.ElementTree as ET
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit

import httpx

from app.core.cancellation import check_cancellation
from app.trends._urls import trend_url
from app.trends.collector import TrendRecord

_MAX_BYTES = 4 * 1024 * 1024
_BASE = "https://api.bilibili.com/x/web-interface/"
_VIDEO = re.compile(r"/video/(BV[A-Za-z0-9]{10}|av[1-9][0-9]{0,18})/?")
_TOPICS = re.compile(r"#([^#\r\n]{1,40})#|【([^】\r\n]{1,40})】")
Source = Literal["popular", "ranking", "rss"]


def _read(client: httpx.Client, url: str, params: dict[str, str | int]) -> bytes:
    deadline = monotonic() + 25
    with client.stream("GET", url, params=params) as result:
        result.raise_for_status()
        if result.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("公开榜单返回了未请求的压缩格式")
        body = bytearray()
        for chunk in result.iter_bytes():
            check_cancellation()
            if monotonic() > deadline or len(body) + len(chunk) > _MAX_BYTES:
                raise ValueError("公开榜单超时或超过 4 MiB")
            body.extend(chunk)
    return bytes(body)


def _video(value: object) -> str | None:
    url = trend_url(value)
    if not url:
        return None
    parsed = urlsplit(url)
    if parsed.netloc not in {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}:
        return None
    match = _VIDEO.fullmatch(parsed.path)
    return "https://www.bilibili.com/video/" + match[1] if match else None


def _feed(raw: bytes) -> list[tuple[str, str, list[str]]]:
    xml = raw.decode("utf-8-sig")
    if "\x00" in xml or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml, re.I):
        raise ValueError("榜单 RSS 不支持实体或 DTD")
    rows: list[tuple[str, str, list[str]]] = []
    stack: list[str] = []
    channel = False
    for event, element in ET.iterparse(io.StringIO(xml), events=("start", "end")):
        if event == "start":
            stack.append(element.tag)
            if len(stack) > 24:
                raise ValueError("榜单嵌套过深")
            if stack == ["rss", "channel"]:
                channel = True
            continue
        if stack == ["rss", "channel", "item"]:
            categories = [c.text for c in element.findall("category") if c.text]
            rows.append((element.findtext("title") or "", element.findtext("link") or "", categories))
            element.clear()
        stack.pop()
    if not channel:
        raise ValueError("未找到 RSS 频道")
    return rows


def _videos(raw: bytes) -> list[tuple[str, str, list[str]]]:
    payload = json.loads(raw)
    if not isinstance(payload, dict) or type(payload.get("code")) is not int:
        raise ValueError("榜单接口响应状态无效")
    if payload["code"] != 0:
        raise RuntimeError(f"B 站公开榜单返回业务错误 {payload['code']}，未调用模型")
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("list"), list):
        raise ValueError("缺少榜单列表")
    rows = []
    for item in data["list"]:
        if not isinstance(item, dict) or not isinstance(item.get("title"), str):
            raise ValueError("榜单条目无标题")
        if not isinstance(item.get("bvid"), str) or not re.fullmatch(r"BV[A-Za-z0-9]{10}", item["bvid"]):
            continue
        category = item.get("tname")
        rows.append(
            (
                item["title"],
                f"https://www.bilibili.com/video/{item.get('bvid', '')}",
                [category] if isinstance(category, str) else [],
            )
        )
    if data["list"] and not rows:
        raise ValueError("榜单缺少视频编号")
    return rows


def public_trends(source: Source, region: int, limit: int, topic: str = "") -> list[TrendRecord]:
    """从固定的匿名公开源采集一页，主题只在本地过滤，失败不触发模型。"""
    headers = {"Accept-Encoding": "identity", "User-Agent": "BiliLiveCut/1.0 (public trends)"}
    params: dict[str, str | int] = {}
    if source == "rss":
        url = f"https://rsshub.app/bilibili/ranking/{region or 'all'}"
    else:
        headers["Referer"] = "https://www.bilibili.com/v/popular/"
        if source == "popular":
            url = _BASE + "popular"
            params = {"pn": 1, "ps": min(50, limit)}
        elif source == "ranking":
            url = _BASE + "ranking/v2"
            params = {"rid": region, "type": "all"}
        else:
            raise ValueError("未知公开源")
    try:
        with httpx.Client(headers=headers, timeout=10, follow_redirects=False, trust_env=False) as client:
            content = _read(client, url, params)
        rows = _feed(content) if source == "rss" else _videos(content)
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"公开榜单访问失败（HTTP {exc.response.status_code}），未调用模型") from exc
    except (httpx.HTTPError, ValueError, ET.ParseError, RecursionError) as exc:
        raise RuntimeError(f"公开榜单获取或解析失败（{type(exc).__name__}），未调用模型") from exc
    records = []
    seen: set[str] = set()
    needle = topic.strip().casefold()
    for position, (title, link, topics) in enumerate(rows):
        title = " ".join(title.split())[:200]
        canonical = _video(link)
        if not canonical or canonical in seen or not title:
            continue
        seen.add(canonical)
        topics.extend(a or b for a, b in _TOPICS.findall(title))
        tags = list(dict.fromkeys(tag.strip()[:40] for tag in topics if tag.strip()))[:12]
        if needle not in " ".join([title, *tags]).casefold():
            continue
        records.append(
            TrendRecord(
                source=f"bilibili-{source}",
                title=title,
                category=tags[0] if tags else None,
                tags=tags,
                heat=round(100 * (len(rows) - position) / len(rows), 2),
                url=canonical,
            )
        )
        if len(records) >= limit:
            break
    if rows and not seen:
        raise RuntimeError("榜单未返回可信的视频条目，未调用模型")
    return records
