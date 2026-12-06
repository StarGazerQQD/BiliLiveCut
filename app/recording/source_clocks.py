# ruff: noqa: D100
from __future__ import annotations

import hashlib
import math
from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

CLOCK_PREFIX = "source_clock:v1:"
IDENTITY_PREFIX = "source_identity:v1:"


class MessageClock(BaseModel):
    """补充历史 ts 之外的时钟，并保留档案重建记录的原始身份。"""

    model_config = ConfigDict(extra="forbid")
    occurred_at: AwareDatetime | None = None
    collected_at: AwareDatetime | None = None
    archive_record: str | None = None


class SourceIdentity(BaseModel):
    """保留场次身份、重建编号偏移和原始录制尝试。"""

    namespace: str
    origin: Literal["recording", "legacy", "archive"]
    library_id: str | None = None
    original_session_id: int | None = None
    offsets: dict[str, int] = Field(default_factory=dict)
    attempts: list[str] = Field(default_factory=list)


def session_identity(
    owner: str | None, platform: str, source: str, started: datetime, original_id: int
) -> SourceIdentity:
    """对没有 UUID 的旧场次使用可重现的组合身份，不公开平台 URL。"""
    if owner:
        return SourceIdentity(namespace=owner, origin="recording")
    stamp = started.replace(tzinfo=started.tzinfo or UTC).astimezone(UTC).isoformat()
    material = f"{platform}\0{source}\0{stamp}\0{original_id}"
    return SourceIdentity(namespace=hashlib.sha256(material.encode()).hexdigest(), origin="legacy")


def bilibili_clock(payload: dict[str, object]) -> MessageClock | None:
    """只采用上游明确提供的发送时间；缺失或越界时保留原接收时钟。"""
    command = str(payload.get("cmd", "")).split(":", 1)[0]
    value = None
    data = payload.get("data")
    if command == "SUPER_CHAT_MESSAGE" and isinstance(data, dict):
        value = data.get("start_time")
    elif command == "SEND_GIFT" and isinstance(data, dict):
        value = data.get("timestamp")
    elif command == "DANMU_MSG":
        info = payload.get("info")
        if isinstance(info, list) and len(info) > 9 and isinstance(info[9], dict):
            value = info[9].get("ts")
        if value is None and isinstance(info, list) and info and isinstance(info[0], list) and len(info[0]) > 4:
            millis = info[0][4]
            if type(millis) is int and 1_000_000_000_000 <= millis < 253402300800000:
                value = millis / 1000
    if type(value) not in (int, float) or not 0 < value < 253402300800 or not math.isfinite(value):
        return None
    try:
        stamp = datetime.fromtimestamp(value, UTC)
    except (ValueError, OSError, OverflowError):
        return None
    return MessageClock(occurred_at=stamp)
