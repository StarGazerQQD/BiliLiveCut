# ruff: noqa: D100
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, Response

from app.clipping.narrative import (
    NarrativeConflict,
    NarrativeDraft,
    NarrativeError,
    NarrativeView,
    compile_timeline,
    read_draft,
    save_draft,
)
from app.clipping.narrative_project import export_project
from app.core.media_usage import media_reference_scope
from app.db.session import get_session
from app.web.services.review_workflow import review_actor

router = APIRouter(prefix="/sessions/{session_id}/narrative")


def _admin(request: Request) -> None:
    if review_actor(request)[1] != "admin":
        raise HTTPException(403, "访问原片及剪辑工程需要管理员权限")


@router.get("")
def narrative(session_id: int, request: Request, candidate: int | None = Query(None, gt=0)) -> NarrativeView:
    """打开本场草稿或从候选的历史审核边界取得单区间草稿。"""
    _admin(request)
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        try:
            draft = read_draft(db, session_id, candidate)
            return compile_timeline(db, session_id, candidate, draft)[0]
        except KeyError as exc:
            raise HTTPException(404, "场次或候选不存在") from exc
        except NarrativeError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.post("/preview")
def preview_narrative(
    session_id: int, payload: NarrativeDraft, request: Request, candidate: int | None = Query(None, gt=0)
) -> NarrativeView:
    """用相同的工程时钟预览未保存的剪辑区间。"""
    _admin(request)
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        try:
            return compile_timeline(db, session_id, candidate, payload)[0]
        except KeyError as exc:
            raise HTTPException(404, "场次或候选不存在") from exc
        except NarrativeError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.put("")
@media_reference_scope()
def update_narrative(
    session_id: int, payload: NarrativeDraft, request: Request, candidate: int | None = Query(None, gt=0)
) -> NarrativeView:
    """在写事务中核对修订并保存顺序，随后只读解析预览。"""
    _admin(request)
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        try:
            saved = save_draft(db, session_id, candidate, payload)
        except KeyError as exc:
            raise HTTPException(404, "场次或候选不存在") from exc
        except NarrativeConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except NarrativeError as exc:
            raise HTTPException(422, str(exc)) from exc

    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        try:
            return compile_timeline(db, session_id, candidate, saved)[0]
        except KeyError as exc:
            raise HTTPException(404, "场次或候选不存在") from exc
        except NarrativeError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.get("/project", response_class=Response)
def download_project(
    session_id: int, request: Request, revision: int = Query(ge=0), candidate: int | None = Query(None, gt=0)
) -> Response:
    """下载所选修订的原片引用、可编辑字幕及弹幕标记。"""
    _admin(request)
    with get_session() as db:
        db.connection().exec_driver_sql("BEGIN")
        try:
            draft = read_draft(db, session_id, candidate)
            if draft.revision != revision:
                raise NarrativeConflict("草稿已更新，请重新预览后导出")
            view, paths = compile_timeline(db, session_id, candidate, draft)
            data = export_project(view, paths)
        except KeyError as exc:
            raise HTTPException(404, "场次或候选不存在") from exc
        except NarrativeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return Response(
        data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="session-{session_id}-edit-{revision}.zip"',
            "Cache-Control": "private, no-store",
        },
    )
