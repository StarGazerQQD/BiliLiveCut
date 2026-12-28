# ruff: noqa: D100
from __future__ import annotations

import io
import json
import math
from collections.abc import Iterator
from typing import Literal
from xml.etree.ElementTree import Element

from pydantic import AwareDatetime, BaseModel

from app.db.entities import DanmakuType
from app.plugins.live_source import DanmakuEvent
from app.sources.bilibili.messages import (
    DanmakuMessage,
    GiftMessage,
    GuardMessage,
    SuperChatMessage,
    parse_stream_message,
)


class _Receipt(BaseModel):
    version: Literal[1]
    session_id: int
    platform: str
    source_id: str
    kind: Literal["session", "raw", "normalized"]
    storage_identity: str | None = None
    received_at: AwareDatetime
    payload: dict[str, object]


def _weight(amount: float) -> float:
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("事件权重无效")
    return amount


def _paid(data: GiftMessage | GuardMessage | SuperChatMessage) -> tuple[str, str | None, str, float]:
    if isinstance(data, SuperChatMessage):
        return data.message or "醒目留言", data.user_info.name, DanmakuType.SUPERCHAT, _weight(data.price)
    if isinstance(data, GuardMessage):
        return (
            f"{data.gift_name or '上舰'} × {data.num}",
            data.username,
            DanmakuType.GUARD,
            _weight(data.price * data.num / 1000),
        )
    return (
        f"{data.gift_name or '礼物'} × {data.count}",
        data.user_name,
        DanmakuType.GIFT,
        _weight(data.total_coin / 1000) or 1.0,
    )


def recorder_event(node: Element) -> tuple[str, str | None, str, float]:
    """录播姬的 SC 使用元，礼物和大航海使用单价及件数，原始消息可提供总额。"""
    try:
        raw = node.get("raw")
        if raw:
            message = json.loads(raw)
            parsed = parse_stream_message(message) if isinstance(message, dict) else None
            if (
                (node.tag == "gift" and isinstance(parsed, GiftMessage) and parsed.total_coin)
                or (node.tag == "sc" and isinstance(parsed, SuperChatMessage) and parsed.price)
                or (node.tag == "guard" and isinstance(parsed, GuardMessage) and parsed.price)
            ):
                return _paid(parsed)
        price = _weight(float(node.get("price", "0")))
        if node.tag == "sc":
            return node.text or "醒目留言", node.get("user"), DanmakuType.SUPERCHAT, price
        count = int(node.get("giftcount", node.get("count", "1")))
        if count <= 0:
            raise ValueError("数量无效")
        guard = node.tag == "guard"
        name = node.get("giftname") or ("上舰" if guard else "礼物")
        amount = _weight(price * count / 1000)
        return (
            f"{name} × {count}",
            node.get("user"),
            DanmakuType.GUARD if guard else DanmakuType.GIFT,
            amount if guard else (amount or 1.0),
        )
    except (ValueError, OverflowError, RecursionError) as exc:
        raise ValueError("录播姬付费事件字段无效") from exc


def archive_rows(text: str) -> Iterator[tuple[float, str, str | None, str, float]]:
    """以首个归档头的接收时间为相对零点，追加头不能改变所属直播间或重置时钟。"""
    header = None
    for number, line in enumerate(io.StringIO(text), 1):
        try:
            row = _Receipt.model_validate_json(line)
            if header is None:
                if row.kind != "session":
                    raise ValueError("缺少归档头")
                header = row
            if (row.session_id, row.platform, row.source_id) != (header.session_id, header.platform, header.source_id):
                raise ValueError("归档身份不匹配")
            if row.kind == "session":
                if row.storage_identity != header.storage_identity:
                    raise ValueError("续写身份不匹配")
                continue
            point = (row.received_at - header.received_at).total_seconds()
            if row.kind == "normalized":
                event = DanmakuEvent.model_validate(row.payload)
                yield point, event.content, event.user_name, DanmakuType.DANMAKU, 1.0
                continue
            if row.platform != "bilibili":
                raise ValueError("不支持的原始事件平台")
            raw = row.payload
            payload = raw.get("data")
            if "cmd" not in raw and isinstance(payload, dict):
                raw = payload
            parsed = parse_stream_message(raw)
            if isinstance(parsed, DanmakuMessage):
                yield point, parsed.content, parsed.user.name, DanmakuType.DANMAKU, 1.0
            elif isinstance(parsed, (GiftMessage, GuardMessage, SuperChatMessage)):
                yield (point, *_paid(parsed))
            elif str(raw.get("cmd")).partition(":")[0] in {"SUPER_CHAT_MESSAGE", "GUARD_BUY", "SEND_GIFT", "DANMU_MSG"}:
                raise ValueError("事件内容无效")
        except (ValueError, OverflowError, RecursionError) as exc:
            raise ValueError(f"JSONL 第 {number} 行事件或归档身份无效") from exc
    if header is None:
        raise ValueError("JSONL 缺少归档头")
