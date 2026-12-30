# ruff: noqa: D100
from __future__ import annotations

from sqlalchemy import ColumnElement, or_
from sqlmodel import col, select

from app.db.entities import HighlightCandidate, HighlightEvent, HighlightTopic

_CHRONICLE = "chronicle:"


def is_chronicle_key(key: str) -> bool:
    """合库可多次添加 library:<编号>: 前缀，原有来源标记保持不变。"""
    return key.startswith(_CHRONICLE) or (key.startswith("library:") and f":{_CHRONICLE}" in key)


def is_chronicle_candidate() -> ColumnElement[bool]:
    """按候选业务键筛选编年史，包含历史上仍标记为待审核的记录。"""
    key = col(HighlightCandidate.dedup_hash)
    return or_(key.op("GLOB")(f"{_CHRONICLE}*"), key.op("GLOB")(f"library:*:{_CHRONICLE}*"))


def is_chronicle_event() -> ColumnElement[bool]:
    """仅排除身份可核实的合成事件，旧库关联异常仍按原规则处理。"""
    return (
        select(HighlightCandidate.id)
        .where(HighlightCandidate.id == HighlightEvent.candidate_id, is_chronicle_candidate())
        .correlate(HighlightEvent)
        .exists()
    )


def is_chronicle_topic_link() -> ColumnElement[bool]:
    """识别旧库中指向编年史首段的话题关联，不删除历史关系。"""
    return (
        select(HighlightEvent.id)
        .where(HighlightEvent.id == HighlightTopic.event_id, is_chronicle_event())
        .correlate(HighlightTopic)
        .exists()
    )
