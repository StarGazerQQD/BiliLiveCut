# ruff: noqa: D100
from __future__ import annotations

import re
from datetime import UTC, datetime
from itertools import islice
from typing import Literal

from pydantic import AwareDatetime, BaseModel
from sqlmodel import Session, select

from app.accelerators.dispatcher import text_similarity_many
from app.analysis.interaction_evidence import Interaction
from app.analysis.interaction_index import EDGE, EventHit, active_records, edge_id, index_state, lookup
from app.analysis.knowledge import KnowledgeConflict
from app.db.entities import InteractionEdgeRow
from app.db.session import get_session

Relation = Literal["reply", "thanks", "fulfillment"]
Strength = Literal["explicit", "possible", "topic", "manual"]
Decision = Literal["pending", "confirmed", "rejected", "withdrawn"]

__all__ = ["EDGE", "Decision", "Edge", "Relation", "Strength", "connected", "history", "link", "review", "suggest"]


class Edge(BaseModel):
    """关系的两端均使用原始身份，按修订保留人工驳回和更正。"""

    id: str
    source: str
    target: str
    relation: Relation
    strength: Strength
    reason: str
    state: Decision
    version: int
    actor: str | None = None
    at: AwareDatetime


def history(db: Session, key: str) -> list[Edge]:
    """按联合主键索引读取一条边的全部修订。"""
    rows = db.exec(
        select(InteractionEdgeRow.edge_json)
        .where(InteractionEdgeRow.edge_id == key)
        .order_by(InteractionEdgeRow.version)
    ).all()
    return [Edge.model_validate_json(v) for v in rows]


def connected(db: Session, event: str) -> list[Edge]:
    """按 is_latest + source/target 复合索引同时返回入边与出边。"""
    rows = (
        db.connection()
        .exec_driver_sql(
            """SELECT edge_json FROM interaction_edges
               WHERE is_latest = 1 AND (source_event_id = ? OR target_event_id = ?)
               ORDER BY at_iso DESC, edge_id ASC, version DESC""",
            (event, event),
        )
        .fetchall()
    )
    return [Edge.model_validate_json(row[0]) for row in rows]


def _append(db: Session, edge: Edge) -> Edge:
    if edge.version > 1:
        db.connection().exec_driver_sql(
            "UPDATE interaction_edges SET is_latest = 0 WHERE edge_id = ? AND is_latest = 1",
            (edge.id,),
        )
    db.add(
        InteractionEdgeRow(
            edge_id=edge.id,
            version=edge.version,
            source_event_id=edge.source,
            target_event_id=edge.target,
            relation=edge.relation,
            state=edge.state,
            at_iso=edge.at.isoformat(),
            is_latest=True,
            edge_json=edge.model_dump_json(),
        )
    )
    db.flush()
    return edge


def link(
    db: Session,
    source: EventHit,
    target: EventHit,
    relation: Relation,
    strength: Strength,
    reason: str,
    actor: str | None,
) -> Edge:
    """手工连接或登记待核对建议。重复执行保留已有人工判定。"""
    a, b = source.record.event.id, target.record.event.id
    if a == b or not source.record.active or not target.record.active:
        raise ValueError("请选择两个不同且仍可核对的事件")
    key = edge_id(relation, a, b)
    existing = history(db, key)
    if existing:
        return existing[-1]
    return _append(
        db,
        Edge(
            id=key,
            source=a,
            target=b,
            relation=relation,
            strength=strength,
            reason=reason,
            state="pending",
            version=1,
            at=datetime.now(UTC),
            actor=actor,
        ),
    )


def review(
    db: Session, key: str, expected: int, state: Literal["confirmed", "rejected", "withdrawn"], reason: str, actor: str
) -> Edge:
    """并发审核校验修订号，仅显式人工操作可以更改判定。"""
    previous = history(db, key)
    if not previous:
        raise KeyError(key)
    old = previous[-1]
    if old.version != expected:
        raise KnowledgeConflict("关系已更新，请先核对最新决定")
    if old.state == state:
        return old
    return _append(
        db,
        old.model_copy(
            update=dict(version=expected + 1, state=state, reason=reason, actor=actor, at=datetime.now(UTC))
        ),
    )


_TITLE = re.compile(r"[《「『](.{1,96}?)[》」』]")
_THANKS = re.compile(r"感谢|谢谢|多谢|ありがとう|thank(?:s| you)", re.I)
_GROUP = re.compile(
    r"(?:感谢|谢谢|多谢)\s*(?:大家|各位|你们|诸位|所有(?:人|朋友|观众))|みんなありがとう|thank you everyone", re.I
)
_PERFORM = re.compile(
    r"(?:现在|这就|来给大家|开始|刚才|刚刚|已经|刚)(?:来|给大家)?(?:唱|演唱|演奏)|唱完|演唱完|演奏完|歌います"
)
_PROMISE = re.compile(r"稍后|明天|下次|待会|答应|一会|会唱|约好|约定|あとで")
_NEGATED = re.compile(r"没有|还没|不会|不想|别|不能|如果|假如|要是|并未|不打算|没法")
_REFERENCE = re.compile(r"(SC|留言|订单|消息)\s*[#＃]\s*([A-Za-z0-9_-]+)", re.I)
_NAMESPACES = {"sc": "sc", "留言": "chat", "消息": "chat", "订单": "gift"}


_Match = tuple[Relation, Strength, str]
_TOPIC_MIN = 0.55


def _suggest(a: Interaction, b: Interaction, *, same_session: bool) -> _Match | Literal["compare"] | None:
    first, second = a.media_offset_at or a.occurred or a.received, b.occurred or b.received
    if first is None or second is None or (b.until or second) < first:
        return None
    titles = set(_TITLE.findall(a.text)) & set(_TITLE.findall(b.text))
    named = bool(a.actor and a.actor.casefold() in b.text.casefold())
    references = _REFERENCE.findall(b.text)
    cited = same_session and any(
        _NAMESPACES[label.casefold()] == a.kind and value == a.upstream for label, value in references
    )
    if references and not cited:
        return None
    strength: Strength = "explicit" if a.identity == "platform" and a.occurred and second >= first else "possible"
    if _THANKS.search(b.text) and a.kind in {"sc", "gift", "guard", "chat"}:
        if cited:
            return "thanks", strength, "回应提到同类消息编号，需结合来源身份及时间核对"
        if same_session and a.kind in {"sc", "gift", "guard"} and _GROUP.search(b.text):
            return "thanks", "possible", "回应面向多人，无法仅据此确定个人或笔数"
        if named and same_session:
            return "thanks", "possible", "回应提到显示名，仍需核对同名观众与多笔互动"
        if a.kind in {"sc", "gift", "guard"} and not titles:
            return None
    if titles:
        if _PERFORM.search(b.text) and not (_PROMISE.search(b.text) or _NEGATED.search(b.text)):
            return "fulfillment", "possible", "相同作品名和演唱或完成表述，需回看原片核实履约"
        if _PROMISE.search(b.text) and not _NEGATED.search(b.text):
            return "reply", "possible", "回应提到相同作品及后续安排"
        return "reply", "topic", "仅出现相同作品名"
    if cited:
        return "reply", strength, "回应提到同类消息编号"
    if len(a.text.strip()) >= 5 and a.text.strip() in b.text:
        return "reply", "possible", "回应包含原句，需核对说话对象"
    if len(a.text.strip()) >= 4 and len(b.text.strip()) >= 4:
        return "compare"
    return None


def suggest(sid: int, eid: str, target_sid: int) -> list[Edge]:
    """只比较编辑选择的另一场或本场，不将同名不同主播的记录自动串联。"""
    matches: list[tuple[EventHit, _Match]] = []
    with get_session() as db:
        selected = lookup(db, sid, eid)
        if not selected.record.active:
            raise ValueError("源事件已被后续索引替代")
        before = (index_state(db, sid), index_state(db, target_sid))
        if not before[1]:
            raise ValueError("请先为目标场次建立互动索引")
        source = selected.record.event
        if selected.record.community != before[1].community:
            return []
        speech = active_records(db, target_sid, "speech")
        while batch := list(islice(speech, 128)):
            candidates = []
            texts = []
            for record in batch:
                event = record.event
                if source.id == event.id or (
                    source.revision
                    and source.revision == event.revision
                    and (event.offset or 0) <= (source.offset or 0)
                ):
                    continue
                rule = _suggest(source, event, same_session=sid == target_sid)
                if rule is not None:
                    candidates.append((record, rule))
                    if rule == "compare":
                        texts.append(event.text)
            scores = iter(text_similarity_many(source.text, texts, threshold=_TOPIC_MIN))
            for record, rule in candidates:
                if rule == "compare":
                    if next(scores) < _TOPIC_MIN:
                        continue
                    rule = ("reply", "topic", "仅文本主题相似")
                matches.append((EventHit(session_id=target_sid, record=record), rule))
    result = []
    pending = iter(matches)
    while chunk := list(islice(pending, 64)):
        with get_session(operation="interaction_suggest") as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            if before != (index_state(db, sid), index_state(db, target_sid)):
                raise KnowledgeConflict("互动索引已更新，请重新查找回应")
            if not lookup(db, sid, eid).record.active:
                raise KnowledgeConflict("来源已撤回，请重新查找回应")
            for target, match in chunk:
                if not lookup(db, target_sid, target.record.event.id).record.active:
                    raise KnowledgeConflict("目标已撤回，请重新查找回应")
                result.append(link(db, selected, target, *match, actor=None))
    return result
