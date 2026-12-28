# ruff: noqa: D100
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.analysis.history_search import (
    ArchiveHit,
    ArchiveSession,
    ArchiveSource,
    InvalidArchiveQuery,
    catalog,
    search_archive,
)
from app.analysis.hybrid import SearchUnavailable
from app.analysis.interaction_evidence import EventKind
from app.analysis.interaction_graph import Edge, Relation, history, link, review, suggest
from app.analysis.interaction_index import EventPage, IndexState, InvalidEventQuery, list_events, lookup, refresh
from app.analysis.knowledge import KnowledgeConflict
from app.analysis.vector_search import watch_scan
from app.db.session import get_session
from app.recording.source_location import SourceLocation
from app.web.services.interactions import EventDetails, detail, endpoint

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


@router.get("/history/sessions")
def archive_sessions() -> list[ArchiveSession]:
    """列出可选的主播和待建立历史索引的场次。"""
    with get_session() as db:
        return catalog(db)


class LocatedArchiveHit(ArchiveHit):
    """命中筛选条件的本机副本及实际可回看的位置。"""

    model_config = ConfigDict(extra="forbid")
    location: SourceLocation | None


class LocatedArchivePage(BaseModel):
    """按原始事件身份计数，从符合筛选的副本中选择可播放的原片。"""

    model_config = ConfigDict(extra="forbid")
    items: list[LocatedArchiveHit]
    total: int
    indexed_sessions: int
    pending_sessions: int


@router.get("/history/search")
def find_history(
    request: Request,
    q: str = Query("", max_length=200),
    hybrid: bool = False,
    session_id: int | None = Query(None, gt=0),
    platform: str | None = Query(None, max_length=100),
    creator: str | None = Query(None, max_length=200),
    kind: EventKind | None = None,
    source: ArchiveSource | None = None,
    relation: Relation | None = None,
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
) -> LocatedArchivePage:
    """按时间、主播、来源和已确认的互动关系检索原片。"""
    active = hybrid and bool(q.strip())
    with watch_scan(active) as check_scan, get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        try:
            page = search_archive(
                db,
                q,
                actor=str(getattr(request.state, "auth_user", "local-admin")),
                hybrid=hybrid,
                session_id=session_id,
                platform=platform,
                creator=creator,
                kind=kind,
                source=source,
                relation=relation,
                since=since,
                until=until,
                offset=offset,
                limit=limit,
            )
            items = []
            for item in page.items:
                best = endpoint(db, item.hit)
                for sid in item.sessions:
                    if best.location and best.location.status == "located":
                        break
                    if sid != item.hit.session_id:
                        other = endpoint(db, lookup(db, sid, item.hit.record.event.id))
                        if other.location and (best.location is None or other.location.status == "located"):
                            best = other
                items.append(LocatedArchiveHit(hit=best.hit, sessions=item.sessions, location=best.location))
            page.verify_current()
            if active:
                check_scan()
            return LocatedArchivePage(
                items=items,
                total=page.total,
                indexed_sessions=page.indexed_sessions,
                pending_sessions=page.pending_sessions,
            )
        except InvalidArchiveQuery as exc:
            raise HTTPException(422, str(exc)) from exc
        except SearchUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc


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
        except InvalidEventQuery as exc:
            raise HTTPException(422, str(exc)) from exc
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
