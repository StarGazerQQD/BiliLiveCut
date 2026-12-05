# ruff: noqa: D100
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.analysis.interaction_evidence import EventKind
from app.analysis.interaction_graph import Edge, Relation, history, link, review, suggest
from app.analysis.interaction_index import EventPage, IndexState, list_events, lookup, refresh
from app.analysis.knowledge import KnowledgeConflict
from app.db.session import get_session
from app.web.services.interactions import EventDetails, detail

router = APIRouter()
EventId = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]
Key = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
SessionId = Annotated[int, Path(gt=0)]


class LinkRequest(BaseModel):
    """编辑明确选择两个场次中的来源。"""

    model_config = ConfigDict(extra="forbid")
    target_session: int = Field(gt=0)
    target: Key
    relation: Relation
    reason: str = Field(min_length=1, max_length=500)


class DecisionRequest(BaseModel):
    """用户决定及其审阅时的关系版本。"""

    model_config = ConfigDict(extra="forbid")
    expected: int = Field(ge=1)
    state: Literal["confirmed", "rejected", "withdrawn"]
    reason: str = Field(min_length=1, max_length=500)


class CorrectionRequest(LinkRequest):
    """核对旧关系版本后原子更正目标或关系类型。"""

    expected: int = Field(ge=1)


def _actor(request: Request) -> str:
    return str(getattr(request.state, "auth_user", "local-admin"))


@router.post("/sessions/{sid}/interactions/refresh")
def build_index(sid: SessionId) -> IndexState:
    """显式更新采样前的互动与完整转写索引。"""
    try:
        return refresh(sid)
    except KeyError as exc:
        raise HTTPException(404, "场次不存在") from exc
    except KnowledgeConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(422, "互动档案或来源身份无法核对，请检查场次存储目录") from exc


@router.get("/sessions/{sid}/interactions")
def events(
    sid: SessionId,
    q: str = Query("", max_length=200),
    kind: EventKind | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
) -> EventPage:
    """在选定场次中检索互动、回应或观众身份。"""
    with get_session() as db:
        try:
            return list_events(db, sid, q, kind, offset, limit)
        except KeyError as exc:
            raise HTTPException(404, "场次不存在") from exc


@router.get("/sessions/{sid}/interactions/{eid}")
def get_event(sid: SessionId, eid: EventId) -> EventDetails:
    """查看原片及双向关联。"""
    with get_session() as db:
        try:
            return detail(db, lookup(db, sid, eid))
        except KeyError as exc:
            raise HTTPException(404, "互动事件不存在") from exc


@router.post("/sessions/{sid}/interactions/{eid}/suggest")
def propose(sid: SessionId, eid: EventId, target_session: int = Query(gt=0)) -> list[Edge]:
    """为单个已选事件在指定目标场次中查找疑似回应。"""
    try:
        return suggest(sid, eid, target_session)
    except KeyError as exc:
        raise HTTPException(404, "互动事件不存在") from exc
    except KnowledgeConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/sessions/{sid}/interactions/{eid}/links")
def create_link(sid: SessionId, eid: EventId, payload: LinkRequest, request: Request) -> Edge:
    """手工补充跨场次关联，保留两端原件。"""
    with get_session(operation="interaction_link") as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            return link(
                db,
                lookup(db, sid, eid),
                lookup(db, payload.target_session, payload.target),
                payload.relation,
                "manual",
                payload.reason,
                _actor(request),
            )
        except KeyError as exc:
            raise HTTPException(404, "关联端点不存在") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.patch("/interaction-links/{eid}")
def decide_link(eid: EventId, payload: DecisionRequest, request: Request) -> Edge:
    """确认、驳回或撤销关联。"""
    with get_session(operation="interaction_review") as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            return review(db, eid, payload.expected, payload.state, payload.reason, _actor(request))
        except KeyError as exc:
            raise HTTPException(404, "关联不存在") from exc
        except KnowledgeConflict as exc:
            raise HTTPException(409, str(exc)) from exc


@router.get("/interaction-links/{eid}/history")
def revisions(eid: EventId) -> list[Edge]:
    """复查曾经确认或驳回的理由。"""
    with get_session() as db:
        rows = history(db, eid)
        if not rows:
            raise HTTPException(404, "关联不存在")
        return rows


@router.post("/sessions/{sid}/interactions/{eid}/links/{old_id}/correct")
def correct_link(sid: SessionId, eid: EventId, old_id: EventId, payload: CorrectionRequest, request: Request) -> Edge:
    """一次提交撤销旧边并登记更正后的边，保留旧边的审阅历史。"""
    with get_session(operation="interaction_correct") as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            old = history(db, old_id)
            if not old or old[-1].source != eid:
                raise KeyError(old_id)
            if old[-1].state == "withdrawn":
                raise KnowledgeConflict("旧关系已撤销，请核对最新记录")
            actor = _actor(request)
            new = link(
                db,
                lookup(db, sid, eid),
                lookup(db, payload.target_session, payload.target),
                payload.relation,
                "manual",
                payload.reason,
                actor,
            )
            if new.id == old_id or new.state in {"withdrawn", "rejected"}:
                raise ValueError("请选择不同且仍待确认或已确认的关系")
            review(db, old_id, payload.expected, "withdrawn", payload.reason, actor)
            return new
        except KeyError as exc:
            raise HTTPException(404, "关系或端点不存在") from exc
        except KnowledgeConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
