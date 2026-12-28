# ruff: noqa: D100
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.analysis.hybrid import SearchUnavailable
from app.analysis.knowledge import (
    Category,
    Decision,
    KnowledgeConflict,
    ScopeKind,
    Statement,
    Version,
    automatic_enabled,
    create_entry,
    decide,
    scope_for,
    set_automatic,
    versions,
)
from app.analysis.knowledge_search import (
    SearchPage,
    VocabularyUse,
    rebuild_index,
    related,
    search,
    validate_query,
    vocabulary_uses,
)
from app.analysis.knowledge_sources import EvidenceView, LocalSource, capture
from app.analysis.vector_search import watch_scan
from app.db.session import get_session
from app.plugins.live_source import SourceError
from app.web.services.knowledge import resolve

router = APIRouter(prefix="/knowledge")
EntryId = Annotated[str, Path(pattern=r"^(?:[0-9a-f]{32}|[0-9a-f]{64})$")]


class EntryRequest(BaseModel):
    """创建人工知识或单独的出现、别名、关系记录。"""

    model_config = ConfigDict(extra="forbid")
    scope: ScopeKind
    session_id: int | None = Field(default=None, gt=0)
    statement: Statement
    sources: list[LocalSource] = Field(default_factory=list, max_length=32)


class ReviewRequest(BaseModel):
    """用打开编辑器时的版本校验并发修改。"""

    model_config = ConfigDict(extra="forbid")
    expected: int = Field(ge=1)
    action: Literal["confirm", "correct", "withdraw"]
    correction: Statement | None = None


class Accumulation(BaseModel):
    """是否将后续成功的分段摘要作为待审知识记录。"""

    model_config = ConfigDict(extra="forbid")
    enabled: bool


class EntryDetail(BaseModel):
    """版本、独立来源及同主题的其他解释。"""

    model_config = ConfigDict(extra="forbid")
    history: list[Version]
    sources: list[EvidenceView]
    conflicts: list[Version]
    first_occurrence: Version | None


def _actor(request: Request) -> str:
    return str(getattr(request.state, "auth_user", "local-admin"))


@router.get("")
def find_entries(
    request: Request,
    q: str = Query(default="", max_length=200),
    hybrid: bool = False,
    scope: ScopeKind | None = None,
    session_id: int | None = Query(default=None, gt=0),
    category: Category | None = None,
    decision: Decision | None = None,
    current_only: bool = False,
    effective_at: AwareDatetime | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> SearchPage:
    """按证据类型、确认状态、有效时点及用户可见的范围查找。"""
    actor = _actor(request)
    active = hybrid and bool(q.strip()) and decision != "withdrawn"
    with watch_scan(active) as check_scan, get_session() as db:
        if active:
            db.connection().exec_driver_sql("BEGIN")
        try:
            validate_query(q)
            selected = scope_for(db, scope, session_id, actor) if scope else None
        except (ValueError, SourceError) as exc:
            raise HTTPException(422, str(exc)) from exc
        try:
            result = search(
                db,
                actor,
                query=q,
                hybrid=hybrid,
                scope=selected,
                category=category,
                decision=decision,
                current_only=current_only,
                effective_at=effective_at,
                limit=limit,
                offset=offset,
            )
            if active:
                check_scan()
            return result
        except SearchUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc


@router.post("", status_code=201)
def add_entry(payload: EntryRequest, request: Request) -> Version:
    """从本库登记的素材或人工意见创建待核对条目。"""
    actor = _actor(request)
    with get_session(operation="knowledge_create") as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            scope = scope_for(db, payload.scope, payload.session_id, actor, initialize=True)
            evidence = []
            for source in payload.sources:
                if scope.kind in {"session", "room", "creator"} and source.session_id != payload.session_id:
                    if scope_for(db, scope.kind, source.session_id, actor, initialize=True).key != scope.key:
                        raise ValueError("所选来源不属于指定范围")
                ref = capture(db, source)
                if ref not in evidence:
                    evidence.append(ref)
            return create_entry(db, scope, payload.statement, evidence, actor=actor)
        except (ValueError, SourceError) as exc:
            raise HTTPException(422, str(exc)) from exc


@router.get("/accumulation")
def accumulation() -> Accumulation:
    """读取本媒体库的自动积累开关。"""
    with get_session() as db:
        return Accumulation(enabled=automatic_enabled(db))


@router.put("/accumulation")
def change_accumulation(payload: Accumulation) -> Accumulation:
    """控制此后产生的模型判断能否进入知识库。"""
    with get_session(operation="knowledge_switch") as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        set_automatic(db, payload.enabled)
    return payload


from app.web.contracts import KnowledgeRebuildResponse  # noqa: E402


@router.post("/rebuild-index", response_model=KnowledgeRebuildResponse)
def regenerate_index() -> dict[str, int]:
    """从保留的修订重建所有连接共用的知识库全文索引。"""
    with get_session(operation="knowledge_index") as db:
        return {"revisions": rebuild_index(db)}


@router.get("/{entry}")
def entry_details(entry: EntryId, request: Request, sequence: int | None = Query(default=None, ge=1)) -> EntryDetail:
    """归属不符或原件丢失时保留人工记录，避免指向其他文件。"""
    with get_session() as db:
        history = versions(db, entry)
        if not history or (
            history[-1].scope.kind == "user"
            and history[-1].scope.key != scope_for(db, "user", None, _actor(request)).key
        ):
            raise HTTPException(404, "知识记录不存在")
        chosen = next((v for v in history if v.sequence == sequence), None) if sequence is not None else history[-1]
        if chosen is None:
            raise HTTPException(404, "知识修订不存在")
        conflicts, first = related(db, chosen)
        return EntryDetail(
            history=history,
            sources=[resolve(db, s) for s in chosen.evidence],
            conflicts=conflicts,
            first_occurrence=first,
        )


@router.patch("/{entry}")
def review_entry(entry: EntryId, payload: ReviewRequest, request: Request) -> Version:
    """追加人工确认、纠正或撤销；原始证据及历史意见继续保留。"""
    with get_session(operation="knowledge_review") as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            return decide(db, entry, payload.expected, payload.action, _actor(request), payload.correction)
        except KeyError as exc:
            raise HTTPException(404, "知识记录不存在") from exc
        except KnowledgeConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.get("/{entry}/uses")
def entry_uses(
    entry: EntryId,
    sequence: int = Query(ge=1),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
) -> list[VocabularyUse]:
    """查看指定场次或主播词条版本的使用记录，包括撤销前已经产生的结果。"""
    with get_session() as db:
        item = next((v for v in versions(db, entry) if v.sequence == sequence), None)
        if item is None or item.scope.kind not in {"session", "creator"} or not item.statement.vocabulary:
            raise HTTPException(404, "词典修订不存在")
        return vocabulary_uses(db, entry, sequence, offset=offset, limit=limit)
